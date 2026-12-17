"""Self-hosted OIDC: opt-in Google offline renewal + verified-email allowlist.

Carried on studio/live (upstream NousResearch/hermes-agent#100147 / PR #100157 is not merged).
Run this suite against each rebased provider before promotion.
"""

from __future__ import annotations

import json
import urllib.parse
from unittest.mock import patch

import pytest

import plugins.dashboard_auth.self_hosted as oidc_plugin
from hermes_cli.dashboard_auth import InvalidCodeError, ProviderError, RefreshExpiredError
from tests.plugins.dashboard_auth.test_self_hosted_provider import (
    _ISSUER,
    _make_provider,
    _mint_id_token,
    _mock_post,
    rsa_keypair as _rsa_keypair,
)

rsa_keypair = _rsa_keypair

_REDIRECT = "https://dash.example.com/auth/callback"
_OFFLINE = {"access_type": "offline", "prompt": "consent"}
_OWNER = "owner@example.com"
_SECRET = "test-secret-not-real"


@pytest.fixture
def audit_path(tmp_path):
    path = tmp_path / "dashboard-auth.log"
    with patch("hermes_cli.dashboard_auth.audit._resolve_log_path", return_value=path):
        yield path


def _events(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _guarded(rsa_keypair, *, emails=frozenset({_OWNER}), secret: str | None = _SECRET, params=_OFFLINE):
    p = _make_provider(rsa_keypair, client_secret=secret)
    p._extra_authorize_params = dict(params)
    p._allowed_emails = emails
    p._guarded = True
    return p


def _token(rsa_keypair, *, email=_OWNER, verified=True):
    return _mint_id_token(rsa_keypair, email=email, extra_claims={"email_verified": verified})


class TestOfflineAuthorizeParams:
    def test_authorize_url_carries_offline_and_consent(self, rsa_keypair):
        url = _guarded(rsa_keypair).start_login(redirect_uri=_REDIRECT).redirect_url
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        assert q["access_type"] == "offline" and q["prompt"] == "consent"
        assert q["code_challenge_method"] == "S256"

    def test_extras_cannot_override_standard_params(self, rsa_keypair):
        p = _guarded(rsa_keypair, params={"state": "evil", "client_id": "evil", "access_type": "offline"})
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(p.start_login(redirect_uri=_REDIRECT).redirect_url).query))
        assert q["state"] != "evil" and q["client_id"] != "evil"

    def test_env_wires_extras_and_allowlist(self, monkeypatch):
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_EXTRA_AUTHORIZE_PARAMS", "access_type=offline&prompt=consent")
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_ALLOWED_EMAILS", "Owner@Example.com, b@example.com")
        monkeypatch.setattr(oidc_plugin, "_load_config_oauth_section", dict)
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_ISSUER", _ISSUER)
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_CLIENT_ID", "cid")
        kw = oidc_plugin._settings()
        assert kw["extra_authorize_params"] == _OFFLINE
        assert kw["allowed_emails"] == frozenset({"owner@example.com", "b@example.com"})


class TestOptIn:
    def test_unconfigured_changes_nothing(self, rsa_keypair, audit_path):
        p = _make_provider(rsa_keypair)
        assert p._guarded is False
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(p.start_login(redirect_uri=_REDIRECT).redirect_url).query))
        assert "access_type" not in q and "prompt" not in q
        # Any email, verified or not, still verifies: no allowlist exists.
        s = p.verify_session(access_token=_token(rsa_keypair, email="anyone@else.org", verified=False))
        assert s is not None and not _events(audit_path)

    def test_unconfigured_settings_are_none(self, monkeypatch):
        for k in ("HERMES_DASHBOARD_OIDC_EXTRA_AUTHORIZE_PARAMS", "HERMES_DASHBOARD_OIDC_ALLOWED_EMAILS"):
            monkeypatch.delenv(k, raising=False)
        assert oidc_plugin._resolve_extra_authorize_params(None) == {}
        assert oidc_plugin._resolve_allowed_emails(None) is None

    def test_blank_env_allowlist_is_explicit_empty(self, monkeypatch):
        monkeypatch.setenv("HERMES_DASHBOARD_OIDC_ALLOWED_EMAILS", "")
        assert oidc_plugin._resolve_allowed_emails(None) == frozenset()


class TestFailClosed:
    def test_empty_allowlist_refuses_login_with_audit(self, rsa_keypair, audit_path):
        p = _guarded(rsa_keypair, emails=frozenset())
        with pytest.raises(ProviderError):
            p.start_login(redirect_uri=_REDIRECT)
        (ev,) = _events(audit_path)
        assert ev["reason"] == "allowlist_empty" and ev["event"] == "login_failure"

    def test_missing_secret_refuses_login_with_audit(self, rsa_keypair, audit_path):
        p = _guarded(rsa_keypair, secret=None)
        with pytest.raises(ProviderError):
            p.start_login(redirect_uri=_REDIRECT)
        assert _events(audit_path)[0]["reason"] == "client_secret_missing"

    def test_audit_has_no_raw_values(self, rsa_keypair, audit_path):
        p = _guarded(rsa_keypair)
        assert p.verify_session(access_token=_token(rsa_keypair, email="intruder@evil.org")) is None
        raw = audit_path.read_text()
        assert "intruder" not in raw and _SECRET not in raw and _OWNER not in raw


class TestAllowlistEveryStage:
    def test_verify_allows_owner_case_insensitive(self, rsa_keypair):
        p = _guarded(rsa_keypair)
        assert p.verify_session(access_token=_token(rsa_keypair, email="OWNER@example.com")) is not None

    @pytest.mark.parametrize("kw,reason", [
        ({"email": "intruder@evil.org"}, "email_not_allowed"),
        ({"verified": False}, "email_unverified"),
        ({"verified": None}, "email_unverified"),
    ])
    def test_verify_denies(self, rsa_keypair, audit_path, kw, reason):
        p = _guarded(rsa_keypair)
        assert p.verify_session(access_token=_token(rsa_keypair, **kw)) is None
        assert _events(audit_path)[-1]["reason"] == reason

    def test_login_and_native_exchange_deny(self, rsa_keypair):
        p = _guarded(rsa_keypair)
        body = {"id_token": _token(rsa_keypair, email="intruder@evil.org"), "refresh_token": "rt", "token_type": "Bearer"}
        with patch("plugins.dashboard_auth._shared.httpx.post", return_value=_mock_post(200, body)):
            with pytest.raises(InvalidCodeError):
                p.complete_login(code="c", state="s", code_verifier="v", redirect_uri=_REDIRECT)

    def test_login_allows_owner_and_keeps_refresh_token(self, rsa_keypair):
        p = _guarded(rsa_keypair)
        body = {"id_token": _token(rsa_keypair), "refresh_token": "rt-1", "token_type": "Bearer"}
        with patch("plugins.dashboard_auth._shared.httpx.post", return_value=_mock_post(200, body)):
            s = p.complete_login(code="c", state="s", code_verifier="v", redirect_uri=_REDIRECT)
        assert s.refresh_token == "rt-1" and s.email == _OWNER

    def test_refresh_denies_removed_email(self, rsa_keypair):
        p = _guarded(rsa_keypair)
        body = {"id_token": _token(rsa_keypair, email="intruder@evil.org"), "token_type": "Bearer"}
        with patch("plugins.dashboard_auth._shared.httpx.post", return_value=_mock_post(200, body)):
            with pytest.raises(RefreshExpiredError):
                p.refresh_session(refresh_token="rt-1")

    def test_refresh_allows_owner(self, rsa_keypair):
        p = _guarded(rsa_keypair)
        body = {"id_token": _token(rsa_keypair), "token_type": "Bearer"}
        with patch("plugins.dashboard_auth._shared.httpx.post", return_value=_mock_post(200, body)):
            assert p.refresh_session(refresh_token="rt-1").refresh_token == "rt-1"

    def test_confidential_only_with_secret(self, rsa_keypair):
        assert _guarded(rsa_keypair)._token_endpoint_auth({})[1]
        assert _make_provider(rsa_keypair)._token_endpoint_auth({}) == ({}, {})


class TestNativeAuditEvents:
    """The native routes already write these events; the guard must not remove them."""

    def test_routes_audit_native_and_refresh_events(self):
        from hermes_cli.dashboard_auth import routes
        from hermes_cli.dashboard_auth.audit import AuditEvent
        import inspect

        src = inspect.getsource(routes)
        for name in ("NATIVE_TOKEN_SUCCESS", "REFRESH_SUCCESS", "REFRESH_FAILURE"):
            assert f"AuditEvent.{name}" in src
        assert AuditEvent.NATIVE_TOKEN_SUCCESS.value == "native_token_success"


def test_private_google_binding(monkeypatch, tmp_path):
    monkeypatch.setattr(oidc_plugin, "_load_config_oauth_section", dict)
    key = "HERMES_DASHBOARD_OIDC_"
    for suffix in ("CLIENT_ID", "CLIENT_SECRET", "ALLOWED_EMAILS"):
        monkeypatch.delenv(key + suffix, raising=False)
    path = tmp_path / "web.json"
    path.write_text(json.dumps({"web": {"client_id": "test.apps.googleusercontent.com", "client_secret": _SECRET}}))
    path.chmod(0o600)
    cfg = {"google_web_file": str(path)}
    monkeypatch.setattr(oidc_plugin, "_load_config_oauth_section", lambda: cfg)
    monkeypatch.setenv(key + "ISSUER", "https://accounts.google.com")
    with pytest.raises(oidc_plugin.SkipRegistration):
        oidc_plugin._settings()
    cfg["allowed_emails"] = [_OWNER]
    opts = oidc_plugin._settings()
    assert opts["extra_authorize_params"] == _OFFLINE
    assert opts["allowed_emails"] == {_OWNER}
    assert opts["client_secret"] == _SECRET
    path.chmod(0o644)
    with pytest.raises(oidc_plugin.SkipRegistration):
        oidc_plugin._settings()
    path.chmod(0o600)
    monkeypatch.setenv(key + "ISSUER", "https://other.example.org")
    with pytest.raises(oidc_plugin.SkipRegistration):
        oidc_plugin._settings()
