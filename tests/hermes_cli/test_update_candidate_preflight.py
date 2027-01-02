"""Tests for staged candidate preflight before POSIX source-update cutover."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from hermes_cli import update_auto, update_auto_precheck, update_auto_run, update_auto_watch
from hermes_cli import update_candidate_preflight as ucp
from hermes_cli import update_cmd, update_cmd_check, update_cmd_git, update_cmd_zip, update_receipt
from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.observability import shared_metrics_contract as metrics_contract
from hermes_cli.subcommands.update import build_update_parser
from hermes_cli.update_auto_state import AutoUpdateContext
from hermes_constants import profile_tombstone_path
from pm.environments import install_state_dir
from pm.package import InstallError


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _write_minimal_candidate_tree(
    repo: Path,
    *,
    version: str = "v1",
    gateway_run_body: str = "VERSION = 'v1'\n",
    gateway_config_body: str | None = None,
    config_body: str | None = None,
    main_body: str | None = None,
    extra_files: dict[str, str] | None = None,
    pyproject_extras: str = 'all = []\nalpha = []\n',
    lock_body: str = "version = 1\n",
) -> None:
    files = {
        "pyproject.toml": (
            "[project]\n"
            'name = "hermes-agent"\n'
            'version = "0.1.0"\n'
            "[project.optional-dependencies]\n"
            f"{pyproject_extras}"
        ),
        "uv.lock": lock_body,
        "hermes_constants.py": (
            "import os\n"
            "from pathlib import Path\n"
            "_default_hermes_root_memo = None\n"
            "CACHE_RESETS = 0\n"
            "def reset_hermes_home_key_cache():\n"
            "    global CACHE_RESETS\n"
            "    CACHE_RESETS += 1\n"
            "def get_hermes_home() -> Path:\n"
            '    return Path(os.environ["HERMES_HOME"])\n'
        ),
        "hermes_cli/__init__.py": "",
        "hermes_cli/main.py": main_body or f"CANDIDATE_VERSION = {version!r}\n",
        "hermes_cli/config_defaults.py": "DEFAULT_CONFIG = {}\n",
        "hermes_cli/config.py": config_body or (
            "import os\n"
            "from pathlib import Path\n"
            "def _parse_cfg(path):\n"
            "    text = Path(path).read_text(encoding='utf-8-sig')\n"
            "    if '[unterminated' in text:\n"
            "        raise ValueError('malformed yaml in config.yaml')\n"
            "    return {'raw': text}\n"
            "def require_readable_config_before_write(path):\n"
            "    return _parse_cfg(path)\n"
            "def load_config_readonly():\n"
            "    return _parse_cfg(Path(os.environ['HERMES_HOME']) / 'config.yaml')\n"
        ),
        "hermes_cli/update_cmd.py": f"CANDIDATE_VERSION = {version!r}\n",
        "gateway/__init__.py": "",
        "gateway/config_loader.py": "_BRIDGED_ALLOW_ALL_USERS = False\nLOADED = True\n",
        "gateway/platforms/__init__.py": "",
        "gateway/platforms/_shared.py": "_UNSCOPED_PROFILE_SECRETS = None\n",
        "gateway/restart_when_idle.py": "READY = True\n",
        "gateway/config.py": gateway_config_body or (
            "import os\n"
            "from pathlib import Path\n"
            "def load_gateway_config(*, strict=False):\n"
            "    home = Path(os.environ['HERMES_HOME'])\n"
            "    text = (home / 'config.yaml').read_text(encoding='utf-8-sig')\n"
            "    if '[unterminated' in text:\n"
            "        raise ValueError('invalid gateway config')\n"
            "    return {'home': str(home), 'strict': strict}\n"
        ),
        "gateway/run.py": gateway_run_body,
        "run_agent.py": f"CANDIDATE_VERSION = {version!r}\n",
        "model_tools.py": "TOOLS = []\n",
        "toolsets.py": "TOOLSETS = []\n",
    }
    if extra_files:
        files.update(extra_files)
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _init_repo_with_head(tmp_path: Path, **kwargs) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _write_minimal_candidate_tree(repo, **kwargs)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial live head")
    return repo, _git(repo, "rev-parse", "HEAD")


def _commit_candidate_branch(repo: Path, branch: str, mutator, message: str = "candidate") -> str:
    head_branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", "-b", branch)
    mutator(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", head_branch)
    return sha


def _make_live_home(tmp_path: Path) -> Path:
    home = tmp_path / "live_home" / ".hermes"
    home.mkdir(parents=True, mode=0o700)
    (home / "config.yaml").write_text("model:\n  default: test-model\n", encoding="utf-8")
    (home / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=live-secret-token\nOPENAI_API_KEY=live-openai-secret\n",
        encoding="utf-8",
    )
    (home / "state.db").write_bytes(b"LIVE-STATE-DB-BYTES-DEFAULT")
    (home / "gateway.pid").write_text("999999\n", encoding="utf-8")

    worker = home / "profiles" / "worker"
    worker.mkdir(parents=True, mode=0o700)
    (worker / "config.yaml").write_text("model:\n  default: worker-model\n", encoding="utf-8")
    (worker / ".env").write_text("TELEGRAM_BOT_TOKEN=worker-secret\n", encoding="utf-8")
    (worker / "state.db").write_bytes(b"LIVE-STATE-DB-BYTES-WORKER")

    # Tombstoned profile must be ignored by profile_homes.
    deleted = home / "profiles" / "retired"
    deleted.mkdir(parents=True, mode=0o700)
    (deleted / "config.yaml").write_text("broken: [unterminated\n", encoding="utf-8")
    tombstone = profile_tombstone_path(deleted)
    tombstone.parent.mkdir(parents=True, exist_ok=True)
    tombstone.write_text("1\n", encoding="utf-8")
    return home


# ---- Config gate, CLI, non-POSIX, and ZIP wiring ----


def test_staged_preflight_enabled_defaults_and_validation(tmp_path: Path):
    home = tmp_path / ".hermes"
    home.mkdir()
    assert ucp.staged_preflight_enabled(home) is False

    (home / "config.yaml").write_text("updates:\n  auto:\n    staged_preflight: true\n", encoding="utf-8")
    assert ucp.staged_preflight_enabled(home) is True

    (home / "config.yaml").write_text("updates:\n  auto:\n    staged_preflight: false\n", encoding="utf-8")
    assert ucp.staged_preflight_enabled(home) is False

    for bad in (
        "updates: bad\n",
        "updates:\n  auto: bad\n",
        "updates:\n  auto:\n    staged_preflight: 'yes'\n",
        "updates:\n  auto:\n    staged_preflight: 1\n",
    ):
        (home / "config.yaml").write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            ucp.staged_preflight_enabled(home)


def test_update_parser_and_auto_validation():
    root_parser = argparse.ArgumentParser()
    sub = root_parser.add_subparsers(dest="command")
    build_update_parser(sub, cmd_update=lambda _a: None)

    default_args = root_parser.parse_args(["update"])
    assert default_args.stage_preflight is False

    flagged = root_parser.parse_args(["update", "--stage-preflight"])
    assert flagged.stage_preflight is True

    auto_args = root_parser.parse_args(["update", "--stage-preflight", "auto", "run-now"])
    with pytest.raises(ValueError, match="override flags"):
        update_auto._validate_options(auto_args)


def test_auto_run_passes_stage_preflight_and_handles_invalid_config(tmp_path: Path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    repo_dir = tmp_path / "repo"
    (repo_dir / ".git").mkdir(parents=True)
    ctx = AutoUpdateContext(
        install=repo_dir,
        home=home,
        receipt_directory=home / "logs" / "update_receipts",
    )
    captured: list[list[str]] = []
    written_statuses: list[dict] = []

    monkeypatch.setattr(update_auto_run, "require_source_install", lambda _c: None)
    monkeypatch.setattr(update_auto_run, "command", lambda _c, args: ["hermes", *args])
    monkeypatch.setattr(update_auto_run, "write_status", lambda _c, s: written_statuses.append(dict(s)))
    monkeypatch.setattr(update_auto_run, "append_log", lambda *_a, **_k: None)
    monkeypatch.setattr(update_auto_run, "_invoke", lambda _c, argv, _env, _corr: captured.append(list(argv)) or 0)
    monkeypatch.setattr(update_auto_run, "find_receipt", lambda _d, _corr: (home / "receipt.json", {"status": "ok"}))
    monkeypatch.setattr(update_auto_run, "receipt_result", lambda _r, _rc: ("updated", 0))

    args = SimpleNamespace(branch=None, channel=None)

    # Default config (False): flag omitted.
    assert update_auto_run.run_update(ctx, {}, args) == 0
    assert "--stage-preflight" not in captured[-1]

    # Enabled on POSIX: flag passed.
    (home / "config.yaml").write_text("updates:\n  auto:\n    staged_preflight: true\n", encoding="utf-8")
    monkeypatch.setattr(ucp, "is_posix_host", lambda: True)
    assert update_auto_run.run_update(ctx, {}, args) == 0
    assert "--stage-preflight" in captured[-1]

    # Enabled on non-POSIX: flag omitted.
    monkeypatch.setattr(ucp, "is_posix_host", lambda: False)
    assert update_auto_run.run_update(ctx, {}, args) == 0
    assert "--stage-preflight" not in captured[-1]

    # Invalid config value records update_failed cleanly into status instead of raising unhandled.
    monkeypatch.setattr(ucp, "is_posix_host", lambda: True)
    (home / "config.yaml").write_text("updates:\n  auto:\n    staged_preflight: 'yes'\n", encoding="utf-8")
    bad_status: dict = {}
    assert update_auto_run.run_update(ctx, bad_status, args) == 12
    assert bad_status["status"] == "update_failed"
    assert bad_status["outcomeSource"] == "config_error"
    assert "boolean" in (bad_status.get("error") or "")


def test_non_posix_and_zip_refusals(tmp_path: Path, monkeypatch):
    stops: list[str] = []
    monkeypatch.setattr(ucp, "is_posix_host", lambda: False)
    res = ucp.run_candidate_preflight(["git"], tmp_path, "HEAD")
    assert res.ok is False
    assert res.stage == "unsupported"
    assert res.stop_class == "candidate_preflight_unsupported"
    assert res.stop_class in metrics_contract.UPDATE_STOP_CLASSES

    monkeypatch.setattr("hermes_cli.update_cmd_common._record_stop", lambda cls: stops.append(cls))
    with pytest.raises(SystemExit) as exc:
        update_cmd_check.require_supported_stage_preflight(SimpleNamespace(stage_preflight=True))
    assert exc.value.code == 1
    assert stops == ["candidate_preflight_unsupported"]

    # ZIP update refuses --stage-preflight before touching network or disk.
    zip_stops: list[str] = []
    monkeypatch.setattr(update_cmd_zip, "_record_stop", lambda cls: zip_stops.append(cls))
    with pytest.raises(SystemExit) as exc2:
        update_cmd_zip._update_via_zip(SimpleNamespace(stage_preflight=True, branch=None))
    assert exc2.value.code == 1
    assert zip_stops == ["candidate_preflight_unsupported"]


# ---- Real git repo preflight behavior ----


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_already_at_target_skips_without_staging(tmp_path: Path, monkeypatch):
    repo, head_sha = _init_repo_with_head(tmp_path)
    started_calls: list[str] = []
    skips: list[tuple[str, str]] = []

    res = ucp.run_candidate_preflight(["git"], repo, head_sha, on_stage_start=started_calls.append)
    assert res.ok is True
    assert res.skipped is True
    assert res.stage == "skipped"
    assert res.detail == "already_at_target"
    assert started_calls == []

    monkeypatch.setattr("hermes_cli.update_receipt.record_skip", lambda step, reason: skips.append((step, reason)))
    assert ucp.candidate_preflight_refusal(["git"], repo, head_sha) is None
    assert skips == [("candidate_preflight", "already_at_target")]


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_good_candidate_isolation_managed_scope_import_bleed_and_plugin_suppression(tmp_path: Path, monkeypatch):
    repo, head_sha = _init_repo_with_head(tmp_path, version="v1")
    live_home = _make_live_home(tmp_path)

    # Populate a fake host managed dir (simulating /etc/hermes with secrets) and verify
    # _build_probe_env isolates both HERMES_MANAGED_DIR and HERMES_CONFIG_BACKEND=remote.
    managed_dir = tmp_path / "fake_etc_hermes"
    managed_dir.mkdir(mode=0o700)
    (managed_dir / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=managed-secret\nMANAGED_SECRET=should-not-leak\n",
        encoding="utf-8",
    )
    (managed_dir / "config.yaml").write_text("managed_only: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))
    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "remote")
    probe_env = ucp._build_probe_env(repo, tmp_path / "u", tmp_path / "h", tmp_path / "t", tmp_path / "x")
    assert probe_env["HERMES_CONFIG_BACKEND"] == "file"
    assert probe_env["HERMES_MANAGED_DIR"] != str(managed_dir)
    assert not Path(probe_env["HERMES_MANAGED_DIR"]).exists()
    assert "TELEGRAM_BOT_TOKEN" not in probe_env
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "ambient-secret-token")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai-secret")

    # Candidate verifies:
    # 1) HERMES_MANAGED_DIR isolated (does not point at fake_etc_hermes and does not exist)
    # 2) HERMES_CONFIG_BACKEND pinned to "file"
    # 3) Import-time env mutations in hermes_cli.main do NOT bleed into profiles (base_env captured pre-import)
    # 4) suppress_plugin_discovery() is active during load_gateway_config(strict=True)
    # 5) No env bleed or bridged singleton bleed between default and worker profiles
    main_with_import_bridge = (
        "import os\n"
        "CANDIDATE_VERSION = 'v2'\n"
        "os.environ['IMPORT_TIME_BRIDGE_LEAK'] = 'from_main_import'\n"
    )
    plugins_discovery_mod = (
        "from contextlib import contextmanager\n"
        "SUPPRESSED = False\n"
        "@contextmanager\n"
        "def suppress_plugin_discovery():\n"
        "    global SUPPRESSED\n"
        "    prev = SUPPRESSED\n"
        "    SUPPRESSED = True\n"
        "    try:\n"
        "        yield\n"
        "    finally:\n"
        "        SUPPRESSED = prev\n"
    )
    probe_config = (
        "import os\n"
        "from pathlib import Path\n"
        "import hermes_cli.main as m\n"
        "assert m.CANDIDATE_VERSION == 'v2'\n"
        "assert os.environ.get('HERMES_CANDIDATE_PREFLIGHT') == '1'\n"
        "assert os.environ.get('HERMES_CONFIG_BACKEND') == 'file'\n"
        "assert not Path(os.environ['HERMES_MANAGED_DIR']).exists()\n"
        "assert 'TELEGRAM_BOT_TOKEN' not in os.environ\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        "assert 'XDG_CONFIG_HOME' in os.environ and os.environ['XDG_CONFIG_HOME'].startswith(str(Path(os.environ['HOME']).parent))\n"
        "def require_readable_config_before_write(path):\n"
        "    p = Path(path)\n"
        "    assert 'IMPORT_TIME_BRIDGE_LEAK' not in os.environ, 'import-time bridge leaked into profile'\n"
        "    assert not (p.parent / '.env').exists(), 'secret .env leaked into staging'\n"
        "    assert not (p.parent / 'state.db').exists(), 'state.db leaked into staging'\n"
        "    assert not (p.parent / 'gateway.pid').exists(), 'gateway.pid leaked into staging'\n"
        "    return {'raw': p.read_text(encoding='utf-8-sig')}\n"
        "def load_config_readonly():\n"
        "    return require_readable_config_before_write(Path(os.environ['HERMES_HOME']) / 'config.yaml')\n"
    )
    probe_gw_config = (
        "import os\n"
        "from pathlib import Path\n"
        "import gateway.config_loader as loader\n"
        "import gateway.platforms._shared as shared\n"
        "import hermes_cli.plugins_discovery as pd\n"
        "def load_gateway_config(*, strict=False):\n"
        "    assert strict is True\n"
        "    assert pd.SUPPRESSED is True, 'plugin discovery was not suppressed'\n"
        "    assert 'PROFILE_BLEED_SENTINEL' not in os.environ, 'env leaked from earlier profile'\n"
        "    assert loader._BRIDGED_ALLOW_ALL_USERS is False, 'bridged bool singleton leaked across profiles'\n"
        "    assert shared._UNSCOPED_PROFILE_SECRETS is None, 'unscoped secrets singleton not reset to None'\n"
        "    loader._BRIDGED_ALLOW_ALL_USERS = True\n"
        "    shared._UNSCOPED_PROFILE_SECRETS = {'leaked': 'secret'}\n"
        "    os.environ['PROFILE_BLEED_SENTINEL'] = os.environ['HERMES_HOME']\n"
        "    return {'raw': (Path(os.environ['HERMES_HOME']) / 'config.yaml').read_text(encoding='utf-8-sig')}\n"
    )

    def _mutate(r: Path):
        (r / "hermes_cli/main.py").write_text(main_with_import_bridge, encoding="utf-8")
        (r / "hermes_cli/plugins_discovery.py").write_text(plugins_discovery_mod, encoding="utf-8")
        (r / "hermes_cli/config.py").write_text(probe_config, encoding="utf-8")
        (r / "gateway/config.py").write_text(probe_gw_config, encoding="utf-8")

    cand_sha = _commit_candidate_branch(repo, "cand-good", _mutate)
    # Keep live_home routed through local file backend in parent process while env var tests probe isolation.
    monkeypatch.delenv("HERMES_CONFIG_BACKEND")

    before_default_db = (live_home / "state.db").read_bytes()
    before_worker_db = (live_home / "profiles" / "worker" / "state.db").read_bytes()
    before_env = (live_home / ".env").read_text(encoding="utf-8-sig")

    scratch_tmp = tmp_path / "preflight_tmp"
    scratch_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch_tmp))

    res = ucp.run_candidate_preflight(["git"], repo, cand_sha, home=live_home)
    assert res.ok is True, res.detail
    assert res.stage == "ok"
    assert res.env_mode == "reused"
    assert res.target_sha == cand_sha
    assert res.profiles_checked == ("default", "worker")

    assert _git(repo, "rev-parse", "HEAD") == head_sha
    assert not (repo / ".git" / "worktrees").exists()
    assert (live_home / "state.db").read_bytes() == before_default_db
    assert (live_home / "profiles" / "worker" / "state.db").read_bytes() == before_worker_db
    assert (live_home / ".env").read_text(encoding="utf-8-sig") == before_env
    assert list(scratch_tmp.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_reused_env_prefers_committed_venv_python_for_bare_store_python(tmp_path: Path, monkeypatch):
    """P0 #1: real install.sh installs run PM's bare store Python; reused mode must use committed venv Python."""
    repo, _ = _init_repo_with_head(tmp_path)
    live_home = _make_live_home(tmp_path)
    cand_sha = _commit_candidate_branch(
        repo,
        "cand-committed-venv",
        lambda r: (r / "hermes_cli/main.py").write_text("CANDIDATE_VERSION = 'v2'\n", encoding="utf-8"),
    )

    marker_file = tmp_path / "committed_venv_used.txt"
    fake_venv = tmp_path / "fake_committed_venv"
    fake_py = fake_venv / "bin" / "python"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"open({str(marker_file)!r}, 'w', encoding='utf-8').write('used')\n"
        f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)

    real_py = Path(sys.executable)
    # Simulate bare sys.executable that would crash if spawned directly!
    broken_bare = tmp_path / "bare_store_python"
    broken_bare.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    broken_bare.chmod(0o755)
    monkeypatch.setattr(ucp.sys, "executable", str(broken_bare))
    monkeypatch.setattr("pm.environments.committed_venv_under", lambda _r, _h: fake_venv)

    res = ucp.run_candidate_preflight(["git"], repo, cand_sha, home=live_home)
    assert res.ok is True, res.detail
    assert res.env_mode == "reused"
    assert marker_file.read_text(encoding="utf-8-sig") == "used"

    # When bare store Python has NO committed venv yet, preflight automatically falls back to staged env.
    monkeypatch.setattr("pm.environments.committed_venv_under", lambda _r, _h: None)
    monkeypatch.setattr("pm.environments.committed_venv", lambda _r: None)
    monkeypatch.setattr(ucp, "_is_bare_store_python", lambda _r: True)
    staged_calls: list[Path] = []

    def _fake_stage_env(**kwargs):
        staged_calls.append(kwargs["source"])
        return real_py

    monkeypatch.setattr("pm.operations.build_environment", _fake_stage_env)
    res_staged = ucp.run_candidate_preflight(["git"], repo, cand_sha, home=live_home)
    assert res_staged.ok is True, res_staged.detail
    assert res_staged.env_mode == "staged"
    assert len(staged_calls) == 1


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_blobless_partial_clone_stages_unfetched_blobs(tmp_path: Path):
    """P0 #2: install.sh uses --filter=blob:none; git archive must lazy-fetch missing target blobs."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    _git(origin, "config", "uploadpack.allowFilter", "true")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _write_minimal_candidate_tree(seed, version="v1", extra_files={"assets/data.txt": "v1-data\n"})
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "v1")
    _git(seed, "remote", "add", "origin", origin.as_uri())
    _git(seed, "push", "-u", "origin", "main")

    # Clone with --filter=blob:none just like scripts/install.sh.
    clone = tmp_path / "blobless_clone"
    _git(tmp_path, "clone", "--filter=blob:none", origin.as_uri(), str(clone))

    # Push a new commit modifying a non-startup file + main.py so its blobs are NOT present locally after fetch.
    (seed / "assets/data.txt").write_text("v2-new-blob-only-on-origin\n", encoding="utf-8")
    (seed / "hermes_cli/main.py").write_text("CANDIDATE_VERSION = 'v2'\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "v2")
    _git(seed, "push", "origin", "main")

    # Fetch updates into the blobless clone (commits/trees only; blobs remain on origin).
    _git(clone, "fetch", "origin", "main")

    live_home = _make_live_home(tmp_path)
    res = ucp.run_candidate_preflight(["git"], clone, "origin/main", home=live_home)
    assert res.ok is True, res.detail
    assert res.env_mode == "reused"


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_broken_candidate_import_and_deleted_transitive_module_fail_closed(tmp_path: Path, monkeypatch):
    repo, head_sha = _init_repo_with_head(
        tmp_path,
        extra_files={"live_only_helper.py": "VALUE = 42\n"},
    )
    live_home = _make_live_home(tmp_path)

    # 1) Direct broken import in gateway.run
    broken_direct = _commit_candidate_branch(
        repo,
        "cand-broken-direct",
        lambda r: (r / "gateway/run.py").write_text("from gateway.does_not_exist import boom\n", encoding="utf-8"),
    )
    res_direct = ucp.run_candidate_preflight(["git"], repo, broken_direct, home=live_home)
    assert res_direct.ok is False
    assert res_direct.stage == "boot_probe"
    assert res_direct.stop_class == "candidate_preflight_failed"
    assert _git(repo, "rev-parse", "HEAD") == head_sha

    # 2) Transitive top-level module deleted in candidate while still present in live_root
    # Simulate an editable-install .pth that puts live_root on sys.path even under `python -I`.
    def _delete_helper(r: Path):
        (r / "live_only_helper.py").unlink()
        (r / "gateway/run.py").write_text("import live_only_helper\n", encoding="utf-8")

    broken_deleted = _commit_candidate_branch(repo, "cand-deleted-helper", _delete_helper)
    shim = tmp_path / "editable_python_shim.py"
    shim.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.path.append({str(repo)!r})\n"
        "args = sys.argv[1:]\n"
        "while args and args[0] in ('-I', '-B'):\n"
        "    args.pop(0)\n"
        "assert args and args[0] == '-c'\n"
        "code = args[1]\n"
        "sys.argv = ['-c', *args[2:]]\n"
        "exec(compile(code, '<editable-shim>', 'exec'), {'__name__': '__main__'})\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setattr(ucp.sys, "executable", str(shim))
    res_deleted = ucp.run_candidate_preflight(["git"], repo, broken_deleted, home=live_home)
    assert res_deleted.ok is False
    assert res_deleted.stage == "boot_probe"
    assert "live_only_helper" in res_deleted.detail

    # 3) Missing required file fails at stage_source
    broken_tree = _commit_candidate_branch(
        repo,
        "cand-missing-file",
        lambda r: (r / "gateway/run.py").unlink(),
    )
    res_missing = ucp.run_candidate_preflight(["git"], repo, broken_tree, home=live_home)
    assert res_missing.ok is False
    assert res_missing.stage == "stage_source"
    assert "gateway/run.py" in res_missing.detail


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_failed_config_read_broken_config_symlink_and_backend_unavailable_fail_closed(tmp_path: Path, monkeypatch):
    repo, _ = _init_repo_with_head(tmp_path)
    live_home = _make_live_home(tmp_path)

    # 1) Candidate rejects user's existing config.yaml under strict gateway load.
    bad_cfg_cand = _commit_candidate_branch(
        repo,
        "cand-strict-cfg",
        lambda r: (r / "gateway/config.py").write_text(
            "def load_gateway_config(*, strict=False):\n"
            "    raise ValueError('deprecated gateway field in user config')\n",
            encoding="utf-8",
        ),
    )
    res = ucp.run_candidate_preflight(["git"], repo, bad_cfg_cand, home=live_home)
    assert res.ok is False
    assert res.stage == "boot_probe"
    assert "deprecated gateway field" in res.detail

    # 2) P1 #6: FailedConfigRead (a dict subclass) returned by load_config_readonly MUST be rejected.
    failed_read_cand = _commit_candidate_branch(
        repo,
        "cand-failed-config-read",
        lambda r: (r / "hermes_cli/config.py").write_text(
            "class FailedConfigRead(dict):\n"
            "    failed = True\n"
            "def require_readable_config_before_write(path):\n"
            "    return {}\n"
            "def load_config_readonly():\n"
            "    return FailedConfigRead({'fallback': True})\n",
            encoding="utf-8",
        ),
    )
    res_fcr = ucp.run_candidate_preflight(["git"], repo, failed_read_cand, home=live_home)
    assert res_fcr.ok is False
    assert res_fcr.stage == "boot_probe"
    assert "FailedConfigRead" in res_fcr.detail

    # 3) P1 #10: ConfigBackendUnavailable (a SystemExit subclass) is caught cleanly as disposable_home failure.
    good_cand = _commit_candidate_branch(
        repo,
        "cand-good-for-home-checks",
        lambda r: (r / "hermes_cli/main.py").write_text("CANDIDATE_VERSION = 'v2'\n", encoding="utf-8"),
    )
    with monkeypatch.context() as mp:
        mp.setattr("hermes_cli.config_backend.config_exists", lambda _p: (_ for _ in ()).throw(ConfigBackendUnavailable("plane offline")))
        res_unavail = ucp.run_candidate_preflight(["git"], repo, good_cand, home=live_home)
    assert res_unavail.ok is False
    assert res_unavail.stage == "disposable_home"
    assert res_unavail.stop_class == "candidate_preflight_failed"
    assert "plane offline" in res_unavail.detail

    # 4) Malformed YAML in worker profile fails closed via config_backend before booting.
    worker_cfg = live_home / "profiles" / "worker" / "config.yaml"
    worker_cfg.write_text("model: [unterminated\n", encoding="utf-8")
    res_bad_yaml = ucp.run_candidate_preflight(["git"], repo, good_cand, home=live_home)
    assert res_bad_yaml.ok is False
    assert res_bad_yaml.stage == "disposable_home"

    # 5) Broken config.yaml symlink fails closed at disposable_home stage instead of silently writing {}.
    worker_cfg.unlink()
    worker_cfg.symlink_to(tmp_path / "nonexistent-config.yaml")
    res_symlink = ucp.run_candidate_preflight(["git"], repo, good_cand, home=live_home)
    assert res_symlink.ok is False
    assert res_symlink.stage == "disposable_home"
    assert "broken config.yaml symlink" in res_symlink.detail


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_manifest_change_uses_staged_env_and_reads_live_root_declined_extras(tmp_path: Path, monkeypatch):
    """P1 #4 & #5: pm/lock.json triggers staged env; declined-extras.json is read from live_root (not staging)."""
    repo, _ = _init_repo_with_head(
        tmp_path,
        pyproject_extras='all = []\nalpha = []\nwhisper = []\ndeclined_one = []\n',
        lock_body="version = 1\n",
        extra_files={"pm/lock.json": '{"version": 1}\n'},
    )
    live_home = _make_live_home(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(live_home))

    # Write a REAL declined-extras.json for live_root (no monkeypatch on declined_extras!).
    state_dir = install_state_dir(repo)
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "declined-extras.json").write_text(json.dumps({"declined": ["declined-one"]}), encoding="utf-8")

    # Modifying pm/lock.json (P1 #5) must trigger env_mode="staged".
    cand_sha = _commit_candidate_branch(
        repo,
        "cand-pm-lock-change",
        lambda r: (r / "pm/lock.json").write_text('{"version": 2}\n', encoding="utf-8"),
    )

    monkeypatch.setattr("pm.install.enabled_extras", lambda: ["alpha", "stt-whisper", "retired_hindsight", "declined_one"])
    monkeypatch.setattr("hermes_cli._launchers.resolve_store_python", lambda _root: None)

    build_calls: list[dict] = []

    def _fake_build_environment(**kwargs):
        build_calls.append(kwargs)
        assert kwargs["source"].is_dir()
        assert kwargs["out"].parent == kwargs["source"].parent
        assert kwargs["frozen"] is True
        assert kwargs["explicit"] is True
        assert kwargs["python"] is None
        return Path(sys.executable)

    monkeypatch.setattr("pm.operations.build_environment", _fake_build_environment)

    res = ucp.run_candidate_preflight(["git"], repo, cand_sha, home=live_home)
    assert res.ok is True, res.detail
    assert res.env_mode == "staged"
    assert len(build_calls) == 1
    assert build_calls[0]["extras"] == ("alpha", "whisper")

    # InstallError during staged env build refuses cleanly at stage_env and cleans up temp dir.
    scratch_tmp = tmp_path / "env_fail_tmp"
    scratch_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch_tmp))

    def _failing_build(**_kwargs):
        raise InstallError("venv", "uv lock mismatch")

    monkeypatch.setattr("pm.operations.build_environment", _failing_build)
    res_fail = ucp.run_candidate_preflight(["git"], repo, cand_sha, home=live_home)
    assert res_fail.ok is False
    assert res_fail.stage == "stage_env"
    assert res_fail.env_mode == "staged"
    assert res_fail.stop_class == "candidate_preflight_failed"
    assert "uv lock mismatch" in res_fail.detail
    assert list(scratch_tmp.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_boot_probe_timeout_refuses_and_cleans_up(tmp_path: Path, monkeypatch):
    repo, _ = _init_repo_with_head(tmp_path)
    live_home = _make_live_home(tmp_path)

    slow_sha = _commit_candidate_branch(
        repo,
        "cand-hang",
        lambda r: (r / "gateway/run.py").write_text("import time; time.sleep(10)\n", encoding="utf-8"),
    )
    scratch_tmp = tmp_path / "timeout_tmp"
    scratch_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch_tmp))

    res = ucp.run_candidate_preflight(["git"], repo, slow_sha, home=live_home, boot_timeout_s=0.35)
    assert res.ok is False
    assert res.stage == "timeout"
    assert res.stop_class == "candidate_preflight_timeout"
    assert res.stop_class in metrics_contract.UPDATE_STOP_CLASSES
    assert list(scratch_tmp.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_refuse_before_commit_point_writes_real_receipt_never_pauses_and_leaves_no_recovery_owed(
    tmp_path: Path, monkeypatch,
):
    repo, head_sha = _init_repo_with_head(tmp_path)
    live_home = _make_live_home(tmp_path)
    broken_sha = _commit_candidate_branch(
        repo,
        "cand-broken-commit-point",
        lambda r: (r / "gateway/run.py").write_text("raise RuntimeError('broken candidate boot')\n", encoding="utf-8"),
    )

    pause_calls: list[str] = []
    resumed_calls: list[object] = []

    monkeypatch.setenv("HERMES_HOME", str(live_home))
    monkeypatch.setattr(update_cmd._m(), "PROJECT_ROOT", repo)
    monkeypatch.setattr(update_cmd._commit, "preflight_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr("hermes_cli.update_downgrade_guard.downgrade_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr("hermes_cli.update_state_compat.state_compat_refusal_for_git_ref", lambda *_a, **_k: None)
    monkeypatch.setattr("hermes_cli.update_state_compat.warn_dangling_profiles", lambda: None)
    monkeypatch.setattr(update_cmd._posix_pause, "pause_at_commit_point", lambda *_a, **_k: pause_calls.append("paused"))
    monkeypatch.setattr(update_cmd, "_resume_paused_gateways_at_exit", lambda w, r: resumed_calls.append((w, r)))
    monkeypatch.setattr(ucp, "installation_home", lambda _r, home=None: live_home)

    with update_receipt.update_receipt_scope():
        update_receipt.begin_update_receipt()
        update_receipt.record_stage("plan", "success")
        with pytest.raises(SystemExit) as exc:
            update_cmd._refuse_before_commit_point(["git"], broken_sha, "armed-pause", stage_preflight=True)
        assert exc.value.code == 1
        receipt_path = update_receipt.finalize_pending_update_receipt(1, "candidate preflight failed")

    receipt_data = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
    assert receipt_data["stop_class"] == "candidate_preflight_failed"
    assert receipt_data["stop_class"] in metrics_contract.UPDATE_STOP_CLASSES
    assert pause_calls == []
    assert resumed_calls == [("armed-pause", None)]
    assert _git(repo, "rev-parse", "HEAD") == head_sha

    # Verify against the REAL finalized receipt on disk.
    ctx = AutoUpdateContext(
        install=repo,
        home=live_home,
        receipt_directory=live_home / "logs" / "update_receipts",
    )
    assert (ctx.receipt_directory / "latest-update.json").is_file()
    assert update_auto_precheck.recovery_owed(ctx) is False


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_fork_upstream_sync_runs_candidate_preflight_before_commit_point(tmp_path: Path, monkeypatch):
    """P1 #9: fork upstream sync must preflight upstream/main before arming commit point."""
    origin_bare = tmp_path / "origin.git"
    upstream_bare = tmp_path / "upstream.git"
    origin_bare.mkdir()
    upstream_bare.mkdir()
    _git(origin_bare, "init", "--bare", "-b", "main")
    _git(upstream_bare, "init", "--bare", "-b", "main")

    fork, head_sha = _init_repo_with_head(tmp_path)
    _git(fork, "remote", "add", "origin", origin_bare.as_uri())
    _git(fork, "remote", "add", "upstream", upstream_bare.as_uri())
    _git(fork, "push", "-u", "origin", "main")
    _git(fork, "push", "upstream", "main")

    # Push a broken commit onto upstream/main (syntax-valid, so target_syntax_error passes,
    # but boot probe fails!).
    upstream_work = tmp_path / "upstream_work"
    _git(tmp_path, "clone", upstream_bare.as_uri(), str(upstream_work))
    (upstream_work / "gateway/run.py").write_text("from gateway.broken_upstream import nope\n", encoding="utf-8")
    _git(upstream_work, "add", "-A")
    _git(upstream_work, "commit", "-m", "broken upstream")
    _git(upstream_work, "push", "origin", "main")

    live_home = _make_live_home(tmp_path)
    armed: list[str] = []
    monkeypatch.setattr("hermes_cli.update_cmd_commit.arm_commit_point", lambda *_a, **_k: armed.append("armed"))
    monkeypatch.setattr("hermes_cli.update_state_compat.state_compat_refusal_for_git_ref", lambda *_a, **_k: None)
    monkeypatch.setattr(ucp, "installation_home", lambda _r, home=None: live_home)

    with pytest.raises(update_cmd_git.UpstreamTargetBroken) as exc:
        update_cmd_git._sync_with_upstream_if_needed(["git"], fork, assume_yes=True, stage_preflight=True)

    assert exc.value.stop_class == "candidate_preflight_failed"
    assert armed == []
    assert _git(fork, "rev-parse", "HEAD") == head_sha


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_watch_mode_skips_sha_rejected_by_candidate_preflight(tmp_path: Path):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "updates:\n  auto:\n    staged_preflight: true\n    settle_minutes: 0\n    cooldown_minutes: 0\n",
        encoding="utf-8",
    )
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    ctx = AutoUpdateContext(
        install=repo_dir,
        home=home,
        receipt_directory=home / "logs" / "update_receipts",
    )
    policy = update_auto_watch.read_watch_policy(home)
    broken_sha = "a" * 40
    next_sha = "b" * 40

    watch_state, tripped = update_auto_watch.record_watch_outcome(
        {}, broken_sha, "failed", policy, now_ts=1000.0, owed_recovery=False,
    )
    assert tripped is False
    assert watch_state["failedSha"] == broken_sha
    assert watch_state["consecutiveFailures"] == 1
    assert update_auto_precheck.recovery_owed(ctx) is False

    broken_probe = update_auto_watch.WatchProbe(
        supported=True,
        update_available=True,
        channel="main",
        repository="NousResearch/hermes-agent",
        branch="main",
        current_sha="0" * 40,
        target_sha=broken_sha,
        etag='"e1"',
        not_modified=False,
    )
    decision = update_auto_watch.evaluate_watch_gate(
        watch_state, broken_probe, policy, now_ts=1060.0, recovery_pending=False,
    )
    assert decision.action == "skipped_failed_sha"

    next_probe = update_auto_watch.WatchProbe(
        supported=True,
        update_available=True,
        channel="main",
        repository="NousResearch/hermes-agent",
        branch="main",
        current_sha="0" * 40,
        target_sha=next_sha,
        etag='"e2"',
        not_modified=False,
    )
    decision2 = update_auto_watch.evaluate_watch_gate(
        decision.watch_state, next_probe, policy, now_ts=1120.0, recovery_pending=False,
    )
    assert decision2.action == "apply"


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only staged candidate preflight")
def test_real_repo_boot_probe_smoke(tmp_path: Path):
    """End-to-end boot probe against the real Hermes checkout (proves real imports + strict gateway load)."""
    repo_root = Path(__file__).resolve().parents[2]
    check = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD~1^{commit}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if check.returncode != 0:
        pytest.skip("shallow checkout has no HEAD~1 commit")

    live_home = _make_live_home(tmp_path)
    before_db = (live_home / "state.db").read_bytes()
    res = ucp.run_candidate_preflight(["git"], repo_root, "HEAD~1", home=live_home)
    assert res.ok is True, res.detail
    assert res.env_mode == "reused"
    assert res.profiles_checked == ("default", "worker")
    assert (live_home / "state.db").read_bytes() == before_db
