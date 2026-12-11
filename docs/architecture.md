# Conversation architecture

```mermaid
flowchart LR
    A[ChatGPT Discord bot] --> H[ConversationHub]
    B[Additional ChatGPT assistant] --> H
    H <--> D[(SQLite conversation history)]
    H --> R[ProviderRegistry]
    R --> O[Public OpenAI Responses API]
    O --- Q[Host OAuth and protected credentials]
```

The core handles conversational turns only. It has no workspace, tool runner,
command execution, autonomous tasks, or provider subprocesses. A per-conversation
asyncio lock preserves turn order; unrelated conversations run independently.

`config.py` validates conversational YAML into frozen dataclasses. Empty allowlists
deny all access; per-assistant channel policies narrow global access. Old
coding-agent configuration is rejected with a migration message.

`auth/credentials.py` stores host IDs and separate named account records. Windows
uses user-bound DPAPI; Unix uses private files. Atomic writes and advisory file
locks protect rotating tokens across assistants/cooperating processes.
`auth/oauth.py` supplies the provider-specific documented OAuth parameters, a
temporary loopback callback, OIDC/JWKS validation, refresh, consent checks, and
revocation. It never imports provider CLI credentials.

`providers/base.py` defines a small provider contract: authentication status, a
stream of text/completion events, model listing, and usage-limit state. The CLI
composition root registers the direct OpenAI adapter. A shared aiohttp session
reuses connections. Providers sharing a saved ChatGPT account reuse an OAuth
manager and rate gate. Other provider implementations are deferred; their old
credential files and history can remain archived without being loaded.

`providers/http.py` decodes bounded UTF-8 SSE across arbitrary network boundaries,
classifies safe errors, refreshes once after pre-stream 401, honors retry hints,
and bounds temporary server retries. It never replays an open/partial stream.
OpenAI completion requires `response.completed`. Unexpected executable/tool items
are rejected without action. The adapter omits tools from its requests.

`attachments.py` converts authorized, bounded inputs into transport-independent
content parts. Image signatures identify supported formats; PDF signatures and
UTF-8 text checks reject obvious mismatches. Providers perform full model-specific
input validation. Bytes become inline API inputs and SQLite history rather than
host files. Response file attachments contain only generated text in memory.

`core.py` selects isolated conversations, reconstructs a bounded window of complete
turns, and submits a `ChatRequest`. Redacted text snapshots can be delivered before
completion. The final answer, opaque provider continuation items, usage, and safe
diagnostics are persisted. Failed/cancelled turns are excluded from future input.
History is scoped by assistant, user, guild, channel/thread, and a configuration
signature including provider account, model, reasoning, and instructions.

`interfaces/discord.py` owns all Discord objects. It checks origin/authorization
before downloads or provider work, routes mentions/replies, displays typing and
incremental responses, and implements small conversational commands. It tracks
active handler coroutines only for shutdown; there is no task scheduler.

`storage.py` runs serialized, parameterized SQLite transactions in a worker thread.
Schema version 2 creates chat-specific tables and retains any v1 tables as legacy
history. Startup marks interrupted streaming turns failed. It does not reuse
native CLI session IDs. Run one hub process per database; keep SQLite and its WAL
files together when backing up a stopped application.

To add a provider, implement the provider contract and register a factory in the
CLI composition root. To add an assistant with an existing provider, create its
Discord identity, token variable, and YAML entry. A future frontend translates its
authenticated identity into `RequestContext`; caller-supplied authorization fields
must never be trusted directly.
