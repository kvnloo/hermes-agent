"""Diagnostic only: attribute pre-init imports on one real CLI turn with CPython -X importtime."""

import concurrent.futures as cf
from collections import Counter
import json
from pathlib import Path
import re
import secrets
import signal
import os
import sys
import subprocess
import tempfile
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch
from split import timings


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import bench
    import trials

    bench.require_live()
    stub = bench.HERMES.read_text()
    if not stub.startswith("#!/bin/sh\nexec ") or stub.count(" -I -c ") != 1:
        raise SystemExit("Requires trusted installed CPython -I -c shell launcher")
    groups = Counter()
    cumulative = []

    def timed(args, *, text, check, capture_output, timeout, **kw):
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

            def drain(stream):
                return [(perf_counter_ns(), line) for line in stream]

            stdout = pool.submit(drain, p.stdout)
            stderr = pool.submit(drain, p.stderr)
            try:
                rc = pool.submit(p.wait).result(timeout=timeout)
                out = stdout.result(timeout=3)
                err = stderr.result(timeout=3)
            except BaseException:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
        events = [(t, json.loads(x)) for t, x in out if x.strip()]
        timings(events, start, perf_counter_ns(), [])
        for t, x in err:
            match = re.fullmatch(
                r"import time:\s*(\d+)\s*\|\s*(\d+)\s*\|\s*([\w.]+)", x.strip()
            )
            if match and t < events[0][0]:
                module = match[3]
                groups[module.split(".")[0]] += int(match[1])
                cumulative.append((int(match[2]), module))
        return subprocess.CompletedProcess(
            args, rc, "".join(x for _, x in out), "".join(x for _, x in err)
        )

    with tempfile.TemporaryDirectory(dir=bench.TMP) as sandbox:
        wrapper = Path(sandbox) / "hermes"
        wrapper.write_text(stub.replace(" -I -c ", " -I -X importtime -c ", 1))
        wrapper.chmod(0o700)
        with (
            patch.object(bench, "HERMES", wrapper),
            patch.object(
                bench,
                "subprocess",
                SimpleNamespace(run=timed, DEVNULL=subprocess.DEVNULL),
            ),
        ):
            f = trials.exercise("transport", "plain", secrets.randbits(64))
    if not f["passed"] or not f["clean_payload"] or f["tools"] or not groups:
        raise SystemExit("invalid profile or failed parity")
    print(
        "LOCAL ONLY; inspect module names before sharing; self microseconds by top package",
        groups.most_common(15),
    )
    print(
        "Cumulative, nested values (do not add):", sorted(cumulative, reverse=True)[:16]
    )


if __name__ == "__main__":
    main()
