"""``hook-probe`` control verb: one harmless tool call through the gateway's in-process pre_tool_call chain.

A reload-plugins once left tool calls inside the long-lived gateway hanging on a pre_tool_call callback
while ``identify`` kept answering; a fresh-process probe cannot see that. The verb runs
``resolve_pre_tool_block("read_file", ...)`` on the executor turn bodies use, bounded, and a hang answers
``ok=false`` without ever holding the control loop.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from gateway.control_socket import GatewayControlServer
from gateway.run_hook_probe_verb import hook_probe_verb


def _runner(tmp_path, profiles=None):
    pool = concurrent.futures.ThreadPoolExecutor(thread_name_prefix="hermes-gateway")
    return SimpleNamespace(
        _get_executor=lambda: pool, _served_profile_homes=profiles or {},
        _primary_profile_name="default", _pool=pool)


def _call(server, verb, params=None):
    raw = json.dumps({"verb": verb, "id": 1, **({"params": params} if params else {})}).encode()
    return json.loads(server.handle_request_line(raw).decode())


def test_clean_chain_is_ok_and_runs_on_the_turn_executor(tmp_path, monkeypatch):
    seen = {}

    def fake(tool_name, args, **kw):
        seen["tool"], seen["path"] = tool_name, args["path"]
        seen["thread"] = threading.current_thread().name
        seen["existed"] = Path(args["path"]).exists()
        return None

    monkeypatch.setattr("hermes_cli.plugins.resolve_pre_tool_block", fake)
    runner = _runner(tmp_path)
    result = hook_probe_verb(runner)({})
    assert result["ok"] is True and result["blocked_reason"] is None
    assert isinstance(result["elapsed_ms"], int)
    assert seen["tool"] == "read_file" and seen["existed"] is True
    assert seen["thread"].startswith("hermes-gateway")  # the executor turn bodies use
    assert not Path(seen["path"]).exists()  # temp file cleaned up


def test_a_block_is_reported_not_swallowed(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.resolve_pre_tool_block", lambda *a, **k: "BLOCKED: nope")
    result = hook_probe_verb(_runner(tmp_path))({})
    assert result["ok"] is False and result["blocked_reason"] == "BLOCKED: nope"


def test_a_raising_chain_is_ok_false(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("hook exploded")

    monkeypatch.setattr("hermes_cli.plugins.resolve_pre_tool_block", boom)
    result = hook_probe_verb(_runner(tmp_path))({})
    assert result["ok"] is False and "hook exploded" in result["blocked_reason"]


def test_hung_hook_times_out_within_bound_and_identify_still_answers(tmp_path, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr("hermes_cli.plugins.resolve_pre_tool_block",
                        lambda *a, **k: release.wait(30) and None)
    runner = _runner(tmp_path)
    server = GatewayControlServer(home=tmp_path, verb_handlers={"hook-probe": hook_probe_verb(runner, bound_s=0.5)})
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as control:  # the control-socket workers
            started = time.monotonic()
            probe = control.submit(_call, server, "hook-probe")
            time.sleep(0.1)  # probe is now stuck in the hook
            ident = _call(server, "identify")
            assert ident["ok"] is True  # control loop not held
            assert time.monotonic() - started < 0.4
            answer = probe.result(timeout=5)
            elapsed = time.monotonic() - started
        assert answer["ok"] is True  # envelope ok; the probe result says the chain is stuck
        assert answer["result"]["ok"] is False
        assert "timed out" in answer["result"]["blocked_reason"]
        assert 400 <= answer["result"]["elapsed_ms"] < 2000
        assert elapsed < 2.0
    finally:
        release.set()
        runner._pool.shutdown(wait=False)


def test_unserved_profile_is_refused_without_running_the_chain(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr("hermes_cli.plugins.resolve_pre_tool_block", lambda *a, **k: called.append(1))
    result = hook_probe_verb(_runner(tmp_path))({"profile": "ghost"})
    assert result["ok"] is False and "not served" in result["blocked_reason"]
    assert called == []


def test_served_profile_runs_under_its_scope(tmp_path, monkeypatch):
    entered = []

    class _Scope:
        def __enter__(self):
            entered.append("in")

        def __exit__(self, *a):
            entered.append("out")

    monkeypatch.setattr("gateway.run._profile_runtime_scope", lambda home, **k: (entered.append(home), _Scope())[1])
    monkeypatch.setattr("hermes_cli.plugins.resolve_pre_tool_block", lambda *a, **k: None)
    home = tmp_path / "profiles" / "tek"
    result = hook_probe_verb(_runner(tmp_path, {"tek": home}))({"profile": "tek"})
    assert result["ok"] is True
    assert entered == [home, "in", "out"]


def test_verb_is_registered_in_bootstrap():
    src = (Path(__file__).parents[2] / "gateway" / "run_bootstrap.py").read_text()
    assert '"hook-probe": hook_probe_verb(runner)' in src
