# Personal AI Conversation Hub — revised specification

This specification replaces the autonomous coding-agent brief. The product is a
self-hosted, personal conversational AI hub accessed through Discord.

## Product goal

The owner can ask quick programming questions, discuss concepts, ask general
questions, upload images or supported documents, and continue conversations from a
phone or another Discord client. Assistant identities can have different speaking
styles and subject areas while sharing provider accounts where authorized.

Prioritize low interaction overhead, early streamed text, and a small maintainable
codebase. Asking a question should not create an autonomous task or require a
workspace, execution policy, task ID, or approval workflow.

## Stack and components

- Python 3.14, uv, asyncio, discord.py, and aiohttp.
- YAML for assistant/provider configuration.
- SQLite for conversation history, message associations, usage, and diagnostics.
- PyJWT with cryptography for OIDC signature validation.
- pytest for meaningful regression tests.
- AGPL-3.0-only licensing.

Keep configuration, authorization, OAuth credentials, API adapters, conversation
history, and the Discord interface independent. The conversation core accepts
ordinary data, not Discord objects. Additional interfaces/providers can use the
same core through a small streaming provider contract.

## Provider access

### ChatGPT / OpenAI

Implement the officially documented
[Sign in with ChatGPT OSS integration](https://developers.openai.com/siwc/token-sharing-open-source),
including dynamic client registration and a stable opaque host ID. Host sign-in
uses state, OIDC nonce, PKCE S256, a loopback callback, and verified ID tokens.
Save the issued client ID with its validated account identity, granted scopes,
renewable credentials, and expiration. Reuse the registration and host ID.

Use the public Responses API directly for eligible ChatGPT-plan-backed inference.
Every HTTP request sets `store: false` and `stream: true`, sends context as an input
array, and supplies instructions without a prohibited system-message item.
Do not use Codex CLI, app-server, private ChatGPT endpoints, or copied provider
credentials. A prior CLI login does not substitute for this application's OAuth
consent. Do not automatically fall back to API-key billing.

Honor current preview constraints, including omitted unsupported request fields
and no HTTP `previous_response_id`. Accept a reply as complete only after
`response.completed`; handle failed, incomplete, and interrupted streams distinctly.
Retain supported opaque response context for subsequent turns without displaying
internal reasoning. Use the signed-in account's eligible model catalog.

ChatGPT is the only provider included in this version. Additional providers are
deferred. Preserve the modular provider interface, but do not configure or contact
removed integrations or require their credentials, projects, or billing setup.

## Authentication persistence

Sign-in and sign-out happen only on the host. Multiple assistants may use one saved
provider account; separate named account registrations remain separate.

Validate signatures, issuer, audience, expiration, and nonce before accepting a new
ID token. Returning sign-in must match the saved identity/client. Keep a failed
sign-in attempt from replacing an active registration. Check granted inference
permissions after sign-in and refresh.

Credential records are excluded from Git and stored outside the general SQLite
database. Protect them with owner-only permissions and Windows user-bound
encryption where applicable. Write tokens/expiry/scopes together atomically and
serialize rotating-token refreshes, including cooperating host processes. Retain
credentials after temporary infrastructure failures; clear confirmed unusable
tokens and request host reauthorization. Attempt revocation on sign-out and report
unconfirmed remote revocation while still clearing local tokens.

Never expose access/refresh/ID tokens, bot tokens, or authorization URLs containing
credentials in Discord, application logs, or generated text. Redaction applies to
streaming snapshots as well as final/persisted text.

## Discord behavior

Run one Discord client per assistant in a shared process. Each has its own
application, bot token, name, avatar, and identity. Adding an assistant using an
existing provider requires configuration and a bot token, not new Python code.

Normal conversations use explicit mentions or replies to the assistant's own
messages. Strip its bot mention from the provider prompt. Conversations can remain
in a channel or an existing thread; automatic thread creation is optional and off
by default. Other assistants should remain responsive during a long answer.

Show streamed text promptly, throttle subsequent message edits, preserve Markdown
and code fences, and handle Discord message/file limits. Long replies may use a
generated text attachment after a streamed preview. Suppress unwanted mass mentions.
Small mention/reply commands may reset context, stop a reply, and display settings,
models, local usage, authentication state, or help. OAuth consent is never performed
through a Discord message or DM.

### Mandatory access rules

- Disable DM intents and silently ignore every DM, even from the owner.
- Verify guild origin explicitly before all processing.
- Require an explicitly authorized user ID, guild ID, and channel ID or permitted thread.
- An assistant's own channel list can only narrow the global policy.
- Authorize before reading attachment bytes, resolving replies, creating a thread,
  creating history records, or contacting a provider.
- Silently ignore unauthorized input, bots, and webhooks. Agent mentions generated
  by another bot must not trigger responses or loops.
- Apply the same checks to all administrative commands and future assistants.

## Conversations and attachments

Persist user inputs, assistant answers, supported inline attachment content,
configuration identity, provider-specific opaque continuation items, timestamps,
completion/failure information, and Discord associations in SQLite.

Isolate history by assistant, user, guild, and channel/thread. Changing provider,
saved account, model, reasoning settings, or instructions starts clean context.
Starting a new conversation does not erase old history. Replying to an old message
can continue its saved conversation only within the same authorized scope.

The context sent to each API request is bounded by a turn count and serialized
size. Omit oldest complete turns when the window is full; never silently truncate
the newest input. Failed or partial answers are recorded but excluded from normal
future context. Preserve complete turns across application restart and mark
interrupted replies appropriately.

Support image inputs and files only where the provider/model accepts them.
Initially support PNG/JPEG/GIF/WebP, PDFs, and UTF-8 text/code. Enforce count/byte
limits, validate recognized formats, and treat filenames as labels. Send images
and PDFs inline without needing an upload API or local workspace. Do not execute
attachments, extract archives, fetch arbitrary URLs, or resolve model-selected
host paths. SQLite attachment history is private local data and needs protected
storage and backups.

## Usage and reliability

Persist reported input/output/reasoning token usage, selected model, request ID,
and safe error diagnostics. Local usage totals are not an estimate of remaining
subscription allowance or project charges.

Handle authorization/eligibility errors, unsupported model/input/options, quota
limits, retry hints, transient service failures, and interrupted streams. Share
account-level limit handling across assistants using that account. Honor provided
retry delays and use bounded pre-stream backoff for temporary errors. Never
automatically replay a partly generated reply or change billing routes.

On ChatGPT plan-usage limit errors, pause new account requests, link to ChatGPT
usage settings, and allow an explicit retry after the owner reviews the limit.
Do not invent reset times. Keep account credentials on temporary service failures.
Cancelling a reply closes its HTTP stream; there are no model subprocesses or host
actions to terminate or roll back.

## Excluded from the initial implementation

Workspaces, command execution, filesystem tools, autonomous coding, tool runners,
multi-agent delegation, task scheduling/IDs/states, execution permissions, approval
queues, provider CLI integrations, and a general orchestration framework are out
of scope. Assistants may explain or write code in chat but cannot execute it.

Also defer web dashboards, REST interfaces, audio/video, arbitrary binary document
types, automatic summarization, hot reload, and browserless credential transfer.

## Acceptance and validation

Regression tests cover authorization and absolute DM silence, conversation
isolation/persistence, streamed response updates, model/reasoning request options,
inline image/file history, OAuth state/PKCE/OIDC checks, credential persistence and
refresh behavior, rate-limit recovery, and failure/interrupt handling. Test with
local fixtures and loopback callbacks without sending real Discord messages or
using provider inference. After host credentials and bot setup, verify both live
provider integrations with the owner's accounts before declaring deployment ready.
