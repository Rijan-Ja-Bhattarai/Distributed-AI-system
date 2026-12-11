# Security boundaries

Discord is a private conversational interface. Assistants have no host execution
tools, model-selected file access, workspaces, shell, autonomous actions, or tool
approval flow. Code in an answer or an attachment remains data.

## Discord access

DM intents are disabled. Every incoming message without a guild is discarded
before any other processing, including messages from the owner. Bots, webhooks,
and requests outside explicit user/guild/channel policies are silently ignored.
Authorization precedes reference resolution, attachment reads, thread creation,
SQLite conversation creation, and provider access. The core authorizes again, and
administrative commands use the same policy.

Threads are allowed by their own ID or an allowed parent. An assistant-specific
list can narrow that access. History is isolated by assistant, user, guild, and
channel/thread. Discord channel membership still determines who can see messages
already posted there; input authorization does not hide responses from members
who can view that channel. Keep the guild/channels private.

Generated messages use `AllowedMentions.none()`. Other bots' mentions cannot start
responses or create loops. Tokens must be distinct for separate bot identities.

## OAuth and credentials

Authentication opens the host's system browser and a temporary callback listener
bound only to `127.0.0.1`. State, nonce, and PKCE are fresh per attempt. ID tokens
are checked against published signing keys with issuer, audience, expiry, and
nonce checks. Returning sign-in also validates the selected account identity and
issued client ID. Discovery endpoints are restricted to trusted provider hosts;
token requests do not follow redirects. Account credentials are not combined.

OpenAI uses its documented dynamic-registration flow and public Responses route.
The app only calls its fixed OAuth, model-catalog, and inference endpoints. It
does not grant providers local tools. Only ChatGPT is enabled; credentials left
over from removed integrations are not loaded, refreshed, or used for requests.

Credential records are separate from SQLite, ignored by Git, and atomically
replaced. Windows encrypts their entire contents with user-bound DPAPI; moving
these files to another OS user/host is not a supported credential-transfer flow.
Unix credential records must have owner-only permissions. Stable opaque host IDs
and client/account mappings remain across reauthorization and logout. Advisory
locks serialize refreshes, including cooperating processes. Do not edit token
files while the app is running.

Temporary provider/network failures retain credentials. Terminal refresh failures
clear unusable tokens and require host sign-in. Missing scopes block inference
after sign-in or refresh. Logout attempts remote revocation and clears local
tokens even when discovery or the revocation endpoint is unavailable; the host
command explicitly reports unconfirmed revocation. Disconnect the application in
provider account settings if needed.

No OAuth token is accepted from Discord or placed in SQLite, browser storage, or
application logs. Authorization URLs can contain an ID-token hint and are opened
directly without printing them. OAuth callback access logging is disabled. Bot
tokens belong in the host environment or the ignored `.env`, never YAML or chat.

## Streaming, inputs, and persistence

Known runtime OAuth tokens and environment secrets are registered for redaction.
Streaming withholds unfinished secret prefixes; redaction applies before display,
log formatting, and text persistence. Raw HTTP bodies, authorization headers,
provider stderr, and arbitrary exception details are not relayed to Discord.
Safe diagnostics retain status/code/parameter/request ID and a response-shape
classification, not the provider's raw error text. Redaction is a safeguard, not a
guarantee against every possible user-supplied secret; avoid sending credentials
as conversation input or screenshots.

Incoming attachments are read only after authorization and bounded by both
advertised and actual bytes. Supported image/file signatures and text encodings
are checked; full input parsing happens at the selected provider. Filenames are
sanitized labels, not paths. No archives are extracted, URLs fetched, files
executed, or model-selected host files uploaded. Outgoing response files are
created from generated text bytes in memory.

SQLite stores private conversation text, inline image/document data, provider
continuation items, usage, and diagnostics. Protect its directory, WAL files, and
backups with host permissions. History is not encrypted by this application.
`!new` resets active context without deleting old records. History/context size
limits bound each API request; the database itself has no automatic retention or
purge policy in this initial version.

Only completed turns become future API context. Errors after partial text are
reported as incomplete, and no automatic replay can duplicate an open stream.
Provider plan/project quotas still apply when the owner clears a local cooldown.
ChatGPT usage pauses and retry timers are in memory; restarting the process
clears those local gates without changing real provider limits.

Run one process per database under your own dedicated host account. Local tests
verify policies and protocol handling using fixtures and loopback callbacks. Live
provider eligibility, OAuth consent, API quota access, and Discord permissions
must still be verified with your configured accounts before deployment.
