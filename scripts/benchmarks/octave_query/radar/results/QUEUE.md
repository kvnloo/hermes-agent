# Research queue — no deployment

2026-12-21T18:19:22.195598+00:00

36/36 repositories with sampled source, 390 files, 106 with pattern hits. 68 recent commit leads not in the comparison sample.
Partial or empty samples: none. A missing match does not prove absence.

Live stream medians (ms): launch → init 566.2, init → result 3725.5, result → exit 102.7, wall 4330.7. One of each task; not an A/B. Medians need not add.

First: held-out runtime.describe phase keeps by absolute paired milliseconds. Then: untested ideas by new sample signals and breadth of matching paths, not projected gains. Held or unsampled ideas last. Links are leads, not permission or confirmation. Check code, original authors, file licenses and notices before any port.

- Same route, model, effort, policy markers, prompt, tool catalog, session isolation, budgets and permissions.
- Exact answers, files, persisted messages, output contract, event order, timeout/error/cancel and resume semantics. Stop on any mismatch.
- Screen first. Freeze treatment and primary metric before independent held-out ABBA blocks. No speed credit for a failed or partial arm.
- Require host + client resource accounting, tail latency and an independent full-turn replication before considering rollout. No default changes here.

## thin — phase only

Target: `hermes_cli/main.py → gateway_chat_startup.py`. Profile pre-init imports. A: stock stream; B: lazy CLI-only presentation imports, same launcher and bootstrap. Then try an already-running host as a separate arm.

Measure: spawn to init ms, then full wall and peak client + idle host RSS. Veto: Any difference in consent, owner selection, plugins, cwd, flags, error exit, resume or cancellation.

runtime.describe only: spawn 70.61 → reopen 4.54 ms median. Paired median saved 66.36 ms. Mean paired reduction 93.3% (95% bootstrap 92.4%–93.9%); 12/12 blocks faster. KEEP.

11 external projects flagged. [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent/blob/b938355219d76359b5a86d3a5622ca0b523dcf6b/hermes_cli/gateway_chat.py#L13) (NOASSERTION) · [charmbracelet/crush](https://github.com/charmbracelet/crush/blob/61d70b178c1b39cb0509f4e260218c882b6bd90c/internal/cmd/run.go#L115) (NOASSERTION) · [google-gemini/gemini-cli](https://github.com/google-gemini/gemini-cli/blob/84cf74b131c2fce9c57d6f7aa7fff2602149b146/packages/cli/src/nonInteractiveCli.ts#L59) (Apache-2.0) · [vllm-project/vllm](https://github.com/vllm-project/vllm/blob/3b733a57331029e66e2de6255e9164484dd0213c/rust/src/cmd/src/main.rs#L184) (Apache-2.0) · [earendil-works/pi](https://github.com/earendil-works/pi/blob/dadd95045c6902b9c05c4f19a0e35bd7c788c553/packages/coding-agent/src/modes/rpc/rpc-mode.ts#L55) (MIT) · [gufo-org/gufo](https://github.com/gufo-org/gufo/blob/40100d6842b533359395a46af2e49e0431eab890/src/cli/main.cpp#L153) (MIT)

## connect — phase only

Target: `hermes_cli/gateway_connection.py + gateway_client.py`. Only for an already warm multi-query host. A: reopen; B: retain one connection while rechecking owner and capabilities per request.

Measure: per-query attach + close ms, then burst wall and retained RSS. Veto: Stale epoch, reconnect duplication, cross-profile event, unbounded idle state or fallback on wrong owner.

runtime.describe only: reopen 5.08 → retain 2.16 ms median. Paired median saved 3.10 ms. Mean paired reduction 47.1% (95% bootstrap 24.4%–63.1%); 11/12 blocks faster. KEEP.

13 external projects flagged. [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent/blob/b938355219d76359b5a86d3a5622ca0b523dcf6b/hermes_cli/gateway_client.py#L53) (NOASSERTION) · [encode/httpx](https://github.com/encode/httpx/blob/e347fb5e93b91f7cf63a575f595f33db8d90fe20/httpx/_transports/default.py#L156) (BSD-3-Clause) · [harehare/mq](https://github.com/harehare/mq/blob/6b5e260531a348392e504edcf86495d4768038c5/crates/mq-crawler/src/http_client.rs#L276) (MIT) · [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk/blob/8472c8a24364fe3015cae5948de5f58904edd708/src/mcp/server/streamable_http.py#L174) (MIT) · [nexu-io/opengame](https://github.com/nexu-io/opengame/blob/08a122c1031c78bc086af21f37a42c68ccd286d8/src/mcp/http-transport.ts#L274) (Apache-2.0) · [nexu-io/opentv](https://github.com/nexu-io/opentv/blob/c861434924fcbcf5a72312db46f601aba7d7993f/web/src/api/client.ts#L984) (Apache-2.0)

## index — inspect

Target: `tools/builtin/files/tool.py`. Use metadata to prioritize traversal of repeated workspace queries; keep the authoritative walker and exact result ordering. Include cold, churn and overflow.

Measure: cold and repeated complete-search wall ms, background CPU and bytes. Veto: Ignored paths, symlinks, hidden files, rename, overflow or concurrent edit diverge from uncached results.

13 external projects flagged. [Aider-AI/aider](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/repomap.py#L19) (Apache-2.0) · [BurntSushi/ripgrep](https://github.com/BurntSushi/ripgrep/blob/3e85c6c148fdce38a99ceeb9d2780dc7b03b4a4f/crates/ignore/src/walk.rs#L575) (Unlicense) · [alookai/alook](https://github.com/alookai/alook/blob/b564f5b710cc4a2279adfd6e7de64c8c43d2b850/src/web/src/lib/community/ws/invalidation-projections.ts#L54) (Apache-2.0) · [astral-sh/ruff](https://github.com/astral-sh/ruff/blob/dd7fb608115dff99b62ca625cb9b3bdcdf08c717/crates/ty_project/src/watch/watcher.rs#L6) (MIT) · [lemonade-sdk/lemonade](https://github.com/lemonade-sdk/lemonade/blob/fe25082ed283efcf2a077c6e4cdef12d17ef6872/src/cpp/server/directory_watcher.cpp#L50) (Apache-2.0)

## parallel — inspect

Target: `agent/tool_call_batches.py + agent/tool_executor.py`. Compare current scheduler with bounded contiguous independent reads before the first barrier; include read/write/read and repeated subagent cases.

Measure: matched multi-read critical path ms and p95 wait. Veto: Read crossing a mutation, changed authorization count, callback order, failure handling or uncancelled work.

18 external projects flagged. [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent/blob/b938355219d76359b5a86d3a5622ca0b523dcf6b/agent/tool_executor.py#L52) (NOASSERTION) · [alookai/alook](https://github.com/alookai/alook/blob/b564f5b710cc4a2279adfd6e7de64c8c43d2b850/src/api/src/services/message-dispatcher.ts#L346) (Apache-2.0) · [earendil-works/pi](https://github.com/earendil-works/pi/blob/dadd95045c6902b9c05c4f19a0e35bd7c788c553/packages/agent/src/agent-loop.ts#L646) (MIT) · [openai/codex](https://github.com/openai/codex/blob/9f76ef5111db0a0640e2867ea148c83816ddc3f2/codex-rs/core/src/tools/parallel.rs#L59) (Apache-2.0) · [vercel-labs/fx](https://github.com/vercel-labs/fx/blob/9b1aa2a96c379e8d9a5776d303a582373bf052d6/src/core/agent/runtime/parallel_execution.zig#L40) (Apache-2.0) · [astral-sh/ruff](https://github.com/astral-sh/ruff/blob/dd7fb608115dff99b62ca625cb9b3bdcdf08c717/crates/ty_project/src/parallel.rs#L5) (MIT)

## events — inspect

Target: `hermes_cli/gateway_client.py + gateway/session_events.py`. Measure queue depth and slow-consumer lag. Batch internal wakeups only, not external events; compare bounded queues at fixed load.

Measure: p95 delivery lag ms, peak RSS and first event. Veto: Lost, duplicated or reordered event, broken gap signal, orphan RPC or stalled cancellation.

9 external projects flagged. [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent/blob/b938355219d76359b5a86d3a5622ca0b523dcf6b/hermes_cli/gateway_client.py#L190) (NOASSERTION) · [nexu-io/opengame](https://github.com/nexu-io/opengame/blob/08a122c1031c78bc086af21f37a42c68ccd286d8/src/infra/queues.ts#L542) (Apache-2.0) · [gufo-org/gufo](https://github.com/gufo-org/gufo/blob/40100d6842b533359395a46af2e49e0431eab890/src/runtime/cache/streaming.cpp#L891) (MIT) · [zed-industries/zed](https://github.com/zed-industries/zed/blob/424843ec7fd80495be12ed3d7daaa4f4dbc4dacf/crates/dap/src/transport.rs#L125) (NOASSERTION) · [aaif-goose/goose](https://github.com/aaif-goose/goose/blob/d7dcf763dfddd8e2fe123320fcee593c555406e6/crates/oi-kit-agent/src/mcp/client.rs#L174) (Apache-2.0) · [earendil-works/pi](https://github.com/earendil-works/pi/blob/dadd95045c6902b9c05c4f19a0e35bd7c788c553/packages/coding-agent/src/modes/rpc/rpc-mode.ts#L25) (MIT)

## prefix — inspect

Target: `agent/prompt_cache_boundary.py`. Measure stable-prefix byte churn across resumed requests; test deterministic serialization only inside an existing cache segment, with no priming calls.

Measure: provider-reported cache reads, billable input, first token ms. Veto: Prompt drift, stale instructions, added requests, vendor fallback or cross-tenant cache scope.

6 external projects flagged. [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent/blob/b938355219d76359b5a86d3a5622ca0b523dcf6b/agent/prompt_cache_clock.py#L15) (NOASSERTION) · [earendil-works/pi](https://github.com/earendil-works/pi/blob/dadd95045c6902b9c05c4f19a0e35bd7c788c553/packages/ai/src/cache-warming.ts#L31) (MIT) · [sgl-project/sglang](https://github.com/sgl-project/sglang/blob/864da97180a52632482515ffcb221c480c454196/python/sglang/srt/mem_cache/radix_cache.py#L39) (Apache-2.0) · [vllm-project/vllm](https://github.com/vllm-project/vllm/blob/3b733a57331029e66e2de6255e9164484dd0213c/vllm/v1/core/kv_cache_manager.py#L36) (Apache-2.0) · [Aider-AI/aider](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py#L115) (Apache-2.0) · [openai/codex](https://github.com/openai/codex/blob/9f76ef5111db0a0640e2867ea148c83816ddc3f2/codex-rs/core/src/client.rs#L381) (Apache-2.0)

## shell — inspect

Target: `tools/terminal_tool.py`. Profile repeated shell startup first. Test reuse of immutable launch metadata only, never rendered secrets or session state.

Measure: cold and repeated harmless command wall ms. Veto: Cwd, environment, approval, rc-file change, backend, isolation, exit or signal mismatch.

2 external projects flagged. [openai/codex](https://github.com/openai/codex/blob/9f76ef5111db0a0640e2867ea148c83816ddc3f2/codex-rs/core/src/shell_snapshot.rs#L30) (Apache-2.0) · [vercel-labs/fx](https://github.com/vercel-labs/fx/blob/9b1aa2a96c379e8d9a5776d303a582373bf052d6/src/core/terminal/shell_snapshot.zig#L366) (Apache-2.0)

## catalog — hold JSON variant

Target: `tools/deferral.py + agent/tool_snapshot.py`. Cache only schema serialization within one immutable catalog generation; invalidate on plugin, toolset, permission and provider change. Never remove tools.

Measure: serialization CPU ms, wire bytes and first useful output. Veto: Any schema byte, order, authorization, deferred lookup or newly installed tool differs.

Fixed-mode Responses projection only (14 schemas): stock 2.62 → warm one-entry JSON cache 43.37 µs per call; 0/12 blocks faster. reject JSON cache. This screens one implementation, not the broader recipe or the original Qwen Code cache.

6 external projects flagged. [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent/blob/b938355219d76359b5a86d3a5622ca0b523dcf6b/agent/tool_snapshot.py#L87) (NOASSERTION) · [abacusai/abacusai-bot](https://github.com/abacusai/abacusai-bot/blob/07510d07764c8555f0ba1bd8c9866b68af52060e/packages/agent/src/mcp/tool-search.ts#L20) (MIT) · [vercel-labs/fx](https://github.com/vercel-labs/fx/blob/9b1aa2a96c379e8d9a5776d303a582373bf052d6/src/core/mcp/selected_schema.zig#L35) (Apache-2.0) · [redhat-developer/yaml-language-server](https://github.com/redhat-developer/yaml-language-server/blob/0f2d3641df109657286f2b74ed1a79455ddf8baf/src/languageservice/services/yamlSchemaService.ts#L258) (MIT) · [QwenLM/qwen-code](https://github.com/QwenLM/qwen-code/blob/ceedddaaa4d65ed680a5dd21b4416e813de09875/packages/core/src/core/client.ts#L165) (Apache-2.0) · [openai/codex](https://github.com/openai/codex/blob/9f76ef5111db0a0640e2867ea148c83816ddc3f2/codex-rs/core/src/tools/parallel.rs#L890) (Apache-2.0)

## Recent leads beyond the recipes

Review diffs manually. Subject tags are not claims about implementations or performance. Full URLs, authors when available, licenses and changes in queue.json.

- [sgl-project/sglang](https://github.com/sgl-project/sglang/commit/864da97180a52632482515ffcb221c480c454196) — 2026-12-21 — caching, optimize, perf, prefetch
- [anomalyco/opencode](https://github.com/anomalyco/opencode/commit/fe33a4c98e4a14214468a539be29f4b62311c67e) — 2026-12-21 — perf
- [anomalyco/opencode](https://github.com/anomalyco/opencode/commit/8c4e95175cbc8ee236c09b2d0d183bebe68927af) — 2026-12-21 — perf
- [anomalyco/opencode](https://github.com/anomalyco/opencode/commit/995880a7bc5af1d4e914173521ebb4d8f35f5090) — 2026-12-21 — perf
- [anomalyco/opencode](https://github.com/anomalyco/opencode/commit/24167fc34d2709b542ecb4ec90eca48c966aefb7) — 2026-12-21 — perf
- [vllm-project/vllm](https://github.com/vllm-project/vllm/commit/586d380f9bef229b3f4dd753dcba6507c077547b) — 2026-12-21 — perf
- [anomalyco/opencode](https://github.com/anomalyco/opencode/commit/3e2930a30510d5365d718434216b24654dd58f23) — 2026-12-21 — perf
- [anomalyco/opencode](https://github.com/anomalyco/opencode/commit/a45a8403ebe4cf8f788a2f579bf43e2d50037a80) — 2026-12-21 — perf
- [anomalyco/opencode](https://github.com/anomalyco/opencode/commit/88784aa93ad67f31ae7120681340dc808ee42698) — 2026-12-21 — perf
- [pyrefly-org/pyrefly](https://github.com/pyrefly-org/pyrefly/commit/98dd1402b30cc60f7e6c906bfd9219b073bbb789) — 2026-12-21 — faster
- [jesdga95/basalt](https://github.com/jesdga95/basalt/commit/1779e79226e9e09c7b28bb34fd901cedfbc65d5c) — 2026-12-21 — reuse
- [jesdga95/basalt](https://github.com/jesdga95/basalt/commit/2abd933dc2e5b78a2d9e5b32303a33d295591571) — 2026-12-21 — pool
