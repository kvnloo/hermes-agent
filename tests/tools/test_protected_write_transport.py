"""Protected agent-instruction writes routed through the selected approval transport (#908).

Studio port: upstream collapsed tests/tools/test_file_write_safety.py (#167525), so the
#908 cases live here with the fixtures they need from the old TestProtectedInstructionFiles.
"""
import pytest


class TestProtectedInstructionSelectedTransport:
    """Writes to agent-instruction files ALWAYS require approval.

    AGENTS.md / CLAUDE.md / SOUL.md / .cursorrules / project-local .hermes
    config steer future agent behavior, so a prompt-injected agent writing
    them is a persistence vector. The gate must ask the human every time —
    even under yolo/auto-approve — and fail closed when no human channel
    exists. Ported from: RooCodeInc/Roo-Code RooProtectedController
    (Apache-2.0); symlink lesson from #41351.
    """

    @pytest.fixture(autouse=True)
    def _gate_on(self, monkeypatch):
        import tools.builtin.files.guards as ft
        monkeypatch.setattr(
            ft, "_protected_instruction_config", lambda: (True, [])
        )
        yield

    @pytest.fixture
    def approvals(self, monkeypatch):
        """Install a CLI approval callback; record calls; scripted answers."""
        from tools.terminal_tool import set_approval_callback
        state = {"calls": [], "answer": "deny"}

        def cb(command, description, **kwargs):
            state["calls"].append(
                {"command": command, "description": description, **kwargs}
            )
            return state["answer"]

        set_approval_callback(cb)
        yield state
        set_approval_callback(None)

    def _write(self, path, content="injected"):
        import json
        from tools.builtin.files.tool import write_file_tool
        return json.loads(write_file_tool(str(path), content))

    # ---- selected approval transport ------------------------------------

    def _configure_selected_transport(self, monkeypatch, present, *, fallback=None):
        from approval import context as approval_context, prompt as approval_prompt
        from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest

        manager = PluginManager()
        manifest = PluginManifest(
            name="fixture-protected-write", version="1.0.0", description="fixture",
            source="user", key="fixture-protected-write",
        )
        seen = []

        def record(request):
            seen.append(request)
            return present(request)

        PluginContext(manifest, manager).register_approval_transport("phone", record)
        monkeypatch.setattr(approval_prompt, "get_plugin_manager", lambda: manager)
        monkeypatch.setattr(
            approval_context, "_get_approval_transport_config", lambda: ("phone", fallback)
        )
        return seen

    @pytest.mark.parametrize("surface", ["cli", "gateway"])
    def test_selected_transport_approves_protected_write_once_even_under_yolo(
        self, tmp_path, monkeypatch, surface
    ):
        import approval.gate as A
        from approval import context as approval_context

        monkeypatch.setattr(A, "_YOLO_MODE_FROZEN", True)
        seen = self._configure_selected_transport(monkeypatch, lambda req: req.respond("once"))
        if surface == "cli":
            tok = approval_context.set_hermes_interactive_context(True)
            monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
        else:
            tok = approval_context.set_hermes_interactive_context(False)
            monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
        try:
            target = tmp_path / "AGENTS.md"
            res1 = self._write(target, "first")
            res2 = self._write(target, "second")
        finally:
            approval_context.reset_hermes_interactive_context(tok)

        assert not res1.get("error"), res1
        assert not res2.get("error"), res2
        assert target.read_text(encoding="utf-8") == "second"
        # One-shot: every protected write prompts again with only once/deny offered.
        assert len(seen) == 2
        assert all(r.pattern_key == "protected_instruction_file" for r in seen)
        assert all(r.allowed_choices == ("once", "deny") for r in seen)
        assert all(r.surface == surface for r in seen)

    def test_selected_transport_deny_and_wider_scope_block_protected_write(
        self, tmp_path, approvals, monkeypatch
    ):
        from approval import prompt as approval_prompt

        target = tmp_path / "AGENTS.md"
        target.write_text("original", encoding="utf-8")

        # Explicit deny over transport: builtin callback stays unused.
        seen = self._configure_selected_transport(monkeypatch, lambda req: req.respond("deny"))
        res = self._write(target, "denied")
        assert res.get("error") and "BLOCKED" in res["error"]
        assert target.read_text(encoding="utf-8") == "original"
        assert len(seen) == 1
        assert approvals["calls"] == []

        # Wider scope ("session") rejected by host validator.
        self._configure_selected_transport(monkeypatch, lambda req: req.respond("session"))
        res = self._write(target, "wider scope")
        assert res.get("error") and "Selected approval transport failed" in res["error"]
        assert target.read_text(encoding="utf-8") == "original"
        assert approvals["calls"] == []

        # Defense-in-depth at the protected-write boundary even if _transport_choice returns "session".
        self._configure_selected_transport(monkeypatch, lambda req: req.respond("once"))
        monkeypatch.setattr(approval_prompt, "_transport_choice", lambda *_a, **_k: ("session", None))
        res = self._write(target, "boundary wider scope")
        assert res.get("error") and "BLOCKED" in res["error"]
        assert target.read_text(encoding="utf-8") == "original"
        assert approvals["calls"] == []

    def test_selected_transport_failure_fails_closed_and_honors_builtin_fallback(
        self, tmp_path, approvals, monkeypatch
    ):
        def boom(_req):
            raise RuntimeError("offline")

        target = tmp_path / "SOUL.md"
        self._configure_selected_transport(monkeypatch, boom, fallback=None)
        approvals["answer"] = "once"
        res = self._write(target, "no fallback")
        assert res.get("error") and "Selected approval transport failed (error)" in res["error"]
        assert not target.exists()
        assert approvals["calls"] == []

        # Explicit transport_fallback: builtin falls through to the existing CLI callback.
        self._configure_selected_transport(monkeypatch, boom, fallback="builtin")
        res = self._write(target, "fallback approved")
        assert not res.get("error"), res
        assert target.read_text(encoding="utf-8") == "fallback approved"
        assert len(approvals["calls"]) == 1

    @pytest.mark.parametrize(
        ("env", "use_callback", "use_fork"),
        [
            ({"HERMES_GATEWAY_SESSION": "1"}, False, True),
            ({"HERMES_CRON_SESSION": "1"}, True, False),
            ({"HERMES_SINGLE_QUERY_SESSION": "1", "HERMES_INTERACTIVE": "1"}, True, False),
            ({"HERMES_SESSION_PLATFORM": "webhook", "HERMES_EXEC_ASK": "1"}, False, False),
            ({}, False, False),
        ],
        ids=["detached_fork", "cron", "single_query", "webhook", "headless"],
    )
    def test_selected_transport_is_not_called_in_fork_unattended_or_headless_contexts(
        self, tmp_path, monkeypatch, env, use_callback, use_fork
    ):
        from contextlib import nullcontext
        from agent.turn_facade import bind_detached_fork_origin
        from approval import context as approval_context
        from tools.terminal_tool import set_approval_callback

        seen = self._configure_selected_transport(monkeypatch, lambda req: req.respond("once"))
        for var in (
            "HERMES_CRON_SESSION", "HERMES_SINGLE_QUERY_SESSION", "HERMES_INTERACTIVE",
            "HERMES_GATEWAY_SESSION", "HERMES_SESSION_PLATFORM", "HERMES_EXEC_ASK",
        ):
            monkeypatch.delenv(var, raising=False)
        for var, value in env.items():
            monkeypatch.setenv(var, value)
        tok = approval_context.set_hermes_interactive_context(False)
        target = tmp_path / "AGENTS.md"
        scope = bind_detached_fork_origin("plugin_fork:sidecheck") if use_fork else nullcontext()
        try:
            if use_callback:
                set_approval_callback(lambda *_a, **_k: "once")
            with scope:
                res = self._write(target, "blocked")
        finally:
            set_approval_callback(None)
            approval_context.reset_hermes_interactive_context(tok)

        assert res.get("error") and "BLOCKED" in res["error"]
        assert not target.exists()
        assert seen == []

    # ---- prompt names owner, path, tool and diff (12f132f2ca5) ----

    def test_prompt_names_owner_path_and_diff(self, tmp_path, approvals):
        """The prompt must let the human judge the write alone: whose file, where, what changes."""
        prof = tmp_path / ".hermes" / "profiles" / "alpha"
        prof.mkdir(parents=True)
        target = prof / "SOUL.md"
        target.write_text("keep\nold rule\n", encoding="utf-8")
        approvals["answer"] = "deny"
        self._write(target, "keep\nnew rule\nextra\n")
        call = approvals["calls"][0]
        assert call["description"].startswith("Change alpha profile's SOUL.md (+2 −1 lines). Path: ")
        assert str(target.resolve()).split("/")[-1] in call["description"]
        assert call["command"].splitlines()[0].startswith("write_file ")
        assert "-old rule" in call["command"] and "+new rule" in call["command"]

    def test_patch_prompt_shows_old_and_new(self, tmp_path, approvals):
        import json
        from tools.builtin.files.tool import patch_tool
        target = tmp_path / "AGENTS.md"
        target.write_text("alpha\nbeta\n", encoding="utf-8")
        approvals["answer"] = "deny"
        json.loads(patch_tool(path=str(target), old_string="beta", new_string="gamma"))
        call = approvals["calls"][0]
        assert "AGENTS.md (+1 −1 lines)" in call["description"] and "project " in call["description"]
        assert call["command"].startswith("patch ") and "-beta" in call["command"] and "+gamma" in call["command"]
