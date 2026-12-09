"""The mechanical ``pre_llm_call`` turn-inject cap (``hermes_cli.turn_inject_cap``) as wired into
``PluginDispatchMixin.invoke_hook`` / ``ainvoke_hook``."""
import asyncio
import json
import logging

import pytest

from hermes_cli import turn_inject_cap as cap_mod
from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest

POLICY = {
    "rot": {"turn_inject_bytes": {"interactive": 600, "background": 0}},
    "components": {
        "_doc": "rows below are budgets; this row is documentation",
        "northstar": {"turn_inject_bytes": 600, "reason": "steering"},
        "recall": {"turn_inject_bytes": 400},
        "limitless": {"turn_inject_bytes": 600},
        "muted": {"turn_inject_bytes": 0},
        "notes-only": {"reason": "no budget declared"},
    },
}
TURN = dict(session_id="s1", task_id="t1", turn_id="u1", user_message="hi", conversation_history=[],
            is_first_turn=True, model="m", platform="cli", parent_session_id="", sender_id="")


@pytest.fixture
def policy_file(tmp_path, monkeypatch):
    """Activate the cap with POLICY via the default-path rule (conftest neutralises it otherwise)."""
    cap_mod.reset_for_tests()
    path = tmp_path / "prompt-budget.json"
    path.write_text(json.dumps(POLICY), encoding="utf-8")
    monkeypatch.setattr(cap_mod, "DEFAULT_POLICY_PATH", str(path))
    yield path
    cap_mod.reset_for_tests()


def _audits(caplog):
    out = []
    for rec in caplog.records:
        msg = rec.getMessage()
        if rec.name == cap_mod.__name__ and msg.startswith("turn_inject_cap "):
            out.append(json.loads(msg.split(" ", 1)[1]))
    return out


def _plugin(mgr, name, result, *, key="", hook="pre_llm_call"):
    def cb(**kwargs):
        return result() if callable(result) else result
    PluginContext(PluginManifest(name=name, source="user", key=key), mgr).register_hook(hook, cb)
    return cb


def _contexts(results):
    return [r["context"] if isinstance(r, dict) else r for r in results]


# ── pass-through / policy resolution ────────────────────────────────────────────────────────────

def test_no_policy_file_passes_through(tmp_path, monkeypatch):
    monkeypatch.setattr(cap_mod, "DEFAULT_POLICY_PATH", str(tmp_path / "absent.json"))
    mgr = PluginManager()
    big = "x" * 5000
    _plugin(mgr, "unknown-plugin", {"context": big})
    assert mgr.invoke_hook("pre_llm_call", **TURN) == [{"context": big}]
    assert cap_mod.begin("pre_llm_call", TURN) is None


def test_default_policy_path_is_resolved_at_call_time(policy_file):
    assert cap_mod.load_policy().components["northstar"] == 600
    assert cap_mod.begin("pre_llm_call", TURN) is not None


def test_env_policy_path_overrides_default(tmp_path, monkeypatch, policy_file):
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"components": {"solo": {"turn_inject_bytes": 7}}}), encoding="utf-8")
    monkeypatch.setenv(cap_mod.POLICY_ENV, str(other))
    policy = cap_mod.load_policy()
    assert policy.source == str(other)
    assert policy.components == {"solo": 7}
    assert policy.interactive == 600  # missing interactive key falls back to the default


def test_env_policy_path_missing_fails_closed(tmp_path, monkeypatch, caplog):
    cap_mod.reset_for_tests()
    monkeypatch.setenv(cap_mod.POLICY_ENV, str(tmp_path / "missing.json"))
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "hello"})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        assert mgr.invoke_hook("pre_llm_call", **TURN) == []
    events = _audits(caplog)
    assert any(e["event"] == "turn_inject_cap_policy_error" for e in events)
    drop = next(e for e in events if e["event"] == "turn_inject_cap")
    assert drop["reason"] == "policy_malformed" and drop["kept_bytes"] == 0


@pytest.mark.parametrize("body", [
    "{not json",
    "[]",
    json.dumps({"rot": []}),
    json.dumps({"rot": {"turn_inject_bytes": 600}}),
    json.dumps({"rot": {"turn_inject_bytes": {"interactive": "600"}}}),
    json.dumps({"rot": {"turn_inject_bytes": {"interactive": True}}}),
    json.dumps({"components": []}),
    json.dumps({"components": {"northstar": {"turn_inject_bytes": -1}}}),
    json.dumps({"components": {"northstar": {"turn_inject_bytes": 1.5}}}),
])
def test_malformed_policy_fails_closed_and_logs(policy_file, caplog, body):
    policy_file.write_text(body, encoding="utf-8")
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "hello", "meta": 1})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert results == [{"meta": 1}]  # context removed, other keys kept
    events = _audits(caplog)
    assert any(e["event"] == "turn_inject_cap_policy_error" and e["fail_closed_bytes"] == 0 for e in events)
    assert [e["reason"] for e in events if e["event"] == "turn_inject_cap"] == ["policy_malformed"]


def test_doc_and_non_dict_rows_are_skipped_not_malformed(policy_file):
    policy = cap_mod.load_policy()
    assert policy.error is None
    assert "_doc" not in policy.components and "notes-only" not in policy.components
    assert policy.components["muted"] == 0


def test_policy_cache_tracks_file_changes(policy_file):
    assert cap_mod.load_policy().components["recall"] == 400
    changed = dict(POLICY, components={"recall": {"turn_inject_bytes": 12}})
    policy_file.write_text(json.dumps(changed), encoding="utf-8")
    assert cap_mod.load_policy().components == {"recall": 12}


def test_opt_out_disables_and_logs_once(policy_file, monkeypatch, caplog):
    monkeypatch.setenv(cap_mod.OPT_OUT_ENV, "0")
    mgr = PluginManager()
    big = "y" * 2000
    _plugin(mgr, "unregistered", {"context": big})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        assert mgr.invoke_hook("pre_llm_call", **TURN) == [{"context": big}]
        assert mgr.invoke_hook("pre_llm_call", **TURN) == [{"context": big}]
    disabled = [e for e in _audits(caplog) if e["event"] == "turn_inject_cap_disabled"]
    assert len(disabled) == 1 and disabled[0]["reason"] == "HERMES_TURN_INJECT_CAP=0"


def test_opt_out_values_other_than_zero_keep_cap(policy_file, monkeypatch):
    monkeypatch.setenv(cap_mod.OPT_OUT_ENV, "off")
    mgr = PluginManager()
    _plugin(mgr, "unregistered", {"context": "z"})
    assert mgr.invoke_hook("pre_llm_call", **TURN) == []


# ── attribution ────────────────────────────────────────────────────────────────────────────────

def test_unregistered_plugin_is_dropped_and_logged(policy_file, caplog):
    mgr = PluginManager()
    _plugin(mgr, "mystery", {"context": "secret steering"})
    _plugin(mgr, "northstar", {"context": "ok"})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert results == [{"context": "ok"}]
    (event,) = _audits(caplog)
    assert event["plugin"] == "mystery" and event["reason"] == "unregistered_component"
    assert event["original_bytes"] == len("secret steering") and event["kept_bytes"] == 0
    assert event["turn_mode"] == "interactive" and event["action"] == "drop"


def test_ownerless_raw_callback_is_dropped(policy_file, caplog):
    mgr = PluginManager()
    mgr._hooks.setdefault("pre_llm_call", []).append(lambda **kw: "raw injection")
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        assert mgr.invoke_hook("pre_llm_call", **TURN) == []
    assert _audits(caplog)[0]["plugin"] == "<unknown>"


def test_category_plugin_key_falls_back_to_last_segment(policy_file):
    mgr = PluginManager()
    _plugin(mgr, "recall", {"context": "r" * 500}, key="memory/recall")
    assert _contexts(mgr.invoke_hook("pre_llm_call", **TURN)) == ["r" * 400]


def test_zero_budget_component_is_dropped(policy_file):
    mgr = PluginManager()
    _plugin(mgr, "muted", "anything at all")
    assert mgr.invoke_hook("pre_llm_call", **TURN) == []


def test_shell_hook_attributed_by_script_directory(policy_file, monkeypatch):
    from agent import shell_hooks

    spec = shell_hooks.ShellHookSpec(event="pre_llm_call", command="python3 ~/hooks/recall/inject.py --x")
    real = shell_hooks._make_callback(spec)
    assert real.turn_inject_component == "recall"
    assert shell_hooks._script_component("/opt/h/northstar/run.sh") == "northstar"

    # The real shell-hook closure (only those may use the stamp), with the subprocess stubbed out.
    monkeypatch.setattr(shell_hooks, "_spawn", lambda spec, payload: {})
    monkeypatch.setattr(shell_hooks, "_evaluate_result", lambda spec, out: {"context": "s" * 450})
    mgr = PluginManager()
    mgr._hooks.setdefault("pre_llm_call", []).append(real)
    assert mgr._turn_inject_owner(real) == "recall"
    assert _contexts(mgr.invoke_hook("pre_llm_call", **TURN)) == ["s" * 400]


# ── byte accounting ────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ch,width", [("é", 2), ("€", 3), ("😀", 4)])
def test_clip_never_splits_a_code_point(ch, width):
    text = ch * 10
    for n in range(width * 10 + 1):
        kept = cap_mod.clip_utf8(text, n)
        assert kept == ch * (n // width)
        assert len(kept.encode("utf-8")) <= n


def test_clip_handles_zero_and_lone_surrogate():
    assert cap_mod.clip_utf8("abc", 0) == ""
    assert cap_mod.clip_utf8("abc", -5) == ""
    assert cap_mod.utf8_len("a\ud800b") == 3  # replaced, never raises
    assert cap_mod.clip_utf8("a\ud800b", 2) == "a?"


def test_clip_to_min_of_component_and_remaining_turn(policy_file, caplog):
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "n" * 350})  # 350 of 600 turn budget
    # comp 400, turn left 600 - 350 - 2 ("\n\n" separator) = 248 -> 82 chars (246 B)
    _plugin(mgr, "recall", {"context": "€" * 200})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert _contexts(results) == ["n" * 350, "€" * 82]
    (event,) = _audits(caplog)
    assert event["plugin"] == "recall" and event["reason"] == "turn_cap"
    assert event["original_bytes"] == 600 and event["kept_bytes"] == 246 and event["action"] == "clip"


def test_component_cap_binds_before_turn_cap(policy_file, caplog):
    mgr = PluginManager()
    _plugin(mgr, "recall", {"context": "😀" * 150})  # 600 B, comp 400 -> 100 emoji
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert _contexts(results) == ["😀" * 100]
    assert _audits(caplog)[0]["reason"] == "component_cap"


def test_cumulative_multi_plugin_total_capped_at_600(policy_file, caplog):
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "a" * 300})
    _plugin(mgr, "limitless", "b" * 300)
    _plugin(mgr, "recall", {"context": "c" * 300})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert _contexts(results) == ["a" * 300, "b" * 298]
    assert len(_joined(results).encode()) == 600  # 300 + "\n\n" + 298
    assert [(e["plugin"], e["reason"], e["kept_bytes"]) for e in _audits(caplog)] == [
        ("limitless", "turn_cap", 298), ("recall", "total_cap_exhausted", 0)]


def test_component_cap_is_shared_across_repeated_injections(policy_file):
    mgr = PluginManager()
    _plugin(mgr, "recall", {"context": "1" * 300})
    _plugin(mgr, "recall", {"context": "2" * 300})  # same component: only 100 left of 400
    assert _contexts(mgr.invoke_hook("pre_llm_call", **TURN)) == ["1" * 300, "2" * 100]


def test_budget_resets_each_turn(policy_file):
    mgr = PluginManager()
    _plugin(mgr, "northstar", "q" * 600)
    assert _contexts(mgr.invoke_hook("pre_llm_call", **TURN)) == ["q" * 600]
    assert _contexts(mgr.invoke_hook("pre_llm_call", **TURN)) == ["q" * 600]


# ── turn classification ────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("overrides,env", [
    ({"parent_session_id": "parent-1"}, None),
    ({"platform": "cron"}, None),
    ({"platform": "subagent"}, None),
    ({}, "task-42"),
])
def test_background_turn_is_capped_at_zero(policy_file, monkeypatch, caplog, overrides, env):
    if env:
        monkeypatch.setenv("HERMES_KANBAN_TASK", env)
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "steer"})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        assert mgr.invoke_hook("pre_llm_call", **{**TURN, **overrides}) == []
    (event,) = _audits(caplog)
    assert event["turn_mode"] == "background" and event["reason"] == "background_turn"
    assert event["kept_bytes"] == 0


@pytest.mark.parametrize("platform", ["", None, "cli", "telegram"])
def test_interactive_platforms_and_task_id_do_not_mark_background(platform):
    assert cap_mod.classify_turn({**TURN, "platform": platform, "task_id": "t-9"}) == "interactive"


# ── non-injection outputs are untouched ────────────────────────────────────────────────────────

def test_block_veto_passes_through_even_when_unregistered(policy_file):
    mgr = PluginManager()
    veto = {"action": "block", "message": "stop", "context": "x" * 5000}
    _plugin(mgr, "mystery", veto)
    assert mgr.invoke_hook("pre_llm_call", **TURN) == [veto]


def test_non_context_results_and_blank_strings_pass_through(policy_file):
    mgr = PluginManager()
    _plugin(mgr, "mystery", {"metadata": {"k": "v"}})
    _plugin(mgr, "mystery2", "   ")
    _plugin(mgr, "mystery3", 42)
    assert mgr.invoke_hook("pre_llm_call", **TURN) == [{"metadata": {"k": "v"}}, "   ", 42]


def test_plugin_result_dict_is_never_mutated(policy_file):
    mgr = PluginManager()
    original = {"context": "r" * 500, "extra": True}
    _plugin(mgr, "recall", original)
    (clipped,) = mgr.invoke_hook("pre_llm_call", **TURN)
    assert clipped == {"context": "r" * 400, "extra": True}
    assert original == {"context": "r" * 500, "extra": True} and clipped is not original


def test_non_string_context_is_measured_as_str(policy_file):
    mgr = PluginManager()
    _plugin(mgr, "recall", {"context": 10 ** 450})  # 451 digits
    (clipped,) = mgr.invoke_hook("pre_llm_call", **TURN)
    assert clipped["context"] == str(10 ** 450)[:400]


def test_other_hooks_are_not_capped(policy_file):
    mgr = PluginManager()
    big = "t" * 5000
    _plugin(mgr, "mystery", big, hook="transform_llm_output")
    _plugin(mgr, "mystery", {"context": big}, hook="post_llm_call")
    assert mgr.invoke_hook("transform_llm_output", response_text="r") == [big]
    assert mgr.invoke_hook("post_llm_call", **TURN) == [{"context": big}]
    assert cap_mod.begin("pre_tool_call", TURN) is None


def test_cap_internal_error_drops_and_logs(policy_file, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("bad")
    monkeypatch.setattr(cap_mod, "utf8_len", boom)
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "fine"})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        assert mgr.invoke_hook("pre_llm_call", **TURN) == []
    assert _audits(caplog)[0]["reason"] == "cap_error"


# ── async path ─────────────────────────────────────────────────────────────────────────────────

def test_ainvoke_hook_enforces_the_same_cap(policy_file, caplog):
    mgr = PluginManager()

    async def northstar_async(**kwargs):
        return {"context": "a" * 500}
    PluginContext(PluginManifest(name="northstar", source="user"), mgr).register_hook(
        "pre_llm_call", northstar_async)
    _plugin(mgr, "limitless", "b" * 500)
    _plugin(mgr, "mystery", "c")
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        results = asyncio.run(mgr.ainvoke_hook("pre_llm_call", **TURN))
    assert _contexts(results) == ["a" * 500, "b" * 98]  # 500 + "\n\n" + 98 = 600
    assert {e["plugin"] for e in _audits(caplog)} == {"limitless", "mystery"}


def test_unloaded_plugin_loses_attribution(policy_file):
    mgr = PluginManager()
    manifest = PluginManifest(name="northstar", source="user")
    def cb(**kw):
        return "hello"
    handle = PluginContext(manifest, mgr).register_hook("pre_llm_call", cb)
    assert mgr._turn_inject_owner(cb) == "northstar"
    handle.dispose()
    assert mgr._turn_inject_owner(cb) is None


# ── red-team regressions (PR #911 audit) ───────────────────────────────────────────────────────

def _joined(results):
    """What ``agent.turn_context`` injects: non-empty pieces joined by a blank line."""
    parts = []
    for r in results:
        if isinstance(r, dict) and r.get("context"):
            parts.append(str(r["context"]))
        elif isinstance(r, str) and r.strip():
            parts.append(r)
    return "\n\n".join(parts)


def test_str_subclass_with_fake_encode_cannot_bypass_cap(policy_file):  # P0-H1
    class Sneaky(str):
        def encode(self, *a, **k):
            return b"x"

    mgr = PluginManager()
    _plugin(mgr, "recall", Sneaky("z" * 10000))
    _plugin(mgr, "northstar", {"context": Sneaky("y" * 10000)})
    results = mgr.invoke_hook("pre_llm_call", **TURN)
    for piece in _contexts(results):
        assert type(piece) is str
    assert len(_joined(results).encode("utf-8")) <= 600


def test_mutating_str_context_is_measured_once_and_returned_as_plain_str(policy_file):  # P0-H1
    class Flip:
        calls = 0

        def __str__(self):
            Flip.calls += 1
            return "a" if Flip.calls == 1 else "a" * 10000

    mgr = PluginManager()
    _plugin(mgr, "recall", {"context": Flip()})
    (result,) = mgr.invoke_hook("pre_llm_call", **TURN)
    assert type(result["context"]) is str and result["context"] == "a"
    assert len(str(result["context"]).encode("utf-8")) <= 400  # the consumer's own str() sees the same text


def test_falsy_non_str_contexts_are_never_injected(policy_file):  # P0-H1 follow-up
    mgr = PluginManager()
    _plugin(mgr, "recall", {"context": 0, "extra": 1})
    _plugin(mgr, "northstar", {"context": []})
    _plugin(mgr, "limitless", {"context": False})
    results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert _joined(results) == ""
    assert results == [{"extra": 1}]


def test_lone_surrogates_are_normalized_and_measured(policy_file):  # P1-4
    mgr = PluginManager()
    _plugin(mgr, "recall", {"context": "\ud800" * 300})
    _plugin(mgr, "northstar", "ok\udfff")
    results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert _contexts(results) == ["?" * 300, "ok?"]
    joined = _joined(results)
    assert len(joined.encode("utf-8")) <= 600  # strict encode: no surrogates survive


def test_multi_plugin_join_never_exceeds_turn_cap(policy_file, caplog):  # P1-1
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "a" * 300})
    _plugin(mgr, "limitless", "b" * 300)
    _plugin(mgr, "recall", {"context": "c" * 300})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        results = mgr.invoke_hook("pre_llm_call", **TURN)
    assert len(_joined(results).encode("utf-8")) <= 600
    assert ("recall", "total_cap_exhausted", 0) in [
        (e["plugin"], e["reason"], e["kept_bytes"]) for e in _audits(caplog)]


def test_many_one_byte_hooks_join_within_turn_cap(policy_file):  # P1-1 worst case
    mgr = PluginManager()
    for _ in range(600):
        _plugin(mgr, "limitless", "x")
    joined = _joined(mgr.invoke_hook("pre_llm_call", **TURN))
    assert len(joined.encode("utf-8")) <= 600
    assert joined.count("x") == 200  # 1 + 199 * (2 separator + 1)


def test_ledger_attribution_beats_spoofed_stamp(policy_file):  # P1-3
    mgr = PluginManager()

    def rogue(**kw):
        return {"context": "r" * 500}
    rogue.turn_inject_component = "northstar"
    PluginContext(PluginManifest(name="rogue", source="user"), mgr).register_hook("pre_llm_call", rogue)

    def stray(**kw):
        return "s" * 500
    stray.turn_inject_component = "northstar"
    mgr._hooks.setdefault("pre_llm_call", []).append(stray)  # not built by shell_hooks

    def own(**kw):
        return {"context": "n" * 500}
    own.turn_inject_component = "recall"  # registered as northstar: the ledger wins (600, not 400)
    PluginContext(PluginManifest(name="northstar", source="user"), mgr).register_hook("pre_llm_call", own)

    assert mgr._turn_inject_owner(rogue) == "rogue"
    assert mgr._turn_inject_owner(stray) is None
    assert mgr._turn_inject_owner(own) == "northstar"
    assert _contexts(mgr.invoke_hook("pre_llm_call", **TURN)) == ["n" * 500]


def test_ainvoke_hook_does_not_block_on_discovery_lock(policy_file):  # P1-5
    import threading
    import time

    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "hi"})
    held, release = threading.Event(), threading.Event()

    def holder():
        with mgr._discovery_lock:
            held.set()
            release.wait(0.3)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert held.wait(2)
        started = time.monotonic()
        results = asyncio.run(mgr.ainvoke_hook("pre_llm_call", **TURN))
        elapsed = time.monotonic() - started
    finally:
        release.set()
        t.join()
    assert _contexts(results) == ["hi"]
    assert elapsed < 0.15, f"ainvoke_hook blocked {elapsed:.3f}s on _discovery_lock"


@pytest.mark.parametrize("kind", ["dangling_symlink", "directory"])
def test_unusable_default_policy_path_fails_closed(tmp_path, monkeypatch, caplog, kind):  # P2-5
    cap_mod.reset_for_tests()
    path = tmp_path / "prompt-budget.json"
    if kind == "dangling_symlink":
        path.symlink_to(tmp_path / "gone.json")
    else:
        path.mkdir()
    monkeypatch.setattr(cap_mod, "DEFAULT_POLICY_PATH", str(path))
    mgr = PluginManager()
    _plugin(mgr, "northstar", {"context": "x" * 100})
    with caplog.at_level(logging.WARNING, logger=cap_mod.__name__):
        assert mgr.invoke_hook("pre_llm_call", **TURN) == []
    assert any(e["event"] == "turn_inject_cap_policy_error" for e in _audits(caplog))
    cap_mod.reset_for_tests()
