"""Orchestrate opt-in gateway preflight and manual ownership handoff."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from gateway.control_socket import identify_gateway, query_gateway_control
from gateway.standby import POLL_INTERVAL_S, READY_TIMEOUT_S, RestartHandoff, StandbyTicket, restart_handoff_mode
from utils import read_json_or_empty


class StandbyError(RuntimeError):
    """The requested restart did not pass standby preflight or commit."""


@contextmanager
def start_standby(home: Path, predecessor_pid: int):
    from agent.deadline import poll_until
    from hermes_cli._launchers import resolve_store_python, runtime_command
    from hermes_cli._startup_fast import project_root_str
    from hermes_cli.gateway_restart_env import restart_watcher_env
    from hermes_constants import profile_name_for_home
    from hermes_dir_acl import make_user_dir
    from pm.environments import running_from_selected_environment

    if os.name == "posix" and home.is_dir() and home.stat().st_uid != os.geteuid():  # windows-footgun: ok — POSIX guard
        raise StandbyError("Run standby preflight as the user that owns the gateway home.")
    ticket = StandbyTicket.create(home)
    log_path = home / "logs" / "gateway-standby.log"
    child = None
    offered = False
    try:
        root = Path(project_root_str())
        args = ["--standby", ticket.token, str(predecessor_pid)]
        if profile := profile_name_for_home(home):
            args.extend(["--profile", profile])
        # A developer venv can provision the host toolchain without selecting PM dependencies.
        # That provisioned interpreter has no packages of its own.
        if sys.prefix != sys.base_prefix and not running_from_selected_environment(root):
            argv = [sys.executable, "-m", "gateway.run", *args]
        else:
            argv = runtime_command(root, args, module="gateway.run", home=home,
                                   python=resolve_store_python(root) or sys.executable)
        env = restart_watcher_env(argv, host=False, home=str(home))
        env["HERMES_HOME"] = str(home)
        make_user_dir(log_path.parent, exist_ok=True)
        with log_path.open("ab") as log:
            child = subprocess.Popen(  # detached-spawn: ok — a committed successor outlives the restart caller
                argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
            )
        poll_until(lambda: child.poll() is not None or ticket.ready.is_file(), READY_TIMEOUT_S, POLL_INTERVAL_S)
        if child.poll() is not None or read_json_or_empty(ticket.ready).get("pid") != child.pid:
            status = f"exited ({child.returncode})" if child.returncode is not None else "timed out"
            raise StandbyError(f"Gateway standby {status} before it was ready. See {log_path}.")
        offered = True
        yield ticket, child.pid
    finally:
        # Withdrawing ready and committing it are mutually exclusive. A lost RPC reply or Ctrl+C
        # must not kill a successor once the old gateway has committed to exiting.
        if not offered or ticket.withdraw():
            if child is not None and child.poll() is None:
                child.kill()
                child.wait()
            ticket.clear()


def restart_with_standby(home: Path, mode: RestartHandoff, identity: dict, *, preflight_only: bool = False) -> bool:
    """Return True when the warmed process owns the relaunch, False to use the existing path."""
    if mode is RestartHandoff.OFF:
        return False
    pid = identity.get("pid") or 0
    with start_standby(home, pid) as (ticket, child_pid):
        if preflight_only or mode is RestartHandoff.PREFLIGHT or identity.get("warm_handoff") is not True:
            print("✓ Gateway standby preflight passed.")
            return False
        reply = query_gateway_control(home, "restart-handoff", params={"token": ticket.token, "pid": child_pid}, timeout=6)
        if (reply or {}).get("accepted") is not True and not ticket.committed.is_file():
            raise StandbyError("Gateway did not accept the standby handoff.")
        print(f"✓ Gateway standby PID {child_pid} ready. The gateway will hand off when idle.")
        return True


def active_standby_pid(pid: int) -> bool:
    """A standby enters process scans only after publishing the normal PID claim."""
    from gateway.status import _read_pid_record, get_running_pid
    from hermes_cli.dashboard_procs import _hermes_home_for_pid

    home = _hermes_home_for_pid(pid)
    if not home:
        return False
    path = Path(home) / "gateway.pid"
    return (_read_pid_record(path) or {}).get("pid") == pid and get_running_pid(path, cleanup_stale=False) == pid


def prepare_cli_restart(args) -> bool:
    from hermes_cli import gateway as gw
    from hermes_cli.gateway_lifecycle_guards import _candidate_homes

    explicit = getattr(args, "handoff", False)
    system = getattr(args, "system", False)
    home = _candidate_homes(system=system)[0]
    mode = RestartHandoff.HANDOFF if explicit else restart_handoff_mode(home)
    if mode is RestartHandoff.OFF:
        return False
    if getattr(args, "all", False):
        if explicit:
            raise SystemExit("--handoff targets one gateway. Run it without --all.")
        return False
    try:
        return restart_with_standby(
            home, mode, identify_gateway(home) or {},
            preflight_only=bool(gw._installed_service_kind() or system),
        )
    except (StandbyError, OSError) as exc:
        print(f"Gateway restart aborted. {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def defer_update_pauses(units: list, jobs: list, bare: list) -> tuple[list, list, list]:
    """Opted-in gateways reach the existing post-swap restart with their old process intact."""
    from hermes_cli.gateway import find_profile_gateway_processes
    from hermes_cli.update_fleet_scope import home_in_update_scope, update_scope_homes

    scope = update_scope_homes()
    opted_in = {home for home in scope if restart_handoff_mode(home) is not RestartHandoff.OFF}
    if not opted_in:
        return units, jobs, bare
    mapped = {proc.pid for proc in find_profile_gateway_processes()} if bare else set()

    def still_pause(entry, *, manual=False):
        home = entry.get("home")
        if (not home_in_update_scope(home, opted_in) or (manual and entry["pid"] not in mapped)):
            return True
        label = entry.get("unit") or entry.get("label") or f"gateway PID {entry['pid']}"
        print(f"  ↷ {label} keeps serving through the checkout update for standby preflight")
        return False

    return ([entry for entry in units if still_pause(entry)],
            [entry for entry in jobs if still_pause(entry)],
            [entry for entry in bare if still_pause(entry, manual=True)])


def prepare_updated_gateway(home: Path | None, pid: int, label: str, *, supervised: bool = False) -> bool | None:
    """Return whether the standby owns relaunch, or None when preflight failed."""
    if home is None:
        return False
    mode = restart_handoff_mode(home)
    if mode is RestartHandoff.OFF:
        return False
    try:
        identity = identify_gateway(home) or {}
        if identity.get("pid") != pid:
            identity = {"pid": pid}  # the verified update target may have no compatible control socket
        return restart_with_standby(home, mode, identity, preflight_only=supervised)
    except (StandbyError, OSError) as exc:
        print(f"  ⚠ {label}: gateway restart skipped. {exc}")
        return None


async def restart_from_chat(runner, acknowledge, *, via_service: bool):
    """Keep the gateway live through preflight, then send its usual restart acknowledgement."""
    from gateway.standby import accept_standby, manual_handoff_supported
    from hermes_constants import get_process_hermes_home

    home = get_process_hermes_home()
    mode = restart_handoff_mode(home)

    async def restart(ticket=None, pid=None):
        if runner._restart_requested or runner._draining:
            return "A gateway restart is already pending."
        reply = await acknowledge()
        if ticket is None:
            runner.request_restart(detached=not via_service, via_service=via_service)
        elif not accept_standby(runner, home, ticket.token, pid):
            return "Gateway did not accept the standby handoff."
        return reply

    if mode is RestartHandoff.OFF:
        reply = await acknowledge()
        runner.request_restart(detached=not via_service, via_service=via_service)
        return reply
    loop = asyncio.get_running_loop()

    def preflight():
        with start_standby(home, os.getpid()) as (ticket, pid):
            if mode is RestartHandoff.HANDOFF and manual_handoff_supported(runner):
                return asyncio.run_coroutine_threadsafe(restart(ticket, pid), loop).result()
        return asyncio.run_coroutine_threadsafe(restart(), loop).result()
    if getattr(runner, "_restart_preparing_standby", False):
        return "A gateway restart preflight is already pending."
    runner._restart_preparing_standby = True
    try:
        return await asyncio.to_thread(preflight)
    except (StandbyError, OSError) as exc:
        return f"Gateway restart aborted. {exc}"
    finally:
        runner._restart_preparing_standby = False
