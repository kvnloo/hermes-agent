"""Bounded GitHub state probes for the dispatcher's existing PR guard."""
from __future__ import annotations

import json
import shutil
import subprocess
import time

# Adapted from Kyle Durepos's NousResearch/hermes-agent#159841.
_TTL = 300
_cache: dict[str, tuple[float, str | None, str | None]] = {}


def resolve_pr(url: str) -> tuple[str | None, str | None]:
    """Return (state, author login); an unavailable state is cached too."""
    key = url.casefold().replace('http://', 'https://', 1)
    cached = _cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < _TTL:
        return cached[1], cached[2]
    state = author = None
    try:
        if gh := shutil.which('gh'):
            done = subprocess.run(
                [gh, 'pr', 'view', key, '--json', 'state,author'],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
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