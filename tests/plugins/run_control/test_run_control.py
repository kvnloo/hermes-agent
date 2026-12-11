import importlib.util
import json
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3] / "plugins" / "run-control" / "__init__.py"


@pytest.fixture()
def rc(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("run_control_under_test", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setenv("HERMES_RC_DIR", str(tmp_path / "rc"))
    for k in ("HERMES_RC_DELIVERABLES", "HERMES_RC_DEADLINE_S", "HERMES_RC_DRAFT_AFTER"):
        monkeypatch.delenv(k, raising=False)
    m.reset()
    return m


def test_declared_paths_only_from_output_sentences(rc):
    t = "Read /app/in.csv carefully. Write the answer to /app/out.json when done."
    assert rc.declared_paths(t) == ["/app/out.json"]


def test_snapshot_and_rollback_on_corruption(rc, tmp_path, monkeypatch):
    out = tmp_path / "o.json"
    monkeypatch.setenv("HERMES_RC_DELIVERABLES", str(out))
    rc.on_pre_llm_call(user_message="x")
    out.write_text('{"a": 1}')
    rc.on_post_tool_call()
    out.write_text("{broken")  # agent clobbers it
    rc.on_post_tool_call()
    rc.on_session_end()
    assert json.loads(out.read_text()) == {"a": 1}


def test_deleted_deliverable_restored(rc, tmp_path, monkeypatch):
    out = tmp_path / "r.txt"
    monkeypatch.setenv("HERMES_RC_DELIVERABLES", str(out))
    rc.on_pre_llm_call(user_message="x")
    out.write_text("hello")
    rc.on_post_tool_call()
    out.unlink()
    rc.on_session_end()
    assert out.read_text() == "hello"


def test_draft_nudge_after_n_calls_once(rc, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_RC_DELIVERABLES", str(tmp_path / "none.txt"))
    monkeypatch.setenv("HERMES_RC_DRAFT_AFTER", "2")
    rc.on_pre_llm_call(user_message="x")
    assert rc.on_transform_tool_result(result="r") is None
    rc.on_post_tool_call()
    rc.on_post_tool_call()
    assert "first draft" in rc.on_transform_tool_result(result="r")
    assert rc.on_transform_tool_result(result="r") is None


def test_deadline_nudges_fire_once_each(rc, monkeypatch):
    monkeypatch.setenv("HERMES_RC_DEADLINE_S", "100")
    rc.on_pre_llm_call(user_message="x")
    rc._S["t0"] = time.time() - 60
    assert "50%" in rc.on_pre_llm_call(user_message="x")["context"]
    assert rc.on_pre_llm_call(user_message="x") is None
    rc._S["t0"] = time.time() - 95
    assert "92%" in rc.on_transform_tool_result(result="r")


def test_two_strike_breaker_and_reset(rc):
    rc.on_post_api_request(finish_reason="length")
    assert rc.on_transform_tool_result(result="r") is None
    rc.on_post_api_request(finish_reason="length")
    assert "in parts" in rc.on_transform_tool_result(result="r")
    assert rc.on_transform_tool_result(result="r") is None  # one-shot
    rc.on_post_api_request(finish_reason="stop")
    rc.on_post_api_request(finish_reason="length")
    assert rc.on_transform_tool_result(result="r") is None  # a normal reply reset the strike count


def test_pre_verify_continues_once_when_missing(rc, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_RC_DELIVERABLES", str(tmp_path / "m.txt"))
    rc.on_pre_llm_call(user_message="x")
    assert rc.on_pre_verify()["action"] == "continue"
    assert rc.on_pre_verify() is None


def test_inert_without_config(rc):
    assert rc.on_pre_llm_call(user_message="just chat") is None
    assert rc.on_transform_tool_result(result="r") is None
    assert rc.on_pre_verify() is None
