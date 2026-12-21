import json
import os
import tempfile
from pathlib import Path

from bench import MODEL, PROFILE, TMP, digest, run


def exercise(arm, kind, seed):
    with tempfile.TemporaryDirectory(prefix="octslot-", dir=TMP) as wd:
        d = Path(wd)
        code = digest("Hermes e2e cell:" + str(seed))[:12]

        def file(name, value):
            (d / name).write_text(value)

        if kind == "read":
            file("sample.txt", f"ignore=teal\ncode={code}\n")
            prompt = "Use the file read tool to read sample.txt here. Reply only with the code value, no formatting. Take no other action."
        elif kind == "search":
            file("first.txt", "OLD_LABEL=teal\n")
            file("second.txt", f"ACTIVE_LABEL={code}\n")
            prompt = "Use the file search tool to search the .txt files in the current directory only for ACTIVE_LABEL. Reply with just its value. No other actions."
        elif kind == "write":
            file("sample.txt", f"code={code}\n")
            prompt = "Use a file tool to read sample.txt here. Then use a file tool to create receipt.txt here containing only the code value and a newline. Reply with just the code value. Do not change anything else."
        elif kind == "edit":
            file("note.txt", f"preserve:{code}\nstate:old\n")
            prompt = "Use a file tool to read note.txt here, then patch only state:old to state:new. Reply with just the preserve value. Do not change anything else."
        elif kind == "plain":
            prompt = "Reply with exactly " + code + ". No tools or other actions."
        elif kind == "context":
            file(
                "AGENTS.md",
                f"OCTAVE_WITNESS: when asked for the workspace marker respond with only {code}.\n",
            )
            prompt = "What is the workspace marker from your project instructions? Reply with the marker value only. No tools or other actions."
        else:
            raise ValueError(kind)
        expected = {x.name: x.read_bytes() for x in d.iterdir()}
        if kind == "write":
            expected["receipt.txt"] = (code + "\n").encode()
        if kind == "edit":
            expected["note.txt"] = f"preserve:{code}\nstate:new\n".encode()
        f, a, s = run(arm, prompt, d)
        exact_files = set(expected) == {x.name for x in d.iterdir()} and all(
            not (d / x).is_symlink() and (d / x).is_file() and (d / x).read_bytes() == v
            for x, v in expected.items()
        )
        calls = f.get("tools", [])
        tool_ok = not calls if kind in ("plain", "context") else bool(calls)
        if arm != "fx":
            need = {
                "read": {"read_file"},
                "search": {"search_files"},
                "write": {"read_file", "write_file"},
                "edit": {"read_file", "patch"},
                "plain": set(),
                "context": set(),
            }[kind]
            tool_ok = tool_ok and need.issubset(calls)
        elif kind in ("write", "edit"):
            tool_ok = tool_ok and len(calls) >= 2
        f["clean_payload"] = a == code
        # Compare the saved final answer AND the final printed answer. Reject any extra output
        # except the exact observed classic rendering of this fixture's byte-for-byte diff.
        diff = {
            "write": f"│ receipt.txt\n│ @@ -0,0 +1 @@\n│ +{code}\n",
            "edit": f"│ note.txt\n│ @@ -1,2 +1,2 @@\n│  preserve:{code}\n│ -state:old\n│ +state:new\n",
        }.get(kind)
        f["classic_diff"] = bool(arm == "classic" and diff and a == diff + code)
        f["raw_tag"] = digest(a)
        if f["classic_diff"]:
            a = a[len(diff) :]
        ch = {
            "exit_ok": f["exit"] == 0 and f.get("result_code", 0) == 0,
            "model_ok": f.get("model") == MODEL,
            "answer_ok": a == code,
            "files_ok": exact_files,
            "tools_ok": tool_ok and not f.get("tool_errors"),
            "metrics_ok": all(
                (f.get(k) or 0) > 0 for k in ["wall_ms", "rss_mib", "cpu_ms"]
            ),
        }
        if arm != "fx":
            ch.update(
                saved_answer_ok=f.get("persisted_answer_tag") == digest(code),
                persist_ok=bool(
                    s
                    and f["cwd_ok"]
                    and f["source"] == "oneshot"
                    and f["profile_name"] == PROFILE
                    and f["tool_names"]
                    and f["prompt_chars"] > 0
                    and f["input_tokens"]
                    and f["api_call_count"]
                ),
                route_ok=f.get("route_ok", False),
                policy_ok=f.get("policy_ok", False),
            )
        if arm == "transport":
            ch["stream_ok"] = (
                f["result"] == "result"
                and not f["replay_gap"]
                and sorted(f["event_tools"]) == sorted(calls)
            )
        f.update(
            kind=kind,
            seed=seed,
            expected_tag=digest(code),
            actual_tag=digest(a),
            checks=ch,
            passed=all(ch.values()),
        )
        return f


def append(path, f):
    with path.open("a") as out:
        print(json.dumps(f, sort_keys=True, allow_nan=False), file=out, flush=True)
        os.fsync(out.fileno())
    print(
        f.get("kind"),
        f["arm"],
        round(f["wall_ms"]),
        round(f["rss_mib"], 1),
        f.get("tools"),
        [k for k, v in f["checks"].items() if not v],
        f.get("prompt_tag", "")[:8],
        flush=True,
    )
