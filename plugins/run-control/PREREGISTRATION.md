# run-control A/B preregistration (v1)

Frozen before any benchmark run. Any change after the first run needs a new version and is reported as a deviation.

## Question
Does the `run-control` plugin (deliverable contract with snapshot/rollback, deadline nudges, two-strike output-cap breaker) raise the pass rate of stock Hermes on a public benchmark?

## Benchmark
- Primary: Terminal-Bench 2.0 (`terminal-bench@2.0`, Apache-2.0) via Harbor (Apache-2.0), using Harbor's built-in `hermes` installed agent.
- Science secondary (phase 2, only if primary is ambiguous): ScienceAgentBench, because tasks end in a program/output file, which fits the deliverable contract. SciCode is function-completion with no file deliverable. Its license and harness are checked before use; not yet verified.

## Arms
- A (stock): Hermes at pinned commit `51f8e7ef1b8`, plugin not enabled.
- B (plugin): same commit and config, `run-control` enabled. `HERMES_RC_DEADLINE_S` is set to the task's agent timeout. Deliverables come from the task text (no per-task hand configuration).
- Same model, provider, reasoning effort, toolsets, max turns and timeouts in both arms. Model is named in the run manifest before run 1.

## Tasks and seeds
- 20 tasks, drawn with a fixed seed (recorded in the manifest) stratified by difficulty, same for both arms. Task names are frozen in the manifest before run 1.
- 3 seeds per arm per task. Trial order is interleaved A/B to cancel provider drift.
- Noise floor: before the A/B, one A/A pair (stock vs stock, same tasks) sets the smallest detectable effect. If A/A already differs beyond the CI, the run is void.

## Metrics
- Primary: mean over tasks of per-task pass fraction (reward 1 of 3 seeds). Unit of analysis is the task.
- Secondary: input and output tokens, wall time, dollar cost per trial, timeouts, empty-deliverable rate, plugin event counts.

## Decision rule
- Plugin wins if the paired bootstrap (10,000 resamples of tasks) 95% CI of Δ pass rate (B minus A) has a lower bound above 0, AND median wall time and mean cost per trial are not more than 15% above stock.
- Plugin loses or is null if the CI includes 0 or lies below it. Null results are reported the same way.
- No stopping on interim looks, no dropping tasks or seeds after seeing results. Infrastructure failures (container build, API 5xx) are re-run once with the same seed, counted, and reported.
- Predictions (frozen, confidence in brackets): Δ pass +0.03 to +0.08 [guess, 35% that the CI excludes 0 at n=20×3]. Rollback and draft nudges matter only on tasks with a file deliverable and a timeout.

## Spend
Smoke (1 seed, 3-5 tasks) is the only run before sign-off. Full run waits for the owner's written yes on a cost estimate.

## Evidence
Per-trial results table, Harbor job directories, plugin `events.jsonl`, and the verdict file are stored with the report. A separate judge scores the verdict; the experimenter does not.
