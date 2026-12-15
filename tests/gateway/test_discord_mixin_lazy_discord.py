"""Mixins imported before the lazy installer ran must still see the real ``discord`` package."""

from types import SimpleNamespace

import discord
import pytest

from plugins.platforms.discord import adapter_slash_auth, adapter_thread_titles


@pytest.fixture
def stale_none(monkeypatch):
    # Reproduces the import-time state when discord.py was not yet installed.
    monkeypatch.setattr(adapter_slash_auth, "discord", None)
    monkeypatch.setattr(adapter_thread_titles, "discord", None)


def test_slash_auth_detects_dm_after_stale_none_binding(stale_none):
    mixin = adapter_slash_auth.DiscordSlashAuthMixin.__new__(
        adapter_slash_auth.DiscordSlashAuthMixin
    )
    seen = {}
    mixin._refresh_live_gates = lambda: None
    mixin._is_allowed_user = lambda uid, **kw: seen.update(kw) or True
    dm = object.__new__(discord.DMChannel)
    interaction = SimpleNamespace(channel=dm, user=SimpleNamespace(id=5), guild=None)
    assert mixin._evaluate_slash_authorization(interaction) == (True, None)
    assert seen["is_dm"] is True


def test_guild_channel_labels_recognises_thread_after_stale_none_binding(stale_none):
    mixin = adapter_thread_titles.DiscordThreadTitlesMixin.__new__(
        adapter_thread_titles.DiscordThreadTitlesMixin
    )
    thread = object.__new__(discord.Thread)
    mixin._format_thread_chat_name = lambda t: "THREAD"
    mixin._get_effective_topic = lambda c, is_thread=False: (
        "topic" if is_thread else None
    )
    assert mixin._guild_channel_labels(thread) == ("THREAD", "topic")
