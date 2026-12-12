"""Launch-time venv currency without a PM worker round trip.

Every self-managed launch asks ``venv_is_current`` (``hermes_cli.venv_sync.prepare_launch``). Outside
PM's runtime that question goes to a worker process: an interpreter start, a runtime check, Hermes's
version from git and every profile's plugin selection. That costs about a second on an idle machine
and several under load, before Hermes prints anything, for an answer that is almost always "current,
as at the last launch".

When a worker answers "current" to the default question (no extra, no plugin input), it also records
what that answer was computed from:

* each file it opened, by stat identity at the moment it opened it;
* each directory it listed, by stat identity;
* each path it only probed with ``stat``/``lstat``, by kind (file, directory, missing, ...);
* when it ran git, the repository's ``HEAD``, the branch ref it names, ``packed-refs`` and the tags.

A later launch from the same checkout and Hermes home trusts that answer while every recorded input
is unchanged, which it checks with ``stat`` calls alone. Anything else goes to the worker exactly as
before: a changed, new or vanished input, a missing or unreadable receipt, a check that wrote a file
or ran anything but git, a Windows host, an ``extras``/``plugins`` question. So a receipt can only
skip a worker whose answer is already known; it never decides one.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import threading

_FORMAT = 1
_XCODE_SELECT_LINK = "/var/db/xcode_select_link"
_PREFIX = "venv-currency-"
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC


def supported() -> bool:
    """Windows answers ``isfile``/``exists`` natively, below the ``os.stat`` this records through."""
    return os.name != "nt"


# macOS ``auto_master`` mounts ``auto_home`` on ``/home`` and ``-hosts`` on ``/net``: the first
# ``stat`` of anything under them waits on ``automountd``/``opendirectoryd`` and can hang forever.
# A foreign Linux ``/home/<user>/...`` that leaks into ``$PATH`` must never reach the filesystem.
_DARWIN_AUTOMOUNT_ROOTS = ("/home", "/net", "/System/Volumes/Data/home", "/System/Volumes/Data/net")


def automounted(path) -> bool:
    """True for a darwin path under an automount root; decided lexically, never by touching the disk."""
    if sys.platform != "darwin":
        return False
    try:
        text = os.path.normpath(os.fsdecode(path))
    except (TypeError, ValueError):
        return False
    if text.startswith("//") and not text.startswith("///"):
        text = "/" + text.lstrip("/")  # POSIX keeps a leading ``//``; the kernel resolves it as ``/``
    return any(text == root or text.startswith(root + "/") for root in _DARWIN_AUTOMOUNT_ROOTS)


def _identity(project_root: Path) -> dict:
    from hermes_constants import get_hermes_home

    return {"format": _FORMAT, "repo": os.path.abspath(project_root),
            "home": os.path.abspath(get_hermes_home()), "platform": sys.platform}


def receipt_path(project_root: Path) -> Path:
    """One receipt per (checkout, Hermes home): profiles that share an install never evict each other's."""
    from pm.environments import install_state_dir

    identity = json.dumps(_identity(project_root), sort_keys=True).encode()
    return install_state_dir(Path(project_root)) / f"{_PREFIX}{hashlib.sha256(identity).hexdigest()[:16]}.json"


# -- observing an input -----------------------------------------------------------------------------

_stat, _lstat, _readlink = os.stat, os.lstat, os.readlink


def _content(path: str):
    """A file's identity: any rewrite, replace or truncation changes it."""
    try:
        st = _stat(path)
    except OSError:
        return None
    return [stat.S_IFMT(st.st_mode), st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev]


def _listing(path: str):
    """A directory's identity: adding, removing or renaming an entry changes its mtime."""
    try:
        st = _stat(path)
    except OSError:
        return None
    return [stat.S_IFMT(st.st_mode), st.st_mtime_ns, st.st_ino, st.st_dev]


def _kind(path: str, *, follow: bool):
    """What a bare existence/type probe learned, and nothing more (its mtime is not an input)."""
    try:
        st = _stat(path) if follow else _lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError as exc:
        return f"error:{exc.errno}"
    return stat.S_IFMT(st.st_mode)


def _link(path: str):
    try:
        return _readlink(path)
    except OSError as exc:
        return f"error:{exc.errno}"


_OBSERVE = {
    "f": _content,
    "d": _listing,
    "s": lambda path: _kind(path, follow=True),
    "l": lambda path: _kind(path, follow=False),
    "r": _link,
}


# -- recording a check ------------------------------------------------------------------------------

_observing = threading.local()  # set while this thread observes an input: its own stats are not inputs


class Recording:
    def __init__(self):
        self.inputs: dict[tuple[str, str], object] = {}
        self.refused: str | None = None
        self._lock = threading.RLock()

    def add(self, kind: str, path) -> None:
        if getattr(_observing, "active", False):
            return
        if isinstance(path, int):
            self.refuse("an input was read through a file descriptor")
            return
        _observing.active = True
        try:
            path = os.path.abspath(os.fsdecode(path))
            if automounted(path):
                return  # not an input a receipt can vouch for; never stat it (see ``automounted``)
            with self._lock:
                # The first observation counts: it is what the answer was computed from. A later
                # change in the same check then shows up as a mismatch on the next launch, never as
                # a match.
                if (kind, path) not in self.inputs:
                    self.inputs[(kind, path)] = _OBSERVE[kind](path)
        finally:
            _observing.active = False

    def refuse(self, reason: str) -> None:
        with self._lock:
            self.refused = self.refused or reason

    def add_git(self, cwd) -> None:
        """The state ``git rev-parse``/``describe``/``branch`` read: HEAD, its ref, packed refs, tags."""
        here = Path(os.path.abspath(os.fsdecode(cwd) if cwd is not None else os.getcwd()))
        for directory in (here, *here.parents):
            dot = directory / ".git"
            self.add("l", dot)
            if dot.is_dir():
                gitdir = dot
                break
            if dot.is_file():
                self.add("f", dot)
                try:
                    text = dot.read_text(encoding="utf-8-sig").strip()
                except OSError:
                    self.refuse("unreadable .git file")
                    return
                if not text.startswith("gitdir:"):
                    self.refuse("unrecognized .git file")
                    return
                gitdir = (directory / text[len("gitdir:"):].strip()).resolve()
                break
        else:
            return  # Not a repository: git answers the same until one appears, and that is a new .git.
        common = gitdir
        self.add("s", gitdir / "commondir")
        try:
            common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8-sig").strip()).resolve()
        except OSError:
            pass
        self.add("f", gitdir / "HEAD")
        try:
            head = (gitdir / "HEAD").read_text(encoding="utf-8-sig").strip()
        except OSError:
            head = ""
        if head.startswith("ref:"):
            ref = head[len("ref:"):].strip()
            self.add("f", common / ref)
            self.add("s", common / ref)
        self.add("f", common / "packed-refs")
        self.add("s", common / "packed-refs")
        self.add("d", common / "refs" / "tags")


_active: Recording | None = None
_hooked = False
_hook_lock = threading.Lock()


def _audit(event: str, args: tuple) -> None:
    recording = _active
    if recording is None or getattr(_observing, "active", False):
        return
    if event == "open":
        path, mode, flags = args
        if isinstance(path, int):
            return  # an already-open descriptor (os.fdopen); its path was recorded when it opened
        writes = any(c in mode for c in "wax+") if isinstance(mode, str) else bool((flags or 0) & _WRITE_FLAGS)
        if writes and os.fsdecode(path) == os.devnull:
            return  # ``subprocess.DEVNULL`` opens it read-write: it stores nothing, so it is no write
        if writes:
            recording.refuse(f"the check wrote {os.fsdecode(path)}")
        elif not os.fsdecode(path).endswith(".pyc"):  # bytecode follows its source, which is recorded
            recording.add("f", path)
    elif event in ("os.listdir", "os.scandir"):
        recording.add("d", "." if args[0] is None else args[0])
    elif event == "subprocess.Popen":
        _executable, argv, cwd, _env = args
        program = argv if isinstance(argv, (str, bytes)) else (argv[0] if argv else "")
        if os.path.basename(os.fsdecode(program)) in ("git", "git.exe"):
            recording.add_git(cwd)
        elif os.path.basename(os.fsdecode(program)) == "xcode-select" and list(argv[1:]) == ["-p"]:
            # macOS's git-usable probe: ``-p`` only reads the selected developer dir, a symlink.
            recording.add("l", _XCODE_SELECT_LINK)
            recording.add("r", _XCODE_SELECT_LINK)
        elif _is_marker_probe(argv):
            # The target interpreter's PEP 508 markers: a pure function of that interpreter file.
            recording.add("f", os.path.realpath(os.fsdecode(program)))
        else:
            recording.refuse(f"the check ran {os.fsdecode(program)}")
    elif event in ("os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.startfile") and not _in_popen():
        recording.refuse(f"the check started a process ({event})")


def _is_marker_probe(argv) -> bool:
    workspace = sys.modules.get("pm.workspace")
    probe = getattr(workspace, "_MARKER_ENVIRONMENT_PROBE", None)
    return (probe is not None and not isinstance(argv, (str, bytes))
            and [os.fsdecode(a) for a in argv[1:]] == ["-I", "-c", probe])


def _in_popen() -> bool:
    """``subprocess`` itself may spawn through ``os.posix_spawn``; it was judged at ``subprocess.Popen``."""
    frame = sys._getframe(1)
    while frame is not None:
        if os.path.basename(frame.f_code.co_filename) == "subprocess.py":
            return True
        frame = frame.f_back
    return False


def _observed(original, kind: str):
    def call(path, *args, **kwargs):
        recording = _active
        if recording is not None and not getattr(_observing, "active", False):
            if args or kwargs.get("dir_fd") is not None:
                recording.refuse("an input was probed relative to a directory descriptor")
            elif not isinstance(path, int):
                follow = kwargs.get("follow_symlinks", True)
                recording.add("l" if kind == "s" and not follow else kind, path)
        return original(path, *args, **kwargs)
    return call


@contextmanager
def recording():
    """Record the inputs of the check run inside this block (one block at a time per process)."""
    global _active, _hooked
    with _hook_lock:
        if not _hooked:
            sys.addaudithook(_audit)  # audit hooks cannot be removed: it is idle while _active is None
            _hooked = True
        if _active is not None:
            raise RuntimeError("a currency check is already being recorded")
        current = Recording()
        _active = current
        os.stat, os.lstat, os.readlink = _observed(_stat, "s"), _observed(_lstat, "l"), _observed(_readlink, "r")
    try:
        yield current
    finally:
        with _hook_lock:
            os.stat, os.lstat, os.readlink = _stat, _lstat, _readlink
            _active = None


# -- the receipt ------------------------------------------------------------------------------------

def write(project_root: Path, recorded: Recording) -> bool:
    """Publish *recorded* as the receipt of a "current" answer; False when it cannot vouch for one."""
    if not supported() or recorded.refused is not None or not recorded.inputs:
        return False
    if any(automounted(path) for _kind, path in recorded.inputs):
        return False
    target = receipt_path(project_root)
    body = {"identity": _identity(project_root),
            "inputs": sorted([kind, path, value] for (kind, path), value in recorded.inputs.items())}
    staging = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        staging.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
        os.replace(staging, target)
    except OSError:
        staging.unlink(missing_ok=True)
        return False
    return True


def holds(project_root: Path) -> bool:
    """True only when a receipt for this checkout and home exists and none of its inputs changed."""
    if not supported():
        return False
    try:
        body = json.loads(receipt_path(project_root).read_text(encoding="utf-8-sig"))
        identity = body.get("identity")
        if not isinstance(identity, dict) or identity.get("platform") != sys.platform:
            return False  # a receipt from another platform describes paths this host must not probe
        if identity != _identity(project_root):
            return False
        inputs = body["inputs"]
        if not isinstance(inputs, list) or not inputs:
            return False
        if any(automounted(path) for _kind, path, _value in inputs):
            return False  # judged lexically, before the first stat of any input
        for kind, path, value in inputs:
            if _OBSERVE[kind](path) != value:
                return False
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def venv_is_current_recorded() -> bool:
    """Worker operation: ``venv_is_current()``, plus a receipt when the answer is "current"."""
    from pm import paths
    from pm.install import venv_is_current

    root = paths.repo_root()
    if not supported():
        return venv_is_current()
    with recording() as recorded:
        current = venv_is_current()
    if current:
        write(root, recorded)
    return current
