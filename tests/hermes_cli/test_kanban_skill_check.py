"""Create-time skill check must read the assignee's config, not the worker's frozen snapshot."""
import json
from unittest import mock

from agent import safe_worker_policy as swp
from hermes_cli import kanban_skill_check as k


def test_check_bypasses_worker_snapshot():
    seen = []

    def classify(names):
        seen.append(swp.worker_config_snapshot())
        return {}

    fake_policy = swp._SafeWorkerPolicy(
        pid=swp.os.getpid(),
        safe_mode=False,
        ignore_user_config=False,
        config_json=json.dumps({"skills": {"disabled": ["dream-loop"]}}),
    )
    with mock.patch("hermes_cli.profiles.profile_exists", return_value=True), \
         mock.patch("hermes_cli.profiles.get_profile_dir", return_value="/tmp"), \
         mock.patch.object(k, "_classify", classify), \
         mock.patch.object(swp, "_policy", fake_policy):
        assert swp.worker_config_snapshot() == {"skills": {"disabled": ["dream-loop"]}}
        assert k.unavailable_task_skills("director", ["dream-loop"]) == {}
        assert swp.worker_config_snapshot() == {"skills": {"disabled": ["dream-loop"]}}
    assert seen == [None]
