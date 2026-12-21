"""Isolate the cost of loading the session environment module, not a chat latency test."""

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

from octave.evidence import decide

WORKER = """
import importlib.util, json, resource, sys, time
sys.path.insert(0, sys.argv[1])
t = time.perf_counter_ns()
spec = importlib.util.spec_from_file_location('agent.session_client_env', sys.argv[2])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
fixture = {'PATH':'/usr/bin', 'GOPATH':'/project', 'IGNORED_SAMPLE':'no'}
r = module.collect_client_env(fixture, {})
if r != {'PATH':'/usr/bin','GOPATH':'/project'}: raise ValueError('toolchain selection')
if module.accept_client_env(r, {}, local=False): raise ValueError('non-local host paths')
if module.accept_client_env(r, {}, local=True) != r: raise ValueError('local host paths')
print(json.dumps({'load_ms':(time.perf_counter_ns()-t)/1e6,
                  'rss_mib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/2**20,
                  'modules':len(sys.modules),'terminal':'tools.terminal_tool' in sys.modules}))
"""


def main(repo, candidate):
    if sys.platform != "darwin":
        raise SystemExit("RSS units are for macOS")
    repo = repo.resolve()
    paths = [repo / "agent/session_client_env.py", candidate.resolve()]
    panel = []
    with tempfile.TemporaryDirectory() as d:
        env = dict(PATH="/usr/bin:/bin", HOME=d, HERMES_HOME=d, TMPDIR=d)
        for _ in range(8):
            block = []
            for index in (0, 1, 1, 0):
                out = subprocess.check_output(
                    [sys.executable, "-I", "-B", "-c", WORKER, repo, paths[index]],
                    env=env,
                    cwd=d,
                    timeout=30,
                    text=True,
                )
                block.append(json.loads(out))
            panel.append(block)
    print(
        json.dumps(
            {
                "median": [
                    {
                        m: (
                            sum(b[i][m] for b in panel for i in indexes)
                            if m == "terminal"
                            else statistics.median(
                                b[i][m] for b in panel for i in indexes
                            )
                        )
                        for m in ("load_ms", "rss_mib", "modules", "terminal")
                    }
                    for indexes in ((0, 3), (1, 2))
                ],
                "paired": {
                    m: decide(
                        [1 - (b[1][m] + b[2][m]) / (b[0][m] + b[3][m]) for b in panel],
                        min_effect=0.05,
                        n_boot=10000,
                        seed=12212028,
                    ).to_dict()
                    for m in ("load_ms", "rss_mib")
                },
                "blocks": panel,
            },
            indent=2,
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("candidate_module", type=Path)
    args = parser.parse_args()
    main(args.repo, args.candidate_module)
