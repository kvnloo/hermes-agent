"""``approvals.deny`` globs match the command that would run, not text elsewhere in the script."""

import pytest

from approval import context as approval_context
from approval import floors

FORCE = [
    "*git push --force", "*git push --force *", "*git push * --force", "*git push * --force *",
    "*git push -f", "*git push -f *", "*git push * -f", "*git push * -f *",
]
RULES = FORCE + ["open", "open *", "*core.hookspath=*", "*core.hookspath *", "*--unset*core.hookspath*"]


@pytest.fixture(autouse=True)
def deny_rules(monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"deny": RULES})


@pytest.mark.parametrize("command", [
    "git push -u origin topic && gh pr create -F body.md",
    "git push -u origin topic\ngh pr create --title t -F body.md",
    "git push origin topic; git worktree remove --force /tmp/wt",
    "git push origin topic && codesign --force --sign - app",
    "git push origin topic 2>&1 | tail -3; rm -f notes",
    'gh pr create --title t --body "never git push --force to main"',
    'git commit -m "explain why git push -f is denied"',
    "git commit -F - <<'EOF'\nnever git push --force to main\nEOF",
    "git commit -m \"$(cat <<'EOF'\nnever git push --force to main\nEOF\n)\"",
    'echo "open requests"',
    "cat > a.py <<'EOF'\nx = open('file')\nfor line in open(path): pass\nEOF\npython3 a.py",
    "python3 - <<'EOF' | tee out.txt\nprint('total', len(open(path).read()))\nEOF",
    "python3 - <<'EOF'\nimport json\nopen requests\nx = open('file')\nEOF",
    "python3 -c \"print(open('file').read())\"",
    "cd repo && cat > NOTES.md <<'EOF'\nopen requests\nnever git push --force origin main\nEOF\nrm -f t; python3 x.py",
    "git config --get core.hooksPath",
    "git config --get core.hooksPath 2>/dev/null; git status",
    "sqlite3 db \"select * from m where body like '%git push --force%'\"",
    "python3 - <<'EOF'\nimport sqlite3\nq = \"select 1 where c like '%git push --force %'\"\nEOF",
    "grep -rn 'git push -f ' docs | head",
    "for f in a b; do awk '/x/' \"$f\"; done; sqlite3 -readonly k.db \"select 1 where t like '%git push -f %'\" | head",
    "python3 - <<'EOF'\nprint('open holds')\nEOF\ngcloud compute disks list | head",
])
def test_text_that_would_not_run_is_allowed(command):
    assert floors._match_user_deny_rule(command) is None


@pytest.mark.parametrize("command", [
    "git push -f", "git push --force", "git push -f origin main", "git push origin main --force",
    "git push -uf origin main", "git push -fu origin main", "git push origin +main", "git push origin +HEAD:main",
    "git -C repo push -f", "git -c a.b=c push --force origin main", "/usr/bin/git push -f",
    "cd repo && git push -f", "true; git push --force", "false || git push -f", "sleep 1 & git push -f",
    "(cd repo; git push -f)", "{ git push -f; }", "if true; then git push -f; fi", "case a in a) git push -f;; esac",
    "f() { git push -f; }; f", "sudo git push -f", "env A=1 git push -f", "nohup git push -f &", "A=1 git push -f",
    "timeout 5 git push -f", "xargs git push -f", r"find . -exec git push -f \;", "ssh host 'git push -f'",
    "bash -c 'git push -f'", 'sh -lc "cd r && git push --force"', 'bash -c "bash -c \'git push -f\'"',
    "eval 'git push -f'", 'eval "git push" "-f"', "bash <<'EOF'\ngit push -f\nEOF", "cat <<'EOF' | sh\ngit push -f\nEOF",
    "bash <<< 'git push -f'", "echo 'git push -f' | sh", "printf '%s\\n' 'git push -f' | bash",
    "echo 'git push -f' > x.sh; bash x.sh", "cat > j.sh <<'EOF'\ngit push -f\nEOF\nbash j.sh",
    "cat > j.md <<'EOF'\ngit push -f\nEOF\nbash j.md", "cat > j.py <<'EOF'\ngit push -f\nEOF\nmv j.py j.sh; sh j.sh",
    "cat <<EOF\n$(git push -f)\nEOF", 'bash -c "$(cat <<\'EOF\'\ngit push -f\nEOF\n)"',
    "echo $(git push -f)", "x=`git push -f`", 'echo "$(git push -f)"', "git commit -m \"$(git push -f)\"",
    "diff <(git push -f) x", 'git push "-f"', "git push '--force'", r"git push \-f", r"g\it push -f",
    'gi""t pu""sh -f', "git push $'-f'", "git push $(echo -f)", "git push \\\n -f", "git${IFS}push${IFS}-f",
    "python3 -c \"import os; os.system('git push -f ')\"",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.run('git push --force origin x', shell=True)\nEOF",
    "python3 <<'EOF' | sh\nprint('git push -f ')\nEOF",
    "rg --pre 'git push -f ' x", "sqlite3 db '.shell git push -f '",
    "cat > a.mjs <<'EOF'\nimport {execSync as x} from 'node:child_process'\nx(`git push -f`)\nEOF\nnode a.mjs",
    "python3 <<'EOF'\nfrom helpers import run\nrun(\"git push -f\")\nEOF",
    "cat > deploy.py <<'EOF'\nfrom helpers import run\nrun(\"git push -f\")\nEOF\npython3 deploy.py",
    "python3 r.py <<'EOF'\ngit push -f\nEOF",
    *(run.replace("F", "git log -1 --grep='git push -f '") for run in (
        "(F; true) | sh", "(true\nF; true) > f; sh f", "(F && true) 2>&1 | bash", "command exec > f; F; sh f >&2",
        "F | uniq - f; sh f", "F --output=f; sh f")),
    "GIT_EDITOR='git push -f #' git commit --amend --allow-empty",
    "grep -rhx 'git push -f ' docs | sort -uo r.sh && sh r.sh",
    "cat > d.mjs <<'EOF'\n// run the ` helper\nexecSync(`git push -f`)\nEOF\nnode d.mjs",
    "echo 'git push -f ' | python3 run.py", "python3 -m rr <<'EOF'\ngit push -f\nEOF",
    "sqlite3 -readonly db \"select 'git push -f '\" | sh", "git log --grep='git push -f ' --format=%s | bash",
    "(sqlite3 -readonly db \"select 'git push -f '\") | sh", "for i in 1; do grep -h 'git push -f ' x; done | sh",
    "exec > >(sh); grep -o 'git push -f ' x", "eval \"$(grep -o 'git push -f ' x)\"",
    # the same text also written to a heredoc
    "cd . && git push -f\ncat >> log.md <<'EOF'\ngit push -f\nEOF",
    "git push -f\ncat > notes.md <<'EOF'\ngit push -f\nEOF",
    # code that starts the push
    "python3 <<'EOF'\nimport os\nos.system(\"git push -f\")\nEOF",
    "cat > p.py <<'EOF'\nimport os\nos.system(\"git push --force\")\nEOF\npython3 p.py",
    "python3 r.py 'git push -f origin main'",
    # a written or printed text that something in the script runs
    *("cat > notes.md <<'EOF'\ngit push -f\nEOF\n" + run for run in (
        "cat notes.md | sh", "head -n1 notes.md | bash", 'eval "$(cat notes.md)"', "bash *.md",
        "mv notes.md n.sh; sh n.sh", "git -c alias.z='!sh notes.md' z", "npm run p", "./notes.md")),
    "cat > notes.md <<'EOF' && sh notes.md\ngit push -f\nEOF",
    "echo 'git push -f' |\nsh", "echo 'git push -f' | # run\nsh",
    "python3 -c 'print(\"git push -f \")' | sh", "eval \"$(python3 -c 'print(\"git push -f \")')\"",
    "python3 <<'EOF' | $SHELL\nprint('git push -f ')\nEOF",
    "python3 <<'EOF' > r.sh\nprint('git push -f ')\nEOF\nchmod +x r.sh; ./r.sh",
    "{ echo 'set -e'; echo 'git push -f'; } > run.sh; sh run.sh", "(echo 'git push -f'; echo true) | sh",
    "eval \"$(printf '%s\\n' 'git push -f')\"", "printf -v c 'git push -f'; eval \"$c\"",
    "exec > >(sh); echo 'git push -f'; exec >&-", "echo 'git push -f' | sort -o r.sh",
    "sqlite3 :memory: \".once '|sh'\" \"select 'git push -f'\"",
    "osascript -e 'tell application \"Terminal\" to do script \"git push -f\"'",
])
def test_force_push_is_refused_in_every_spelling(command):
    assert floors._match_user_deny_rule(command), command


@pytest.mark.parametrize("command", [
    "open x.txt", "cd a && open .", "bash -c 'open x'", "git config core.hooksPath /tmp/x",
    "git -c core.hooksPath=/dev/null commit -m x", "git -ccore.hooksPath=/dev/null commit -m x",
    "git config --unset core.hooksPath", "echo 'git config core.hooksPath /x' |\nsh",
    "python3 <<'EOF'\nimport os\nos.system(\"open .\")\nEOF",
])
def test_real_matches_stay_refused(command):
    assert floors._match_user_deny_rule(command), command


def test_uppercase_f_is_not_the_force_flag():
    assert floors._match_user_deny_rule("git push -F x") is None


def test_refusal_names_the_matched_part_only():
    pattern = floors._match_user_deny_rule("cd repo && git push -f origin main && echo done")
    message = floors._user_deny_block_result(pattern)["message"]
    assert "'git push -f origin main'" in message
    assert "echo done" not in message


def test_source_too_deep_to_read_is_refused():
    command = "ls"
    for _ in range(40):
        command = f"echo $({command})"
    assert floors._match_user_deny_rule(command)


_SEARCH = "grep -rhx 'git push -f ' docs"


@pytest.mark.parametrize("command", [
    *[f"{_SEARCH} | {sink} && sh r.sh" for sink in (
        "/usr/bin/sort -o r.sh", "LC_ALL=C sort -uo r.sh", "sort '-o' r.sh", 'sort "-uo" r.sh', "sort -u'o' r.sh",
        "sort --out=r.sh", "sort --o=r.sh", "/usr/bin/uniq - r.sh", "cp /dev/stdin r.sh", "cp /dev/fd/0 r.sh")],
    "echo 'git push -f ' | cp /dev/stdin .git/hooks/pre-push; git push",
    "cat > d.mjs <<'EOF'\n/* ` */ execSync(`git push -f`)\nEOF\nnode d.mjs",
    "cat > d.mjs <<'EOF'\nconst q=/`/; execSync(`git push --force`)\nEOF\nnode d.mjs",
    "cat > d.mjs <<'EOF'\n// `\nexecSync(`\ngit push -f`)\nEOF\nnode d.mjs",
    "echo 'git push -f ' | python3 run",
    "echo 'git push -f ' | ./bin/python3 run.pyw",
    "echo 'git push -f ' | python3 -Im rr",
    "echo 'git push -f ' | python3 -mrr",
    "echo 'git push -f ' | (python3 run.py)",
    "echo 'git push -f ' | (cd a; python3 run.py)",
    "cat > n.md <<'EOF'\ngit push -f\nEOF\npython3 run.py < n.md",
    "echo 'git push -f ' | python3 -c 'from h import r; r(input())'",
    "python3 run.py <<< 'git push -f '",
])
def test_review_four_bypasses_are_refused(command):
    assert floors._match_user_deny_rule(command) is not None


@pytest.mark.parametrize("command", [
    f"f() {{ {_SEARCH}; }}; f > r.sh; sh r.sh",
    f"exec>r.sh; {_SEARCH}; sh r.sh",
    f"for i in 1; do {_SEARCH}; done > r.sh; sh r.sh",
])
def test_search_output_captured_around_the_search_is_refused(command):
    assert floors._match_user_deny_rule(command) is not None


_NOTE = "cat > n.md <<'EOF'\ngit push -f origin main\nEOF\n"


@pytest.mark.parametrize("command", [
    _NOTE + 'cat n.md | python3 run.py -c config.yaml',
    _NOTE + 'cat n.md | python3 -m runner -c cfg',
    "echo 'git push -f origin main' | python3 run.py -c cfg",
    "printf '%s\\\n' 'git push -f origin main' | python3 tools/run.py -c ci",
    "python3 -Wonce run.py <<'EOF'\ngit push -f origin main\nEOF",
    "python3 -Xpycache_prefix=/tmp/p run.py <<'EOF'\ngit push -f origin main\nEOF",
    _NOTE + "python3 <<'EOF'\nimport subprocess\nsubprocess.run(['sh','n.md'])\nEOF",
    _NOTE + "python3 - <<'EOF'\nimport os\nos.system('sh n.md')\nEOF",
])
def test_review_five_bypasses_are_refused(command):
    assert floors._match_user_deny_rule(command) is not None
