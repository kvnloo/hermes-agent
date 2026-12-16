"""Bounded GitHub state probes for the dispatcher's existing PR guard."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time

# Adapted from Kyle Durepos's NousResearch/hermes-agent#159841.
_TTL = 300
_cache: dict[str, tuple[float, str | None, str | None]] = {}


def _resolve_gh() -> str | None:
    # The launchd service can omit Homebrew from PATH. Reuse the local
    # environment's system-only fallback, without changing the gateway PATH.
    from tools.environments.local import _SANE_PATH

    entries = os.environ.get('PATH', '').split(os.pathsep)
    if os.name != 'nt':
        entries.extend(_SANE_PATH.split(os.pathsep))
    return shutil.which('gh', path=os.pathsep.join(p for p in entries if os.path.isabs(p)))


def resolve_pr(url: str) -> tuple[str | None, str | None]:
    """Return (state, author login); an unavailable state is cached too."""
    key = url.casefold().replace('http://', 'https://', 1)
    cached = _cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < _TTL:
        return cached[1], cached[2]
    state = author = None
    try:
        if gh := _resolve_gh():
            done = subprocess.run(
                [gh, 'pr', 'view', key, '--json', 'state,author'],
                check=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, encoding='utf-8', errors='replace', timeout=5,
            )
            if done.returncode == 0:
                data = json.loads(done.stdout)
                if isinstance(data, dict) and data.get('state') in ('OPEN', 'MERGED', 'CLOSED'):
                    state = data['state']
                    identity = data.get('author')
                    if isinstance(identity, dict) and isinstance(identity.get('login'), str):
                        author = identity['login']
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if len(_cache) >= 1024:
        _cache.pop(next(iter(_cache)))
    _cache[key] = time.monotonic(), state, author
    return state, author


def review_guard(refs, latest_outcome, resolve, open_prs):
    """A timeout leaves the scope incomplete even when one PR is open."""
    partial = latest_outcome == "timed_out"
    candidates, unknown = [], False
    for _, url, author in refs:
        state, login = resolve(url)
        if state == "OPEN" or (partial and state is None):
            candidates.append((url, author, login))
        unknown |= state is None
    if not candidates:
        return "active_pr" if unknown else None
    if open_prs is not None:
        open_prs.extend(candidates)
    return "pr_partial_review" if partial else "pr_review"


def handoff(conn, task_id, assignee, run_id, candidates, profile_exists, *, partial, dry_run):
    """Keep the implementer out of review. Never infer completion from a URL."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.profiles import list_profiles

    excluded = {assignee.casefold()}
    excluded.update(name.casefold() for _, author, login in candidates for name in (author, login) if name)
    last_worker = conn.execute(
        "SELECT profile FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if last_worker and last_worker[0]:
        excluded.add(last_worker[0].casefold())
    reviewer = next((p.name for p in list_profiles(lazy_skill_count=True)
                     if p.name.casefold() not in excluded
                     and (profile_exists is None or profile_exists(p.name))), None)
    snapshot = (assignee, run_id)
    urls = ", ".join(dict.fromkeys(url for url, _, _ in candidates))
    if reviewer is None:
        if partial and not dry_run:
            kb.block_task(conn, task_id, kind="needs_input", ready_snapshot=snapshot,
                          reason="Worker timed out. Assign an independent reviewer to check all deliverables "
                                 "and the existing PR before resuming: " + urls)
        return "pr_review_needs_reviewer"
    summary = ("Worker timed out. Verify PR state and all deliverables. Request changes for missing work "
               "on the existing PR, avoid duplicate PRs: " if partial else "Review open PR: ")
    if dry_run or kb.request_review(conn, task_id, reviewer=reviewer, ready_snapshot=snapshot, summary=summary + urls):
        return None
    return "pr_review_retry"


def repeated_hold(conn, task_id, reason):
    """Keep the first event of a continuous PR hold. Still probe on every tick."""
    if reason not in ("active_pr", "pr_review_needs_reviewer", "pr_review_retry"):
        return False
    row = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if not row or row[0] != "respawn_guarded":
        return False
    from hermes_cli import kanban_db as kb

    return kb._json_dict(row[1]).get("reason") == reason
