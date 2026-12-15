"""Preflight Kanban's profile-local forced skills without loading instructions."""

from pathlib import Path


def forced_skill_error(assignee: str | None, skills: list[str] | None) -> str | None:
    """Return a diagnostic for pins the named local profile cannot load.

    An unassigned card or a remote/external lane has no local catalog to check.
    Plugin-qualified names are left to the assignee's plugin runtime.
    """
    if not assignee or not skills:
        return None
    names = [name for name in dict.fromkeys(skills) if ':' not in name]
    if not names:
        return None

    from agent.runtime_scope import bind_profile_scope
    from agent.safe_worker_policy import _bypass_worker_config_snapshot
    from agent.skill_utils import get_disabled_skill_names, get_skill_search_roots, parse_frontmatter
    from hermes_cli.profiles import resolve_profile_env
    from tools.skills_tool import find_all_skills, locate_skill, skill_lookup_path_error

    try:
        home = Path(resolve_profile_env(assignee))
    except (FileNotFoundError, ValueError):
        return None

    # A managed worker's frozen config snapshot is the creator's; the assignee's skill state must
    # come from the assignee's own config.yaml (context-local, so other threads keep the snapshot).
    with bind_profile_scope(home, hydrate_secrets=False), _bypass_worker_config_snapshot():
        roots = get_skill_search_roots(home / 'skills', include_project=False)
        disabled = get_disabled_skill_names()
        missing = []
        for name in names:
            if name in disabled or skill_lookup_path_error(name):
                missing.append(name)
                continue
            _, _, path = locate_skill(name, None, roots)
            if path is None:
                missing.append(name)
                continue
            try:
                text = path.read_text(encoding='utf-8-sig')
            except (OSError, UnicodeError):
                missing.append(name)
                continue
            frontmatter, _ = parse_frontmatter(text)
            if (frontmatter.get('name') or name) in disabled:
                missing.append(name)
        if not missing:
            return None
        available = sorted(item['name'] for item in find_all_skills(include_project=False))
    names_text = ', '.join(repr(name) for name in missing)
    available_text = ', '.join(available[:30]) or '(none)'
    if len(available) > 30:
        available_text += f' (+{len(available) - 30} more; see hermes -p {assignee} skills list --enabled-only)'
    return (f'Forced skill(s) unavailable in assignee profile {assignee!r}: {names_text}. '
            f'Available skills: {available_text}. Install or enable the required skills, '
            'or change the pins or assignee.')
