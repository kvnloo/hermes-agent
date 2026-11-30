"""skill_manage ``changed_paths`` receipts and the approved-replay ``post_tool_call``.

Contract: a successful real mutation reports every file it wrote, created or removed as an
absolute, symlink-free path. Staged, failed and rolled-back results report none. An approved
``/skills approve`` replay emits ``post_tool_call`` for ``skill_manage`` exactly once, with the
replay's actual result.
"""
import json
import os
from pathlib import Path

import pytest

SK = "---\nname: {n}\ndescription: Use when probing receipts. Behavior.\n---\n# Probe\nStep 1.\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    (hermes_home / "skills").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    import importlib

    import tools.skill_manager_tool as smt
    importlib.reload(smt)
    return hermes_home


@pytest.fixture
def post_tool_calls(monkeypatch):
    """Every post_tool_call that reaches the plugin layer (where shell hooks listen)."""
    calls = []
    monkeypatch.setattr("hermes_cli.plugins.has_hook", lambda name: name == "post_tool_call")

    def _invoke(name, **kwargs):
        if name == "post_tool_call":
            calls.append(kwargs)
        return []
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", _invoke)
    return calls


def _smt():
    import tools.skill_manager_tool as smt
    return smt


def _ops(*ops):
    return json.loads(_smt().skill_manage(action="", name="", operations=list(ops)))


def _create(name="probe"):
    r = _ops({"action": "create", "name": name, "content": SK.format(n=name)})
    assert r["success"], r
    return Path(os.path.realpath(_smt()._find_skill(name)["path"]))


def _set_skill_approval(enabled):
    import hermes_cli.config as cfg
    c = cfg.load_config()
    c.setdefault("skills", {})["write_approval"] = enabled
    cfg.save_config(c)


def _assert_receipt(paths):
    assert isinstance(paths, list) and paths
    for p in paths:
        assert os.path.isabs(p) and os.path.realpath(os.path.dirname(p)) == os.path.dirname(p), p


# --- direct writes -----------------------------------------------------------------

def test_direct_patch_reports_the_file_it_wrote(home):
    skill = _create()
    r = json.loads(_smt().skill_manage(action="patch", name="probe",
                                       old_string="Step 1.", new_string="Step ONE."))
    assert r["success"], r
    assert r["changed_paths"] == [str(skill / "SKILL.md")]
    _assert_receipt(r["changed_paths"])


def test_each_single_op_action_reports_its_file(home):
    skill = _create()
    ref = str(skill / "references" / "a.md")
    assert _ops({"action": "write_file", "name": "probe", "file_path": "references/a.md",
                 "file_content": "a"})["changed_paths"] == [ref]
    assert _ops({"action": "patch", "name": "probe", "file_path": "references/a.md",
                 "old_string": "a", "new_string": "b"})["changed_paths"] == [ref]
    full = _ops({"action": "patch", "name": "probe", "content": SK.format(n="probe") + "More.\n"})
    assert full["changed_paths"] == [str(skill / "SKILL.md")]
    removed = _ops({"action": "remove_file", "name": "probe", "file_path": "references/a.md"})
    assert removed["changed_paths"] == [ref]
    assert not os.path.exists(ref)


def test_create_reports_skill_md(home):
    r = _ops({"action": "create", "name": "fresh", "content": SK.format(n="fresh")})
    assert r["changed_paths"] == [os.path.realpath(home / "skills" / "fresh" / "SKILL.md")]


def test_delete_reports_every_removed_file(home):
    skill = _create()
    _ops({"action": "write_file", "name": "probe", "file_path": "scripts/r.py", "file_content": "pass"})
    r = _ops({"action": "delete", "name": "probe"})
    assert r["success"], r
    assert r["changed_paths"] == sorted([str(skill / "SKILL.md"), str(skill / "scripts" / "r.py")])
    assert not skill.exists()


def test_archived_delete_reports_sources_and_archive_copies(home, monkeypatch):
    skill = _create()
    dest = home / "skills" / ".archive" / "probe"

    def _archive(name):
        dest.parent.mkdir(parents=True)
        skill.rename(dest)
        return True, f"archived to {dest}"  # tools.skill_usage._relocate's message shape
    monkeypatch.setattr("tools.skill_usage.archive_skill", _archive)
    monkeypatch.setattr(_smt(), "_is_background_review", lambda: True)
    monkeypatch.setattr(_smt(), "_background_review_delete_guard", lambda *a: None)
    monkeypatch.setattr(_smt(), "_curator_consolidation_delete_guard", lambda *a: None)
    r = json.loads(_smt()._skill_manage_from({"action": "delete", "name": "probe"}))
    assert r["success"] and r["_archived"], r
    assert r["changed_paths"] == sorted([str(skill / "SKILL.md"),
                                         os.path.realpath(dest / "SKILL.md")])


def test_external_dir_through_a_symlink_reports_the_real_file(home, tmp_path):
    # The live layout: skills.external_dirs names a checkout that may be reached by an alias.
    real = tmp_path / "repo" / "skills" / "linked"
    real.mkdir(parents=True)
    (real / "SKILL.md").write_text(SK.format(n="linked"))
    os.symlink(tmp_path / "repo", tmp_path / "alias")
    import hermes_cli.config as cfg
    c = cfg.load_config()
    c.setdefault("skills", {})["external_dirs"] = [str(tmp_path / "alias" / "skills")]
    cfg.save_config(c)
    r = json.loads(_smt().skill_manage(action="patch", name="linked",
                                       old_string="Step 1.", new_string="Step ONE."))
    assert r["success"], r
    assert r["changed_paths"] == [os.path.realpath(real / "SKILL.md")]
    assert "/alias/" not in r["changed_paths"][0]


def test_failed_write_reports_nothing(home):
    _create()
    r = json.loads(_smt().skill_manage(action="patch", name="probe",
                                       old_string="not there", new_string="x"))
    assert r["success"] is False and "changed_paths" not in r


# --- batch -------------------------------------------------------------------------

def test_batch_reports_the_union_once_committed(home):
    r = _ops({"action": "create", "name": "probe", "content": SK.format(n="probe")},
             {"action": "write_file", "name": "probe", "file_path": "references/a.md", "file_content": "a"},
             {"action": "patch", "name": "probe", "old_string": "Step 1.", "new_string": "Step 2."})
    assert r["success"], r
    skill = os.path.realpath(home / "skills" / "probe")
    assert r["changed_paths"] == [os.path.join(skill, "SKILL.md"),
                                  os.path.join(skill, "references", "a.md")]
    _assert_receipt(r["changed_paths"])


def test_rolled_back_batch_reports_nothing(home):
    skill = _create()
    r = _ops({"action": "patch", "name": "probe", "old_string": "Step 1.", "new_string": "Step ONE."},
             {"action": "patch", "name": "probe", "old_string": "absent", "new_string": "x"})
    assert r["success"] is False and "changed_paths" not in r, r
    assert "Step 1." in (skill / "SKILL.md").read_text()


# --- staged vs applied ---------------------------------------------------------------

def test_staged_write_is_not_a_mutation(home):
    skill = _create()
    _set_skill_approval(True)
    r = _ops({"action": "patch", "name": "probe", "old_string": "Step 1.", "new_string": "Step ONE."})
    assert r["staged"] is True and "changed_paths" not in r, r
    assert "Step 1." in (skill / "SKILL.md").read_text()


@pytest.mark.parametrize("ops", [
    [{"action": "patch", "name": "probe", "old_string": "Step 1.", "new_string": "Step ONE."}],
    [{"action": "patch", "name": "probe", "old_string": "Step 1.", "new_string": "Step ONE."},
     {"action": "write_file", "name": "probe", "file_path": "references/a.md", "file_content": "a"}],
], ids=["single", "batch"])
def test_approved_replay_emits_post_tool_call_once_with_its_result(home, post_tool_calls, ops):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import write_approval as wa
    skill = _create()
    _set_skill_approval(True)
    staged = _ops(*ops)
    assert staged["staged"] is True, staged
    post_tool_calls.clear()

    out = handle_pending_subcommand(wa.SKILLS, ["approve", staged["pending_id"]])

    assert "Approved 1" in out, out
    assert wa.pending_count(wa.SKILLS) == 0
    assert "Step ONE." in (skill / "SKILL.md").read_text()
    assert len(post_tool_calls) == 1, post_tool_calls
    event = post_tool_calls[0]
    assert event["tool_name"] == "skill_manage" and event["status"] == "ok"
    result = json.loads(event["result"])
    assert result["success"] is True and not result.get("staged")
    expected = {str(skill / "SKILL.md")} | ({str(skill / "references" / "a.md")} if len(ops) > 1 else set())
    assert set(result["changed_paths"]) == expected


def test_failed_replay_emits_its_failure_and_stays_pending(home, post_tool_calls):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import write_approval as wa
    skill = _create()
    _set_skill_approval(True)
    staged = _ops({"action": "patch", "name": "probe", "old_string": "Step 1.", "new_string": "Step ONE."})
    (skill / "SKILL.md").write_text(SK.format(n="probe").replace("Step 1.", "Changed meanwhile."))
    post_tool_calls.clear()

    out = handle_pending_subcommand(wa.SKILLS, ["approve", staged["pending_id"]])

    assert "Failed:" in out and wa.pending_count(wa.SKILLS) == 1
    assert len(post_tool_calls) == 1
    result = json.loads(post_tool_calls[0]["result"])
    assert result["success"] is False and "changed_paths" not in result


def test_dispatched_tool_call_carries_the_receipt_to_post_tool_call(home, post_tool_calls):
    from model_tools import handle_function_call
    skill = _create()
    post_tool_calls.clear()
    handle_function_call("skill_manage", {"operations": [
        {"action": "patch", "name": "probe", "old_string": "Step 1.", "new_string": "Step ONE."}]},
        task_id="t-receipt")
    events = [e for e in post_tool_calls if e["tool_name"] == "skill_manage"]
    assert len(events) == 1
    assert json.loads(events[0]["result"])["changed_paths"] == [str(skill / "SKILL.md")]
