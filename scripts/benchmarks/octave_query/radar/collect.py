"""Bounded read-only GitHub collector. Cache public blobs by object ID, never import them."""

import argparse
import base64
import concurrent.futures as cf
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlencode

HERMES = "NousResearch/hermes-agent"
FX = "vercel-labs/fx"
SEEDS = [
    HERMES,
    FX,
    "openai/codex",
    "anomalyco/opencode",
    "google-gemini/gemini-cli",
    "earendil-works/pi",
    "block/goose",
    "charmbracelet/crush",
    "Aider-AI/aider",
    "cline/cline",
    "QwenLM/qwen-code",
    "zed-industries/zed",
    "astral-sh/ruff",
    "facebook/watchman",
    "BurntSushi/ripgrep",
    "vllm-project/vllm",
    "sgl-project/sglang",
    "modelcontextprotocol/python-sdk",
    "encode/httpx",
    "tokio-rs/axum",
]
QUERIES = [
    "topic:coding-agent stars:>250",
    '"coding agent" in:description stars:>75',
    "topic:llm-inference stars:>500",
    "topic:language-server stars:>500",
]
PIN = {
    HERMES: [
        "hermes_cli/main.py",
        "hermes_cli/gateway_client.py",
        "hermes_cli/gateway_connection.py",
        "hermes_cli/gateway_chat.py",
        "agent/tool_call_batches.py",
        "agent/tool_executor.py",
        "tools/deferral.py",
        "agent/tool_snapshot.py",
        "agent/prompt_cache_boundary.py",
        "gateway/session_events.py",
        "hermes_cli/_startup_fast.py",
        "agent/prompt_cache_clock.py",
    ],
    FX: [
        "src/core/shared/http_pool.zig",
        "src/core/cli/cli_ask.zig",
        "src/core/agent/runtime/cache_warming.zig",
        "src/core/agent/runtime/parallel_execution.zig",
        "src/core/mcp/catalog_freshness.zig",
        "src/core/terminal/shell_snapshot.zig",
        "src/core/tooling/toolbox.zig",
        "src/core/workspace/file_index.zig",
        "src/core/mcp/selected_schema.zig",
        "src/core/session/session_store.zig",
        "src/core/cli/cli_surface.zig",
        "src/main.zig",
    ],
    "openai/codex": [
        "codex-rs/core/src/client.rs",
        "codex-rs/core/src/tools/parallel.rs",
        "codex-rs/app-server/src/lib.rs",
    ],
    "anomalyco/opencode": [
        "packages/opencode/src/cli/cmd/run.ts",
        "packages/opencode/src/server/server.ts",
        "packages/opencode/src/session/prompt.ts",
    ],
    "google-gemini/gemini-cli": [
        "packages/core/src/core/coreToolScheduler.ts",
        "packages/core/src/core/client.ts",
        "packages/cli/src/nonInteractiveCli.ts",
    ],
    "earendil-works/pi": [
        "packages/coding-agent/src/modes/rpc/rpc-mode.ts",
        "packages/agent/src/agent-loop.ts",
    ],
    "modelcontextprotocol/python-sdk": [
        "src/mcp/client/streamable_http.py",
        "src/mcp/client/session.py",
    ],
    "encode/httpx": ["httpx/_client.py"],
    "tokio-rs/axum": ["axum/src/serve.rs", "axum/src/extract/ws.rs"],
    "Aider-AI/aider": ["aider/repomap.py", "aider/coders/base_coder.py"],
    "BurntSushi/ripgrep": ["crates/core/main.rs", "crates/ignore/src/walk.rs"],
    "sgl-project/sglang": ["python/sglang/srt/mem_cache/radix_cache.py"],
    "vllm-project/vllm": [
        "vllm/v1/core/kv_cache_manager.py",
        "vllm/v1/core/block_pool.py",
    ],
}
# (what to read, what counts as an implementation lead). Never score comments or docs.
RULES = {
    "thin": (
        r"app.server|rpc.mode|daemon|startup|non.?interactive|cmd/run|gateway.chat|cli.ask|main\.",
        r"runAskTurn\(|run_rpc|runRpc|connect_gateway|run_gateway_chat|runNonInteractive|Client::connect|connectToServer|connect_to_server|args\.attach|\.serve\(|startServer\(|runAsk\(|runPrompt\(|impl .*Server|stdio_server\(",
    ),
    "connect": (
        r"http.pool|connection.pool|websocket|gateway.client|transport|client\.|streamable.http",
        r"keep_?alive|[Cc]onnection[Pp]ool|http_pool|pool_max_idle|connect_gateway\(|reuse_connection|cached_connection|persistent_client|idle_timeout|pooled_client|\.acquireConnection\(",
    ),
    "parallel": (
        r"tool.scheduler|parallel|tool.executor|tool.call.batches|agent.loop|scheduler|dispatch",
        r"parallelReadOnlyPrefixLen|tool_supports_parallel|can_run_parallel|parallel_?(?:execution|tool|call|safe|batch)|supports_parallel|concurrency_limit|Semaphore\(|\.buffer_unordered\(|Promise\.all(?:Settled)?\(|ThreadPoolExecutor\(|join_all\(|asyncio\.gather\(|rayon::|walk_parallel\(",
    ),
    "prefix": (
        r"prefix.cach|prompt.cach|cache.warm|radix.cache|kv.cache|block.pool|cache.control|prompt\.",
        r"prefix_cach|find_longest_cache_hit|prompt_cache|cache_control|cache_breakpoint|match_prefix|prefixCache|cache_read_input|cache_warm|cachePoint|cachedContent|cache_key\s*=",
    ),
    "catalog": (
        r"schema|tool.snapshot|catalog|defer|toolbox|tool.registry|tool.search",
        r"selected_schema|renderBounded\(|entriesHash\(|defer(?:red)?_tool|defer_loading|tool_search|catalog_generation|tool_snapshot|schema_cache|advertised_names|\.listTools\(|loadToolSchema|deferredTools",
    ),
    "index": (
        r"file.index|repomap|file.watcher|file.search|walk\.|incremental|watcher|invalidation",
        r"FileIndex|WatchmanClient|notify::|inotify_|watchFile\(|\.watch\(|\.invalidate\(|tags_cache|tree_sitter|WalkBuilder::|ignore::Walk|incremental_update",
    ),
    "events": (
        r"session.events|queue|event.stream|backpressure|channel|gateway.client|transport|streaming",
        r"Queue\(maxsize|unsubscribeBackpressure|\.bounded\(|bounded_channel|backpressure|high_water_mark|highWaterMark|mpsc::channel|\.setMaxListeners\(|asyncio\.Queue\(|max_queue\s*=|\.drain\(\)|replay_gap",
    ),
    "shell": (
        r"shell.snapshot|shell.env|terminal.tool|shell.integration|shell.cache|command.environment",
        r"[sS]hell_?[sS]napshot|checkStartupFiles|markReplayFailed|startup_files|snapshot_path|shell_env_cache|approvalEpoch\(",
    ),
}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
OID = re.compile("[0-9a-f]{40}")
EXCLUDE = re.compile(
    r"(^|/)(tests?|__tests__|docs?|examples?|third.party|vendor|generated|dist|node_modules|fixtures?|benchmarks?|mocks?)/|(^|[._/-])(tests?|spec|mock|generated|snap)[._/-]|\.min\.",
    re.I,
)
LANG = re.compile(
    r"\.(py|rs|ts|tsx|go|zig|js|mjs|cc|cpp|java|kt|cs|c|swift|rb|ex|scala)$"
)
MAX_FILE = 650_000


def get(path):
    r = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", path],
        capture_output=True,
        timeout=30,
    )
    if r.returncode:
        status = re.search(rb"HTTP (\d{3})", r.stderr)
        raise OSError("http-" + (status.group(1).decode() if status else "error"))
    return json.loads(r.stdout)


def err(e):
    return (
        str(e) if re.fullmatch(r"http-([0-9]{3}|error)", str(e)) else type(e).__name__
    )


def valid(f):
    p = f["path"]
    return (
        f["type"] == "blob"
        and f["mode"] in ("100644", "100755")
        and OID.fullmatch(f["sha"])
        and 0 < f.get("size", 0) <= MAX_FILE
        and LANG.search(p)
        and not EXCLUDE.search(p)
        and len(p) < 300
        and re.fullmatch(r"[a-zA-Z0-9_./+-]+", p)
        and ".." not in p.split("/")
    )


def choose(repo, tree, count):
    files = {f["path"]: f for f in tree if valid(f)}
    picks = [p for p in PIN.get(repo, []) if p in files]
    groups = []
    for path_rx, _ in RULES.values():
        candidates = [p for p in files if re.search(path_rx, p, re.I)]
        groups.append(
            sorted(
                candidates,
                key=lambda p: (not re.search(path_rx, Path(p).name, re.I), len(p), p),
            )
        )
    for i in range(count):
        for group in groups:
            if len(group) > i and group[i] not in picks:
                picks.append(group[i])
    return [files[p] for p in picks[:count]]


def verified(data, f):
    header = ("blob %s\0" % len(data)).encode()
    if (
        len(data) != f["size"]
        or hashlib.sha1(header + data, usedforsecurity=False).hexdigest() != f["sha"]
    ):
        raise ValueError("wrong Git object")
    return data.decode("utf-8")


def blob(repo, f, cache):
    k = f["sha"]
    if not OID.fullmatch(k):
        raise ValueError("object id")
    slot = cache / k
    if slot.exists():
        return verified(slot.read_bytes(), f)
    item = get(f"repos/{repo}/git/blobs/{k}")
    if item["encoding"] != "base64":
        raise ValueError("blob encoding")
    data = base64.b64decode(item["content"])
    text = verified(data, f)
    with tempfile.NamedTemporaryFile(dir=cache, delete=False) as s:
        s.write(data)
    Path(s.name).replace(slot)
    return text


def detect(text):
    hits = {}
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if (
            not line
            or line.startswith(("#", "//", "*", "/*", '"', "'", "test "))
            or len(line) > 400
        ):
            continue
        for key, (_, rx) in RULES.items():
            if len(hits.get(key, [])) < 3 and re.search(rx, line, re.I):
                hits.setdefault(key, []).append(n)
    return hits


def scan(repo, count, cache):
    row = dict(repo=repo, files=[], errors=[], complete=False)
    try:
        meta = get("repos/" + repo)
        resolved = meta["full_name"]
        if meta["private"] or not NAME.fullmatch(resolved):
            raise ValueError("public only")
        repo = resolved
        row.update(
            repo=repo,
            license=(meta.get("license") or {}).get("spdx_id") or "UNKNOWN",
            archived=meta["archived"],
            fork=meta["fork"],
        )
        commits = get("repos/" + repo + "/commits?per_page=20")
        c = commits[0]
        row.update(head=c["sha"], date=c["commit"]["committer"]["date"], recent=[])
        if not OID.fullmatch(row["head"]):
            raise ValueError("head")
        for entry in commits:
            title = entry["commit"]["message"].split("\n")[0]
            tags = re.findall(
                r"\b(perf|latency|startup|reuse|pool|parallel|cache|caching|memory|lazy|batch|throughput|faster|optimize|prefetch)\b",
                title.lower(),
            )
            if tags:
                row["recent"].append(
                    dict(
                        tags=sorted(set(tags)),
                        sha=entry["sha"],
                        date=entry["commit"]["committer"]["date"],
                        author=(entry.get("author") or {}).get("login"),
                    )
                )
        tree = get(f"repos/{repo}/git/trees/{c['commit']['tree']['sha']}?recursive=1")
        row["truncated"] = tree["truncated"]
        picks = choose(repo, tree["tree"], count)
        for f in picks:
            try:
                text = blob(repo, f, cache)
                row["files"].append(
                    dict(
                        path=f["path"], oid=f["sha"], bytes=f["size"], hits=detect(text)
                    )
                )
            except Exception as exc:
                row["errors"].append([f["path"], err(exc)])
                if err(exc) in ("http-403", "http-429", "http-401"):
                    break
        row["complete"] = bool(picks) and not row["errors"] and not row["truncated"]
    except Exception as exc:
        row["errors"].append(["repo", err(exc)])
    return row


def discover(queries, extra, seeds):
    repos = {s.lower(): s for s in seeds}
    searches = []
    for q in queries:
        s = dict(query=q, added=[])
        searches.append(s)
        try:
            result = get(
                "search/repositories?"
                + urlencode(
                    dict(
                        q=q + " is:public archived:false fork:false",
                        sort="updated",
                        order="desc",
                        per_page=30,
                    )
                )
            )
            s["incomplete"] = result["incomplete_results"]
            for r in result["items"]:
                name = r["full_name"]
                if len(s["added"]) >= extra or len(repos) >= 60:
                    break
                if (r.get("license") or {}).get("spdx_id") in (
                    None,
                    "NOASSERTION",
                    "OTHER",
                ):
                    continue
                if (
                    NAME.fullmatch(name)
                    and name.lower() not in repos
                    and not r["private"]
                ):
                    repos[name.lower()] = name
                    s["added"].append(name)
        except Exception as exc:
            s["error"] = err(exc)
    return searches, list(repos.values())


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--cache", type=Path, required=True)
    p.add_argument(
        "--repo", action="append", default=[], help="owner/name; replaces seeds"
    )
    p.add_argument(
        "--search",
        action="append",
        default=[],
        help="public GitHub query; replaces defaults",
    )
    p.add_argument(
        "--extra",
        type=int,
        default=3,
        help="new projects per query; zero disables searches",
    )
    p.add_argument("--files", type=int, default=12)
    p.add_argument("--jobs", type=int, default=3)
    a = p.parse_args()
    if not (
        1 <= a.files <= 24
        and 1 <= a.jobs <= 4
        and 0 <= a.extra <= 10
        and len(a.repo) <= 60
        and len(a.search) <= 6
        and all(NAME.fullmatch(x) for x in a.repo)
    ):
        p.error(
            "check repo names or bounds: files 1..24, jobs 1..4, extra 0..10, <=60 repos, <=6 queries"
        )
    if a.output.exists():
        p.error("choose a fresh snapshot name")
    a.cache.mkdir(parents=True, exist_ok=True)
    start = datetime.now(timezone.utc).isoformat()
    queries, repos = discover(
        (a.search or QUERIES) if a.extra else [], a.extra, a.repo or SEEDS
    )
    with cf.ThreadPoolExecutor(a.jobs) as pool:
        rows = []
        for r in pool.map(lambda repo: scan(repo, a.files, a.cache), repos):
            rows.append(r)
            print(
                r["repo"],
                len(r["files"]),
                sum(len(x["hits"]) for x in r["files"]),
                r["errors"][:1],
                flush=True,
            )
    with a.output.open("x") as out:
        json.dump(
            dict(
                version=1,
                started=start,
                files_per_repo=a.files,
                searches=queries,
                repos=rows,
            ),
            out,
            indent=2,
            sort_keys=True,
        )
        out.write("\n")
    if not all(r["complete"] for r in rows) or any(
        q.get("error") or q.get("incomplete") for q in queries
    ):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
