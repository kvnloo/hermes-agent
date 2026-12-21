# One-shot query timing and integration notes

`stream_stages.summarize(process.stdout.splitlines(), process.returncode)` consumes one completed `--format stream-json` query. Keep stdout separate from stderr. It returns offsets from the emitter’s init event and deltas between first occurrences, in milliseconds. Invalid, failed and incomplete streams raise `ValueError`; record those attempts as failures. Do not discard or retry them to improve timing. Check the answer, tool calls, persisted session and workspace separately.

Time process creation through exit independently. The difference from the init-to-result interval includes both launch and teardown. First text is not necessarily a model’s first token. The summary retains no prompts, tool payloads or session identifiers.

Run the parser tests from the repository root:

```sh
python -m pytest -q scripts/benchmarks/octave_query/test_stream_stages.py
```

## Sources and scope

- [affaan-m’s LatencyTrace](https://github.com/affaan-m/hermes-agent/commit/142a444514b693605c865e200018c8a72957c8ec): adapted first-hit timing and deltas for offline measurement only. No prompt classifier, inference-effort changes or timeout tuning.
- [chy1211 and Teknium](https://github.com/NousResearch/hermes-agent/pull/146222): quiet output and the inline-diff display setting, including the positive display case.
- [nosmile99 and 100yenadmin](https://github.com/NousResearch/hermes-agent/pull/143759): validation and forwarding of explicit run budgets as session policy, including the omission identified by Mpdev007. This is not a guarantee that a provider request can be interrupted at its deadline.
- [Terrigible](https://github.com/Terrigible/hermes-agent/commit/351409785ce8468c3ab042d4d381a2a60fcc9334): manifest version parsing with fallback. Measure whole-process performance separately from parser throughput.

These are integration experiments. The benchmark does not switch transports or change any live defaults. The [original Octave comparison](https://github.com/kvnloo/hermes-agent/tree/bench/hermes-query-parity/scripts/benchmarks/octave_query) predates these ports; it is not a measurement of this branch.
