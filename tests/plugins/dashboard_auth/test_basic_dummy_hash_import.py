"""The unknown-user dummy hash costs no scrypt at import and still costs one scrypt per verify."""
import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

import plugins.dashboard_auth.basic as mod

REPO = Path(__file__).resolve().parents[3]

# Count scrypt calls made while importing the plugin, in a fresh interpreter: re-importing it
# in-process would leave a second module object (and its registration) behind for later tests.
_PROBE = """
import hashlib, sys
calls = []
real = hashlib.scrypt
hashlib.scrypt = lambda *a, **kw: calls.append(kw.get("n")) or real(*a, **kw)
import plugins.dashboard_auth.basic as m
print(m.__file__)
print(len(calls))
"""


def _counting(monkeypatch):
    calls = []
    real = hashlib.scrypt

    def counting(*a, **kw):
        calls.append(kw.get("n"))
        return real(*a, **kw)

    monkeypatch.setattr(hashlib, "scrypt", counting)
    return calls


def test_import_runs_no_scrypt(tmp_path):
    out = subprocess.run([sys.executable, "-c", _PROBE], check=False, cwd=REPO, capture_output=True, text=True,
                         timeout=120, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
                                           "HERMES_HOME": str(tmp_path / ".hermes")})
    assert out.returncode == 0, out.stderr
    *_, where, count = out.stdout.strip().splitlines()
    assert Path(where).resolve().is_relative_to(REPO), where  # the tree under test, not an install
    assert count == "0"


def test_dummy_hash_matches_live_scrypt_parameters():
    parsed = mod._parse_password_hash(mod._DUMMY_HASH)
    assert parsed is not None
    n, r, p, salt, dk = parsed
    assert (n, r, p, len(salt), len(dk)) == (
        mod._SCRYPT_N, mod._SCRYPT_R, mod._SCRYPT_P, mod._SCRYPT_SALT_BYTES, mod._SCRYPT_DKLEN)
    assert mod._verify_password("dummy-password-for-constant-time-verify", mod._DUMMY_HASH)


@pytest.mark.parametrize("password", ["wrong", ""])
def test_unknown_user_verify_runs_exactly_one_scrypt(monkeypatch, password):
    calls = _counting(monkeypatch)
    assert mod._verify_password(password, mod._DUMMY_HASH) is False
    assert calls == [mod._SCRYPT_N]
