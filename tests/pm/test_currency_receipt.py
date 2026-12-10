"""Launch currency: a repeat launch must not wait on a PM worker, and must still see every change."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from pm import paths
from tests.pm._fixtures import (
    client as client,  # noqa: PLC0414 -- the self-alias is load-bearing: it suppresses F811 for the pytest fixture parameter shadowing this import
    isolated_python as isolated_python,  # noqa: PLC0414 -- the self-alias is load-bearing: it suppresses F811 for the pytest fixture parameter shadowing this import
)
from tests.pm.test_worker import _current_environment

# Spawns children with a home it builds itself; the parent's must stay real.
pytestmark = [
    pytest.mark.real_machine_home,
    pytest.mark.skipif(sys.platform == "win32", reason="receipts are POSIX-only; Windows always asks a worker"),
]


@pytest.fixture
def workers(client, monkeypatch):
    """Every request that reached a PM worker process, by operation."""
    asked = []
    exchange = client._exchange

    def counted(process, message, **kwargs):
        asked.append(message["operation"])
        return exchange(process, message, **kwargs)

    monkeypatch.setattr(client, "_exchange", counted)
    monkeypatch.setattr(client, "is_runtime", lambda: False)
    return asked


def test_repeat_launch_answers_current_without_a_worker(client, workers, tmp_path, monkeypatch):
    _current_environment(tmp_path, monkeypatch, [])
    assert client.venv_is_current()
    assert len(workers) == 1, "the first launch must ask a worker"
    for _ in range(3):
        assert client.venv_is_current()
    assert len(workers) == 1, f"unchanged launches still waited on a PM worker: {workers}"


def test_the_startup_drift_check_reuses_the_launch_receipt(client, workers, tmp_path, monkeypatch):
    from pm import install

    _current_environment(tmp_path, monkeypatch, [])
    assert client.venv_is_current()
    monkeypatch.setattr(install, "venv_is_current", lambda **_: pytest.fail("the check was computed twice"))
    assert install.drift().get("venv") is None


def _change_lock(repo):
    (repo / "uv.lock").write_text("version = 2\n", encoding="utf-8")


def _change_layout(repo):
    (repo / "setup.cfg").write_text("[metadata]\n", encoding="utf-8")  # was only probed (absent), never read


def _change_facts(repo):
    from pm.environments import runtime_facts_path, selected_venv
    from pm.lock import Facts

    Facts(runtime_facts_path(repo)).record_state("venv", "0" * 64, [], environment=selected_venv(repo))


def _remove_venv(repo):
    from pm.environments import selected_venv

    (selected_venv(repo) / "pyvenv.cfg").unlink()


def _change_python_pin(repo):
    from pm.lock import Lockfile

    pins = Lockfile(paths.lockfile_path())
    pins.set_pin("python", "test.9", {"any": {"url": "https://example.invalid/python", "sha256": "9" * 64}})
    pins.save()


@pytest.mark.parametrize("change", [_change_lock, _change_layout, _change_facts, _remove_venv, _change_python_pin],
                         ids=["lock", "layout", "facts", "venv-gone", "pin"])
def test_any_changed_input_goes_back_to_the_worker(client, workers, tmp_path, monkeypatch, change):
    repo = _current_environment(tmp_path, monkeypatch, [])
    assert client.venv_is_current() and client.venv_is_current()
    assert len(workers) == 1
    change(repo)
    assert not client.venv_is_current()
    assert len(workers) == 2, "a changed input was answered from the receipt"
    assert not client.venv_is_current()
    assert len(workers) == 3, "a stale answer must never be cached"


def test_enabling_a_plugin_in_any_profile_goes_back_to_the_worker(client, workers, tmp_path, monkeypatch):
    plugin = tmp_path / "home/profiles/sibling/plugins/dependency"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: dependency\npython_dependencies: [fixture-dep==1]\n", encoding="utf-8")
    _current_environment(tmp_path, monkeypatch, [])
    assert client.venv_is_current() and client.venv_is_current()
    assert len(workers) == 1
    (plugin.parent.parent / "config.yaml").write_text("plugins:\n  enabled: [dependency]\n", encoding="utf-8")
    assert not client.venv_is_current(), "a newly enabled plugin member was hidden by the receipt"
    assert len(workers) == 2


def test_receipts_are_per_home_and_skip_explicit_questions(client, workers, tmp_path, monkeypatch):
    from pm.plugin_inputs import Members

    _current_environment(tmp_path, monkeypatch, [])
    assert client.venv_is_current()
    other = tmp_path / "other-home"
    monkeypatch.setenv("HERMES_HOME", str(other))
    client.venv_is_current()  # whatever the other home's answer, it is that home's own
    assert workers == ["venv_is_current_recorded"] * 2
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    assert client.venv_is_current()
    assert workers == ["venv_is_current_recorded"] * 2, "two homes must not evict each other's receipt"
    assert client.venv_is_current(extras=[], plugins=Members([]))
    assert workers[-1] == "venv_is_current", "an explicit question must always reach the worker"


def test_a_stale_answer_writes_no_receipt(client, workers, tmp_path, monkeypatch):
    from pm import currency_receipt

    repo = _current_environment(tmp_path, monkeypatch, [])
    (repo / "uv.lock").write_text("version = 2\n", encoding="utf-8")
    assert not client.venv_is_current()
    assert not currency_receipt.receipt_path(repo).exists()


def test_recording_refuses_writes_and_foreign_processes(tmp_path):
    from pm import currency_receipt

    source = tmp_path / "input"
    source.write_text("x", encoding="utf-8")
    with currency_receipt.recording() as wrote:
        source.read_text(encoding="utf-8-sig")
        (tmp_path / "output").write_text("y", encoding="utf-8")
    assert wrote.refused and not currency_receipt.write(tmp_path, wrote)
    with currency_receipt.recording() as ran:
        subprocess.run([sys.executable, "-c", "pass"], check=True)
    assert ran.refused and not currency_receipt.write(tmp_path, ran)
    with currency_receipt.recording() as read:
        source.read_text(encoding="utf-8-sig")
        (tmp_path / "absent").exists()
    assert read.refused is None
    assert {(kind, Path(path).name) for kind, path in read.inputs} >= {("f", "input"), ("s", "absent")}


def test_discarding_child_output_is_not_a_write(tmp_path):
    """git probes run with ``stdout=DEVNULL``; refusing that left every launch without a receipt."""
    from pm import currency_receipt

    with currency_receipt.recording() as recorded:
        subprocess.run(["git", "--version"], cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        with open(os.devnull, "w", encoding="utf-8") as sink:
            sink.write("discarded")
    assert recorded.refused is None


@pytest.mark.skipif(sys.platform != "darwin", reason="xcode-select exists on macOS only")
def test_the_developer_dir_probe_is_an_input_not_a_refusal():
    from pm import currency_receipt

    with currency_receipt.recording() as recorded:
        subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, check=False)
    assert recorded.refused is None
    assert ("l", currency_receipt._XCODE_SELECT_LINK) in recorded.inputs


def test_the_marker_probe_is_an_input_of_the_interpreter_file():
    from pm import currency_receipt, workspace

    with currency_receipt.recording() as recorded:
        subprocess.run([sys.executable, "-I", "-c", workspace._MARKER_ENVIRONMENT_PROBE],
                       capture_output=True, check=True)
    assert recorded.refused is None
    assert ("f", os.path.realpath(sys.executable)) in recorded.inputs
    with currency_receipt.recording() as other:
        subprocess.run([sys.executable, "-I", "-c", "pass"], check=True)
    assert other.refused


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_answers_are_tied_to_head(tmp_path, monkeypatch):
    from pm import currency_receipt

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args):
        done = subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        return done.stdout

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "one")
    with currency_receipt.recording() as recorded:
        git("rev-parse", "HEAD")
    assert recorded.refused is None
    assert currency_receipt.write(repo, recorded)
    assert currency_receipt.holds(repo)
    git("commit", "-q", "--allow-empty", "-m", "two")
    assert not currency_receipt.holds(repo), "a new commit must invalidate a git-derived answer"
    with currency_receipt.recording() as recorded:
        git("rev-parse", "HEAD")
    assert currency_receipt.write(repo, recorded) and currency_receipt.holds(repo)
    git("tag", "v9")
    assert not currency_receipt.holds(repo), "a new tag changes what `git describe` reports"
