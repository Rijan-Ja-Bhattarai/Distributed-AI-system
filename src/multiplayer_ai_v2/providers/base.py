from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from ..models import AuthStatus, ChatRequest, HubError, ProviderEvent


class Provider(ABC):
    @abstractmethod
    def auth_status(self) -> AuthStatus: ...

    @abstractmethod
    def stream(self, request: ChatRequest) -> AsyncIterator[ProviderEvent]: ...

    @abstractmethod
    async def models(self) -> list[dict]: ...

    def usage_status(self) -> str:
        return "No provider limit information is available."

    def retry_usage(self) -> None:
        return None


class ProviderRegistry:
    def __init__(self) -> None:
        self._providers: dict[str, Provider] = {}

    def register(self, name: str, provider: Provider) -> None:
        if name in self._providers:
            raise ValueError("Provider already registered")
        self._providers[name] = provider

    def get(self, name: str) -> Provider:
        try:
            return self._providers[name]
        except KeyError:
            raise HubError("Provider is not configured") from None
