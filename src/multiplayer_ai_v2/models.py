"""Transport-independent conversation data. There are no executable tools."""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RequestContext:
    user_id: int
    guild_id: int | None
    channel_id: int
    parent_channel_id: int | None = None
    is_thread: bool = False
    is_bot: bool = False
    is_webhook: bool = False
    message_id: int | None = None


@dataclass(frozen=True)
class Attachment:
    name: str
    content: bytes = field(repr=False)
    content_type: str | None = None


@dataclass(frozen=True)
class ContentPart:
    kind: str
    text: str = ""
    name: str = ""
    mime_type: str = ""
    data: str = field(default="", repr=False)  # Base64, without a data-URI prefix.


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: tuple[ContentPart, ...]
    provider_items: tuple[dict, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class ChatRequest:
    messages: tuple[ChatMessage, ...]
    instructions: str
    model: str | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class ProviderEvent:
    kind: str
    text: str = ""
    usage: Usage | None = None
    provider_items: tuple[dict, ...] = ()
    model: str | None = None
    request_id: str | None = None


@dataclass(frozen=True)
class AuthStatus:
    state: str
    detail: str


@dataclass(frozen=True)
class ChatResult:
    conversation_id: str
    text: str
    usage: Usage
    model: str | None = None


class HubError(Exception):
    """Contains only a message suitable for an authorized user."""


class AuthorizationError(HubError):
    pass


class ProviderError(HubError):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        param: str | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
        shape: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.param = status, code, param
        self.request_id, self.retry_after, self.shape = request_id, retry_after, shape

    def diagnostic(self) -> dict:
        return {k: v for k, v in vars(self).items() if v is not None}
