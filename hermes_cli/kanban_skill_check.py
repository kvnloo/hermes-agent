"""Create-time check that a card's forced ``skills`` load in its assignee's profile.

A forced skill the assignee cannot load used to pass create and then kill every spawn of the
worker (t_0d1741d2). ``unavailable_task_skills`` resolves each name the way the worker will:
under the assignee's profile home, so that profile's ``skills/``, ``external_dirs`` and
``skills.disabled`` decide. An assignee with no profile on this host fails open (the card may
run elsewhere, and the worker no longer dies over it either).
"""
from __future__ import annotations

import logging
from typing import Iterable

logger = logging.getLogger(__name__)

# Kanban workers run with the CLI platform policy (gateway/session_kanban.py).
_WORKER_PLATFORM = "cli"


def unavailable_task_skills(assignee: str | None, skills: Iterable[str] | None) -> dict[str, str]:
    """``{name: "missing" | "disabled"}`` for each forced skill *assignee* cannot load; ``{}``
    when every one resolves or the check cannot run here."""
    names = [s.strip() for s in (skills or ()) if isinstance(s, str) and s.strip()]
    if not names or not assignee:
        return {}
    try:
        from hermes_cli.profiles import get_profile_dir, profile_exists
        if not profile_exists(assignee):
            return {}
        home = get_profile_dir(assignee)
    except Exception:
        return {}
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    try:
        token = set_hermes_home_override(str(home))
    except Exception as exc:  # e.g. a hosted scope that refuses a profile switch
        logger.debug("skill check skipped for %s: %s", assignee, exc)
        return {}
    try:
        # A kanban worker's frozen config snapshot is the *creator's* config; checking the
        # assignee's skills under set_hermes_home_override must read the assignee's config.yaml
        # via a context-local bypass (thread-safe; never mutates module globals).
        from agent.safe_worker_policy import _bypass_worker_config_snapshot
        with _bypass_worker_config_snapshot():
            return _classify(names)
    except Exception as exc:
        logger.debug("skill check failed open for %s: %s", assignee, exc)
        return {}
    finally:
        reset_hermes_home_override(token)


def _classify(names: list[str]) -> dict[str, str]:
    from agent.skill_commands import _load_skill_payload
    from agent.skill_utils import get_disabled_skill_names
    disabled = get_disabled_skill_names(platform=_WORKER_PLATFORM)
    out: dict[str, str] = {}
    for name in dict.fromkeys(names):
        loaded = _load_skill_payload(name)
        if not loaded:
            # skill_view itself refuses a disabled skill, so a failed load on a disabled name
            # is the "installed but disabled" case.
            out[name] = "disabled" if name in disabled else "missing"
            continue
        canonical = loaded[2]
        bare = canonical.split(":", 1)[1] if ":" in canonical else canonical
        if {name, canonical, bare} & disabled:
            out[name] = "disabled"
    return out


def unavailable_skills_message(assignee: str, unavailable: dict[str, str]) -> str:
    listed = ", ".join(f"{name} ({why})" for name, why in unavailable.items())
    return (f"skill(s) unavailable to {assignee}: {listed}. Enable a disabled skill in that "
            f"profile (`hermes -p {assignee} skills list`), install a missing one where {assignee} "
            "can see it (e.g. shared skills), or drop it from skills / pick an assignee that has it.")
