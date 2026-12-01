"""A card whose forced skills are all missing/disabled in the worker profile must still run.

Before t_0d1741d2 the owner-side worker raised ``kanban_skills_unavailable`` before the first
turn: rc=1, no card-visible reason, and the dispatcher gave up after repeated spawn failures.
"""
from __future__ import annotations

from pathlib import Path


class _Agent:
    session_id = "s-test"

    def __init__(self):
        self.prompts = []

    def run_conversation(self, prompt, conversation_history=None, turn_author=None):
        self.prompts.append(prompt)
        return {"final_response": "done", "completed": True, "messages": []}


def test_all_forced_skills_unavailable_runs_with_a_note(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from gateway import session_kanban

    agent = _Agent()
    context = {"skills": ["boat-trace-agentsview"], "context": "CARD CONTEXT", "task_id": "t_x",
               "run_id": 1, "goal_mode": False}
    result = session_kanban._run_task_turns(agent, {"text": "work kanban task t_x"}, [], context)

    assert result["final_response"] == "done"
    assert len(agent.prompts) == 1
    prompt = agent.prompts[0]
    assert "boat-trace-agentsview" in prompt
    assert "unavailable" in prompt
    assert "CARD CONTEXT" in prompt and "work kanban task t_x" in prompt
