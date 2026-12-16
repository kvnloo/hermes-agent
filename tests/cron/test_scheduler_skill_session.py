"""Skills attached to a cron job are loaded before the agent exists; the load still names the run."""

from unittest.mock import MagicMock, patch

from hermes_cli import lifecycle
from tests.cron.test_scheduler import _run_owned_job


def test_attached_skill_load_is_attributed_to_the_cron_session(tmp_path, monkeypatch):
    skill = tmp_path / "skills" / "demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo-skill\ndescription: demo\n---\nbody\n", encoding="utf-8")
    events = []
    monkeypatch.setattr(lifecycle, "has_hook", lambda name: name == "on_skill_lifecycle")
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: events.append(kw) or [])
    job = {"id": "test-job", "name": "test", "prompt": "hello", "skills": ["demo-skill"]}
    fake_db = MagicMock()
    fake_db.handle.lineage.tip.side_effect = lambda session_id: session_id

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("persistence_assembly.open_persistence", return_value=fake_db.handle), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider",
               return_value={"api_key": "test-key", "base_url": "https://example.invalid/v1",
                             "provider": "openrouter", "api_mode": "chat_completions"}), \
         patch("run_agent.AIAgent") as agent_cls:
        agent_cls.return_value.run_conversation.return_value = {"final_response": "ok"}
        success, *_ = _run_owned_job(job, tmp_path, fake_db)

    assert success is True
    assert [e["session_id"] for e in events if e["action"] == "loaded"] == ["canonical-cron-session"]
