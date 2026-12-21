"""Observe fresh real turns. Never print or save streams or session identifiers."""

import argparse
import concurrent.futures as cf
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

CASES = {
    "plain": [],
    "read": ["read_file"],
    "search": ["search_files"],
    "write": ["read_file", "write_file"],
    "edit": ["read_file", "patch"],
}


def timings(events, start, stop, expected):
    times = [ts for ts, _ in events]
    types = [ev["type"] for _, ev in events]
    if not (
        types
        and types[0] == "system"
        and events[0][1].get("subtype") == "init"
        and types.count("system") == 1
        and types.count("result") == 1
        and types[-1] == "result"
        and events[-1][1].get("exit_code") == 0
        and events[-1][1].get("session_id")
        and [start, *times, stop] == sorted([start, *times, stop])
    ):
        raise ValueError("stream boundary")
    tool_events = [
        (ev["type"], ev.get("name"))
        for _, ev in events
        if ev["type"] in ("tool_use", "tool_result")
    ]
    if tool_events != [(op, t) for t in expected for op in ("tool_use", "tool_result")]:
        raise ValueError("tool order or result mismatch")
    return {
        "before_init": (times[0] - start) / 1e6,
        "turn": (times[-1] - times[0]) / 1e6,
        "after_result": (stop - times[-1]) / 1e6,
        "wall": (stop - start) / 1e6,
        "first_use": (times[types.index("tool_use")] - times[0]) / 1e6
        if expected
        else None,
    }


def measure(bench, trials, kind, seen):
    marks = {}

    def timed(args, *, text, capture_output, check, timeout, **kw):
        if not (text and capture_output and not check):
            raise ValueError("unexpected runner")
        start = perf_counter_ns()
        with (
            subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                **kw,
            ) as p,
            cf.ThreadPoolExecutor(3) as pool,
        ):
            output = pool.submit(
                lambda: [(perf_counter_ns(), line) for line in p.stdout]
            )
            errors = pool.submit(p.stderr.read)
            try:
                rc = pool.submit(p.wait).result(timeout=timeout)
                lines = output.result(timeout=3)
                stderr = errors.result(timeout=3)
                end = perf_counter_ns()
            except BaseException:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
        if rc:
            raise ValueError("launcher failed")
        events = [(ts, json.loads(line)) for ts, line in lines if line.strip()]
        marks.update(timings(events, start, end, CASES[kind]))
        return subprocess.CompletedProcess(
            args, rc, "".join(x for _, x in lines), stderr
        )

    with patch.object(
        bench, "subprocess", SimpleNamespace(run=timed, DEVNULL=subprocess.DEVNULL)
    ):
        f = trials.exercise("transport", kind, secrets.randbits(64))
    checks = {k: bool(v) for k, v in f["checks"].items()}
    ident = (f["prompt_tag"], f["tool_names"], f.get("runtime_revision"))
    checks.update(
        clean=bool(f["clean_payload"]),
        exact_tools=f["tools"] == CASES[kind],
        fresh=bool(f["session_tag"]) and f["session_tag"] not in seen,
        stable=not seen or ident == next(iter(seen.values())),
    )
    seen[f["session_tag"]] = ident
    return dict(
        kind=kind, ms=marks, checks=checks, cpu_ms=f["cpu_ms"], rss_mib=f["rss_mib"]
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import bench
    import trials

    bench.require_live()
    seen = {}
    with args.output.open("x") as log:
        for kind in CASES:
            row = measure(bench, trials, kind, seen)
            print(json.dumps(row, allow_nan=False), file=log, flush=True)
            failed = [key for key, ok in row["checks"].items() if not ok]
            print(kind, row["ms"], failed, flush=True)
            if failed:
                raise SystemExit(2)


if __name__ == "__main__":
    main()
