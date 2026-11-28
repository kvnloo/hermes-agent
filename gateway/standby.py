"""Warm a gateway before it is allowed to acquire runtime ownership."""

from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from utils import atomic_json_write, read_json_or_empty

READY_TIMEOUT_S = 60.0
POLL_INTERVAL_S = 0.1


class RestartHandoff(str, Enum):
    OFF = "off"
    PREFLIGHT = "preflight"
    HANDOFF = "handoff"


def restart_handoff_mode(home: Path) -> RestartHandoff:
    from hermes_cli.config_effective import load_user_config_effective

    gateway = load_user_config_effective(home / "config.yaml").get("gateway")
    value = gateway.get("restart_handoff") if isinstance(gateway, dict) else None
    try:
        return RestartHandoff(value)
    except ValueError:
        return RestartHandoff.OFF


def manual_handoff_supported(runner) -> bool:
    from gateway.restart import is_container_restart_context, is_supervised_gateway_launch

    return getattr(runner, "_warm_handoff_supported", False) and os.name == "posix" and not (
        is_supervised_gateway_launch() or is_container_restart_context() or os.getenv("HERMES_DESKTOP_MANAGED")
    )


@dataclass(frozen=True)
class StandbyTicket:
    directory: Path

    @classmethod
    def create(cls, home: Path) -> StandbyTicket:
        from uuid import uuid4

        ticket = cls.for_token(home, uuid4().hex)
        ticket.directory.mkdir(mode=0o700)
        return ticket

    @classmethod
    def for_token(cls, home: Path, token: str) -> StandbyTicket:
        if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{32}", token) is None:
            raise ValueError("invalid gateway standby token")
        return cls(home / f".gateway-standby-{token}")

    @property
    def token(self) -> str:
        return self.directory.name.removeprefix(".gateway-standby-")

    @property
    def ready(self) -> Path:
        return self.directory / "ready.json"

    @property
    def committed(self) -> Path:
        return self.directory / "committed.json"

    def publish_ready(self, predecessor_pid: int, predecessor_start: int | None) -> None:
        from gateway.status import get_process_start_time
        from hermes_cli.version_info import get_code_identity

        code = get_code_identity()
        atomic_json_write(self.ready, {
            "pid": os.getpid(), "start_time": get_process_start_time(os.getpid()),
            "predecessor_pid": predecessor_pid, "predecessor_start": predecessor_start,
            "code_sha": code.get("sha"), "code_version": code.get("version"), "ready_at": time.time(),
        }, mode=0o600)

    def withdraw(self) -> bool:
        try:
            self.ready.unlink()
        except FileNotFoundError:
            return False
        return True

    def successor_alive(self) -> bool:
        from gateway.status import _live_pid_from_record

        return _live_pid_from_record(read_json_or_empty(self.committed)) is not None

    def clear(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)


def accept_standby(runner, home: Path, token: str, pid: int) -> bool:
    """Commit on the gateway loop, where a competing restart cannot run between checks."""
    from gateway.status import _live_pid_from_record, get_process_start_time

    if not isinstance(pid, int) or pid <= 1 or not manual_handoff_supported(runner):
        return False
    if runner._restart_task_started or runner._draining or runner._stop_task:
        return False
    ticket = StandbyTicket.for_token(home, token)
    ready = read_json_or_empty(ticket.ready)
    if (ready.get("predecessor_pid") != os.getpid() or ready.get("predecessor_start") is None
            or ready["predecessor_start"] != get_process_start_time(os.getpid())
            or _live_pid_from_record(ready) != pid):
        return False
    try:
        ticket.ready.rename(ticket.committed)
    except FileNotFoundError:
        return False  # The client withdrew before the gateway committed.
    runner.request_restart(detached=False, via_service=False)
    runner._restart_standby_ticket = ticket
    return True


def handoff_handler(runner, loop):
    from hermes_constants import get_process_hermes_home

    home = get_process_hermes_home()

    def handle(params: dict) -> dict:
        async def accept() -> dict:
            return {"accepted": accept_standby(runner, home, params.get("token"), params.get("pid"))}

        return asyncio.run_coroutine_threadsafe(accept(), loop).result(timeout=5.0)

    return handle


def warm_standby(config, profile_homes) -> None:
    from gateway.run import _own_policy_open_startup_violation, _profile_runtime_scope, _warm_turn_machinery_sync
    from hermes_cli.config_effective import load_user_config_effective
    from hermes_cli.plugin_identity import plugin_listed
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    from hermes_constants import get_default_hermes_root, get_process_hermes_home

    launch_home = get_process_hermes_home()
    primary = get_default_hermes_root() if config.multiplex_profiles else launch_home
    for home in dict.fromkeys([launch_home, primary, *(home for _, home in profile_homes)]):
        with _profile_runtime_scope(home):
            settings = load_user_config_effective(home / "config.yaml", fail_closed=True).get("plugins")
            enabled = settings.get("enabled") if isinstance(settings, dict) else None
            discover_plugins()
            broken = [p["key"] for p in get_plugin_manager().list_plugins()
                      if p["error"] and plugin_listed(frozenset((p["key"], p["name"])), enabled)]
            if broken:
                raise RuntimeError(f"Standby plugins failed to load: {', '.join(broken)}")
            if home == primary:
                if reason := _own_policy_open_startup_violation(config):
                    raise RuntimeError(reason)
                _warm_turn_machinery_sync()


@dataclass(frozen=True)
class Standby:
    ticket: StandbyTicket
    predecessor_pid: int
    predecessor_start: int | None

    async def wait_for_ownership(self, homes) -> bool:
        from agent.deadline import poll_until
        from gateway.runtime_ownership import process_ownership, reserve_waiting_out_transient_holders
        from gateway.status import _live_pid_from_record

        self.ticket.publish_ready(self.predecessor_pid, self.predecessor_start)
        if not poll_until(self.ticket.committed.is_file, READY_TIMEOUT_S, POLL_INTERVAL_S):
            # Expiry and the predecessor's commit race on the same ready record.
            if self.ticket.withdraw() or not self.ticket.committed.is_file():
                return False
        # An idle restart can wait indefinitely while the predecessor serves live work.
        cancel = threading.Event()
        reservation = asyncio.create_task(asyncio.to_thread(
            reserve_waiting_out_transient_holders, process_ownership, homes, wait_s=math.inf,
            cancel=cancel, predecessor=(self.predecessor_pid, self.predecessor_start),
        ))
        try:
            while not reservation.done():
                await asyncio.wait({reservation}, timeout=POLL_INTERVAL_S)
                if not self.ticket.committed.is_file():
                    return False
            await reservation
        finally:
            cancel.set()
            await asyncio.gather(reservation, return_exceptions=True)
        # The separate host rendezvous lock and final exit hooks survive the profile-lock release.
        predecessor = {"pid": self.predecessor_pid, "start_time": self.predecessor_start}
        while self.ticket.committed.is_file() and _live_pid_from_record(predecessor) is not None:
            await asyncio.sleep(POLL_INTERVAL_S)
        return self.ticket.committed.is_file()


def run_standby(token: str, predecessor_pid: str) -> None:
    from gateway.run import _exit_after_graceful_shutdown, _guard_corrupt_user_config
    from gateway.run_bootstrap import start_gateway
    from gateway.runtime_ownership import process_ownership
    from gateway.status import get_process_start_time
    from hermes_constants import get_process_hermes_home

    ticket = StandbyTicket.for_token(get_process_hermes_home(), token)
    pid = int(predecessor_pid)
    standby = Standby(ticket, pid, get_process_start_time(pid) if pid > 1 else None)
    activated = False
    try:
        _guard_corrupt_user_config()
        success = asyncio.run(start_gateway(standby=standby))
        code = 0 if success else 1
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    finally:
        activated = ticket.committed.exists()
        ticket.clear()
        process_ownership.close()
    if activated:
        _exit_after_graceful_shutdown(code)
    raise SystemExit(code)
