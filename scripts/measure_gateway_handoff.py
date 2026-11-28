#!/usr/bin/env python3
"""Measure identify-socket availability through restart in a fresh, disposable home."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gateway.control_socket import identify_gateway
from utils import read_json_or_empty


def run_scenario(base: Path, scenario: str) -> dict:
    import psutil

    # A detached shutdown diagnostic can finish writing after the gateway exits.
    with tempfile.TemporaryDirectory(dir=base, prefix=f"{scenario[:2]}-", ignore_cleanup_errors=True) as name:
        work = Path(name)
        home = work / "h"
        user = work / "u"
        temp = work / "t"
        for directory in (home, user, temp):
            directory.mkdir(mode=0o700)
        # Construct the environment from scratch. Never inherit credentials, runtime directories,
        # profile selection, a service bus, or the owner's locks from the measuring shell.
        env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "HOME": str(user),
            "HERMES_HOME": str(home),
            "HERMES_RUNTIME_DIR": str(work / "runtime"),
            "HERMES_GATEWAY_LOCK_DIR": str(work / "locks"),
            "TMPDIR": str(temp),
            "HERMES_UPDATE_CHECK": "0",
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
        }
        (home / "config.yaml").write_text("agent:\n  environment_probe: false\n", encoding="utf-8")
        command = [sys.executable, "-m", "hermes_cli.main", "gateway"]
        with (base / f"{work.name}.log").open("wb") as log:
            children = [subprocess.Popen([*command, "run"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=log, start_new_session=True)]  # detached-spawn: ok — measured processes are explicitly reaped
            try:
                deadline = time.monotonic() + 45
                parent = children[0]
                while time.monotonic() < deadline:
                    old = identify_gateway(home, timeout=0.08) or {}
                    if old.get("pid") == parent.pid and old.get("state") in {"ready", "running", "serving"}:
                        break
                    if parent.poll() is not None:
                        raise RuntimeError(f"Initial gateway exited ({parent.returncode}), see {log.name}")
                    time.sleep(0.1)
                else:
                    raise RuntimeError(f"Initial gateway never became ready ({old}), see {log.name}")

                if scenario == "bad":
                    plugin = home / "plugins" / "handoff-broken"
                    plugin.mkdir(parents=True)
                    (plugin / "plugin.yaml").write_text(
                        "name: handoff-broken\nversion: 1.0.0\ndescription: Standby boot probe\n",
                        encoding="utf-8",
                    )
                    (plugin / "__init__.py").write_text(
                        'raise ImportError("injected successor import failure")\n', encoding="utf-8",
                    )
                    with (home / "config.yaml").open("a", encoding="utf-8") as config:
                        config.write("plugins:\n  enabled: [handoff-broken]\n")

                time.sleep(2)  # wait for post-READY startup work before starting a timed run
                return measure_restart(home, command, env, log, children, scenario)
            finally:
                pids = {child.pid for child in children}
                for child in children:
                    with suppress(psutil.NoSuchProcess):
                        pids.update(process.pid for process in psutil.Process(child.pid).children(recursive=True))
                # The replacement may already be reparented. Read its PID from our own home.
                for record in [home / "gateway.pid", *home.glob(".gateway-standby-*/*.json")]:
                    if pid := read_json_or_empty(record).get("pid"):
                        pids.add(pid)
                owned = []
                for pid in pids:
                    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                        process = psutil.Process(pid)
                        if process.environ().get("HERMES_HOME") == str(home):
                            process.terminate()
                            owned.append(process)
                _, alive = psutil.wait_procs(owned, timeout=10)
                for process in alive:
                    process.kill()
                psutil.wait_procs(alive, timeout=5)
                for child in children:
                    child.wait(timeout=10)
                standby_log = home / "logs" / "gateway-standby.log"
                if standby_log.exists():
                    log.write(b"\n--- gateway-standby.log ---\n")
                    log.write(standby_log.read_bytes())


def measure_restart(home, command, env, log, children, scenario) -> dict:
    old_pid = children[0].pid
    started = time.monotonic()
    restart = subprocess.Popen(
        [*command, "restart", "--detach", *(["--handoff"] if scenario != "normal" else [])],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
    )
    children.append(restart)
    samples = []
    pending = deque()
    next_poll = started
    done_at = None
    with ThreadPoolExecutor(max_workers=4) as probes:
        while next_poll - started < 90:
            sample_at = time.monotonic()
            pending.append((sample_at, probes.submit(identify_gateway, home, timeout=0.35)))
            while pending and pending[0][1].done():
                at, probe = pending.popleft()
                samples.append((at, (probe.result() or {}).get("pid")))
            status = restart.poll()
            if status is not None and done_at is None:
                done_at = sample_at
            if scenario == "bad" and done_at is not None and sample_at - done_at >= 2:
                break
            if scenario != "bad":
                if status not in (None, 0):
                    raise RuntimeError(f"Restart exited {status}, see {log.name}")
                if status == 0 and samples and samples[-1][1] not in (None, old_pid):
                    break
            next_poll += 0.1
            time.sleep(max(0, next_poll - time.monotonic()))
        else:
            raise RuntimeError(f"Restart did not settle, see {log.name}")
        for at, probe in pending:
            samples.append((at, (probe.result() or {}).get("pid")))

    final_pid = next(pid for _, pid in reversed(samples) if pid is not None)
    if scenario == "bad":
        errors = (home / "logs" / "gateway-standby.log").read_text(encoding="utf-8-sig")
        if (restart.returncode != 1 or children[0].poll() is not None or final_pid != old_pid
                or any(pid not in (None, old_pid) for _, pid in samples)
                or "Standby plugins failed to load: handoff-broken" not in errors):
            raise RuntimeError(f"Failed standby did not preserve the old gateway, see {log.name}")
    elif scenario == "handoff" and children[0].poll() != 0:
        raise RuntimeError(f"Handoff did not exit the manual predecessor cleanly, see {log.name}")

    gap = 0.0
    if final_pid != old_pid:
        first_new = min(at for at, pid in samples if pid == final_pid)
        last_old = max(at for at, pid in samples if pid == old_pid and at < first_new)
        gap = round(first_new - last_old, 3)
    return {
        "scenario": scenario, "old_pid": old_pid, "final_pid": final_pid,
        "restart_exit": restart.returncode, "old_exit": children[0].poll(),
        "missed_polls": sum(pid is None for _, pid in samples), "cutover_bracket_s": gap,
        "elapsed_s": round(samples[-1][0] - started, 3), "polls": len(samples), "log": log.name,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--scenario", choices=("normal", "handoff", "bad"), action="append")
    args = parser.parse_args()
    for scenario in args.scenario or ("normal", "handoff", "bad"):
        print(json.dumps(run_scenario(args.work_dir.resolve(strict=True), scenario)), flush=True)


if __name__ == "__main__":
    main()
