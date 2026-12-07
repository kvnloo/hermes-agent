"""Create-time skill check must read the assignee's config, not the creator worker's frozen snapshot (t_7678e052)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from agent import safe_worker_policy as swp
from agent import skill_utils
from hermes_cli import kanban_skill_check as k
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


def _make_profile(root: Path, name: str, *, disabled: list[str], skills: list[str]) -> Path:
    home = root / "profiles" / name
    home.mkdir(parents=True, exist_ok=True)
    dis_yaml = "\n".join(f"    - {s}" for s in disabled)
    cfg = f"skills:\n  disabled:\n{dis_yaml}\n" if disabled else "skills:\n  disabled: []\n"
    (home / "config.yaml").write_text(cfg, encoding="utf-8")
    for s in skills:
        sdir = home / "skills" / "creative" / s
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {s}\ndescription: test skill {s}\n---\n# {s}\n",
            encoding="utf-8",
        )
    return home


def _bind_creator_policy(monkeypatch, snapshot: dict) -> None:
    policy = swp._SafeWorkerPolicy(os.getpid(), False, False, json.dumps(snapshot))
    monkeypatch.setattr(swp, "_policy", policy)


def test_cross_profile_check_reads_assignee_config_not_creator_snapshot(tmp_path, monkeypatch):
    """Exact t_7678e052 regression: pc worker has dream-loop disabled in its frozen snapshot,
    while director has dream-loop enabled. Creating a director card with skills=['dream-loop']
    must succeed, while an actually disabled or missing skill on director must still be rejected."""
    director_home = _make_profile(tmp_path, "director", disabled=["retired-skill"], skills=["dream-loop", "retired-skill"])
    creator_snapshot = {"skills": {"disabled": ["dream-loop"]}}

    _bind_creator_policy(monkeypatch, creator_snapshot)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: name == "director")
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: director_home)
    skill_utils._raw_config_cache_clear()

    # 1. Fixed behavior: director has dream-loop enabled -> available ({})
    assert k.unavailable_task_skills("director", ["dream-loop"]) == {}
    # 2. Director's OWN disabled skill is still caught as disabled
    assert k.unavailable_task_skills("director", ["retired-skill"]) == {"retired-skill": "disabled"}
    # 3. Missing skill on director is still caught as missing
    assert k.unavailable_task_skills("director", ["nonexistent-skill"]) == {"nonexistent-skill": "missing"}

    # 4. Mutant control: without _bypass_worker_config_snapshot, the creator's snapshot leaks in
    #    and falsely reports dream-loop as disabled on director!
    tok = set_hermes_home_override(str(director_home))
    try:
        assert k._classify(["dream-loop"]) == {"dream-loop": "disabled"}
    finally:
        reset_hermes_home_override(tok)


def test_bypass_is_context_local_and_thread_safe(tmp_path, monkeypatch):
    """Entering _bypass_worker_config_snapshot in thread A must never drop the frozen worker
    snapshot observed concurrently by thread B."""
    director_home = _make_profile(tmp_path, "director", disabled=[], skills=["dream-loop"])
    creator_snapshot = {"skills": {"disabled": ["dream-loop"]}}
    _bind_creator_policy(monkeypatch, creator_snapshot)
    skill_utils._raw_config_cache_clear()

    entered = threading.Barrier(2)
    done = threading.Barrier(2)
    observed_in_b: list[dict] = []

    def worker_a():
        tok = set_hermes_home_override(str(director_home))
        try:
            with swp._bypass_worker_config_snapshot():
                entered.wait(timeout=5)
                assert skill_utils._load_raw_config() == {"skills": {"disabled": []}}
                assert swp.worker_config_snapshot() is None
                done.wait(timeout=5)
        finally:
            reset_hermes_home_override(tok)

    def worker_b():
        entered.wait(timeout=5)
        observed_in_b.append(skill_utils._load_raw_config())
        done.wait(timeout=5)

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    ta.join(timeout=10)
    tb.join(timeout=10)
    assert not ta.is_alive() and not tb.is_alive()
    assert observed_in_b == [creator_snapshot]
