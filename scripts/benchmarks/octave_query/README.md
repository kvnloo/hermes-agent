# One-shot Hermes: memory versus time to a verified answer

This is a fork-only experiment, not a new Hermes mode. Keep the full CLI as the default. No production changes, model calls or client imports are needed to replay the measurements.

## Replay offline

Use a checkout of [Octave](https://github.com/kvnloo/octave/tree/b272eef91a0695d412c366ba90321b9b199ba026) on `PYTHONPATH` (Python 3.14 tested). From this directory:

```sh
export PYTHONPATH=/path/to/octave
python3 -B replay.py
python3 -B -m unittest -v test_replay
```

`observations.json` is an allowlisted export of the actual eight held-out blocks. It contains numeric timings, status bits and tool names, not sessions, input text or model output. The replay checks block order, measurements, parity flags, exact observed Hermes tool sequences and allowed output shapes, then reruns Octave's paired decision. It cannot independently reconstruct the private sessions. The original run separately rechecked all 34 Hermes sessions (including two screen calls), file bytes, normalized prompt, tool catalog, provider and persisted answers. The screen is not part of the reported sample.

## Observations (macOS, 2026-12-21)

| Client | Task and answer checks | Clean payload | Median client peak RSS | Median CPU | Median elapsed |
|---|---:|---:|---:|---:|---:|
| Hermes classic quiet | 16/16 | 8/16 | 224.5 MiB | 1.700 s | 7.71 s |
| Hermes stream result | 16/16 | 16/16 | 165.4 MiB | 0.785 s | 7.21 s |
| fx reference | 7/8 | 7/8 | 22.8 MiB | 0.035 s | 5.04 s |

Hermes 1.0.7, existing profile gateway, new CLI and session for every measured call. `chat --cli --oneshot -Q` versus the same request with `--format stream-json`. Use the terminal result text, not concatenated events. Same model request (gpt-6.2-sol, low effort), no Hermes provider fallback. fx 0.0.18 used its own context, tools and non-persistent mode, one call per block alternating before/after. It missed one search answer. Include all attempts; fx is descriptive, not a third matched arm. `/usr/bin/time -l` measures the invoked client, not the gateway, concurrent capacity or whole system. Wall time includes inference/network/tools, not external validation.

- Eight ABBA blocks, averaging repeats within each block before computing relative gain. Primary endpoint: peak client RSS, **26.0% lower** (bootstrap 95% interval 25.2–26.4%, 8/8 wins, 5% minimum). CPU fell in all blocks but repeated timings were noisy.
- **No reliable latency improvement**: 4/8 wins, mean paired reduction −4.6%, interval −25.3% to +15.7%. Both edit blocks were slower (55.7%, 25.9%). Raw medians answer a different question. Five templates do not establish parity for all workflows.
- Two prior runs stopped on a classic diff prefix and a changed deferred catalog, respectively. Neither is pooled here. The final run allowed only exact known classic fixture diff prefixes, checked clean output separately and required an exact saved answer. It predeclared two previously seen tool snapshots, locked within each block; only one occurred across all calls. Same normalized system prompt throughout. No rules, approvals, memory or tools disabled.
- Both cross-client resumes and a workspace instruction marker worked. `--run-budget 45` was accepted by classic but stream exited 2 before session creation. Acceptance does not prove deadline enforcement. Don't silently discard flags or resubmit a write on failure.
- Separate probes, not part of the main decision: a quiet rendering guard produced clean write/edit output with exact bytes. Deferring a terminal import removed 82 modules but saved only 2.5% RSS in one read block overlapping tests, with worse elapsed times. Neither patch was in the timed comparison. A newer [upstream startup change](https://github.com/NousResearch/hermes-agent/pull/174042) removes the client dependency earlier. Remeasure before drawing conclusions about newer releases.

## Next comparison

First rebaseline the merged client against this panel. Then compare a reused connection (never a reused conversation) against fresh clients. Measure time to first tool, **verified completion** and peak memory separately, including cold gateway starts. Require fresh per-request policy, profile, cwd, tool catalog and session identity. Check budget enforcement, approvals, cancellation, interrupted writes, resume and concurrent isolation before considering any default change.

## Startup follow-up: import cost only

`startup.py` isolates loading `agent/session_client_env.py` and collecting/validating a fixed toolchain environment in fresh isolated Python processes. It does **not** measure full CLI latency or inference. Using the same Python 3.14 environment and base tree for both arms, only the loaded source file changes. Verified the old blob matches the first parent of [the startup merge](https://github.com/NousResearch/hermes-agent/commit/7580a3383923825cc577286483324e8fe40ec4c2) and `session_rules/local_create.py` is unchanged. With the base checkout at the parent of this branch, its dependencies installed and the reviewed merged module saved locally:

```sh
python3 -B startup.py /path/to/base /path/to/merged_session_client_env.py
```

Eight ABBA blocks, 16 samples per arm. Median load and fixture work: **251.5 → 2.0 ms**; median process peak RSS: **74.7 → 19.8 MiB**. The terminal module was present in all 16 baseline processes and no candidate process (`terminal` in the summary counts imports). The fixed local/non-local selection checks passed on all 32 invocations. See `startup.json` for all rows. Shared imports in a full client may absorb much of this difference. Do not subtract these figures from the E2E panel. Remeasure the merged build before adding another lazy import.

## Optional live run (not needed for replay)

This is a parameterized version of the original local driver. It uses real subscriptions, creates sessions, and allows real tools. Use only a disposable, explicitly configured test profile and isolated workspace with no sensitive data. A temporary directory alone does not sandbox tools. Requires macOS `/usr/bin/time -l`, an Octave source checkout as above, an existing authenticated Hermes gateway and fx. Set `OCTAVE_PROFILE` to the profile name, `OCTAVE_MARKERS` to required nonempty prompt fragments separated by `|`, `OCTAVE_HERMES_REPO` to the source checkout matching the tested launcher, and optionally `OCTAVE_HERMES`, `OCTAVE_FX` to executable paths and `OCTAVE_MODEL` for both clients. Use the same model and profile throughout. By default the first control pins the full tool snapshot; `OCTAVE_TOOL_PINS` can predeclare a comma-separated set of allowed catalog digests. All calls inside each ABBA block must still agree.

```sh
# OUT must be a new private directory outside this repository. Up to 34 Hermes and 8 fx invocations.
OCTAVE_LIVE=1 python3 -B driver_block.py "$OUT"
python3 -B verify.py "$OUT"
```

The live verifier checks a completed run's source hashes, Octave ledger, holdout assignment, guards, session uniqueness, saved answer digests and paired RSS decision. Keep all live logs, SQLite data, paths and identifiers local. The supplied public observations deliberately cannot be used as a private ledger. Do not repeat this same panel for adaptive model selection and report it as fresh holdout evidence.

`checks.py` accepts `context`, `resume`, `budget` or `patch /path/to/quiet-checkout`; `budget` probes the **observed refusal**, not desired behavior. `imports_probe.py` and `lazy_probe.py /path/to/import-checkout` are separate diagnostics. All require the same explicit live opt-in. The patch probes require a compatible text launcher with the original Python entry point and alter only a temporary copy. Never use untrusted code as a candidate module or launcher.
