"""Tests for conditional GitHub ETag (If-None-Match / 304 Not Modified) caching in source_check."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from hermes_cli import github_api, source_check, source_releases

pytestmark = pytest.mark.real_release_channels

MAIN_CHANNEL = "/releases/channels/main.json"


def _source_channel(repository: str, branch: str = "main") -> dict:
    return {
        "schema": 1, "name": "main", "repository": repository, "policy": "source-branch",
        "state": "active", "revision": 1, "nextSequence": 1, "identity": None, "head": None,
        "delivery": {"kind": "source-branch", "branch": branch},
    }


@pytest.fixture
def etag_fixture(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.delenv("HERMES_REVISION", raising=False)
    monkeypatch.delenv("HERMES_MANAGED", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(github_api, "_gh_cli_token", lambda: None)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=root, text=True,
        ).strip()

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "base")
    head = git("rev-parse", "HEAD")
    git("remote", "add", "origin", "https://github.com/fixture/repo.git")

    state = {
        "tip": head,
        "etag": '"etag-v1"',
        "compare_calls": 0,
        "commit_calls": 0,
        "if_none_match": [],
        "behind": 0,
        "commits": [],
        "send_etag": True,
        "reject_auth_once": False,
        "rate_limited": False,
        "force_status": None,
        "server_error": False,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == MAIN_CHANNEL:
                body = json.dumps(_source_channel("fixture/repo", "main")).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.startswith("/repos/fixture/repo/commits/"):
                state["commit_calls"] += 1
                inm = self.headers.get("If-None-Match")
                state["if_none_match"].append(inm)
                if state["force_status"] is not None:
                    self.send_response(state["force_status"])
                    self.end_headers()
                    return
                if state["server_error"]:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"message":"Service Unavailable"}')
                    return
                if state["rate_limited"]:
                    self.send_response(403)
                    self.send_header("x-ratelimit-remaining", "0")
                    self.end_headers()
                    self.wfile.write(b'{"message":"API rate limit exceeded"}')
                    return
                if state["reject_auth_once"] and self.headers.get("Authorization"):
                    state["reject_auth_once"] = False
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"message":"Bad credentials"}')
                    return
                if inm and state["send_etag"] and inm == state["etag"]:
                    self.send_response(304)
                    self.send_header("ETag", state["etag"])
                    self.end_headers()
                    return
                self.send_response(200)
                if state["send_etag"] and state["etag"]:
                    self.send_header("ETag", state["etag"])
                self.end_headers()
                self.wfile.write(state["tip"].encode())
                return

            if self.path.startswith("/repos/fixture/repo/compare/"):
                state["compare_calls"] += 1
                payload = {"ahead_by": state["behind"], "commits": state["commits"]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(source_releases, "_PUBLIC_BASE", f"http://127.0.0.1:{server.server_port}")
    original = urllib.request.urlopen

    def local(request, *args, **kwargs):
        url = urlsplit(request.full_url)
        rewritten = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{url.path}" + (f"?{url.query}" if url.query else ""),
            headers=dict(request.header_items()),
        )
        return original(rewritten, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", local)
    yield root, home, head, state
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_force_check_sends_if_none_match_and_reuses_304_without_compare(etag_fixture):
    root, home, _head, state = etag_fixture
    remote_sha = "a" * 40
    state["tip"] = remote_sha
    state["behind"] = 3
    state["commits"] = [{"sha": remote_sha, "commit": {"message": "feat: new", "author": {"name": "dev"}, "committer": {"date": "2027-01-01T00:00:00+00:00"}}}]

    first = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert first["targetSha"] == remote_sha
    assert first["behind"] == 3
    assert first["updateAvailable"] is True
    assert state["if_none_match"] == [None]
    assert state["compare_calls"] == 1

    # Second force check sends the cached ETag, receives 304, and skips the redundant /compare/ call.
    second = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert second["targetSha"] == remote_sha
    assert second["behind"] == 3
    assert second["updateAvailable"] is True
    assert len(second["commits"]) == 1
    assert state["if_none_match"] == [None, '"etag-v1"']
    assert state["compare_calls"] == 1


def test_ttl_expiry_revalidates_with_etag_304_when_force_false(etag_fixture, monkeypatch):
    root, home, _head, state = etag_fixture
    remote_sha = "b" * 40
    state["tip"] = remote_sha
    state["behind"] = 2
    cache_file = home / "source-checks" / "ttl.json"
    now = [1_700_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])

    first = source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=False)
    assert first["targetSha"] == remote_sha
    assert state["commit_calls"] == 1

    # Advance past the 24h cache TTL without force=True -> revalidates via If-None-Match / 304.
    now[0] += source_check._UPDATE_CHECK_CACHE_SECONDS + 10
    second = source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=False)
    assert second["targetSha"] == remote_sha
    assert second["behind"] == 2
    assert state["if_none_match"] == [None, '"etag-v1"']
    assert state["compare_calls"] == 1


def test_new_commit_invalidates_etag_and_updates_target(etag_fixture):
    root, home, _head, state = etag_fixture
    sha1 = "1" * 40
    sha2 = "2" * 40
    state["tip"] = sha1
    state["etag"] = '"etag-1"'
    state["behind"] = 1

    first = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert first["targetSha"] == sha1
    assert state["compare_calls"] == 1

    state["tip"] = sha2
    state["etag"] = 'W/"etag-2"'
    state["behind"] = 2
    second = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert second["targetSha"] == sha2
    assert second["behind"] == 2
    assert state["if_none_match"] == [None, '"etag-1"']
    assert state["compare_calls"] == 2

    third = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert third["targetSha"] == sha2
    assert state["if_none_match"][-1] == 'W/"etag-2"'
    assert state["compare_calls"] == 2


def test_branch_change_does_not_reuse_previous_branch_etag(etag_fixture):
    root, home, _head, state = etag_fixture
    state["tip"] = "3" * 40
    state["etag"] = '"etag-main"'
    source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)

    state["tip"] = "4" * 40
    state["etag"] = '"etag-dev"'
    other = source_check.check_for_updates(install_root=root, home=home, channel="main", branch="dev", force=True)
    assert other["targetSha"] == "4" * 40
    assert state["if_none_match"] == [None, None]


def test_wildcard_crlf_unsolicited_304_rejected_and_200_without_etag_clears_cache(etag_fixture):
    root, home, _head, state = etag_fixture
    state["tip"] = "5" * 40
    state["etag"] = '"etag-good"'
    cache_file = home / "source-checks" / "custom.json"

    source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=True)
    data = json.loads(cache_file.read_text(encoding="utf-8-sig"))
    assert data["etag"]["etag"] == '"etag-good"'

    # Wildcard "*" and CRLF-poisoned ETags must be rejected by _sanitize_etag (never sent as If-None-Match).
    for bad in ("*", ' * ', '"bad"\r\nX-Injected: 1', 'unquoted-token'):
        data["etag"]["etag"] = bad
        cache_file.write_text(json.dumps(data), encoding="utf-8")
        prev_calls = state["commit_calls"]
        res = source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=True)
        assert "error" not in res
        assert res["targetSha"] == "5" * 40
        assert state["commit_calls"] == prev_calls + 1
        assert state["if_none_match"][-1] is None

    # Unsolicited 304 when no If-None-Match was sent must be rejected (never treated as cache hit).
    cache_file.unlink()
    state["force_status"] = 304
    unsolicited = source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=True)
    assert unsolicited.get("error") == "fetch-failed"
    state["force_status"] = None

    # A 200 response that omits ETag clears any cached ETag rather than keeping a stale validator.
    state["send_etag"] = False
    state["tip"] = "6" * 40
    source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=True)
    updated = json.loads(cache_file.read_text(encoding="utf-8-sig"))
    assert "etag" not in updated


def test_transient_fetch_failed_preserves_cached_etag_for_next_recovery(etag_fixture):
    root, home, _head, state = etag_fixture
    state["tip"] = "c" * 40
    state["etag"] = '"etag-keep"'
    cache_file = home / "source-checks" / "transient.json"

    first = source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=True)
    assert first["targetSha"] == "c" * 40

    # Transient 503 fails the check, but must preserve the valid cached ETag for the next retry.
    state["server_error"] = True
    failed = source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=True)
    assert failed.get("error") == "fetch-failed"
    assert json.loads(cache_file.read_text(encoding="utf-8-sig"))["etag"]["etag"] == '"etag-keep"'

    # Once GitHub recovers, the next check still gets a quota-free 304.
    state["server_error"] = False
    recovered = source_check.check_for_updates(install_root=root, home=home, channel="main", cache_path=cache_file, force=True)
    assert recovered["targetSha"] == "c" * 40
    assert state["if_none_match"][-1] == '"etag-keep"'


def test_rejected_token_retries_anonymously_while_spent_403_does_not(etag_fixture, monkeypatch):
    root, home, _head, state = etag_fixture
    state["tip"] = "7" * 40
    state["etag"] = '"etag-auth"'
    source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)

    # Stale token gets 401 on first attempt -> anonymous retry still sends If-None-Match and hits 304.
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_stale_token")
    state["reject_auth_once"] = True
    second = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert second["targetSha"] == "7" * 40
    assert state["if_none_match"] == [None, '"etag-auth"', '"etag-auth"']
    assert state["compare_calls"] == 1

    # Spent 403 rate limit (x-ratelimit-remaining: 0) must NOT retry anonymously.
    calls_before = state["commit_calls"]
    state["rate_limited"] = True
    limited = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert limited.get("error") == "fetch-failed"
    assert state["commit_calls"] == calls_before + 1


def test_transient_unknown_behind_count_is_not_pinned_on_304(etag_fixture):
    root, home, _head, state = etag_fixture
    state["tip"] = "8" * 40
    state["etag"] = '"etag-heal"'
    state["behind"] = "not-an-int"
    first = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert first["behind"] == source_check.UPDATE_AVAILABLE_NO_COUNT
    assert state["compare_calls"] == 1

    state["behind"] = 4
    second = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert second["behind"] == 4
    assert state["if_none_match"] == [None, '"etag-heal"']
    assert state["compare_calls"] == 2


def test_local_head_change_recomputes_behind_even_on_304(etag_fixture):
    root, home, _head, state = etag_fixture
    subprocess.check_call(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "remote-tip"],
        cwd=root,
    )
    remote_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    subprocess.check_call(["git", "reset", "--hard", "HEAD~1"], cwd=root)

    state["tip"] = remote_sha
    state["etag"] = '"etag-same-tip"'
    state["behind"] = 1
    first = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert first["behind"] == 1
    assert first["updateAvailable"] is True

    subprocess.check_call(["git", "reset", "--hard", remote_sha], cwd=root)
    second = source_check.check_for_updates(install_root=root, home=home, channel="main", force=True)
    assert second["currentSha"] == remote_sha
    assert second["targetSha"] == remote_sha
    assert second["behind"] == 0
    assert second["updateAvailable"] is False
    assert state["if_none_match"] == [None, '"etag-same-tip"']
