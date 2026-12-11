from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from multiplayer_ai_v2.interfaces.discord import DiscordAssistantClient, DiscordReply, serve_discord
from multiplayer_ai_v2.models import AuthStatus, ChatResult, HubError, Usage


async def test_no_dm_response_even_for_owner(hub):
    instance, provider = hub
    client = DiscordAssistantClient(instance.config.assistants[0], instance)
    message = Mock(guild=None)
    message.channel.send = AsyncMock()
    await client.on_message(message)
    message.channel.send.assert_not_called()
    assert not client.intents.dm_messages
    assert not client.intents.dm_reactions
    assert not client.intents.dm_typing
    assert not client.allowed_mentions.everyone
    assert not client.allowed_mentions.roles
    assert not client.allowed_mentions.users
    assert provider.requests == []
    await client.close()


@pytest.mark.parametrize(
    "change",
    [
        {"user_id": 900},
        {"guild_id": 900},
        {"channel_id": 900},
        {"is_bot": True},
        {"is_webhook": True},
    ],
)
async def test_interface_denies_before_attachment_download_or_reference_fetch(hub, context, change):
    instance, provider = hub
    client = DiscordAssistantClient(instance.config.assistants[0], instance)
    message = Mock()
    message.channel.send = AsyncMock()
    message.channel.fetch_message = AsyncMock()
    attachment = Mock(read=AsyncMock())
    message.attachments = [attachment]
    with patch(
        "multiplayer_ai_v2.interfaces.discord.message_context",
        return_value=replace(context, **change),
    ):
        await client.on_message(message)
    message.channel.fetch_message.assert_not_called()
    message.channel.send.assert_not_called()
    attachment.read.assert_not_called()
    assert provider.requests == []
    await client.close()


async def test_reply_to_own_help_message_routes_without_stored_history(hub, context):
    instance, provider = hub
    client = DiscordAssistantClient(instance.config.assistants[0], instance)
    client._connection.user = Mock(id=100)
    message = Mock(content="!help", mentions=[])
    message.reference.message_id = 88
    message.channel.fetch_message = AsyncMock(return_value=Mock(author=Mock(id=100)))
    message.channel.send = AsyncMock()
    with patch("multiplayer_ai_v2.interfaces.discord.message_context", return_value=context):
        await client.on_message(message)
    message.channel.send.assert_awaited_once()
    assert provider.requests == []
    await client.close()


async def test_stream_updates_are_immediate_then_throttled(hub, context):
    instance, _ = hub
    channel = Mock()
    sent = Mock(id=100, edit=AsyncMock())
    channel.send = AsyncMock(return_value=sent)
    reply = DiscordReply(channel, instance, "chatgpt", context)
    await reply.update("Hello")
    channel.send.assert_awaited_once_with("Hello")
    await reply.update("Hello world")
    sent.edit.assert_not_called()
    await reply.finish(ChatResult("unused", "Hello world", Usage()))
    sent.edit.assert_awaited_once_with(content="Hello world")


async def test_duplicate_tokens_stop_before_connecting(hub, monkeypatch):
    instance, _ = hub
    for assistant in instance.config.assistants:
        monkeypatch.setenv(assistant.token_env, "same-token")
    with patch.object(DiscordAssistantClient, "start", new_callable=AsyncMock) as start:
        with pytest.raises(HubError, match="different"):
            await serve_discord(instance)
        start.assert_not_called()


async def test_startup_reports_invisible_channel_without_sending_messages(hub, caplog):
    instance, provider = hub
    client = DiscordAssistantClient(instance.config.assistants[0], instance)
    with (
        patch.object(client, "get_guild", return_value=Mock(id=2)),
        patch.object(client, "get_channel", return_value=None),
        caplog.at_level("WARNING", logger="multiplayer_ai_v2.interfaces.discord"),
    ):
        await client.on_ready()
    assert "Configured channel 3 is not visible" in caplog.text
    assert "View Channel permission" in caplog.text
    assert provider.requests == []
    await client.close()


async def test_startup_reports_missing_provider_login(hub, caplog):
    instance, provider = hub
    provider.auth_status = Mock(return_value=AuthStatus("signed_out", "Sign in on the host"))
    client = DiscordAssistantClient(instance.config.assistants[0], instance)
    with caplog.at_level("WARNING", logger="multiplayer_ai_v2.interfaces.discord"):
        await client.on_ready()
    assert "provider is signed_out" in caplog.text
    assert "run ai-hub login" in caplog.text
    assert provider.requests == []
    await client.close()
