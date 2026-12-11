import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from multiplayer_ai_v2.config import AssistantConfig, DiscordConfig, HubConfig, ProviderConfig
from multiplayer_ai_v2.core import ConversationHub
from multiplayer_ai_v2.models import AuthStatus, ProviderEvent, RequestContext, Usage
from multiplayer_ai_v2.providers.base import Provider, ProviderRegistry
from multiplayer_ai_v2.security import Redactor
from multiplayer_ai_v2.storage import Database


class FakeProvider(Provider):
    def __init__(self):
        self.requests = []
        self.started, self.two_active = asyncio.Event(), asyncio.Event()
        self.release = None
        self.active = self.closed = 0
        self.error = None
        self.fragments = ["Hello", " world"]

    def auth_status(self):
        return AuthStatus("signed_in", "Fake account")

    async def models(self):
        return [{"id": "fake-model", "name": "Fake model"}]

    async def stream(self, request):
        self.requests.append(request)
        self.active += 1
        self.started.set()
        if self.active == 2:
            self.two_active.set()
        try:
            if self.release is not None:
                await self.release.wait()
            for text in self.fragments:
                yield ProviderEvent("text", text)
            if self.error:
                raise self.error
            yield ProviderEvent("completed", usage=Usage(10, 5, 2, 15), model="fake-model")
        finally:
            self.active -= 1
            self.closed += 1


@pytest.fixture
def context():
    return RequestContext(1, 2, 3)


@pytest.fixture
def config(tmp_path: Path):
    assistant = AssistantConfig(
        "chatgpt", "ChatGPT", "CHATGPT_TOKEN", "fake", model="test-model", reasoning_effort="low"
    )
    other = replace(assistant, id="writer", name="Writer", token_env="WRITER_TOKEN")
    return HubConfig(
        tmp_path / "data/hub.db",
        tmp_path / "data/auth",
        DiscordConfig(frozenset({1, 4}), frozenset({2}), frozenset({3, 5})),
        (assistant, other),
        {"fake": ProviderConfig("openai")},
    )


@pytest.fixture
async def hub(config):
    provider = FakeProvider()
    registry = ProviderRegistry()
    registry.register("fake", provider)
    instance = ConversationHub(config, registry, Database(config.database), Redactor())
    await instance.initialize()
    yield instance, provider
    await instance.close()
