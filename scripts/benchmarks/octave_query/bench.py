"""One process per slot, pre-existing profile gateway. Keep live receipts private."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent

MODEL = os.getenv("OCTAVE_MODEL", "gpt-6.2-sol")
PROFILE = os.getenv("OCTAVE_PROFILE", "")
DB = Path.home() / ".hermes/profiles" / PROFILE / "state.db"
HERMES = Path(
    os.getenv("OCTAVE_HERMES") or shutil.which("hermes") or "hermes"
).resolve()
FX = Path(os.getenv("OCTAVE_FX") or shutil.which("fx") or "fx").resolve()
TMP = Path(tempfile.gettempdir()).resolve()
MARKERS = tuple(
    m.strip() for m in os.getenv("OCTAVE_MARKERS", "").split("|") if m.strip()
)


def require_live():
    if os.getenv("OCTAVE_LIVE") != "1" or sys.platform != "darwin" or not __debug__:
        raise SystemExit(
            "Requires explicit OCTAVE_LIVE=1, macOS and assertions enabled"
        )
    if (
        not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]*", PROFILE)
        or not DB.is_file()
        or not MARKERS
    ):
        raise SystemExit(
            "Set OCTAVE_PROFILE and OCTAVE_MARKERS for a configured, disposable test profile"
        )
    if not HERMES.is_file():
        raise SystemExit("Set OCTAVE_HERMES to the tested launcher")


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def cmd(arm, prompt, resume=None):
    if arm == "fx":
        assert not resume
        return [
            str(FX),
            "ask",
            "--provider",
            "codex",
            "--model",
            MODEL,
            "--effort",
            "low",
            "--no-fast",
            "--no-ultrafast",
            "--json",
            "--no-save",
            "--",
            prompt,
        ]
    assert arm in ("classic", "transport")
    route = (
        ["--resume", resume]
        if resume
        else [
            "--provider",
            "openai-codex",
            "-m",
            MODEL,
            "--reasoning",
            "low",
            "--max-turns",
            "6",
        ]
    )
    return [
        str(HERMES),
        "--profile",
        PROFILE,
        "chat",
        "--cli",
        "--oneshot",
        "-Q",
        *route,
        *(["--format", "stream-json"] if arm == "transport" else []),
        "-q",
        prompt,
    ]


def metadata(sid, cwd):
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=3) as db:
        db.row_factory = sqlite3.Row
        r = db.execute(
            "SELECT id,model,billing_provider,source,input_tokens,output_tokens,cache_read_tokens,tool_call_count,tool_names,system_prompt,system_prompt_hash,model_config,cwd,api_call_count,runtime_revision,profile_name FROM sessions WHERE id=?"
            if sid
            else "SELECT id,model,billing_provider,source,input_tokens,output_tokens,cache_read_tokens,tool_call_count,tool_names,system_prompt,system_prompt_hash,model_config,cwd,api_call_count,runtime_revision,profile_name FROM sessions WHERE cwd=? ORDER BY started_at DESC LIMIT 1",
            (sid or str(cwd),),
        ).fetchone()
        if not r:
            return {}, None
        f = dict(r)
        sid = f.pop("id")
        ph = f.pop("system_prompt_hash")
        ctx = (
            f.pop("system_prompt")
            or db.execute(
                "SELECT prompt FROM system_prompts WHERE hash=?", (ph,)
            ).fetchone()[0]
        )
        f["prompt_chars"] = len(ctx)
        f["cwd_ok"] = f.pop("cwd") == str(cwd.resolve())
        f["prompt_tag"] = digest(
            ctx.replace(str(cwd.resolve()), "<slot>").replace(str(cwd), "<slot>")
        )
        rt = json.loads(f.pop("model_config"))["gateway_runtime"]
        f["route_ok"] = (
            rt["provider"] == "openai-codex"
            and rt["model"] == MODEL
            and rt["fallback_active"] is False
        )
        f["tools"] = [
            x[0]
            for x in db.execute(
                "SELECT tool_name FROM messages WHERE session_id=? AND role='tool' ORDER BY id",
                (sid,),
            )
        ]
        f["policy_ok"] = bool(MARKERS) and all(m in ctx for m in MARKERS)
        last = db.execute(
            "SELECT content FROM messages WHERE session_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        f["persisted_answer_tag"] = digest((last[0] or "").strip()) if last else None
        return f, sid


def parse_stream(stdout):
    logs = [json.loads(x) for x in stdout.splitlines() if x.strip()]
    if (
        not logs
        or not all(isinstance(item, dict) for item in logs)
        or logs[-1].get("type") != "result"
        or sum(item.get("type") == "result" for item in logs) != 1
    ):
        raise ValueError("expected one terminal result")
    return logs, logs[-1]


def run(arm, prompt, cwd, resume=None):
    require_live()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            ("OCTAVE_", "HERMES_", "TELEGRAM_", "OPENAI_", "ANTHROPIC_")
        )
    }
    env.update(PWD=str(cwd), TMPDIR=str(TMP), NO_COLOR="1")
    args = cmd(arm, prompt, resume)
    t = time.perf_counter_ns()
    p = subprocess.run(
        ["/usr/bin/time", "-l", *args],
        check=False,  # Exit status is a measured outcome, including option refusals.
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=65,
    )
    wall = (time.perf_counter_ns() - t) / 1e6
    rss = re.search(r"(\d+)\s+maximum resident set size", p.stderr)
    cpu = re.search(r"(\d+\.\d+) user\s+(\d+\.\d+) sys", p.stderr)
    f = dict(
        arm=arm,
        exit=p.returncode,
        wall_ms=wall,
        cpu_ms=round((float(cpu[1]) + float(cpu[2])) * 1000) if cpu else None,
        rss_mib=int(rss[1]) / 2**20 if rss else None,
    )
    answer = ""
    sid = None
    if arm == "fx":
        rec = json.loads(p.stdout) if p.stdout.strip().startswith("{") else {}
        answer = rec.get("final_output", rec.get("output", ""))
        f.update(
            model=rec.get("model"),
            usage=rec.get("usage"),
            tools=[t["name"] for t in rec.get("tool_calls", [])],
            tool_errors=[
                t["name"]
                for t in rec.get("tool_calls", [])
                if t.get("status") != "success"
            ],
            result_code=rec.get("exit_code"),
        )
    else:
        if arm == "transport":
            logs, last = parse_stream(p.stdout)
            f.update(
                result=last.get("type"),
                result_code=last.get("exit_code"),
                replay_gap=last.get("replay_gap", False),
                event_tools=[i.get("name") for i in logs if i["type"] == "tool_use"],
                tool_errors=[
                    i.get("name")
                    for i in logs
                    if i["type"] == "tool_result" and i.get("is_error")
                ],
                duration_ms=last.get("duration_ms"),
            )
            answer = last.get("text", "")
            sid = last.get("session_id")
        else:
            answer = p.stdout.strip()
            m = re.search(r"session_id:\s*([\w-]+)", p.stderr + "\n" + p.stdout)
            sid = m[1] if m else None
        m, sid = metadata(sid, cwd)
        f.update(m)
        if sid:
            f["session_tag"] = digest(sid)[:16]
    return f, answer.strip(), sid
