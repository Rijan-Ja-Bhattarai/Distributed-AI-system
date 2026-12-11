# Personal AI Conversation Hub

Chat with your personal ChatGPT assistants through a private Discord guild. Ask
programming questions, discuss concepts, send images/documents, and continue
conversations across restarts. Each assistant can have its own bot identity and
instructions while sharing your ChatGPT account.

This version supports **ChatGPT OAuth only**, using the public Responses API
directly. There are no provider CLIs, API-key fallbacks, execution tools, or
autonomous tasks. The modular provider interface remains available for future
integrations. See the [revised specification](docs/specification.md).

## Setup

Use Python 3.14 and the existing uv environment:

```powershell
uv sync --group dev
Copy-Item assistants.example.yaml assistants.yaml
Copy-Item .env.example .env
```

Copy only files that do not already exist. Preserve existing `.env` values when
editing. Paths resolve relative to the YAML file. The older `agents.yaml`
configuration is retired and is not loaded by default.

1. Create a Discord application/bot for each assistant and enable **Message Content
   Intent**. Set its name and avatar in the Discord Developer Portal.
2. Invite each bot to your private guild. Grant **View Channels**, **Send Messages**,
   **Read Message History**, and **Attach Files** in the intended channels. Optional
   automatic threads also need **Create Public Threads** and **Send Messages in
   Threads**. Administrator permission is unnecessary.
3. Put the bot token in `.env`. The example uses `PROGRAMMER_DISCORD_TOKEN` for the
   ChatGPT assistant; its variable name is configurable in YAML. Every additional
   assistant needs a distinct Discord application/token.
4. Fill **all three** numeric user, guild, and channel allowlists in
   `assistants.yaml`. Empty lists deny access. An assistant's optional
   `allowed_channels` can further narrow the global policy.
5. Sign in with ChatGPT on the host:

```powershell
.\.venv\Scripts\ai-hub.exe login
.\.venv\Scripts\ai-hub.exe auth status
```

The login command opens the host's browser and temporarily listens only on
`127.0.0.1` for the OAuth callback. Sign-in follows the documented
[Sign in with ChatGPT OSS flow](https://developers.openai.com/siwc/token-sharing-open-source),
including dynamic client registration, PKCE, OIDC validation, and permission to
use your ChatGPT plan where eligible. This app does not require you to register
an OAuth client manually or provide an OpenAI API key. An existing Codex login is
not imported. Authorization URLs and tokens never go through Discord.

Choose an eligible model and optional reasoning effort:

```powershell
.\.venv\Scripts\ai-hub.exe models openai
```

Set the returned model identifier in `assistants.yaml`. A null model uses the first
eligible catalog model and retains it for that conversation. An explicit model
avoids the initial catalog request. Configure `reasoning_effort` only where the
model supports it; unsupported settings are reported instead of substituted.

Validate setup and start:

```powershell
.\.venv\Scripts\ai-hub.exe validate
.\.venv\Scripts\ai-hub.exe doctor
.\.venv\Scripts\ai-hub.exe run
```

`doctor` performs local checks without model calls or secret output. `uv run ai-hub`
is equivalent when uv is available on PATH. `agent-hub` and `multiplayer-ai-v2`
remain aliases. Put `--config PATH` before the subcommand for another YAML file.

## Conversations

Mention a bot or reply to one of its messages:

```text
@ChatGPT Explain Python decorators with a small example.
@ChatGPT What does this diagram show? [image attached]
```

The first visible response text is sent immediately. Further updates are
throttled (one second by default) to respect Discord limits. Markdown/code fences
are split correctly. Long answers provide a streamed preview and an in-memory
generated `response.txt` attachment.

History is isolated by assistant, authorized user, guild, and channel/thread.
Simple mentions continue the active conversation. Replies to old assistant
messages can continue that saved conversation within the same scope. Turns in one
conversation are ordered; independent conversations can run concurrently.

Automatic threads are off by default. Set `discord.create_threads: true` to opt in;
threads can inherit an authorized parent channel. Changing account, model,
reasoning, provider, or instructions starts fresh context. Add another assistant
using a distinct bot token and another YAML entry referencing the OpenAI provider.

Images (PNG/JPEG/GIF/WebP), PDFs, and UTF-8 text/code attachments are supported
where the selected model accepts them. Images/files travel inline to the API and
are kept in SQLite history; no host workspace files are created or executed. Count
and byte limits apply. The app does not download user-supplied URLs or extract
archives. Audio/video and arbitrary binary document types are outside this version.

All commands require a mention or reply:

| Command | Purpose |
| --- | --- |
| `!new` | Start fresh context after earlier turns finish; retain stored history |
| `!conversation` | Show your current conversation ID here |
| `!stop` | Stop your current reply for this assistant/channel |
| `!models` | List eligible models |
| `!settings` | Show provider/model/reasoning settings |
| `!auth` | Show local authentication state without credentials |
| `!usage` | Show recorded completed-reply token usage and provider limit information |
| `!retry` | Clear the local usage pause/cooldown; actual provider limits still apply |
| `!help` | Show interaction help |

Every DM is silently ignored, including the owner's. User/guild/channel allowlists
are checked before downloads, history creation, or inference. Bots and webhooks
cannot trigger replies or response loops. Generated mass mentions are disabled.

## Authentication, history, and usage

Credentials are separate from SQLite in `credentials_dir`. Windows uses user-bound
DPAPI encryption; Unix uses owner-only credential files. Atomic updates and
advisory locks serialize rotating-token refreshes across assistants and cooperating
processes. Named accounts remain separate:

```powershell
.\.venv\Scripts\ai-hub.exe auth accounts
.\.venv\Scripts\ai-hub.exe login openai --account second
.\.venv\Scripts\ai-hub.exe auth logout openai
```

Select the saved account with the provider's YAML `account` label. Returning OAuth
cannot silently replace an account identity. `login openai --consent` explicitly
requests renewed consent when needed. Logout attempts revocation and clears local
tokens, reporting unconfirmed revocation. The stable host ID and registration
mapping survive restart/logout. Records belonging to removed providers are
retained on disk without being loaded or used.

Requests use the public Responses API with `store: false`, `stream: true`, and a
bounded SQLite context window. No HTTP `previous_response_id` or provider-hosted
conversation is used. Only `response.completed` marks a successful turn; partial
or failed replies are recorded and excluded from future context. Restart recovery
marks interrupted replies failed. Legacy v1 tables remain archived on migration.

Retry hints and temporary server failures receive bounded handling before a
stream opens. An interrupted stream is never automatically replayed. ChatGPT plan
usage limits pause further requests sharing that account until `!retry`; no reset
time or remaining allowance is guessed. No other billing route is substituted.
Local pauses reset on process restart. Local `!usage` counts completed replies,
not other apps or failed/billed attempts. ChatGPT usage settings are authoritative.

## Development

```powershell
uv run pytest -q
uv run ruff check src tests
uv run ruff format --check src tests
```

Tests use local fixtures, generated signing keys, mock API streams, and loopback
OAuth callbacks. They make no real model calls or Discord posts. Live account
eligibility, OAuth consent, and Discord permissions require your host setup.

Run one application process per database. Protect history, inline attachments,
credential storage, and backups. See [architecture.md](docs/architecture.md) and
[security.md](docs/security.md). Licensed under [GNU AGPL version 3](LICENSE).
