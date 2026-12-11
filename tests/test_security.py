from dataclasses import replace

import pytest

from multiplayer_ai_v2.models import AuthorizationError
from multiplayer_ai_v2.security import Redactor, is_authorized


@pytest.mark.parametrize(
    "change",
    [
        {"guild_id": None},
        {"guild_id": 999},
        {"user_id": 999},
        {"channel_id": 999},
        {"is_bot": True},
        {"is_webhook": True},
        {"channel_id": 999, "parent_channel_id": 3, "is_thread": False},
    ],
)
async def test_unauthorized_has_no_side_effects(hub, context, change):
    instance, provider = hub
    ctx = replace(context, **change)
    for operation in (
        instance.chat("chatgpt", ctx, "secret"),
        instance.new_conversation("chatgpt", ctx),
        instance.stop("chatgpt", ctx),
        instance.usage("chatgpt", ctx),
        instance.reply_conversation("chatgpt", ctx, 123),
    ):
        with pytest.raises(AuthorizationError):
            await operation
    assert provider.requests == []
    assert await instance.db.all("SELECT * FROM chat_turns") == []
    assert await instance.db.all("SELECT * FROM chat_conversations") == []


def test_channel_and_thread_policies(config, context):
    assistant = config.assistants[0]
    assert is_authorized(context, config.discord, assistant)
    thread = replace(context, channel_id=10, parent_channel_id=3, is_thread=True)
    assert is_authorized(thread, config.discord, assistant)
    restricted = replace(assistant, allowed_channels=frozenset({10}))
    assert is_authorized(thread, config.discord, restricted)
    assert not is_authorized(context, config.discord, restricted)
    assert not is_authorized(context, replace(config.discord, allowed_users=frozenset()), assistant)
    assert not is_authorized(
        context, config.discord, replace(assistant, allowed_channels=frozenset())
    )


def test_runtime_oauth_secrets_are_redacted_in_streams(monkeypatch):
    monkeypatch.setenv("CHATGPT_DISCORD_TOKEN", "secret-discord-token")
    redactor = Redactor()
    redactor.add("sensitive-rotating-refresh-token")
    assert redactor.snapshot("Answer sensitive-rotating-") == "Answer "
    assert redactor.snapshot("Answer sensitive-rotating-refresh-token.") == "Answer [REDACTED]."
    assert "secret-discord" not in redactor.redact("secret-discord-token")
    assert (
        redactor.snapshot("ordinary text is streamed immediately")
        == "ordinary text is streamed immediately"
    )


def test_bearer_and_jwt_patterns_are_redacted():
    redactor = Redactor()
    assert "abc.def" not in redactor.redact("Bearer abc.def")
    assert "eyJ" not in redactor.redact("eyJheader.payload.signature")
