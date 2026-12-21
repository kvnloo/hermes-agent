"""Cross-client continuity, flag refusal, and isolated patch proof. No edits to the installed CLI."""

import json
import sys
import tempfile
import uuid
from pathlib import Path

import bench
from trials import exercise


def continuity(first, second):
    with tempfile.TemporaryDirectory(prefix="octresume-", dir=bench.TMP) as wd:
        d = Path(wd)
        marker = uuid.uuid4().hex[:12]
        fixture = d / "sample.txt"
        fixture.write_text("code=" + marker + "\n")
        a, ans, sid = bench.run(
            first,
            "Read sample.txt here with the file read tool. Reply only with the code value, no formatting. No other actions.",
            d,
        )
        assert (
            sid
            and a["exit"] == 0
            and ans == marker
            and "read_file" in a["tools"]
            and a["route_ok"]
        )
        fixture.write_text("code=changed\n")
        b, answer, sid2 = bench.run(
            second,
            "Reply only with the code value from your last answer in this conversation. No tools or other actions.",
            d,
            resume=sid,
        )
        checks = dict(
            exit_ok=b["exit"] == 0,
            exact_value=answer == marker,
            same_session=sid2 == sid,
            saved=b.get("persisted_answer_tag") == bench.digest(marker),
            cwd=b.get("cwd_ok"),
            profile=b.get("profile_name") == a["profile_name"] == bench.PROFILE,
            same_route=b.get("route_ok"),
            tools_pinned=a["tool_names"] == b.get("tool_names"),
            no_new_tools=a["tools"] == b.get("tools"),
            client_ok=b.get("result_code", 0) == 0 and not b.get("replay_gap"),
        )
        return dict(
            probe=first + "->" + second, checks=checks, passed=all(checks.values())
        )


def budget(arm):
    orig = bench.cmd

    def with_budget(*args, **kw):
        cmd = orig(*args, **kw)
        idx = cmd.index("-q")
        return cmd[:idx] + ["--run-budget", "45"] + cmd[idx:]

    try:
        bench.cmd = with_budget
        with tempfile.TemporaryDirectory(prefix="octbudget-", dir=bench.TMP) as wd:
            marker = uuid.uuid4().hex[:12]
            f, a, s = bench.run(
                arm, "Reply exactly " + marker + ". No other actions.", Path(wd)
            )
            return dict(
                probe=arm + " budget",
                exit=f["exit"],
                answer_ok=a == marker,
                session_created=bool(s),
                passed=(
                    f["exit"] == 0 and a == marker and f.get("route_ok")
                    if arm == "classic"
                    else f["exit"] == 2 and not s
                ),
            )
    finally:
        bench.cmd = orig


def patched(src):
    with tempfile.TemporaryDirectory(prefix="octpatch-", dir=bench.TMP) as wd:
        original = bench.HERMES
        launcher = Path(wd) / "hermes"
        proof = Path(wd) / "origin"
        mod = src / "hermes_cli"
        prelude = f"""import hermes_cli, atexit
hermes_cli.__path__.insert(0, {json.dumps(str(mod))})
def verify_origin():
    module = sys.modules.get("hermes_cli.gateway_agent")
    if module is not None:
        with open({json.dumps(str(proof))}, "a") as f:
            print(module.__file__, file=f)
atexit.register(verify_origin)
"""
        script = original.read_text()
        token = "from hermes_cli.main import main"
        assert script.count(token) == 1
        launcher.write_text(script.replace(token, prelude + token))
        launcher.chmod(0o700)
        try:
            bench.HERMES = launcher
            for i, kind in enumerate(["write", "edit"]):
                proof.write_text("")
                r = exercise("classic", kind, -4350 - i)
                origin = proof.read_text().splitlines() == [
                    str(mod / "gateway_agent.py")
                ]
                yield dict(
                    probe="patched quiet " + kind,
                    checks=r["checks"],
                    tools=r.get("tools"),
                    isolated_origin=origin,
                    clean=r["clean_payload"],
                    passed=bool(r["passed"] and r["clean_payload"] and origin),
                )
        finally:
            bench.HERMES = original


if __name__ == "__main__":
    bench.require_live()

    def record(r):
        print(json.dumps(r), flush=True)
        if not r["passed"]:
            raise SystemExit(2)

    if sys.argv[1] == "patch":
        for r in patched(Path(sys.argv[2]).resolve()):
            record(r)
    elif sys.argv[1] == "resume":
        for a, b in [("classic", "transport"), ("transport", "classic")]:
            record(continuity(a, b))
    elif sys.argv[1] == "budget":
        for a in ("transport", "classic"):
            record(budget(a))
    elif sys.argv[1] == "context":
        for arm in ("classic", "transport"):
            f = exercise(arm, "context", -47)
            record({"arm": arm, "checks": f["checks"], "passed": f["passed"]})
    else:
        raise ValueError(sys.argv[1])
