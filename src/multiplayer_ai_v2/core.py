import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace

from .attachments import content_parts
from .config import AssistantConfig, HubConfig
from .models import (
    Attachment,
    ChatMessage,
    ChatRequest,
    ChatResult,
    ContentPart,
    HubError,
    ProviderError,
    RequestContext,
    Usage,
)
from .providers.base import ProviderRegistry
from .security import Redactor, authorize
from .storage import Database, timestamp

log = logging.getLogger(__name__)
SnapshotCallback = Callable[[str], Awaitable[None]]
StartedCallback = Callable[[str], Awaitable[None]]


class ConversationHub:
    def __init__(
        self,
        config: HubConfig,
        providers: ProviderRegistry,
        database: Database,
        redactor: Redactor | None = None,
    ) -> None:
        self.config, self.providers, self.db = config, providers, database
        self.redactor = redactor or Redactor()
        self.assistants = {a.id: a for a in config.assistants}
        self._locks: dict[tuple, asyncio.Lock] = {}
        self._active: dict[tuple, asyncio.Task] = {}
        self._requests: set[asyncio.Task] = set()
        self._closing = False

    async def initialize(self) -> None:
        for assistant in self.assistants.values():
            self.providers.get(assistant.provider)
        await self.db.initialize()

    def assistant(self, assistant_id: str, ctx: RequestContext) -> AssistantConfig:
        assistant = self.assistants.get(assistant_id)
        if assistant is None:
            raise HubError("Unknown assistant")
        authorize(ctx, self.config.discord, assistant)
        return assistant

    @staticmethod
    def _key(assistant_id: str, ctx: RequestContext) -> tuple:
        return assistant_id, ctx.user_id, ctx.guild_id, ctx.channel_id

    def _lock(self, assistant_id: str, ctx: RequestContext) -> asyncio.Lock:
        return self._locks.setdefault(self._key(assistant_id, ctx), asyncio.Lock())

    def _signature(self, assistant: AssistantConfig) -> str:
        provider = self.config.providers[assistant.provider]
        value = [
            assistant.provider,
            provider.kind,
            provider.account,
            assistant.model,
            assistant.reasoning_effort,
            assistant.system_prompt,
        ]
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()

    async def _conversation(
        self,
        assistant: AssistantConfig,
        ctx: RequestContext,
        conversation_id: str | None = None,
        *,
        fresh: bool = False,
    ) -> str:
        scope = (assistant.id, ctx.user_id, ctx.guild_id, ctx.channel_id)
        signature = self._signature(assistant)
        if conversation_id:
            row = await self.db.one(
                "SELECT id FROM chat_conversations WHERE id=? AND assistant_id=? AND user_id=? "
                "AND guild_id=? AND channel_id=? AND signature=?",
                (conversation_id, *scope, signature),
            )
            if row is None:
                raise HubError("Conversation is unavailable in this assistant, user, and channel")
        else:
            row = await self.db.one(
                "SELECT id FROM chat_conversations WHERE assistant_id=? AND user_id=? "
                "AND guild_id=? AND channel_id=? AND active=1 AND signature=?",
                (*scope, signature),
            )
        if row and not fresh:
            return row["id"]
        cid = uuid.uuid4().hex

        def create(conn):
            conn.execute(
                "UPDATE chat_conversations SET active=0 WHERE assistant_id=? AND user_id=? "
                "AND guild_id=? AND channel_id=?",
                scope,
            )
            conn.execute(
                "INSERT INTO chat_conversations VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (cid, *scope, signature, timestamp()),
            )

        await self.db._run(create)
        return cid

    async def _history(
        self, cid: str, current: ChatMessage
    ) -> tuple[tuple[ChatMessage, ...], str | None]:
        rows = await self.db.all(
            "SELECT * FROM chat_turns WHERE conversation_id=? AND state='completed' "
            "ORDER BY created_at DESC LIMIT ?",
            (cid, self.config.max_history_turns),
        )
        remaining = self.config.max_context_bytes - len(json.dumps(asdict(current)).encode())
        if remaining < 0:
            raise HubError("This message and its attachments exceed the conversation context limit")
        selected = []
        for row in rows:
            size = (
                len(row["user_json"].encode())
                + len(row["output_json"].encode())
                + len(row["response_text"].encode())
            )
            if size > remaining:
                break
            remaining -= size
            user = ChatMessage(
                "user", tuple(ContentPart(**p) for p in json.loads(row["user_json"]))
            )
            answer = ChatMessage(
                "assistant",
                (ContentPart("text", row["response_text"]),),
                tuple(json.loads(row["output_json"])),
            )
            selected.append((user, answer))
        messages = tuple(m for pair in reversed(selected) for m in pair) + (current,)
        return messages, rows[0]["model"] if rows else None

    async def _notify(self, callback, value: str) -> None:
        if callback:
            try:
                await callback(value)
            except Exception as exc:
                log.warning("Conversation delivery failed (%s)", type(exc).__name__)

    def _safe_output(self, value):
        if isinstance(value, dict):
            return {
                key: self.redactor.redact(item)
                if key in ("text", "refusal") and isinstance(item, str)
                else self._safe_output(item)
                for key, item in value.items()
            }
        if isinstance(value, (tuple, list)):
            return [self._safe_output(item) for item in value]
        return value

    async def chat(
        self,
        assistant_id: str,
        ctx: RequestContext,
        prompt: str,
        attachments: tuple[Attachment, ...] = (),
        *,
        conversation_id: str | None = None,
        on_snapshot: SnapshotCallback | None = None,
        on_started: StartedCallback | None = None,
    ) -> ChatResult:
        assistant = self.assistant(
            assistant_id, ctx
        )  # Before attachments, SQLite, or provider access.
        if self._closing:
            raise HubError("The hub is shutting down")
        if len(prompt.encode("utf-8")) > 1_000_000:
            raise HubError("Message text exceeds the size limit")
        parts = content_parts(
            prompt,
            attachments,
            byte_limit=self.config.discord.max_attachment_bytes,
            count_limit=self.config.discord.max_attachments,
        )
        task = asyncio.current_task()
        self._requests.add(task)
        key = self._key(assistant_id, ctx)
        try:
            async with self._lock(assistant_id, ctx):
                self.assistant(assistant_id, ctx)
                self._active[key] = task
                cid = await self._conversation(assistant, ctx, conversation_id)
                messages, saved_model = await self._history(cid, ChatMessage("user", parts))
                turn_id = uuid.uuid4().hex
                saved_parts = [asdict(replace(p, text=self.redactor.redact(p.text))) for p in parts]
                await self.db.execute(
                    "INSERT INTO chat_turns "
                    "(id, conversation_id, provider, user_json, state, created_at) "
                    "VALUES (?, ?, ?, ?, 'streaming', ?)",
                    (turn_id, cid, assistant.provider, json.dumps(saved_parts), timestamp()),
                )
                text, completed, usage, output, model, request_id = (
                    "",
                    False,
                    Usage(),
                    (),
                    assistant.model or saved_model,
                    None,
                )
                try:
                    await self._notify(on_started, cid)
                    request = ChatRequest(
                        messages,
                        assistant.system_prompt,
                        assistant.model or saved_model,
                        assistant.reasoning_effort,
                    )
                    stream = self.providers.get(assistant.provider).stream(request)
                    try:
                        async with asyncio.timeout(self.config.request_timeout_seconds):
                            async for event in stream:
                                if event.kind == "text":
                                    text += event.text
                                    if len(text) > 2_000_000:
                                        raise HubError(
                                            "Reply exceeded the configured output safety limit"
                                        )
                                    await self._notify(on_snapshot, self.redactor.snapshot(text))
                                elif event.kind == "completed":
                                    completed = True
                                    usage = event.usage or Usage()
                                    output, model, request_id = (
                                        event.provider_items,
                                        event.model or model,
                                        event.request_id,
                                    )
                    finally:
                        await stream.aclose()
                    if not completed:
                        raise HubError("The provider stream ended before this reply completed")
                    text = self.redactor.snapshot(text, final=True) or "(No text response)"
                    await self.db.execute(
                        "UPDATE chat_turns SET response_text=?, output_json=?, "
                        "state='completed', model=?, input_tokens=?, output_tokens=?, "
                        "reasoning_tokens=?, total_tokens=?, request_id=?, "
                        "finished_at=? WHERE id=?",
                        (
                            text,
                            json.dumps(self._safe_output(output)),
                            model,
                            usage.input_tokens,
                            usage.output_tokens,
                            usage.reasoning_tokens,
                            usage.total_tokens,
                            self.redactor.redact(request_id) if request_id else None,
                            timestamp(),
                            turn_id,
                        ),
                    )
                    return ChatResult(cid, text, usage, model)
                except BaseException as error:
                    cancelled = isinstance(error, asyncio.CancelledError)
                    if cancelled:
                        message = (
                            "Reply stopped. Partial text is excluded "
                            "from future conversation context."
                        )
                    elif isinstance(error, TimeoutError):
                        message = (
                            "The reply timed out. Retry explicitly; no automatic replay was made."
                        )
                    elif isinstance(error, HubError):
                        message = self.redactor.redact(str(error))
                    elif isinstance(error, Exception):
                        log.error("Conversation failed (%s)", type(error).__name__)
                        message = "An internal error interrupted this reply; check the host setup"
                    else:
                        raise
                    diagnostic = error.diagnostic() if isinstance(error, ProviderError) else {}
                    await self.db.execute(
                        "UPDATE chat_turns SET state=?, response_text=?, error=?, "
                        "diagnostic_json=?, "
                        "finished_at=? WHERE id=?",
                        (
                            "cancelled" if cancelled else "failed",
                            self.redactor.redact(text),
                            message,
                            self.redactor.redact(json.dumps(diagnostic)),
                            timestamp(),
                            turn_id,
                        ),
                    )
                    raise HubError(message) from None
                finally:
                    self._active.pop(key, None)
        finally:
            self._requests.discard(task)
            if self._active.get(key) is task:
                self._active.pop(key, None)

    async def new_conversation(self, assistant_id: str, ctx: RequestContext) -> str:
        assistant = self.assistant(assistant_id, ctx)
        async with self._lock(assistant_id, ctx):
            return await self._conversation(assistant, ctx, fresh=True)

    async def conversation(self, assistant_id: str, ctx: RequestContext) -> str:
        assistant = self.assistant(assistant_id, ctx)
        async with self._lock(assistant_id, ctx):
            return await self._conversation(assistant, ctx)

    async def stop(self, assistant_id: str, ctx: RequestContext) -> bool:
        self.assistant(assistant_id, ctx)
        task = self._active.get(self._key(assistant_id, ctx))
        if task is None:
            return False
        if not task.cancelling():
            task.cancel()
        return True

    async def associate_message(
        self, assistant_id: str, ctx: RequestContext, cid: str, message_id: int
    ) -> None:
        assistant = self.assistant(assistant_id, ctx)
        await self._conversation(assistant, ctx, cid)  # Check complete scope/signature.
        await self.db.execute(
            "INSERT OR REPLACE INTO chat_message_links VALUES (?, ?)", (message_id, cid)
        )

    async def reply_conversation(
        self, assistant_id: str, ctx: RequestContext, message_id: int
    ) -> str | None:
        self.assistant(assistant_id, ctx)
        row = await self.db.one(
            "SELECT c.id FROM chat_message_links l "
            "JOIN chat_conversations c ON c.id=l.conversation_id "
            "WHERE l.message_id=? AND c.assistant_id=? AND c.user_id=? "
            "AND c.guild_id=? AND c.channel_id=?",
            (message_id, assistant_id, ctx.user_id, ctx.guild_id, ctx.channel_id),
        )
        return row["id"] if row else None

    async def usage(self, assistant_id: str, ctx: RequestContext) -> dict:
        self.assistant(assistant_id, ctx)
        return await self.db.one(
            "SELECT COUNT(*) AS replies, COALESCE(SUM(t.input_tokens),0) AS input_tokens, "
            "COALESCE(SUM(t.output_tokens),0) AS output_tokens, "
            "COALESCE(SUM(t.reasoning_tokens),0) AS reasoning_tokens "
            "FROM chat_turns t JOIN chat_conversations c ON c.id=t.conversation_id "
            "WHERE c.assistant_id=? AND c.user_id=? AND c.guild_id=? "
            "AND c.channel_id=? AND t.state='completed'",
            (assistant_id, ctx.user_id, ctx.guild_id, ctx.channel_id),
        )

    async def close(self) -> None:
        self._closing = True
        tasks = [t for t in self._requests if t is not asyncio.current_task()]
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.db.close()
