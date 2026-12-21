"""The lightweight gateway client only needs execution environment policy."""

import subprocess
import sys
from pathlib import Path


def test_terminal_loaded_only_when_resolving_task_cwd():
    # pytest itself may have already loaded terminal_tool via another test.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from tools import code_execution_env as env
assert 'tools.terminal_tool' not in sys.modules
assert env._child_cwd_ladder('strict', 'stage', 't') == ('stage', '')
assert 'tools.terminal_tool' not in sys.modules
env._child_cwd_ladder('project', '.', 't')
assert 'tools.terminal_tool' in sys.modules
""",
        ],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        timeout=30,
    )
