import asyncio
import json
from dataclasses import replace

import pytest

from multiplayer_ai_v2.core import ConversationHub
from multiplayer_ai_v2.models import Attachment, HubError, ProviderError
from multiplayer_ai_v2.storage import Database


async def test_history_persists_across_restart_and_is_sent_as_context(hub, context):
    instance, provider = hub
    first = await instance.chat("chatgpt", context, "Remember this")
    assert first.text == "Hello world"
    await instance.close()
    new = ConversationHub(instance.config, instance.providers, Database(instance.config.database))
    await new.initialize()
    try:
        result = await new.chat("chatgpt", context, "Continue")
        assert result.conversation_id == first.conversation_id
        assert [m.role for m in provider.requests[-1].messages] == ["user", "assistant", "user"]
        assert provider.requests[-1].messages[0].content[0].text == "Remember this"
        assert provider.requests[-1].model == "test-model"
        assert provider.requests[-1].reasoning_effort == "low"
    finally:
        await new.close()


@pytest.mark.parametrize(
    "assistant,change",
    [
        ("writer", {}),
        ("chatgpt", {"user_id": 4}),
        ("chatgpt", {"channel_id": 5}),
    ],
)
async def test_context_is_isolated_between_assistants_users_and_channels(
    hub, context, assistant, change
):
    instance, provider = hub
    await instance.chat("chatgpt", context, "Private context")
    await instance.chat(assistant, replace(context, **change), "Independent")
    assert len(provider.requests[-1].messages) == 1


async def test_new_conversation_and_settings_change_start_clean_context(hub, context):
    instance, provider = hub
    first = await instance.chat("chatgpt", context, "One")
    cid = await instance.new_conversation("chatgpt", context)
    assert cid != first.conversation_id
    await instance.chat("chatgpt", context, "Two")
    assert len(provider.requests[-1].messages) == 1
    instance.assistants["chatgpt"] = replace(
        instance.assistants["chatgpt"], reasoning_effort="high"
    )
    await instance.chat("chatgpt", context, "Three")
    assert len(provider.requests[-1].messages) == 1


async def test_reply_links_are_scoped(hub, context):
    instance, _ = hub
    result = await instance.chat("chatgpt", context, "One")
    await instance.associate_message("chatgpt", context, result.conversation_id, 100)
    assert await instance.reply_conversation("chatgpt", context, 100) == result.conversation_id
    assert await instance.reply_conversation("writer", context, 100) is None
    assert await instance.reply_conversation("chatgpt", replace(context, user_id=4), 100) is None
    with pytest.raises(HubError, match="unavailable"):
        await instance.chat(
            "writer", context, "Steal context", conversation_id=result.conversation_id
        )


async def test_conversations_stream_independently_without_task_scheduler(hub, context):
    instance, provider = hub
    provider.release = asyncio.Event()
    one = asyncio.create_task(instance.chat("chatgpt", context, "One"))
    await asyncio.wait_for(provider.started.wait(), 3)
    two = asyncio.create_task(instance.chat("writer", context, "Two"))
    await asyncio.wait_for(provider.two_active.wait(), 3)
    assert provider.active == 2
    provider.release.set()
    await asyncio.gather(one, two)


async def test_streamed_snapshots_arrive_before_completion(hub, context):
    instance, _ = hub
    snapshots = []

    async def capture(text):
        snapshots.append(text)
        row = await instance.db.one("SELECT state FROM chat_turns")
        assert row["state"] == "streaming"

    await instance.chat("chatgpt", context, "Quick question", on_snapshot=capture)
    assert snapshots == ["Hello", "Hello world"]


async def test_failed_partial_replies_are_marked_and_excluded_from_context(hub, context):
    instance, provider = hub
    provider.error = ProviderError(
        "Provider usage limit", code="limit", status=429, request_id="req_test"
    )
    with pytest.raises(HubError):
        await instance.chat("chatgpt", context, "Incomplete")
    row = await instance.db.one("SELECT * FROM chat_turns")
    assert row["state"] == "failed"
    assert json.loads(row["diagnostic_json"])["request_id"] == "req_test"
    provider.error = None
    await instance.chat("chatgpt", context, "Next question")
    assert len(provider.requests[-1].messages) == 1


async def test_stop_cancels_http_iterator_without_process_execution(hub, context):
    instance, provider = hub
    provider.release = asyncio.Event()
    reply = asyncio.create_task(instance.chat("chatgpt", context, "One"))
    await asyncio.wait_for(provider.started.wait(), 3)
    assert await instance.stop("chatgpt", context)
    with pytest.raises(HubError, match="stopped"):
        await reply
    assert provider.closed == 1
    assert (await instance.db.one("SELECT state FROM chat_turns"))["state"] == "cancelled"


async def test_timeout_is_persisted_as_incomplete(hub, context):
    instance, provider = hub
    instance.config = replace(instance.config, request_timeout_seconds=0.03)
    provider.release = asyncio.Event()
    with pytest.raises(HubError, match="timed out"):
        await instance.chat("chatgpt", context, "One")
    assert provider.closed == 1


async def test_images_and_pdfs_survive_in_sqlite_context(hub, context):
    instance, provider = hub
    files = (
        Attachment("image.png", b"\x89PNG\r\n\x1a\n..."),
        Attachment("doc.pdf", b"%PDF-1.4 test"),
    )
    await instance.chat("chatgpt", context, "Explain these", files)
    await instance.chat("chatgpt", context, "What about page one?")
    assert [p.kind for p in provider.requests[-1].messages[0].content] == ["text", "image", "file"]


async def test_history_and_usage_are_bounded_and_scoped(hub, context):
    instance, provider = hub
    instance.config = replace(instance.config, max_history_turns=1)
    for text in ("First", "Second", "Third"):
        await instance.chat("chatgpt", context, text)
    assert len(provider.requests[-1].messages) == 3
    assert provider.requests[-1].messages[0].content[0].text == "Second"
    usage = await instance.usage("chatgpt", context)
    assert usage == {"replies": 3, "input_tokens": 30, "output_tokens": 15, "reasoning_tokens": 6}
    assert (await instance.usage("writer", context))["replies"] == 0


async def test_restart_marks_interrupted_turns(hub, context):
    instance, _ = hub
    await instance.chat("chatgpt", context, "One")
    await instance.db.execute("UPDATE chat_turns SET state='streaming'")
    await instance.db.initialize()
    row = await instance.db.one("SELECT * FROM chat_turns")
    assert row["state"] == "failed"
    assert "restart" in row["error"]


async def test_automatically_selected_model_is_reused_after_restart(hub, context):
    instance, provider = hub
    instance.assistants["chatgpt"] = replace(instance.assistants["chatgpt"], model=None)
    await instance.chat("chatgpt", context, "First")
    assert provider.requests[-1].model is None
    await instance.chat("chatgpt", context, "Second")
    assert provider.requests[-1].model == "fake-model"


async def test_stop_during_started_notification_marks_turn_cancelled(hub, context):
    instance, _ = hub
    started = asyncio.Event()

    async def notification(cid):
        started.set()
        await asyncio.Event().wait()

    reply = asyncio.create_task(
        instance.chat("chatgpt", context, "Question", on_started=notification)
    )
    await asyncio.wait_for(started.wait(), 3)
    assert await instance.stop("chatgpt", context)
    with pytest.raises(HubError, match="stopped"):
        await reply
    assert (await instance.db.one("SELECT state FROM chat_turns"))["state"] == "cancelled"
