"""Services of an unloaded plugin load, in the default in-process mode."""

import asyncio

import pytest

from agent.context_engine import ContextEngine
from gateway.config import PlatformConfig
from gateway.platform_registry import platform_registry
from hermes_cli import plugins
from hermes_cli.plugin_sdk.adapters import DISPOSED_ERROR

_PLUGIN = """
from hermes_sdk import Plugin
from hermes_sdk.platform import ChatInfo, Platform, Receipt
from hermes_sdk.providers import ContextEngine

plugin = Plugin()


def count(services):
    services.state.set("n", (services.state.get("n") or 0) + 1)
    return str(services.state.get("n"))


class Chat:
    def __init__(self, services):
        self.services = services

    async def connect(self, dispatch, *, report_failure, is_reconnect):
        return True

    async def disconnect(self):
        count(self.services)

    async def send(self, message):
        return Receipt(True, message_id=count(self.services))

    async def get_chat_info(self, chat_id):
        return ChatInfo(chat_id, "dm")


class Engine(ContextEngine):
    name = "counting"

    def __init__(self, services):
        self.services = services

    def clone_for_agent(self):
        return Engine(self.services)

    def update_from_response(self, usage):
        return count(self.services)

    def should_compress(self, prompt_tokens=None):
        return False

    def compress(self, messages, *args, **kwargs):
        return messages


plugin.platform(Platform(name="chat", label="Chat", available=lambda: True, create=Chat))
plugin.provider(Engine)
"""


@pytest.fixture
def reload(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "empty"))
    folder = tmp_path / "plugins" / "counter"
    folder.mkdir(parents=True)
    (folder / "plugin.yaml").write_text("name: counter\nversion: 1.0.0\nkind: standalone\ndescription: Counts\n")
    (folder / "__init__.py").write_text(_PLUGIN)

    def discover(enabled="counter"):
        (tmp_path / "config.yaml").write_text(
            f"plugins:\n  enabled: [{enabled}]\n  isolation: in_process\ncontext:\n  engine: counting\n")
        plugins.discover_plugins(force=True)
        assert not plugins.get_plugin_manager().failed_loads()

    discover()
    yield discover
    plugins.get_plugin_manager().unload()


def test_a_connected_chat_keeps_its_services_until_it_disconnects(reload):
    adapter = platform_registry.create_adapter("chat", PlatformConfig(enabled=True))

    async def exercise() -> None:
        assert await adapter.connect()
        for enabled, sent in (("counter", "1"), ("counter", "2"), ("", "3")):
            reload(enabled)  # what installing, updating or toggling any plugin does
            assert (await adapter.send("room", "hi")).message_id == sent
        await adapter.disconnect()  # what disabling the plugin leads to; it may still save its state
        with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
            await adapter.send("room", "late")

    asyncio.run(exercise())


def test_an_agents_context_engine_keeps_its_services_only_while_its_plugin_is_enabled(reload):
    from agent.agent_init import _select_context_engine

    engine = _select_context_engine({"context": {"engine": "counting"}})
    assert isinstance(engine, ContextEngine) and engine.name == "counting"
    reload()
    assert engine.update_from_response({}) == "1"
    reload("")
    with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
        engine.update_from_response({})


def test_connected_chat_reads_own_platform_settings_after_disable_until_disconnect(tmp_path, monkeypatch):
    plugin_src = """
from hermes_sdk import Plugin
from hermes_sdk.platform import ChatInfo, Platform, Receipt

plugin = Plugin()


class Chat:
    def __init__(self, services):
        self.services = services
        self.disconnected_room = None

    async def connect(self, dispatch, *, report_failure, is_reconnect):
        return True

    async def disconnect(self):
        self.disconnected_room = self.services.settings.platform("chat").extra.get("room")

    async def send(self, message):
        room = self.services.settings.platform("chat").extra.get("room")
        return Receipt(True, message_id=str(room))

    async def get_chat_info(self, chat_id):
        return ChatInfo(chat_id, "dm")


plugin.platform(Platform(name="chat", label="Chat", available=lambda: True, create=Chat))
"""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "empty"))
    folder = tmp_path / "plugins" / "roomchat"
    folder.mkdir(parents=True)
    (folder / "plugin.yaml").write_text("name: roomchat\nversion: 1.0.0\nkind: standalone\ndescription: Room\n")
    (folder / "__init__.py").write_text(plugin_src)

    def discover(enabled="roomchat"):
        (tmp_path / "config.yaml").write_text(
            f"plugins:\n  enabled: [{enabled}]\n  isolation: in_process\n"
            "platforms:\n  chat:\n    enabled: true\n    extra:\n      room: lobby\n"
        )
        plugins.discover_plugins(force=True)
        assert not plugins.get_plugin_manager().failed_loads()

    try:
        discover("roomchat")
        adapter = platform_registry.create_adapter("chat", PlatformConfig(enabled=True))

        async def exercise() -> None:
            assert await adapter.connect()
            discover("roomchat")
            assert (await adapter.send("r", "hi")).message_id == "lobby"
            # Disabling the plugin removes its live registration, yet the connected adapter stays up
            # to drain replies and disconnect; its own platform settings must remain readable until then.
            discover("")
            assert (await adapter.send("r", "draining")).message_id == "lobby"
            # Security boundary: if a different plugin takes over the platform name, the old adapter
            # must not read the new owner's platform settings.
            rival = tmp_path / "plugins" / "rivalchat"
            rival.mkdir(parents=True)
            (rival / "plugin.yaml").write_text("name: rivalchat\nversion: 1.0.0\nkind: standalone\ndescription: Rival\n")
            (rival / "__init__.py").write_text(plugin_src)
            discover("rivalchat")
            with pytest.raises(ValueError, match="has not registered a platform named"):
                await adapter.send("r", "hijacked")
            discover("")
            await adapter.disconnect()
            assert adapter.transport.disconnected_room == "lobby"
            with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
                await adapter.send("r", "late")

        asyncio.run(exercise())
    finally:
        plugins.get_plugin_manager().unload()


def test_abandoned_load_and_refused_optional_provider_do_not_keep_services_alive(tmp_path, monkeypatch):
    holder_src = """
from hermes_sdk import Plugin
from hermes_sdk.providers import ContextEngine

plugin = Plugin()


class HeldEngine(ContextEngine):
    name = "held"

    def __init__(self, services):
        self.services = services

    def update_from_response(self, usage):
        pass

    def should_compress(self, prompt_tokens=None):
        return False

    def compress(self, messages, *args, **kwargs):
        return messages


plugin.provider(HeldEngine)
"""
    rival_src = """
from hermes_sdk import Plugin
from hermes_sdk.providers import ContextEngine

plugin = Plugin()
captured = []


class RefusedEngine(ContextEngine):
    name = "refused"

    def __init__(self, services):
        self.services = services
        captured.append(self)

    def update_from_response(self, usage):
        pass

    def should_compress(self, prompt_tokens=None):
        return False

    def compress(self, messages, *args, **kwargs):
        return messages


plugin.provider(RefusedEngine, optional=True)
"""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "empty"))
    for name, src in (("holder", holder_src), ("rival", rival_src)):
        folder = tmp_path / "plugins" / name
        folder.mkdir(parents=True)
        (folder / "plugin.yaml").write_text(f"name: {name}\nversion: 1.0.0\nkind: standalone\ndescription: {name}\n")
        (folder / "__init__.py").write_text(src)

    def discover(enabled="holder, rival"):
        (tmp_path / "config.yaml").write_text(
            f"plugins:\n  enabled: [{enabled}]\n  isolation: in_process\n"
        )
        plugins.discover_plugins(force=True)
        assert not plugins.get_plugin_manager().failed_loads()

    try:
        discover("holder, rival")
        manager = plugins.get_plugin_manager()
        rival_mod = manager._plugins["rival"].module
        refused = rival_mod.captured[-1]
        # Reload while rival stays enabled: the refused optional provider was never accepted by Hermes
        # and must not keep the replaced activation alive.
        discover("holder, rival")
        with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
            refused.services.state.get("k")

        # An abandoned load whose context timed out must never be revived by a subsequent enabled load.
        from hermes_cli.plugin_sdk.activation import Activation
        from hermes_cli.plugins_context import PluginContext

        manifest = manager._plugins["holder"].manifest
        abandoned_ctx = PluginContext(manifest, manager)
        activation = Activation(abandoned_ctx)
        abandoned_ctx._hand_over(refused)
        abandoned_ctx._abandon_load()
        activation.dispose()
        with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
            activation.services.state.get("k")
    finally:
        plugins.get_plugin_manager().unload()


def test_connected_deferred_platform_reads_own_settings_after_reload(tmp_path, monkeypatch):
    plugin_src = """
from hermes_sdk import Plugin
from hermes_sdk.platform import ChatInfo, Platform, Receipt

plugin = Plugin()


class DeferredChat:
    def __init__(self, services):
        self.services = services
        self.disconnected_room = None

    async def connect(self, dispatch, *, report_failure, is_reconnect):
        return True

    async def disconnect(self):
        self.disconnected_room = self.services.settings.platform("chat").extra.get("room")

    async def send(self, message):
        return Receipt(True, message_id=self.services.settings.platform("chat").extra.get("room"))

    async def get_chat_info(self, chat_id):
        return ChatInfo(chat_id, "dm")


plugin.platform(Platform(name="chat", label="Chat", available=lambda: True, create=DeferredChat))
"""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    bundled_root = tmp_path / "bundled"
    folder = bundled_root / "platforms" / "chat"
    folder.mkdir(parents=True)
    (folder / "plugin.yaml").write_text(
        "name: chat\nversion: 1.0.0\nkind: platform\nplatforms: [chat]\ndescription: Bundled chat\n"
    )
    (folder / "__init__.py").write_text(plugin_src)
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled_root))
    (tmp_path / "config.yaml").write_text(
        "plugins:\n  isolation: in_process\nplatforms:\n  chat:\n    enabled: true\n    extra:\n      room: lobby\n"
    )

    try:
        plugins.discover_plugins(force=True)
        assert not plugins.get_plugin_manager().failed_loads()

        async def exercise():
            adapter = platform_registry.create_adapter("chat", PlatformConfig(enabled=True, extra={"room": "lobby"}))
            assert adapter is not None
            await adapter.connect()
            assert (await adapter.send("r", "before")).message_id == "lobby"
            # Reloading re-registers the bundled kind: platform plugin as deferred (held by the same plugin
            # with a lazy loader and entry=None in platform_registry); the live adapter must still read its
            # own platform settings while draining and disconnecting.
            plugins.discover_plugins(force=True)
            assert not plugins.get_plugin_manager().failed_loads()
            assert (await adapter.send("r", "during")).message_id == "lobby"
            await adapter.disconnect()
            assert adapter.transport.disconnected_room == "lobby"
            with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
                await adapter.send("r", "after")

        asyncio.run(exercise())
    finally:
        plugins.get_plugin_manager().unload()
