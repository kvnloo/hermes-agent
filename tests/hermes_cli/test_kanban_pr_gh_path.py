import json
import sys

import pytest

from hermes_cli.kanban_pr_acceptance import collect_acceptance
from tools.environments import local

PR = "https://github.com/example/project/pull/7"
HEAD = "a" * 40


@pytest.mark.platforms("posix")
def test_gate_reads_with_gh_outside_path(tmp_path, monkeypatch):
    """A launchd PATH without Homebrew must not turn an installed gh into an API failure."""
    fallback = tmp_path / "homebrew" / "bin"
    fallback.mkdir(parents=True)
    responses = {
        "graphql": {"data": {"repository": {"pullRequest": {
            "headRefOid": HEAD, "baseRefName": "main", "state": "OPEN", "baseRef": {
                "branchProtectionRule": {"requiredStatusChecks": [{"context": "ci"}]},
            },
        }}}},
        "repos/example/project/rules/branches/main?per_page=100": [[]],
        f"repos/example/project/commits/{HEAD}/check-runs?per_page=100&filter=latest": [{"total_count": 1, "check_runs": [{
            "id": 1, "name": "ci", "head_sha": HEAD, "app": {"id": 1},
            "status": "completed", "conclusion": "success",
        }]}],
        f"repos/example/project/commits/{HEAD}/statuses?per_page=100": [[]],
        "repos/example/project/pulls/7": {"head": {"sha": HEAD}, "base": {"ref": "main"}, "state": "open"},
    }
    gh = fallback / "gh"
    gh.write_text(f"#!{sys.executable}\n"
                  "import json, sys\n"
                  f"print(json.dumps({responses!r}[sys.argv[2]]))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "launchd-bin"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(local, "_SANE_PATH", str(fallback))

    receipt = collect_acceptance(PR, PR)

    assert receipt["ok"], receipt


def test_missing_gh_receipt_names_the_missing_executable(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "launchd-bin"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(local, "_SANE_PATH", str(tmp_path / "homebrew-bin"))

    receipt = collect_acceptance(PR, PR)

    assert not receipt["ok"]
    assert "gh not found" in receipt["detail"]
    assert "install" in receipt["detail"].lower()
