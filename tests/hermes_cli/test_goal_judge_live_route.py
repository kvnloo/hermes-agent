"""#170166: kanban judges between turns follow the worker's route as of its latest turn."""

import json
from types import SimpleNamespace

from agent import auxiliary_client as aux
from hermes_cli import kanban_db as kb
from hermes_cli.cli_single_query import _run_kanban_goal_loop_q
from hermes_cli.goals import kanban_loop
from hermes_cli.kanban_db_connect import connect_closing


def test_cli_kanban_judge_follows_the_workers_route_after_each_turn(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kb.init_db()
    with connect_closing() as conn:
        task_id = kb.create_task(conn, title="ship it", assignee="default")
        kb.claim_task(conn, task_id)
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    judged_on = []

    def judge(goal, response, **kwargs):
        judged_on.append(aux._normalize_main_runtime(None).get("provider"))
        return "continue" if len(judged_on) == 1 else "blocked", "r", False, None, False

    monkeypatch.setattr(kanban_loop, "judge_goal", judge)
    agent = SimpleNamespace(provider="first", model="m")
    agent._current_main_runtime = lambda: {
        "provider": agent.provider,
        "model": agent.model,
    }

    def turn(prompt):
        agent.provider = "fallback"
        return "still working"

    _run_kanban_goal_loop_q(SimpleNamespace(agent=agent), "started", run_turn=turn)

    assert judged_on == ["first", "fallback"]


def test_gateway_kanban_judge_follows_the_cards_route_after_each_turn(
    tmp_path, monkeypatch
):
    from gateway import session_kanban
    from tests.gateway.test_session_kanban_turn_recovery import _Agent, _claimed_frame

    _, _, frame = _claimed_frame(tmp_path, monkeypatch, goal_mode=True)
    judged_on = []

    def judge(goal, response, **kwargs):
        judged_on.append(aux._normalize_main_runtime(None).get("provider"))
        return "continue" if len(judged_on) == 1 else "blocked", "r", False, None, False

    class Agent(_Agent):
        provider = "first"

        def _current_main_runtime(self):
            return {"provider": self.provider}

        def run_conversation(self, message, **kwargs):
            if self.calls:
                self.provider = "fallback"
            return super().run_conversation(message, **kwargs)

    monkeypatch.setattr(kanban_loop, "judge_goal", judge)
    done = {"completed": True, "final_response": "still working"}

    session_kanban.run_worker_turns(Agent([done, done]), frame, [])

    assert judged_on == ["first", "fallback"]
