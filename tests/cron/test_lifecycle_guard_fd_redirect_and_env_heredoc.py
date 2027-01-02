"""Regression and security-boundary tests for fd-redirection splitting and env-wrapped heredocs.

Covers two live false-positive classes in the gateway lifecycle guard:
1. ``>&target`` / ``<&target`` fd and combined redirections (#166180) split on ``&`` and promoted
   the redirect target (``>1 MiB`` files, live SQLite databases, >64 KiB-line JSON files) into
   command position, failing closed even inside sourced rc files.
2. Safe expansion-free ``env`` options (``-u VAR``, ``--unset=VAR``, ``-i``, ``-0``, literal
   ``KEY=val``, ``--``) before/after value-only wrappers and allowlisted heredoc consumers
   (#159145) left Python/cat heredoc bodies unmasked, while unsafe expansion forms
   (``env FOO=$VAR``, ``env -S``, ``./env``) and ``$(...)`` command-position substitutions must
   stay visible and fail closed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from cron.lifecycle_guard import (
    _MAX_LIFECYCLE_SCAN_LINE_BYTES,
    _MAX_REFERENCED_SCRIPT_BYTES,
    scan_gateway_lifecycle,
)
from hermes_cli.sqlite_safe_read import connect_tracked
from tools.terminal_tool_guards import gateway_lifecycle_block


def _oversized(path: Path) -> Path:
    path.write_bytes(b"x" * (_MAX_REFERENCED_SCRIPT_BYTES + 128))
    return path


def _long_line_json(path: Path) -> Path:
    path.write_text('{"blob":"' + ("a" * (_MAX_LIFECYCLE_SCAN_LINE_BYTES + 1024)) + '"}\n', encoding="utf-8")
    return path


def _restart_script(path: Path) -> Path:
    path.write_text("#!/bin/sh\nhermes gateway restart\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class TestFdRedirectionTargets:
    """``>&target`` / ``2>&target`` / ``<&target`` on non-shell commands stay redirect targets."""

    def test_benign_fd_redirects_to_oversized_longline_and_live_sqlite_are_allowed(self, tmp_path):
        big = _oversized(tmp_path / "big.jsonl")
        minified = _long_line_json(tmp_path / "minified.json")
        db = tmp_path / "state.db"
        rc = tmp_path / "rc.sh"
        rc.write_text(
            f"tput setaf 1 >&{big}\n"
            f"if true; then echo ok 2>&{minified}; fi\n",
            encoding="utf-8",
        )
        conn = connect_tracked(db)
        try:
            for command in (
                f"echo hi >&{big}",
                f"echo hi >& {big}",
                f"echo hi 2>&{db}",
                f"echo hi >&{minified}",
                f"echo hi <&{big}",
                f"if true; then echo hi >&{big}; fi",
                f"{{ echo hi >&{big}; }}",
                f"source {rc}",
            ):
                assert scan_gateway_lifecycle(command, cwd=str(tmp_path)) == (False, None), command
        finally:
            conn.close()

    def test_background_and_control_operators_after_redirects_still_block(self, tmp_path):
        evil = _restart_script(tmp_path / "evil.sh")
        out = tmp_path / "out.log"
        out.write_text("ok\n", encoding="utf-8")

        for command in (
            f"echo hi & {evil}",
            f"echo hi > {out} & {evil}",
            f"echo hi & {evil} >{out}",
            f"echo hi >&{out} && {evil}",
            f"echo hi >&{out} & {evil}",
            f"echo hi >&{out}; {evil}",
            f"echo hi >&; {evil}",
            f"echo hi >&{out} | bash {evil}",
            f"echo hi >&{out}\n{evil}",
        ):
            unsafe, _refusal = scan_gateway_lifecycle(command, cwd=str(tmp_path))
            assert unsafe is True, command

    def test_leading_and_shell_runner_fd_redirects_stay_conservative(self, tmp_path):
        evil = _restart_script(tmp_path / "evil.sh")

        for command in (
            f">&/dev/zero bash {evil}",
            f"VAR=1 >&/dev/zero bash {evil}",
            f"bash >&/dev/zero {evil}",
            f"sudo bash >&/dev/zero {evil}",
            f"timeout 30 bash >&/dev/zero {evil}",
            f"source >&/dev/zero {evil}",
            f"time >&/dev/zero bash {evil}",
            f"! >&/dev/zero bash {evil}",
            f"if true; then bash >&/dev/zero {evil}; fi",
            f"xargs >&/dev/zero bash {evil}",
        ):
            unsafe, _refusal = scan_gateway_lifecycle(command, cwd=str(tmp_path))
            assert unsafe is True, command

    def test_kill_fd_redirect_preserves_pid_semantics_without_false_positive_on_pid_one(self):
        # `2>&1` merged into one redirect token must neither trigger on gateway_pid=1 nor hide a
        # real literal-PID kill that follows the redirect.
        assert scan_gateway_lifecycle("kill 9999 2>&1", gateway_pid=1) == (False, None)
        assert scan_gateway_lifecycle("kill 2>&1 -0 424242", gateway_pid=424242) == (False, None)
        assert scan_gateway_lifecycle("kill 2>&1 424242", gateway_pid=424242)[0] is True


class TestSafeEnvWrappedHeredocs:
    """Expansion-free ``env`` flags before/after wrappers mask inert heredoc bodies safely."""

    @pytest.mark.parametrize("opener", [
        "env -u PYTHONPATH python3 - <<'PY'",
        "env --unset=PYTHONPATH -i -0 -- python3 - <<'PY'",
        "env FOO=bar PYTHONWARNINGS=ignore::UserWarning python3 - <<'PY'",
        "env PYTHONPATH= python3 - <<'PY'",
        "env FOO='safe value' python3 - <<'PY'",
        '/usr/bin/env -u PYTHONPATH python3 - <<\'PY\'',
        "timeout 30 env -u PYTHONPATH python3 - <<'PY'",
        "env -u PYTHONPATH timeout 30 python3 - <<'PY'",
        "nice -n 5 env FOO=1 python3 - <<'PY' 2>&1 | grep -v x",
    ])
    def test_safe_env_wrapped_python_heredoc_data_mentions_allowed(self, tmp_path, opener):
        big = _oversized(tmp_path / "big.jsonl")
        minified = _long_line_json(tmp_path / "minified.json")
        db = tmp_path / "state.db"
        conn = connect_tracked(db)
        try:
            for data in (big, minified, db):
                command = f"{opener}\nprint(open('{data}').read()[:10])\nPY"
                assert scan_gateway_lifecycle(command, cwd=str(tmp_path)) == (False, None), (opener, data.name)
        finally:
            conn.close()

    def test_safe_env_wrapped_cat_documentation_heredoc_allowed(self, tmp_path):
        out = tmp_path / "runbook.txt"
        command = (
            f"env -u PYTHONPATH cat > {out} <<'EOF'\n"
            "a human can run: hermes gateway restart\n"
            "EOF"
        )
        assert scan_gateway_lifecycle(command, cwd=str(tmp_path)) == (False, None)

    def test_env_expansion_split_string_and_relative_env_stay_blocked(self, tmp_path):
        big = _oversized(tmp_path / "big.jsonl")
        evil = _restart_script(tmp_path / "evil.sh")

        for command in (
            # Unquoted expansion after `env` can word-split into `bash -s` (P1 regression class).
            "VAR='x bash -s'; env FOO=$VAR cat <<'EOF'\nhermes gateway restart\nEOF",
            "VAR='x bash -s'; env FOO=prefix$VAR cat <<'EOF'\nhermes gateway restart\nEOF",
            "VAR='x bash -s'; env FOO=''$VAR cat <<'EOF'\nhermes gateway restart\nEOF",
            "env -u $VAR cat <<'EOF'\nhermes gateway restart\nEOF",
            "env --unset=$VAR cat <<'EOF'\nhermes gateway restart\nEOF",
            # Shell glob expansion after `env` is not literal.
            "env FOO=* cat <<'EOF'\nhermes gateway restart\nEOF",
            # `-S`/`--split-string` can smuggle a shell command.
            f"env -S 'bash -s' python3 <<'PY'\nbash {big}\nPY",
            f"env --split-string='bash -s' python3 <<'PY'\nbash {big}\nPY",
            # Path-qualified relative `./env` could be any local script.
            "./env cat <<'EOF'\nhermes gateway restart\nEOF",
            # Code consumers still keep inline lifecycle commands and referenced restart scripts visible.
            "env -u PYTHONPATH python3 - <<'PY'\nimport os\nos.system('hermes gateway restart')\nPY",
            f"env -u PYTHONPATH python3 - <<'PY'\nimport os\nos.system('{evil}')\nPY",
            # Top-level `$(...)` command substitutions must stay split conservatively.
            f">/dev/null $(echo bash) {evil}",
            f"time $(echo bash) {evil}",
            f"xargs $(echo bash) {evil}",
        ):
            unsafe, _refusal = scan_gateway_lifecycle(command, cwd=str(tmp_path))
            assert unsafe is True, command


def test_gateway_lifecycle_block_end_to_end_allows_benign_and_blocks_adversarial(tmp_path):
    """Real terminal_tool_guards.gateway_lifecycle_block exercise on local backend."""
    from gateway import systemd_scope

    big = _oversized(tmp_path / "big.jsonl")
    db = tmp_path / "state.db"
    evil = _restart_script(tmp_path / "evil.sh")
    conn = connect_tracked(db)
    try:
        with patch.object(systemd_scope, "_is_supervised_gateway_process", return_value=True):
            assert gateway_lifecycle_block(
                command=f"echo ok >&{big}",
                env=None,
                env_type="local",
                cwd=str(tmp_path),
                workdir=None,
                session_key="track-b-e2e",
            ) is None
            assert gateway_lifecycle_block(
                command=f"env -u PYTHONPATH python3 - <<'PY'\nprint('{db}')\nPY",
                env=None,
                env_type="local",
                cwd=str(tmp_path),
                workdir=None,
                session_key="track-b-e2e",
            ) is None
            blocked = gateway_lifecycle_block(
                command=f"echo ok >&{big} && bash {evil}",
                env=None,
                env_type="local",
                cwd=str(tmp_path),
                workdir=None,
                session_key="track-b-e2e",
            )
            assert blocked is not None
            assert json.loads(blocked)["exit_code"] == 1
            blocked_env = gateway_lifecycle_block(
                command="VAR='x bash -s'; env FOO=$VAR cat <<'EOF'\nhermes gateway restart\nEOF",
                env=None,
                env_type="local",
                cwd=str(tmp_path),
                workdir=None,
                session_key="track-b-e2e",
            )
            assert blocked_env is not None
            assert json.loads(blocked_env)["exit_code"] == 1
    finally:
        conn.close()
