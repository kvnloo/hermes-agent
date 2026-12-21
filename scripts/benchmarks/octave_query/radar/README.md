# Hermes performance radar

**Start with [architecture and decisions](ARCHITECTURE.md) and the [ranked experiments](results/QUEUE.md).** This is a research harness, not a launcher, agent, or rollout bot. It turns new code into reviewable leads and falsifiable experiments. No upstream code is applied automatically. Every queue entry has `deploy: false`.

The included run samples public GitHub source from 36 projects, follows recent commits even where a detector misses, compares selected fork commits to upstream, replays two Octave experiments on a live gateway, and includes five full-turn timing traces and a rejected cache prototype. This is **not** an exhaustive survey. A fast microbenchmark cannot satisfy a functionality or end-to-end gate.

## Reproduce the report offline

From this directory, Python 3.14, with a trusted checkout of [Octave at the measured revision](https://github.com/kvnloo/octave/tree/b272eef91a0695d412c366ba90321b9b199ba026):

```sh
export OCTAVE=/absolute/path/to/octave
export PYTHONPATH="$OCTAVE"
python3.14 -B -m unittest -v test_radar
python3.14 -B rank.py snapshot.json replay --phase phase.json --live split.jsonl --catalog catalog.json
diff -r results replay
```

Use **new** output paths. `rank.py snapshot.json out` needs only the standard library for a source-only queue. Replay validates the probe and Octave engine hashes, measured slot order, seeds, control rejection, timings and parity flags. It recomputes the Octave decisions, screen summary and live medians. It cannot re-derive owner identity, answers or session equality from the intentionally redacted records. These are consistency checks, not authenticated attestations. To repeat the original comparison read the [parent harness](../README.md); this branch repairs its stream parser, requiring exactly one terminal result and rejecting trailing events.

## Refresh the evidence

`gh` with public GitHub read access. Use a local, private cache outside the repo; a fresh sample costs hundreds of API reads. Run a narrow query first. No source from the scanner is imported or executed. Review licenses and copyright notices at the exact file and revision before adapting anything. The GitHub SPDX hint alone is insufficient.

```sh
python3.14 -B collect.py fresh.json --cache ../.local-blobs --jobs 3 --extra 4
python3.14 -B rank.py fresh.json new-queue --previous snapshot.json
python3.14 -B frontier.py fresh.json new-diffs.json --previous snapshot.json --limit 24
# Two prior fork leads; replace with other public Hermes fork commits as needed.
python3.14 -B fork_delta.py snapshot.json new-forks.json affaan-m/hermes-agent@142a444514b693605c865e200018c8a72957c8ec 7couleur/hermes-agent@d9b6dbdd0f1e89e65aa6f0c4d3282a3799d1ddc1
```

- `collect.py` seeds agents, editors, transports, search and inference engines. By default it also searches for recently updated projects. Repeat `--repo owner/name` to replace seeds, `--search 'topic:...'` to replace queries; `--extra 0` disables discovery. Up to 60 repos and 24 source files per repo. The shipped run uses 20 seeds, four search queries and up to 12 selected files per repo. Selection favors pinned paths and filename heuristics, not complete call graphs. Git blob IDs and lengths are checked. Line numbers and pattern hits are leads, not verified implementations. Only use public queries.
- `rescore.py INPUT CACHE NEW` verifies cached blobs again and refreshes line matches after rule changes. `--fill ADDENDUM.json` only fills an empty sample at its original head. The first axum selection was empty; after improving path selection we filled that sample at the same commit and re-scanned the entire cache. [snapshot.json](snapshot.json) includes the supplement and collector digest. Cache contents are not distributed.
- `rank.py` attaches evidence to eight explicit experiment templates. It prioritizes measured absolute time **within the same RPC**, then file changes and breadth of relevant paths, not star counts. `--previous` compares sampled heads, blob IDs and recent commit IDs; changed coverage is not proof of a code change. Don't label old measurements as results of a new checkout.
- `frontier.py` samples recent performance-tagged commit subjects (up to 20 recent commits per repo), round-robins projects, and checks added diff lines. `unmapped_declarations` surfaces symbols outside the current recipes for manual review. Look at the pinned diffs, including surrounding code, and add a rule, a treatment and a negative control before measuring. The [recorded run](frontier.json) reviewed 24 commits across 17 projects, 22 with eligible diffs; 14 surfaced unmapped declarations. One response may be paginated. Omitted patches, deleted files, non-English titles and untagged work can be missed.
- `fork_delta.py` checks explicit public fork leads against the snapshot's upstream head, deduplicates identical SHAs, reports GitHub authors and skips reviewing changes already ancestors of upstream. Review [forks.json](forks.json) separately: ancestry is not patch equivalence, license permission or proof of original authorship. Default-branch discovery intentionally excludes forks. For a fork source scan pass `--repo` explicitly; never count shared code as independent confirmation.
- Partial collections/fetch failures are recorded and exit 2. Inspect gaps, paging flags, missing patches and skipped leads. Stop on budget or rate limits. The diff and ancestry files are separate human review inputs, not automatic boosts in ranking. No unattended job is installed.

## Repeat the measurements (optional, separate from offline replay)

Use a trusted, matched Hermes install and Python, and an already running **local** gateway on a dedicated, configured test profile. Do not run live probes on a production conversation. No remote override. The live panel is macOS-specific (`/usr/bin/time -l`); it invokes the configured model, consumes inference, exercises real tools in temporary fixtures and persists fresh test sessions. Keep all local output private until reviewed. Set `HERMES_PYTHON`, `HERMES_LAUNCHER`, `TEST_PROFILE`, `PROFILE_HOME`, and `REQUIRED_MARKERS` (actual required system prompt sections, pipe-separated) explicitly.

```sh
# Read-only runtime.describe; no model call or conversation created.
HERMES_HOME="$PROFILE_HOME" "$HERMES_PYTHON" -IB probe.py "$OCTAVE" rpc-run
# Local literal schemas and installed converter only. No model.
"$HERMES_PYTHON" -IB catalog.py cache-run.json
# Explicitly opt in only on the test profile. Default model gpt-6.2-sol, low effort.
OCTAVE_LIVE=1 OCTAVE_PROFILE="$TEST_PROFILE" OCTAVE_HERMES="$HERMES_LAUNCHER" OCTAVE_MARKERS="$REQUIRED_MARKERS" python3.14 -B split.py turns.jsonl
python3.14 -B rank.py snapshot.json measured --phase rpc-run/phase.json --live turns.jsonl --catalog cache-run.json
```

`imports.py` is an optional **additional live** diagnostic for the measured shell launcher shape. With the same opt-in environment it instruments a temporary copy via Python import timing. Never upload its module-name output or compare an instrumented clock against stock. Don't publish raw stdout, prompts, profile names, local paths or session IDs. No new profile, permissions, plugin changes or fallback routes are needed by the offline tools.
