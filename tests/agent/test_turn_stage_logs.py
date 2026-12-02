"""agent.log names every stage of a turn: a log reader can account for a short turn's wall time
without guessing. Turn setup and request prep get one line each, hooks log how long they ran,
tool lines split hook time from execution, and the API-call line carries time to first token."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agent.stage_clock import StageClock

FIRST_DELTA_DELAY_S = 0.15
HOOK_SLEEP_S = 0.05


def _ms(line: str, field: str) -> int:
    return int(re.search(rf"\b{field}_ms=(\d+)", line).group(1))


def test_stage_clock_laps_sum_to_the_total_and_flush_restarts():
    now = iter([0.0, 0.25, 0.30, 1.0, 1.5, 1.75]).__next__
    clock = StageClock(now=now)          # start 0.0
    clock.lap("prompt")                  # 0.25
    clock.lap("hooks")                   # 0.30
    clock.lap("prompt")                  # 1.0: repeated names accumulate
    assert clock.flush("persist") == "prompt_ms=950 hooks_ms=50 persist_ms=500 total_ms=1500"  # 1.5
    assert clock.flush("announce") == "announce_ms=250 total_ms=250"  # starts where the last flush ended


class _Provider(BaseHTTPRequestHandler):
    """OpenAI-compatible endpoint that waits before its first streamed delta."""

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        assert req.get("stream") is True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        time.sleep(FIRST_DELTA_DELAY_S)
        for delta, finish in (({"role": "assistant", "content": "ANSWER"}, None), ({}, "stop")):
            chunk = {"id": "m", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *a, **kw):
        pass


@pytest.fixture()
def provider_url():
    srv = HTTPServer(("127.0.0.1", 0), _Provider)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def test_a_turn_logs_setup_request_prep_hooks_and_ttft(provider_url, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    from hermes_cli.plugins import get_plugin_manager
    from run_agent import AIAgent

    def slow_context_hook(**_kw):
        time.sleep(HOOK_SLEEP_S)

    monkeypatch.setitem(get_plugin_manager()._hooks, "pre_llm_call", [slow_context_hook])
    agent = AIAgent(api_key="k", base_url=provider_url, provider="openai-compat", model="test-model",
                    max_iterations=2, enabled_toolsets=[], quiet_mode=True, skip_context_files=True,
                    skip_memory=True, save_trajectories=False, platform="cli", session_id="s-stages")
    try:
        with caplog.at_level(logging.DEBUG):
            result = agent.run_conversation("hello", conversation_history=[], task_id="t")
    finally:
        agent.close()
    assert result["final_response"] == "ANSWER"
    lines = [r.getMessage() for r in caplog.records]

    (setup,) = [m for m in lines if m.startswith("turn setup: ")]
    assert _ms(setup, "pre_llm_hooks") >= HOOK_SLEEP_S * 1000
    for stage in ("stage_message", "system_prompt", "session_row", "compaction", "memory_prefetch", "persist"):
        assert f"{stage}_ms=" in setup
    assert _ms(setup, "total") >= _ms(setup, "pre_llm_hooks")

    (prep,) = [m for m in lines if m.startswith("pre-API stages: ")]
    assert prep.startswith("pre-API stages: call=1 ") and "assemble_request_ms=" in prep

    (hook,) = [m for m in lines if m.startswith("hook timing: event=pre_llm_call ")]
    assert re.search(r"callbacks=test_turn_stage_logs\.[\w.<>]*slow_context_hook:\d+", hook)
    assert _ms(hook, "total") >= HOOK_SLEEP_S * 1000

    (api,) = [m for m in lines if m.startswith("API call #")]
    ttft = float(re.search(r" ttft=([\d.]+)s$", api).group(1))
    latency = float(re.search(r" latency=([\d.]+)s", api).group(1))
    assert FIRST_DELTA_DELAY_S <= ttft <= latency + 0.05


def test_fast_hooks_stay_out_of_the_info_log(caplog):
    from hermes_cli.plugins import PluginManager

    mgr = PluginManager()
    mgr._hooks["post_tool_call"] = [lambda **_kw: None]
    mgr._hooks["on_session_start"] = [lambda **_kw: time.sleep(HOOK_SLEEP_S)]
    with caplog.at_level(logging.DEBUG, logger="hermes_cli.plugins"):
        mgr.invoke_hook("post_tool_call", tool_name="read_file")
        mgr.invoke_hook("on_session_start")  # not a turn hot-path hook: never timed
    timing = [r for r in caplog.records if r.getMessage().startswith("hook timing:")]
    assert [r.levelno for r in timing] == [logging.DEBUG]
    assert "event=post_tool_call" in timing[0].getMessage()


@pytest.mark.parametrize(("command", "label"), [
    ("~/.hermes/agent-hooks/guard.sh --strict", "guard.sh"),
    ("python3 /opt/hooks/audit.py --token abc", "audit.py"),
    ("/usr/local/bin/notify", "notify"),
])
def test_shell_hook_timing_label_is_the_script_without_arguments(command, label):
    from agent.shell_hooks import ShellHookSpec, _make_callback

    spec = ShellHookSpec(event="pre_tool_call", command=command, matcher=None, timeout=5, fail_closed=False)
    assert _make_callback(spec).hook_label == label


def test_tool_line_splits_pre_tool_call_hook_time_from_execution(monkeypatch):
    import hermes_cli.plugins as plugins
    from agent.tool_executor import _run_agent_tool_execution_middleware
    from run_agent import AIAgent

    def slow_pre_tool_hooks(name, args, **_kw):
        time.sleep(HOOK_SLEEP_S)
        return None, None

    monkeypatch.setattr(plugins, "_dispatch_pre_tool_call_hooks", slow_pre_tool_hooks)
    agent = AIAgent(api_key="k", base_url="http://127.0.0.1:1/v1", provider="openai-compat", model="m",
                    enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True,
                    save_trajectories=False, platform="cli")
    try:
        managed = _run_agent_tool_execution_middleware(
            agent, function_name="read_file", function_args={"path": "x"}, effective_task_id="t",
            tool_call_id="c1", execute=lambda _args: "ok")
    finally:
        agent.close()
    assert managed.result == "ok"
    assert HOOK_SLEEP_S <= managed.pre_hook_s < 1.0

    from agent.tool_executor import _ToolCallRef
    ref = _ToolCallRef("read_file", {}, "t", "c1", [], pre_hook_s=0.3)
    assert ref.timing_fields(1.5) == " pre_hook_ms=300 exec_ms=1200"


def test_tool_worker_threads_keep_the_session_log_tag():
    """pre_tool_call hooks and tool internals log from worker threads; their lines must carry
    the turn's ``[session]`` tag or a log reader cannot match them to the turn."""
    from hermes_logging import clear_session_context, get_session_context, set_session_context
    from tools.thread_context import propagate_context_to_thread

    seen = []
    set_session_context("s-worker")
    try:
        worker = threading.Thread(target=propagate_context_to_thread(lambda: seen.append(get_session_context())))
        worker.start()
        worker.join()
    finally:
        clear_session_context()
    assert seen == ["s-worker"]
