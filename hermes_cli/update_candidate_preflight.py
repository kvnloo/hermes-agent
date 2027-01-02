"""Staged candidate preflight before POSIX source-update cutover.

Stages the target git commit into a disposable directory (never touching the live
checkout, ``.git/worktrees``, live ``state.db``, live profile locks, or running
gateways), builds an isolated candidate Python environment via PM when dependency
manifests changed, and boots core CLI/gateway imports + strict read-only config
loading against disposable ``config.yaml`` copies.

On failure at any stage, returns a refusal BEFORE the updater pauses gateways or
moves the checkout. On success, removes the disposable staging tree and hands
control back to the existing commit-point drain and restart pipeline.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

import stat

from hermes_cli.config import require_readable_config_before_write
from hermes_constants import (
    PROFILE_ID_RE,
    get_default_hermes_root,
    get_hermes_home,
    named_profile_has_identity,
    named_profile_is_deleted,
)

DEFAULT_BOOT_TIMEOUT_S = 60.0
DEFAULT_ENV_TIMEOUT_S = 1800
_ARCHIVE_TIMEOUT_S = 180.0
_REQUIRED_CANDIDATE_FILES = (
    "pyproject.toml",
    "hermes_cli/main.py",
    "hermes_cli/config.py",
    "gateway/run.py",
    "gateway/config.py",
)
# Strict superset of update_cmd_validation._UPDATE_CRITICAL_MODULES plus gateway entry points.
_CORE_IMPORT_MODULES = (
    "hermes_cli.main",
    "hermes_cli.config",
    "hermes_cli.config_defaults",
    "hermes_cli.update_cmd",
    "gateway.config",
    "gateway.config_loader",
    "gateway.restart_when_idle",
    "gateway.run",
    "run_agent",
    "model_tools",
    "toolsets",
)
_ALLOWLIST_ENV_KEYS = (
    "PATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)
_FALLBACK_MANIFEST_INPUTS = ("uv.lock", "pyproject.toml", "setup.py", "pm/lock.json")
_EXTRA_SEP_RE = re.compile(r"[-_.]+")

# Executed inside the isolated candidate Python subprocess.
# Never acquires live locks, never connects pollers, never opens live state.db.
_BOOT_PROBE_SCRIPT = """
from contextlib import nullcontext
import importlib
import json
import os
from pathlib import Path
import sys

staged_source = Path(sys.argv[1]).resolve()
live_root = Path(sys.argv[2]).resolve()
staged_home = Path(sys.argv[3]).resolve()
profiles = json.loads(sys.argv[4])
modules = json.loads(sys.argv[5])
marker = sys.argv[6]

# Snapshot clean allowlist env BEFORE importing any candidate module so import-time
# env bridging against the default profile can never bleed into named profiles.
base_env = tuple(os.environ.items())

# Match update_cmd_validation: inherit the updater argv contract so importing
# hermes_cli.main does not invoke startup dotenv / external secret helpers.
sys.argv = ["hermes", "update"]

def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent)
        return True
    except ValueError:
        return False

def _is_live_checkout_path(path: Path) -> bool:
    resolved = path.resolve()
    if resolved == staged_source or _is_within(resolved, staged_source):
        return False
    return resolved == live_root or _is_within(resolved, live_root)

# Strip editable MetaPathFinders and live-checkout sys.path entries so a missing
# or broken candidate module can never silently fall back to the live checkout.
sys.meta_path[:] = [
    finder for finder in sys.meta_path
    if "editable" not in (
        f"{getattr(type(finder), '__module__', '')}.{getattr(type(finder), '__name__', '')}".lower()
    )
]
cleaned = []
for entry in sys.path:
    if not entry:
        continue
    try:
        candidate_entry = Path(entry)
        if _is_live_checkout_path(candidate_entry):
            continue
    except OSError:
        pass
    cleaned.append(entry)
sys.path[:] = [str(staged_source), *cleaned]

loaded = []
for name in modules:
    mod = importlib.import_module(name)
    mod_file = getattr(mod, "__file__", None)
    if not mod_file:
        raise RuntimeError(f"candidate module {name!r} has no __file__")
    if not _is_within(Path(mod_file), staged_source):
        raise RuntimeError(f"candidate module {name!r} loaded from outside staged source: {mod_file}")
    loaded.append(name)

# Fail closed if any transitive module or namespace package leaked from the live checkout.
for mod_name, mod in list(sys.modules.items()):
    mod_file = getattr(mod, "__file__", None)
    if isinstance(mod_file, str) and mod_file:
        try:
            if _is_live_checkout_path(Path(mod_file)):
                raise RuntimeError(f"transitive module {mod_name!r} loaded from live checkout: {mod_file}")
        except OSError:
            pass
    mod_path = getattr(mod, "__path__", None)
    if mod_path is not None:
        for entry in list(mod_path):
            if isinstance(entry, (str, os.PathLike)):
                try:
                    if _is_live_checkout_path(Path(entry)):
                        raise RuntimeError(f"namespace package {mod_name!r} leaked from live checkout: {entry}")
                except OSError:
                    pass

from hermes_cli.config import load_config_readonly, require_readable_config_before_write
from gateway.config import load_gateway_config
import hermes_constants

try:
    from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError
except ImportError:
    ConfigLayer = ConfigStore = OnReadError = None

try:
    from hermes_cli.plugins_discovery import suppress_plugin_discovery
except ImportError:
    suppress_plugin_discovery = nullcontext

def _reset_profile_singletons() -> None:
    if hasattr(hermes_constants, "_default_hermes_root_memo"):
        hermes_constants._default_hermes_root_memo = None
    reset_cache = getattr(hermes_constants, "reset_hermes_home_key_cache", None)
    if callable(reset_cache):
        reset_cache()
    gw_loader = sys.modules.get("gateway.config_loader")
    if gw_loader is not None and hasattr(gw_loader, "_BRIDGED_ALLOW_ALL_USERS"):
        val = getattr(gw_loader, "_BRIDGED_ALLOW_ALL_USERS")
        if isinstance(val, bool):
            gw_loader._BRIDGED_ALLOW_ALL_USERS = False
        elif isinstance(val, (set, dict)):
            val.clear()
    gw_shared = sys.modules.get("gateway.platforms._shared")
    if gw_shared is not None and hasattr(gw_shared, "_UNSCOPED_PROFILE_SECRETS"):
        gw_shared._UNSCOPED_PROFILE_SECRETS = None
    gw_env = sys.modules.get("gateway.config_env")
    if gw_env is not None and hasattr(gw_env, "_EXPLICIT_DISABLE_WARNED"):
        val = getattr(gw_env, "_EXPLICIT_DISABLE_WARNED")
        if isinstance(val, bool):
            gw_env._EXPLICIT_DISABLE_WARNED = False
        elif isinstance(val, (set, dict)):
            val.clear()

checked_profiles = []
for label, rel_path in profiles:
    os.environ.clear()
    os.environ.update(base_env)
    target_home = (staged_home / rel_path).resolve() if rel_path else staged_home
    os.environ["HERMES_HOME"] = str(target_home)
    _reset_profile_singletons()
    require_readable_config_before_write(target_home / "config.yaml")
    if ConfigStore is not None and ConfigLayer is not None and OnReadError is not None:
        cfg = ConfigStore.active().read(ConfigLayer.MERGED, on_error=OnReadError.RAISE, readonly=True, backup=False)
    else:
        cfg = load_config_readonly()
    if not isinstance(cfg, dict) or getattr(cfg, "failed", False) or type(cfg).__name__ == "FailedConfigRead":
        raise RuntimeError(f"candidate config read failed for profile {label}: {type(cfg).__name__}")
    with suppress_plugin_discovery():
        gw_cfg = load_gateway_config(strict=True)
    if gw_cfg is None:
        raise RuntimeError(f"candidate load_gateway_config returned None for profile {label}")
    checked_profiles.append(label)

sys.stdout.write("\\n" + marker + json.dumps({
    "ok": True,
    "stagedSource": str(staged_source),
    "modules": loaded,
    "profilesChecked": checked_profiles,
}) + "\\n")
"""


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    stage: str
    detail: str
    target_sha: str | None = None
    env_mode: str = "none"
    elapsed_s: float = 0.0
    skipped: bool = False
    profiles_checked: tuple[str, ...] = ()

    @property
    def stop_class(self) -> str:
        if self.stage == "unsupported":
            return "candidate_preflight_unsupported"
        if self.stage == "timeout":
            return "candidate_preflight_timeout"
        return "candidate_preflight_failed"


def is_posix_host() -> bool:
    """True on POSIX hosts (staged candidate preflight uses POSIX commit-point pause)."""
    return os.name == "posix"


def _installation_home(*, home: Path | None = None) -> Path:
    """Resolve the installation data root for ``home`` (or active ``HERMES_HOME``)."""
    return get_default_hermes_root(home=home or get_hermes_home()).resolve()


def _profile_homes(home: Path) -> list[Path]:
    """Strict, read-only profile roster under an installation data root.

    Matches ``backup._sibling_profile_homes`` / ``warn_dangling_profiles``: fails closed if
    ``profiles/`` itself is a broken symlink or a live profile dir is unreadable, while skipping
    tombstoned profiles and dangling individual profile symlinks.
    """
    profiles = home / "profiles"
    try:
        entries = sorted(profiles.iterdir())
    except FileNotFoundError:
        if profiles.is_symlink():
            raise RuntimeError(f"broken profiles symlink under {home}: {profiles}")
        entries = []
    homes = [home]
    for entry in entries:
        if entry.name == "default" or not PROFILE_ID_RE.fullmatch(entry.name):
            continue
        if named_profile_is_deleted(entry):
            continue
        try:
            st = entry.stat()
        except FileNotFoundError:
            if entry.is_symlink():
                continue  # Dangling profile symlink (e.g. unmounted volume) — warned by warn_dangling_profiles.
            raise
        if not stat.S_ISDIR(st.st_mode):
            continue
        list(entry.iterdir())  # An unreadable directory is unknown, not an absent profile.
        if named_profile_has_identity(entry):
            homes.append(entry)
    return homes


def _extra_key(name: str) -> str:
    try:
        from pm.extras import current_name

        name = current_name(name)
    except ImportError:
        pass
    return _EXTRA_SEP_RE.sub("-", name).lower()


def _manifest_inputs() -> tuple[str, ...]:
    try:
        from pm.environments import ACTIVATION_INPUTS

        base = tuple(ACTIVATION_INPUTS)
    except ImportError:
        base = _FALLBACK_MANIFEST_INPUTS
    return tuple(dict.fromkeys((*base, "setup.cfg")))


def _git_output(git_cmd: Sequence[str], args: Sequence[str], *, cwd: Path, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
    from hermes_cli.source_check import source_git_env
    from hermes_cli.update_custody import run_git

    return run_git(
        git_cmd,
        list(args),
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        stdin=subprocess.DEVNULL,
        env=source_git_env(),
        check=False,
    )


def _dependency_manifests_changed(git_cmd: Sequence[str], root: Path, head_sha: str, target_sha: str) -> bool:
    """True if any PM dependency manifest differs (or diff could not be proven clean)."""
    res = _git_output(git_cmd, ["diff", "--quiet", head_sha, target_sha, "--", *_manifest_inputs()], cwd=root)
    return res.returncode != 0


def _extract_tar_stream(stream, source_dir: Path) -> None:
    """Extract a streaming tar archive into ``source_dir`` safely across Python 3.11+."""
    use_data_filter = hasattr(tarfile, "data_filter")
    resolved_root = source_dir.resolve()
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        if use_data_filter:
            tar.extractall(source_dir, filter="data")
            return
        for member in tar:
            if member.issym() or member.islnk() or member.isdev():
                continue
            target = (source_dir / member.name).resolve()
            if target != resolved_root and not target.is_relative_to(resolved_root):
                raise RuntimeError(f"refusing archive member outside staging root: {member.name!r}")
            tar.extract(member, source_dir)


def _archive_git_env() -> dict[str, str]:
    """Non-interactive git env for ``git archive`` that preserves lazy blob fetch on partial clones."""
    from hermes_cli._subprocess_compat import no_prompt_git_kwargs
    from hermes_cli.update_custody import _GIT_LOCATION_ENV

    kwargs = no_prompt_git_kwargs()
    env = dict(kwargs["env"])
    for key in _GIT_LOCATION_ENV:
        env.pop(key, None)
    env.pop("GIT_NO_LAZY_FETCH", None)
    env["LANGUAGE"] = "C"
    return env


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    if callable(killpg):
        try:
            killpg(proc.pid, sigkill)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _stage_candidate_source(git_cmd: Sequence[str], root: Path, target_sha: str, source_dir: Path) -> None:
    """Stream ``git archive`` for ``target_sha`` into ``source_dir`` without touching live ``.git``.

    Preserves non-interactive credentials and omits ``GIT_NO_LAZY_FETCH=1`` so blobless
    ``--filter=blob:none`` clones fetch missing blobs on demand without writing a duplicate tarball.
    Redirects ``stderr`` to a disposable file inside the staging root to avoid pipe-buffer deadlocks
    during verbose lazy fetches, and kills/reaps the process group on any exception or interrupt.
    """
    from hermes_cli.process_identity import own_process_groups, release_process_group_once_empty
    from hermes_cli.update_custody import git_argv

    source_dir.mkdir(parents=True, exist_ok=True)
    err_path = source_dir.parent / "archive.stderr"
    argv = git_argv(git_cmd, ["archive", "--format=tar", target_sha])
    timed_out = threading.Event()
    proc: subprocess.Popen[bytes] | None = None
    timer: threading.Timer | None = None
    extract_error: Exception | None = None
    stderr_text = ""

    try:
        with err_path.open("wb") as err_handle:
            proc = subprocess.Popen(
                argv,
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=err_handle,
                stdin=subprocess.DEVNULL,
                env=_archive_git_env(),
                process_group=0,  # detached-spawn: ok — owned by own_process_groups and killed/reaped in finally
            )
            own_process_groups([proc.pid])

            def _on_timeout() -> None:
                timed_out.set()
                _kill_process_group(proc)

            timer = threading.Timer(_ARCHIVE_TIMEOUT_S, _on_timeout)
            timer.daemon = True
            timer.start()

            assert proc.stdout is not None
            try:
                _extract_tar_stream(proc.stdout, source_dir)
            except (OSError, RuntimeError, tarfile.TarError, ValueError) as exc:
                extract_error = exc
                _kill_process_group(proc)
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _kill_process_group(proc)
                proc.wait(timeout=5)
                timed_out.set()
    finally:
        if timer is not None:
            timer.cancel()
        if proc is not None:
            if proc.poll() is None:
                _kill_process_group(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            release_process_group_once_empty(proc.pid, proc=proc)
        if err_path.is_file():
            try:
                raw = err_path.read_bytes()[-8192:]
                stderr_text = raw.decode("utf-8", errors="replace").strip()
            except OSError:
                stderr_text = ""
            err_path.unlink(missing_ok=True)

    if timed_out.is_set():
        raise RuntimeError(f"git archive timed out after {_ARCHIVE_TIMEOUT_S:.0f}s for {target_sha[:12]}")
    if proc is None or proc.returncode != 0:
        code = proc.returncode if proc is not None else -1
        raise RuntimeError(f"git archive failed for {target_sha[:12]}: {stderr_text or f'exit {code}'}")
    if extract_error is not None:
        raise extract_error

    missing = [rel for rel in _REQUIRED_CANDIDATE_FILES if not (source_dir / rel).is_file()]
    if missing:
        raise RuntimeError(f"candidate tree is missing required file(s): {', '.join(missing)}")


def _read_enabled_extras(live_root: Path, staged_source: Path) -> tuple[str, ...]:
    """Recorded extras carried forward into ``staged_source`` (matches ``pm.install._carried``)."""
    try:
        from pm.extras import declined_extras
        from pm.features import declared_extras
        from pm.install import enabled_extras
    except ImportError:
        return ()

    recorded = [str(item) for item in enabled_extras() if isinstance(item, str) and item]
    if not recorded:
        return ()
    declared = {_extra_key(extra): extra for extra in declared_extras(staged_source)}
    refused = {_extra_key(extra) for extra in declined_extras(live_root)}
    carried = [
        declared[key] for extra in recorded
        if (key := _extra_key(extra)) in declared and key not in refused
    ]
    return tuple(sorted(set(carried)))


def _resolve_candidate_base_python(root: Path) -> Path | None:
    """Return PM's committed standalone Python if recorded; otherwise None so PM picks pinned Python."""
    try:
        from hermes_cli._launchers import resolve_store_python

        managed = resolve_store_python(root)
        if managed is not None and managed.is_file():
            return managed
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    return None


def _is_bare_store_python(live_root: Path) -> bool:
    """True when the running interpreter is PM's bare store Python with no venv site-packages."""
    if sys.prefix != sys.base_prefix:
        return False
    try:
        from pm.environments import store_root

        return Path(sys.base_prefix).resolve().is_relative_to(store_root(live_root).resolve())
    except (ImportError, OSError, ValueError):
        return False


def _resolve_reused_candidate_python(live_root: Path, live_home: Path) -> Path | None:
    """Resolve the live install's committed venv interpreter for ``reused`` env mode.

    On real ``install.sh`` POSIX installs, ``sys.executable`` is PM's bare store Python
    (empty site-packages); running it with ``HERMES_INSTALL_ROOT=staged_source`` would fail
    ``activate_dependencies(staged_source)`` with ``NoCommittedEnvironment``. Launching the
    live install's committed venv Python gives the probe third-party deps directly with
    ``sys.prefix != sys.base_prefix`` while keeping zero live checkout paths on ``sys.path``.
    Returns ``None`` if running under bare store Python with no committed venv (caller stages env).
    """
    try:
        from pm.environments import committed_venv, committed_venv_under, venv_python
    except ImportError:
        return Path(sys.executable)

    venv = committed_venv_under(live_root, live_home) or committed_venv(live_root)
    if venv is not None:
        candidate = venv_python(venv)
        if candidate.is_file():
            return candidate
    if _is_bare_store_python(live_root):
        return None
    return Path(sys.executable)


def _stage_candidate_env(
    root: Path,
    source_dir: Path,
    env_dir: Path,
    *,
    env_timeout_s: int,
) -> Path:
    """Build an isolated candidate Python venv through stock ``pm.operations.build_environment``."""
    from pm.operations import build_environment

    base_python = _resolve_candidate_base_python(root)
    extras = _read_enabled_extras(root, source_dir)
    return build_environment(
        source=source_dir,
        out=env_dir,
        python=base_python,
        extras=extras,
        frozen=True,
        explicit=True,
        timeout=env_timeout_s,
    )


def _prepare_disposable_home(live_home: Path, staged_home: Path) -> list[tuple[str, str]]:
    """Copy ONLY ``config.yaml`` per live profile into a disposable home (zero secrets/state.db/locks)."""
    from hermes_cli.config_backend import Changes, config_exists, local_file_layer

    staged_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    profiles: list[tuple[str, str]] = []
    for candidate in _profile_homes(live_home):
        if candidate == live_home:
            label = "default"
            rel = ""
            dst_dir = staged_home
        else:
            label = candidate.name
            rel = f"profiles/{label}"
            dst_dir = staged_home / "profiles" / label
            dst_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        src_cfg = candidate / "config.yaml"
        dst_cfg = dst_dir / "config.yaml"
        exists = config_exists(src_cfg)
        if src_cfg.is_symlink() and not exists:
            raise RuntimeError(f"broken config.yaml symlink in profile {label}: {src_cfg}")
        doc = require_readable_config_before_write(src_cfg) if exists else {}
        backend, target_home = local_file_layer(dst_cfg)
        backend.write_changes(target_home, Changes(document=doc))
        profiles.append((label, rel))
    return profiles


def _build_probe_env(
    staged_source: Path,
    staged_user_home: Path,
    staged_home: Path,
    tmp_dir: Path,
    xdg_root: Path,
) -> dict[str, str]:
    """Strict allowlist environment: zero secrets, managed scope, remote backend, or host state paths."""
    xdg_dirs = {
        "XDG_CONFIG_HOME": xdg_root / "config",
        "XDG_DATA_HOME": xdg_root / "data",
        "XDG_CACHE_HOME": xdg_root / "cache",
        "XDG_STATE_HOME": xdg_root / "state",
        "XDG_RUNTIME_DIR": xdg_root / "runtime",
    }
    for directory in xdg_dirs.values():
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    env: dict[str, str] = {
        "HOME": str(staged_user_home),
        "HERMES_HOME": str(staged_home),
        "HERMES_INSTALL_ROOT": str(staged_source),
        "HERMES_CANDIDATE_PREFLIGHT": "1",
        # Block host /etc/hermes/.env secrets and /etc/hermes/config.yaml overlays,
        # and pin local file backend so the probe never connects to a live remote config plane.
        "HERMES_MANAGED_DIR": str(staged_home / ".no-managed-scope"),
        "HERMES_CONFIG_BACKEND": "file",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "TMPDIR": str(tmp_dir),
        **{key: str(path) for key, path in xdg_dirs.items()},
    }
    for key in _ALLOWLIST_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def _run_boot_probe(
    candidate_python: Path,
    *,
    staged_source: Path,
    live_root: Path,
    staged_user_home: Path,
    staged_home: Path,
    tmp_dir: Path,
    xdg_root: Path,
    profiles: list[tuple[str, str]],
    timeout_s: float,
) -> tuple[str, ...]:
    from hermes_cli._subprocess_compat import bounded_probe_run

    marker = f"__HERMES_CANDIDATE_PREFLIGHT_{secrets.token_hex(16)}__"
    env = _build_probe_env(staged_source, staged_user_home, staged_home, tmp_dir, xdg_root)
    cmd = [
        str(candidate_python),
        "-I",
        "-B",
        "-c",
        _BOOT_PROBE_SCRIPT,
        str(staged_source),
        str(live_root),
        str(staged_home),
        json.dumps(profiles),
        json.dumps(list(_CORE_IMPORT_MODULES)),
        marker,
    ]
    proc = bounded_probe_run(
        cmd,
        timeout=timeout_s,
        errors="replace",
        env=env,
        cwd=staged_source,
        raise_on_spawn_failure=True,
        owned=True,
        text=True,
    )
    if proc is None:
        raise TimeoutError(f"candidate boot probe timed out after {timeout_s:.0f}s")
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-8:])
        raise RuntimeError(f"candidate boot probe exited {proc.returncode}: {tail or 'no output'}")
    output = proc.stdout or ""
    if marker not in output:
        raise RuntimeError("candidate boot probe did not emit a structured verdict")
    payload = output.rsplit(marker, 1)[1].strip().splitlines()[0]
    try:
        verdict = json.loads(payload)
    except ValueError as exc:
        raise RuntimeError(f"candidate boot probe returned invalid JSON: {payload[:160]}") from exc
    if not isinstance(verdict, dict) or verdict.get("ok") is not True:
        raise RuntimeError(f"candidate boot probe did not report ok: {verdict!r}")
    checked = verdict.get("profilesChecked")
    if not isinstance(checked, list) or len(checked) != len(profiles):
        raise RuntimeError(f"candidate boot probe checked {checked!r}, expected {len(profiles)} profile(s)")
    return tuple(str(item) for item in checked)


def _stage_and_probe_in_dir(
    staging: Path,
    *,
    git_cmd: Sequence[str],
    live_root: Path,
    head_sha: str,
    target_sha: str,
    home: Path | None,
    always_build_env: bool,
    boot_timeout_s: float,
    env_timeout_s: int,
    started: float,
) -> PreflightResult:
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from pm.package import InstallError

    staged_source = staging / "source"
    staged_env = staging / "env"
    staged_user_home = staging / "userhome"
    staged_home = staged_user_home / ".hermes"
    staged_tmp = staging / "tmp"
    staged_xdg = staging / "xdg"
    staged_user_home.mkdir(mode=0o700)
    staged_tmp.mkdir(mode=0o700)
    staged_xdg.mkdir(mode=0o700)

    try:
        live_home = _installation_home(home=home)
        profiles = _prepare_disposable_home(live_home, staged_home)
    except (ConfigBackendUnavailable, OSError, RuntimeError, ValueError) as exc:
        return PreflightResult(
            ok=False, stage="disposable_home", detail=str(exc),
            target_sha=target_sha, elapsed_s=round(time.monotonic() - started, 2),
        )

    try:
        _stage_candidate_source(git_cmd, live_root, target_sha, staged_source)
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError, ValueError) as exc:
        return PreflightResult(
            ok=False, stage="stage_source", detail=str(exc),
            target_sha=target_sha, elapsed_s=round(time.monotonic() - started, 2),
        )

    need_env_build = always_build_env or _dependency_manifests_changed(git_cmd, live_root, head_sha, target_sha)
    candidate_python: Path | None = None
    if not need_env_build:
        try:
            candidate_python = _resolve_reused_candidate_python(live_root, live_home)
        except (InstallError, OSError, RuntimeError, ValueError) as exc:
            return PreflightResult(
                ok=False, stage="stage_env", detail=str(exc),
                target_sha=target_sha, env_mode="reused",
                elapsed_s=round(time.monotonic() - started, 2),
            )
        if candidate_python is None:
            need_env_build = True

    if need_env_build:
        env_mode = "staged"
        try:
            candidate_python = _stage_candidate_env(
                live_root, staged_source, staged_env, env_timeout_s=env_timeout_s,
            )
        except (InstallError, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            return PreflightResult(
                ok=False, stage="stage_env", detail=str(exc),
                target_sha=target_sha, env_mode=env_mode,
                elapsed_s=round(time.monotonic() - started, 2),
            )
    else:
        env_mode = "reused"
        assert candidate_python is not None

    try:
        checked = _run_boot_probe(
            candidate_python,
            staged_source=staged_source,
            live_root=live_root,
            staged_user_home=staged_user_home,
            staged_home=staged_home,
            tmp_dir=staged_tmp,
            xdg_root=staged_xdg,
            profiles=profiles,
            timeout_s=boot_timeout_s,
        )
    except TimeoutError as exc:
        return PreflightResult(
            ok=False, stage="timeout", detail=str(exc),
            target_sha=target_sha, env_mode=env_mode,
            elapsed_s=round(time.monotonic() - started, 2),
        )
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        return PreflightResult(
            ok=False, stage="boot_probe", detail=str(exc),
            target_sha=target_sha, env_mode=env_mode,
            elapsed_s=round(time.monotonic() - started, 2),
        )

    return PreflightResult(
        ok=True,
        stage="ok",
        detail=f"staged candidate {target_sha[:12]} verified ({env_mode} env, {len(checked)} profile(s))",
        target_sha=target_sha,
        env_mode=env_mode,
        elapsed_s=round(time.monotonic() - started, 2),
        profiles_checked=checked,
    )


def run_candidate_preflight(
    git_cmd: Sequence[str],
    root: Path,
    target_ref: str,
    *,
    home: Path | None = None,
    always_build_env: bool = False,
    boot_timeout_s: float = DEFAULT_BOOT_TIMEOUT_S,
    env_timeout_s: int = DEFAULT_ENV_TIMEOUT_S,
    on_stage_start: Callable[[str], None] | None = None,
) -> PreflightResult:
    """Stage and preflight ``target_ref`` off the live checkout without stopping gateways."""
    started = time.monotonic()
    if not is_posix_host():
        return PreflightResult(
            ok=False, stage="unsupported",
            detail="Staged candidate preflight is only supported on POSIX source installs.",
        )
    live_root = Path(root).resolve()
    head_res = _git_output(git_cmd, ["rev-parse", "HEAD"], cwd=live_root)
    target_res = _git_output(git_cmd, ["rev-parse", f"{target_ref}^{{commit}}"], cwd=live_root)
    if head_res.returncode != 0 or target_res.returncode != 0:
        err = (target_res.stderr or head_res.stderr or "").strip()
        return PreflightResult(
            ok=False, stage="resolve",
            detail=f"Could not resolve target commit {target_ref!r}: {err or 'git rev-parse failed'}",
            elapsed_s=round(time.monotonic() - started, 2),
        )
    head_sha = head_res.stdout.strip()
    target_sha = target_res.stdout.strip()
    if head_sha == target_sha:
        return PreflightResult(
            ok=True, stage="skipped", detail="already_at_target",
            target_sha=target_sha, elapsed_s=round(time.monotonic() - started, 2), skipped=True,
        )

    if on_stage_start is not None:
        on_stage_start(target_sha)
    with tempfile.TemporaryDirectory(prefix="hermes-candidate-preflight-") as staging_str:
        return _stage_and_probe_in_dir(
            Path(staging_str),
            git_cmd=git_cmd,
            live_root=live_root,
            head_sha=head_sha,
            target_sha=target_sha,
            home=home,
            always_build_env=always_build_env,
            boot_timeout_s=boot_timeout_s,
            env_timeout_s=env_timeout_s,
            started=started,
        )


def preimport_pm_helpers() -> None:
    """Pre-import PM helpers before any commit-point checkout move (for post-move fork upstream sync)."""
    for mod_name in ("pm.operations", "pm.environment", "pm.native_build", "pm.extras", "pm.features", "pm.install"):
        try:
            __import__(mod_name)
        except ImportError:
            pass


def candidate_preflight_refusal(
    git_cmd: Sequence[str],
    root: Path,
    target_ref: str,
    *,
    home: Path | None = None,
    phase_label: str = "before stopping gateways",
) -> tuple[str, str] | None:
    """Run candidate preflight and record receipt steps; return ``(stop_class, message)`` on refusal."""
    from hermes_cli import update_receipt

    preimport_pm_helpers()
    result = run_candidate_preflight(
        git_cmd,
        root,
        target_ref,
        home=home,
        on_stage_start=lambda sha: print(f"→ Preflighting staged candidate {sha[:12]} {phase_label}..."),
    )
    if result.skipped:
        update_receipt.record_skip("candidate_preflight", result.detail)
        return None
    if result.ok:
        update_receipt.record_step("candidate_preflight", True, f"{result.detail} in {result.elapsed_s:.1f}s")
        print(f"✓ Candidate preflight passed ({result.env_mode} env, {result.elapsed_s:.1f}s)")
        return None
    update_receipt.record_step("candidate_preflight", False, f"[{result.stage}] {result.detail}")
    return result.stop_class, f"✗ Staged candidate preflight failed at [{result.stage}]: {result.detail}"
