"""Where required checks come from when GitHub has no rules for a repo.

Private repos on a free plan get a 403 "Upgrade to GitHub Pro" for rulesets and have no
branch protection. The gate then reads `.github/required-checks.txt` at the base branch,
or, without it, requires every latest check run on the exact head to be green.
"""
import base64
import json
import sys

import pytest

from hermes_cli import kanban_pr_acceptance as acc

HEAD, TIP, OLD_BASE = "a" * 40, "c" * 40, "d" * 40
PR = "https://github.com/kvnloo/home/pull/129"
PLAN_403 = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"


class FakeGitHub:
    """Answers the gate's `gh api` calls for one PR; records what was read."""

    def __init__(self, *, rules="plan-403", file=None, runs=(), pr_files=()):
        self.rules, self.file, self.runs, self.pr_files = rules, file, list(runs), list(pr_files)
        self.reads = []

    def __call__(self, _gh, endpoint, *, query=None, paginate=False, profile_home=None):
        self.reads.append(endpoint)
        if endpoint == "graphql":
            return {"data": {"repository": {"pullRequest": {
                "headRefOid": HEAD, "baseRefName": "main", "baseRefOid": OLD_BASE, "state": "OPEN",
                "files": {"totalCount": len(self.pr_files), "nodes": [{"path": p} for p in self.pr_files]},
                "baseRef": {"target": {"oid": TIP}, "branchProtectionRule": None}}}}}
        if "/rules/branches/" in endpoint:
            if self.rules == "plan-403":
                raise acc._RulesUnavailable(endpoint)
            return [self.rules]
        if "/contents/" in endpoint:
            if self.file is None:
                raise acc._GateAuthError("HTTP 404 on contents", status=404)
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(self.file.encode()).decode()}
        if "/check-runs" in endpoint:
            return [{"total_count": len(self.runs), "check_runs": self.runs}]
        if "/statuses" in endpoint:
            return [[]]
        if "/pulls/" in endpoint:
            return {"head": {"sha": HEAD}, "base": {"ref": "main"}, "state": "open"}
        raise AssertionError(endpoint)


def run(name, conclusion="success", app=15368, rid=None):
    return {"id": rid or abs(hash(name)) % 10**6, "name": name, "head_sha": HEAD, "app": {"id": app},
            "status": "completed", "conclusion": conclusion, "html_url": f"https://x/{name}"}


@pytest.fixture
def github(monkeypatch):
    monkeypatch.setattr(acc, "_resolve_gh", lambda: "/test/bin/gh")

    def install(**kw):
        fake = FakeGitHub(**kw)
        monkeypatch.setattr(acc, "_api", fake)
        return fake
    return install


@pytest.mark.platforms("posix")
def test_plan_limit_403_from_gh_is_rules_unavailable_not_auth(tmp_path):
    shim = tmp_path / "gh"
    shim.write_text(f"#!{sys.executable}\nimport sys\nprint('{{}}')\n"
                    f"sys.stderr.write({PLAN_403!r})\nsys.exit(1)\n")
    shim.chmod(0o755)
    with pytest.raises(acc._RulesUnavailable):
        acc._api(str(shim), "repos/kvnloo/home/rules/branches/main")
    # Any other 403 is still an identity problem.
    shim.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('gh: Resource not accessible (HTTP 403)')\nsys.exit(1)\n")
    with pytest.raises(acc._GateAuthError):
        acc._api(str(shim), "repos/kvnloo/home/rules/branches/main")


def test_plan_403_with_repo_file_requires_exactly_the_declared_checks(github):
    fake = github(file="# required on main\nskill-lint\n\n", runs=[run("skill-lint"), run("optional", "failure")])
    receipt = acc.collect_acceptance(PR, PR)
    assert receipt["ok"] and receipt["classification"] == "success"
    assert receipt["required_source"] == "repo-file" and receipt["required_ref"] == TIP
    assert receipt["required"] == [{"context": "skill-lint", "app_id": None}]
    assert f"repos/kvnloo/home/contents/.github/required-checks.txt?ref={TIP}" in fake.reads


def test_repo_file_check_missing_on_head_fails(github):
    github(file="skill-lint\nunit\n", runs=[run("skill-lint")])
    receipt = acc.collect_acceptance(PR, PR)
    assert not receipt["ok"] and receipt["classification"] == "missing"
    assert receipt["required_source"] == "repo-file"


def test_pr_that_edits_the_file_is_judged_by_its_original_base(github):
    fake = github(file="skill-lint\n", runs=[run("skill-lint")], pr_files=[".github/required-checks.txt"])
    receipt = acc.collect_acceptance(PR, PR)
    assert receipt["required_ref"] == OLD_BASE
    assert any(r.endswith(f"?ref={OLD_BASE}") for r in fake.reads)


def test_plan_403_without_file_passes_when_every_check_run_is_green(github):
    github(file=None, runs=[run("skill-lint"), run("unit")])
    receipt = acc.collect_acceptance(PR, PR)
    assert receipt["ok"] and receipt["required_source"] == "all-green"
    assert {r["context"] for r in receipt["required"]} == {"skill-lint", "unit"}


def test_all_green_fallback_fails_on_one_red_run(github):
    github(file=None, runs=[run("skill-lint"), run("unit", "failure")])
    receipt = acc.collect_acceptance(PR, PR)
    assert not receipt["ok"] and receipt["classification"] == "failure"
    assert receipt["required_source"] == "all-green"


def test_all_green_fallback_needs_at_least_one_check_run(github):
    github(file=None, runs=[])
    receipt = acc.collect_acceptance(PR, PR)
    assert not receipt["ok"] and receipt["classification"] == "missing"
    assert "at least one check run" in receipt["detail"]


def test_server_rules_still_win_when_github_has_them(github):
    rules = [{"type": "required_status_checks",
              "parameters": {"required_status_checks": [{"context": "ci", "integration_id": 15368}]}}]
    fake = github(rules=rules, file="skill-lint\n", runs=[run("ci")])
    receipt = acc.collect_acceptance(PR, PR)
    assert receipt["ok"] and receipt["required_source"] == "server-rules"
    assert not any("/contents/" in r for r in fake.reads)


def test_merge_gated_pins_the_gated_head_and_refuses_red(github, monkeypatch):
    calls = []
    monkeypatch.setattr(acc.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or
                        type("Done", (), {"returncode": 0, "stdout": "merged", "stderr": ""})())
    github(file="skill-lint\n", runs=[run("skill-lint", "failure")])
    ok, receipt = acc.merge_gated(PR)
    assert not ok and calls == []
    github(file="skill-lint\n", runs=[run("skill-lint")])
    ok, receipt = acc.merge_gated(PR)
    assert ok and calls == [["/test/bin/gh", "pr", "merge", PR, "--squash", "--match-head-commit", HEAD]]
    assert receipt["required_source"] == "repo-file"
