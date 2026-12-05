"""Approval false positives mined from unattended kanban blocks (Dec 5-6).

Three families, each paired with true positives that MUST keep firing:
1. `rm <absolute path>` is only a "root path" delete when the target is not agent-owned scratch.
2. cp/mv/install/sed -i/tee/dd/pkill/chmod patterns must not cross `;` `&&` `||` `|` newline.
3. read-only `hermes update --plan|--check|--dry-run` is not an update.
"""
import pytest

from tools.approval_detection import detect_dangerous_command

ROOT_PATH = "delete in root path"
UPDATE = "hermes update (restarts gateway, kills running agents)"


def _key(command):
    return detect_dangerous_command(command)[1]


@pytest.mark.parametrize("command", [
    "rm /tmp/x",
    "rm -f /tmp/hermes-verify.py",
    "rm -f /private/tmp/a /private/tmp/b",
    "rm -f <private:volume-path>/scratch/evolve/hermes-verify.py",
    "rm <private:volume-path>/wt/t_1/out.log",
    'rm "/tmp/with space-free.txt"',
    "rm /var/folders/zz/abc/T/x.txt",
])
def test_rm_of_scratch_file_is_not_root_path(command):
    assert _key(command) != ROOT_PATH


@pytest.mark.parametrize("command", [
    "rm /",
    "rm /etc/passwd",
    "rm -f /usr/local/bin/tool",
    "rm /tmp",                       # the scratch root itself
    "rm /tmp/",
    "rm /tmp/../etc/passwd",         # traversal out of scratch
    "rm /tmp/x/../../etc/passwd",
    "rm /tmp/x /etc/passwd",         # a safe operand must not launder a later unsafe one
    "rm -f /tmp/a /tmp/b <private:local-path>/.ssh/id_rsa",
    "rm /tmp/$HOME_VAR",             # expansion could point anywhere
    "rm /tmp/~/x",
    "rm <private:volume-path>/important.db",
    "rm <private:volume-path>",         # whole volume
    "rm <private:volume-path>/other.txt",  # only the scratch subtree is exempt
])
def test_rm_of_non_scratch_still_flagged(command):
    assert _key(command) is not None


@pytest.mark.parametrize("command", [
    "rm /",
    "rm /etc/passwd",
    "rm /tmp/../etc/passwd",
    "rm /tmp/x /etc/passwd",
])
def test_rm_non_scratch_keeps_root_path_key(command):
    assert _key(command) == ROOT_PATH


def test_recursive_rm_of_scratch_is_still_gated():
    # Only the misleading "root path" rule is relaxed; recursive deletion keeps its own gate.
    assert _key("rm -rf <private:volume-path>/owned/card-t_1") == "recursive delete"


@pytest.mark.parametrize("command", [
    "cp a b && grep claude_config_dir config.yaml",
    "cp a b; echo .env",
    "cp a b\ncat .env",
    "mv a b || cat config.yaml",
    "cp a b | tee log.txt && cat .env",
    "install -m 644 a b && cat ~/.bashrc",
    "echo hi | tee out.txt && cat config.yaml",
    "tee out.txt < in && cat /etc/passwd",
    "sed -i s/a/b/ f.txt && cat ~/.bashrc",
    "sed -i s/a/b/ f.txt\ncat ~/.hermes/config.yaml",
    "sed --in-place s/a/b/ f.txt; cat /etc/hosts",
    "dd of=x; echo if=y",
    "pkill foo && echo hermes",
    "killall foo; echo gateway",
    "chmod +x a.sh",
])
def test_patterns_do_not_cross_command_boundaries(command):
    assert _key(command) is None, command


@pytest.mark.parametrize("command,expected", [
    ("cp x .env", "overwrite project env/config file"),
    ("cp a b && cp c .env", "overwrite project env/config file"),
    ("cp a b\ncp c config.yaml", "overwrite project env/config file"),
    ("mv x /etc/hosts", "copy/move file into system config path"),
    ("cp evil ~/.ssh/authorized_keys", "copy/move file into sensitive credential/SSH/shell-rc path"),
    ("echo x | tee ~/.bashrc", "overwrite system file via tee"),
    ("echo x | tee .env", "overwrite project env/config via tee"),
    ("sed -i s/a/b/ ~/.hermes/config.yaml", "in-place edit of Hermes config/env"),
    ("sed -i 's/a;b/c/' ~/.bashrc", "in-place edit of sensitive credential/SSH/shell-rc path"),
    ("sed -i s/a/b/ f.txt && sed -i s/a/b/ ~/.bashrc",
     "in-place edit of sensitive credential/SSH/shell-rc path"),
    ("dd if=/dev/zero of=/dev/sda", "disk copy"),
    ("pkill -f hermes", "kill hermes/gateway process (self-termination)"),
    ("true && pkill -f gateway", "kill hermes/gateway process (self-termination)"),
    ("chmod +x a.sh && ./a.sh", "chmod +x followed by immediate execution"),
    ("chmod +x a.sh; ./a.sh", "chmod +x followed by immediate execution"),
])
def test_same_segment_targets_still_flagged(command, expected):
    assert _key(command) == expected


@pytest.mark.parametrize("command", [
    "hermes update --plan",
    "hermes update --check",
    "hermes update --dry-run",
    "hermes -p <private:profile-name> update --plan",
])
def test_read_only_update_is_not_flagged(command):
    assert _key(command) != UPDATE


@pytest.mark.parametrize("command", [
    "hermes update",
    "hermes update --yes",
    "hermes update --plan && hermes update",
    "hermes update; echo --plan",
    "hermes update --backup\necho --check",
])
def test_real_update_still_flagged(command):
    assert _key(command) == UPDATE
