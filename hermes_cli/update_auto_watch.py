"""ETag-conditional branch watcher, trailing-edge coalescing, and failure circuit breaker.

Used by continuous ``hermes update auto enable --every <duration>`` schedules and
the explicit ``hermes update auto trigger`` event hook. Daily ``--time`` schedules
keep their existing check-and-apply path unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any
from urllib.parse import quote
import urllib.error
import urllib.request

from hermes_cli.config import require_readable_config_before_write
from hermes_cli.config_defaults import DEFAULT_CONFIG
from hermes_cli.update_auto_state import AutoUpdateContext


@dataclass(frozen=True)
class WatchPolicy:
    settle_minutes: float
    cooldown_minutes: float
    max_defer_minutes: float
    max_consecutive_failures: int


@dataclass(frozen=True)
class WatchProbe:
    supported: bool
    update_available: bool
    current_sha: str | None
    target_sha: str | None
    etag: str | None
    not_modified: bool
    repository: str | None
    branch: str | None
    channel: str
    raw_check: dict[str, Any] | None = None

    def as_check_dict(self) -> dict[str, Any]:
        if self.raw_check is not None:
            return dict(self.raw_check)
        return {
            "supported": self.supported,
            "updateAvailable": self.update_available,
            "currentSha": self.current_sha,
            "targetSha": self.target_sha,
            "branch": self.branch,
            "channel": self.channel,
            "notModified": self.not_modified,
            "repository": self.repository,
        }


@dataclass(frozen=True)
class WatchDecision:
    action: str
    reason: str
    watch_state: dict[str, Any]
    remaining_s: float = 0.0


def _sanitize_etag(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or not cleaned.isascii() or not cleaned.isprintable():
        return None
    if "\r" in cleaned or "\n" in cleaned:
        return None
    return cleaned


def _finite_ts(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _non_negative_float(auto: dict[str, Any], key: str, default: float) -> float:
    value = auto.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float("inf"):
        raise ValueError(f"updates.auto.{key} must be a finite number >= 0, got {value!r}")
    return float(value)


def _non_negative_int(auto: dict[str, Any], key: str, default: int) -> int:
    value = auto.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"updates.auto.{key} must be an integer >= 0, got {value!r}")
    return int(value)


def read_watch_policy(home: Path) -> WatchPolicy:
    """Read and validate watch policy knobs from the installation root config."""
    defaults = DEFAULT_CONFIG["updates"]["auto"]
    cfg = require_readable_config_before_write(home / "config.yaml")
    updates = cfg.get("updates")
    if updates is None:
        updates = {}
    elif not isinstance(updates, dict):
        raise ValueError("updates must be a mapping")
    auto = updates.get("auto")
    if auto is None:
        auto = {}
    elif not isinstance(auto, dict):
        raise ValueError("updates.auto must be a mapping")
    return WatchPolicy(
        settle_minutes=_non_negative_float(auto, "settle_minutes", defaults["settle_minutes"]),
        cooldown_minutes=_non_negative_float(auto, "cooldown_minutes", defaults["cooldown_minutes"]),
        max_defer_minutes=_non_negative_float(auto, "max_defer_minutes", defaults["max_defer_minutes"]),
        max_consecutive_failures=_non_negative_int(auto, "max_consecutive_failures", defaults["max_consecutive_failures"]),
    )


def _conditional_github_get(
    url: str,
    *,
    accept: str,
    token: str | None,
    etag: str | None,
) -> tuple[int, str | None, str | None]:
    headers = {"Accept": accept, "User-Agent": "hermes-update-check"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    safe_etag = _sanitize_etag(etag)
    if safe_etag:
        headers["If-None-Match"] = safe_etag
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            body = response.read(2 * 1024 * 1024).decode("utf-8-sig").strip()
            resp_etag = _sanitize_etag(response.headers.get("ETag"))
            return int(getattr(response, "status", 200)), body, resp_etag
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            resp_etag = _sanitize_etag(exc.headers.get("ETag") if exc.headers else None)
            exc.close()
            return 304, None, resp_etag or safe_etag
        raise


class _GitHubProbeError(Exception):
    def __init__(self, cause: BaseException, authenticated: bool) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.authenticated = authenticated


def _conditional_github_sha(repository: str, branch: str, etag: str | None) -> tuple[int, str | None, str | None]:
    """Conditional GET for a branch tip SHA; returns ``(status, sha_or_none, etag)``."""
    from hermes_cli.github_api import github_token
    from hermes_cli.source_check import _sendable_token

    url = f"https://api.github.com/repos/{repository}/commits/{quote(branch, safe='')}"
    accept = "application/vnd.github.sha"
    token = github_token()
    if token is not None and not _sendable_token(token):
        token = None
    try:
        return _conditional_github_get(url, accept=accept, token=token, etag=etag)
    except urllib.error.HTTPError as exc:
        spent = exc.headers is not None and exc.headers.get("x-ratelimit-remaining") == "0"
        if token is None or exc.code not in (401, 403) or spent:
            raise _GitHubProbeError(exc, token is not None) from exc
        exc.close()
    try:
        return _conditional_github_get(url, accept=accept, token=None, etag=etag)
    except urllib.error.HTTPError as exc:
        raise _GitHubProbeError(exc, False) from exc


def _is_ancestor(root: Path, git: str, ancestor_sha: str, descendant_ref: str = "HEAD") -> bool:
    from hermes_cli.source_check import _git_run
    from hermes_cli.update_downgrade_guard import local_presence

    def read(args: list[str]) -> str | None:
        res = _git_run(args, cwd=root, git=git)
        return res.stdout if res is not None and res.returncode == 0 else None

    if local_presence(read, ancestor_sha, ()) == "absent":
        return False
    result = _git_run(["merge-base", "--is-ancestor", ancestor_sha, descendant_ref], cwd=root, git=git)
    return result is not None and result.returncode == 0


def _probe_github_branch(
    context: AutoUpdateContext,
    *,
    repository: str,
    branch: str,
    channel: str,
    git: str,
    state: dict[str, Any],
) -> WatchProbe:
    from hermes_cli.github_api import describe_github_failure, github_token
    from hermes_cli.source_check import _git_stdout, _is_full_sha

    current_sha = _git_stdout(["rev-parse", "HEAD"], cwd=context.install, git=git)
    if not _is_full_sha(current_sha):
        raise ValueError("Update check could not read local HEAD commit")
    cached_etag = _sanitize_etag(state.get("etag"))
    same_target = (
        state.get("channel") in (None, channel)
        and state.get("repository") == repository
        and state.get("branch") == branch
        and _is_full_sha(state.get("targetSha"))
        and cached_etag is not None
    )
    send_etag = cached_etag if same_target else None
    try:
        code, sha, new_etag = _conditional_github_sha(repository, branch, send_etag)
    except _GitHubProbeError as exc:
        raise ValueError(describe_github_failure(exc.cause, authenticated=exc.authenticated)) from exc.cause
    except Exception as exc:
        raise ValueError(describe_github_failure(exc, authenticated=github_token() is not None)) from exc
    if code == 304 and send_etag is not None:
        target_sha = str(state["targetSha"])
        not_modified = True
    else:
        if code == 304 or not _is_full_sha(sha):
            raise ValueError(f"api.github.com returned no valid commit SHA for {repository}@{branch}")
        target_sha = str(sha)
        not_modified = False
    update_available = target_sha != current_sha and not _is_ancestor(context.install, git, target_sha)
    return WatchProbe(
        supported=True,
        update_available=update_available,
        current_sha=current_sha,
        target_sha=target_sha,
        etag=new_etag,
        not_modified=not_modified,
        repository=repository,
        branch=branch,
        channel=channel,
    )


def _check_via_source_check(context: AutoUpdateContext, *, channel: str, branch: str | None) -> WatchProbe:
    from hermes_cli.source_check import check_for_updates

    result = check_for_updates(
        install_root=context.install, home=context.home, branch=branch, channel=channel, force=True,
    )
    if result.get("supported") is not True or result.get("error"):
        raise ValueError(result.get("message") or result.get("reason") or "Update check failed")
    if not isinstance(result.get("updateAvailable"), bool):
        raise ValueError("Update check returned no verified availability verdict")
    if branch is not None and result.get("branch") != branch:
        raise ValueError(f"Update check could not verify the requested branch {branch!r}; refusing a fallback target")
    return WatchProbe(
        supported=True,
        update_available=bool(result["updateAvailable"]),
        current_sha=result.get("currentSha"),
        target_sha=result.get("targetSha"),
        etag=None,
        not_modified=False,
        repository=None,
        branch=result.get("branch"),
        channel=channel,
        raw_check=result,
    )


def probe_watch_target(context: AutoUpdateContext, watch_state: dict[str, Any] | None = None) -> WatchProbe:
    """Check whether the installation target has moved, using ETag 304 when tracking a GitHub branch."""
    from hermes_cli.source_check import _git_stdout, _installed_git
    from hermes_cli.source_releases import _GITHUB_ORIGIN, resolve_source_target
    from hermes_cli.update_auto_run import require_source_install
    from hermes_cli.update_channel import CHANNEL_CANARY, CHANNEL_MAIN, CHANNEL_STABLE
    from hermes_cli.update_channel import read_channel_config, resolve_update_channel

    require_source_install(context)
    state = watch_state if isinstance(watch_state, dict) else {}
    channel = resolve_update_channel(read_channel_config(context.home), context.install)
    git = _installed_git("git")

    # Release channels (stable/canary) never track a git branch; skip extra resolve_source_target round-trips.
    if channel in {CHANNEL_STABLE, CHANNEL_CANARY}:
        return _check_via_source_check(context, channel=channel, branch=None)

    branch: str | None = "main" if channel == CHANNEL_MAIN else resolve_source_target(
        channel, [git], context.install,
    ).branch
    if branch is not None:
        origin = _git_stdout(["remote", "get-url", "origin"], cwd=context.install, git=git) or ""
        match = _GITHUB_ORIGIN.fullmatch(origin)
        if match is not None:
            return _probe_github_branch(
                context, repository=match[1], branch=branch, channel=channel, git=git, state=state,
            )

    return _check_via_source_check(context, channel=channel, branch=branch)


def _normalize_watch_state(watch_state: dict[str, Any] | None) -> dict[str, Any]:
    raw = watch_state if isinstance(watch_state, dict) else {}
    failures = raw.get("consecutiveFailures")
    return {
        "channel": raw.get("channel") if isinstance(raw.get("channel"), str) else None,
        "repository": raw.get("repository") if isinstance(raw.get("repository"), str) else None,
        "branch": raw.get("branch") if isinstance(raw.get("branch"), str) else None,
        "etag": _sanitize_etag(raw.get("etag")),
        "targetSha": raw.get("targetSha") if isinstance(raw.get("targetSha"), str) else None,
        "firstSeenAt": _finite_ts(raw.get("firstSeenAt")),
        "lastChangedAt": _finite_ts(raw.get("lastChangedAt")),
        "lastCheckedAt": _finite_ts(raw.get("lastCheckedAt")),
        "lastAppliedAt": _finite_ts(raw.get("lastAppliedAt")),
        "failedSha": raw.get("failedSha") if isinstance(raw.get("failedSha"), str) else None,
        "consecutiveFailures": failures if isinstance(failures, int) and not isinstance(failures, bool) and failures >= 0 else 0,
        "pausedReason": raw.get("pausedReason") if isinstance(raw.get("pausedReason"), str) else None,
        "owedRecoveryPaused": bool(raw.get("owedRecoveryPaused")) if isinstance(raw.get("owedRecoveryPaused"), bool) else False,
    }


def circuit_breaker_reason(watch_state: dict[str, Any] | None, policy: WatchPolicy) -> str | None:
    """Return the pause reason when the failure circuit breaker is tripped, else None."""
    state = _normalize_watch_state(watch_state)
    if policy.max_consecutive_failures > 0 and state["consecutiveFailures"] >= policy.max_consecutive_failures:
        return state["pausedReason"] or (
            f"Paused after {state['consecutiveFailures']} consecutive auto-update failures; "
            "inspect the log and run `hermes update auto run-now` or re-enable to resume"
        )
    return None


def evaluate_watch_gate(
    watch_state: dict[str, Any] | None,
    probe: WatchProbe,
    policy: WatchPolicy,
    *,
    now_ts: float,
    bypass_settle: bool = False,
    recovery_pending: bool = False,
) -> WatchDecision:
    """Decide whether a watch/trigger cycle should pause, skip, coalesce, wait for cooldown, or apply."""
    state = _normalize_watch_state(watch_state)
    has_prior = any(state[k] is not None for k in ("channel", "repository", "branch", "targetSha", "lastCheckedAt"))
    target_changed = has_prior and (
        state["channel"] != probe.channel
        or state["repository"] != probe.repository
        or state["branch"] != probe.branch
    )
    if target_changed:
        state["firstSeenAt"] = None
        state["lastChangedAt"] = None
        state["failedSha"] = None
    prev_target = None if target_changed else state["targetSha"]
    state["channel"] = probe.channel
    state["repository"] = probe.repository
    state["branch"] = probe.branch
    state["etag"] = probe.etag
    state["targetSha"] = probe.target_sha
    state["lastCheckedAt"] = now_ts

    paused = circuit_breaker_reason(state, policy)
    if paused is not None:
        state["pausedReason"] = paused
        return WatchDecision("paused_failures", paused, state)

    effective_sha = probe.target_sha if probe.update_available else probe.current_sha
    if not probe.update_available and not recovery_pending:
        state["firstSeenAt"] = None
        state["lastChangedAt"] = None
        return WatchDecision("up_to_date", "Hermes is up to date", state)

    if state["failedSha"] and effective_sha and effective_sha == state["failedSha"]:
        return WatchDecision(
            "skipped_failed_sha",
            f"Skipping commit {effective_sha[:12]} after an earlier failed auto-update; waiting for a newer commit",
            state,
        )

    if probe.update_available:
        if state["firstSeenAt"] is None:
            state["firstSeenAt"] = now_ts
        if state["lastChangedAt"] is None or prev_target != probe.target_sha:
            state["lastChangedAt"] = now_ts

    cooldown_s = policy.cooldown_minutes * 60.0
    if cooldown_s > 0 and state["lastAppliedAt"] is not None:
        elapsed = now_ts - float(state["lastAppliedAt"])
        if 0 <= elapsed < cooldown_s:
            remaining = cooldown_s - elapsed
            return WatchDecision(
                "cooldown",
                f"Cooldown active ({remaining:.0f}s remaining before next automated update)",
                state,
                remaining,
            )

    settle_s = policy.settle_minutes * 60.0
    if probe.update_available and not bypass_settle and settle_s > 0:
        last_changed = state["lastChangedAt"]
        first_seen = state["firstSeenAt"]
        quiet_for = max(0.0, now_ts - (float(last_changed) if isinstance(last_changed, (int, float)) else now_ts))
        deferred_for = max(0.0, now_ts - (float(first_seen) if isinstance(first_seen, (int, float)) else now_ts))
        max_defer_s = policy.max_defer_minutes * 60.0
        capped = max_defer_s > 0 and deferred_for >= max_defer_s
        if quiet_for < settle_s and not capped:
            remaining = settle_s - quiet_for
            return WatchDecision(
                "coalescing",
                f"Waiting for branch to settle ({remaining:.0f}s remaining in trailing window)",
                state,
                remaining,
            )

    return WatchDecision("apply", "Update eligible to apply", state)


def record_watch_outcome(
    watch_state: dict[str, Any] | None,
    target_sha: str | None,
    verdict: str,
    policy: WatchPolicy,
    *,
    now_ts: float,
    owed_recovery: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Update failure/cooldown tracking after an automated update attempt; returns ``(state, tripped)``."""
    state = _normalize_watch_state(watch_state)
    if verdict in {"success", "up_to_date"}:
        state["consecutiveFailures"] = 0
        state["failedSha"] = None
        state["pausedReason"] = None
        state["owedRecoveryPaused"] = False
        state["firstSeenAt"] = None
        state["lastChangedAt"] = None
        if verdict == "success":
            state["lastAppliedAt"] = now_ts
        return state, False
    state["failedSha"] = target_sha if isinstance(target_sha, str) and target_sha else state["failedSha"]
    state["consecutiveFailures"] = int(state["consecutiveFailures"]) + 1
    state["firstSeenAt"] = None
    state["lastChangedAt"] = None
    tripped = policy.max_consecutive_failures > 0 and state["consecutiveFailures"] >= policy.max_consecutive_failures
    if tripped:
        state["pausedReason"] = (
            f"Paused after {state['consecutiveFailures']} consecutive auto-update failures; "
            "inspect the log and run `hermes update auto run-now` or re-enable to resume"
        )
        if owed_recovery:
            state["owedRecoveryPaused"] = True
    return state, tripped


def reset_watch_failures(watch_state: dict[str, Any] | None) -> dict[str, Any]:
    """Clear circuit-breaker / failed-SHA hold after manual recovery or re-enable."""
    state = _normalize_watch_state(watch_state)
    state["consecutiveFailures"] = 0
    state["failedSha"] = None
    state["pausedReason"] = None
    state["owedRecoveryPaused"] = False
    return state
