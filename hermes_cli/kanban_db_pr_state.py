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
