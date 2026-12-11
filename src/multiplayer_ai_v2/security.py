import logging
import os
import re

from .config import AssistantConfig, DiscordConfig
from .models import AuthorizationError, RequestContext


def is_authorized(ctx: RequestContext, policy: DiscordConfig, assistant: AssistantConfig) -> bool:
    if ctx.guild_id is None or ctx.is_bot or ctx.is_webhook:
        return False
    if ctx.user_id not in policy.allowed_users or ctx.guild_id not in policy.allowed_guilds:
        return False
    channels = {ctx.channel_id}
    if ctx.is_thread and ctx.parent_channel_id is not None:
        channels.add(ctx.parent_channel_id)
    return bool(channels & policy.allowed_channels) and (
        assistant.allowed_channels is None or bool(channels & assistant.allowed_channels)
    )


def authorize(ctx: RequestContext, policy: DiscordConfig, assistant: AssistantConfig) -> None:
    if not is_authorized(ctx, policy, assistant):
        raise AuthorizationError("Unauthorized request")


class Redactor:
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self.secrets: set[str] = set()
        for secret in secrets:
            self.add(secret)
        for key, value in os.environ.items():
            if re.search(r"TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY", key, re.I):
                self.add(value)

    def add(self, secret: str | None) -> None:
        if isinstance(secret, str) and len(secret) >= 6:
            self.secrets.add(secret)

    def redact(self, value: str) -> str:
        for secret in sorted(self.secrets, key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        value = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", value)
        value = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{12,}|ya29\.[A-Za-z0-9._-]+)", "[REDACTED]", value)
        value = re.sub(
            r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[REDACTED]", value
        )
        return re.sub(
            r"""(?i)(["']?(?:access_token|refresh_token|id_token|client_secret|api_key)["']?\s*[:=]\s*)(["']?)[^\s,"'<>}]+\2""",
            r"\1[REDACTED]",
            value,
        )

    def snapshot(self, text: str, *, final: bool = False) -> str:
        if not final:
            # Withhold an unfinished credential, rather than leaking its prefix during
            # streaming. Ordinary text can be shown immediately; no fixed token buffer.
            keep = len(text)
            for secret in self.secrets:
                start = max(0, len(text) - len(secret) + 1)
                pos = text.find(secret[0], start)
                while pos >= 0:
                    if secret.startswith(text[pos:]):
                        keep = min(keep, pos)
                        break
                    pos = text.find(secret[0], pos + 1)
            match = re.search(r"(?i)(?:\bBearer\s+|\beyJ|\bsk-|\bya29\.)[A-Za-z0-9._~+/=-]*$", text)
            if match:
                keep = min(keep, match.start())
            text = text[:keep]
        return self.redact(text)


class RedactingFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self.redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self.redactor.redact(super().format(record))
