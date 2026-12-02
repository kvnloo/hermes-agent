"""Cross-process cache for read-only display data derived from Git refs."""

import json
import os
from hashlib import sha256
from pathlib import Path


def _key(root: Path, *, extra_refs: tuple[str, ...]) -> str | None:
    # Let Git handle linked worktrees, overridden repositories and reftable.
    git = root / ".git"
    if not git.is_dir() or any(name.startswith("GIT_") for name in os.environ):
        return None
    try:
        config = (git / "config").read_bytes().lower()
        if any(option in config for option in (b"reftable", b"include", b"worktreeconfig")):
            return None
        head = (git / "HEAD").read_text(encoding="ascii").strip()
        refs = list(extra_refs)
        if head.startswith("ref: refs/heads/"):
            refs.append(head.removeprefix("ref: "))
        elif len(head) not in (40, 64) or any(c not in "0123456789abcdef" for c in head):
            return None
        entries = [git / name for name in ("config", "packed-refs", "shallow", "info/grafts")]
        for ref in refs:
            path = git / ref
            if path.is_file() and path.read_bytes().startswith(b"ref:"):
                return None
            entries.append(path)
        for ref_dir in (git / "refs/tags", git / "refs/replace"):
            for folder, _, files in os.walk(ref_dir, onerror=_raise_os_error):
                entries.extend(Path(folder) / name for name in files)
        from utils import file_signature

        facts = []
        for path in sorted(entries):
            try:
                facts.append((str(path.relative_to(git)), file_signature(path.stat())))
            except FileNotFoundError:
                continue
        return sha256(json.dumps([str(root), head, facts]).encode()).hexdigest()
    except (OSError, UnicodeError):
        return None


def _raise_os_error(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error


def cached_git_display(root: Path, name: str, compute, *, extra_refs: tuple[str, ...] = ()) -> dict | None:
    """Reuse a display result while its Git inputs stay unchanged. Never cache worktree status."""
    before = _key(root, extra_refs=extra_refs)
    if before is None:
        return compute()

    from hermes_constants import get_process_hermes_home
    from utils import atomic_json_write, read_json_or_empty

    install = sha256(os.fsencode(root)).hexdigest()[:16]
    cache = get_process_hermes_home() / "cache" / "git-display-v1" / f"{install}-{name}.json"
    saved = read_json_or_empty(cache)
    if saved.get("key") == before and isinstance(saved.get("value"), dict):
        return saved["value"]
    value = compute()
    if value is not None and _key(root, extra_refs=extra_refs) == before:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            atomic_json_write(cache, {"key": before, "value": value}, mode=0o600)
        except OSError:
            pass
    return value
