import json
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from multiplayer_ai_v2.models import ChatMessage, ChatRequest, ContentPart, ProviderError
from multiplayer_ai_v2.providers.http import ProviderHTTP, RateGate, api_error, sse_json
from multiplayer_ai_v2.providers.openai import OpenAIProvider


def encode_events(*events):
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


class FakeContent:
    def __init__(self, body, *, break_stream=False):
        self.body, self.break_stream = body, break_stream

    async def read(self, size):
        result, self.body = self.body[:size], self.body[size:]
        return result

    async def iter_chunked(self, size):
        for index in range(0, len(self.body), 7):
            yield self.body[index : index + 7]
        if self.break_stream:
            raise aiohttp.ClientPayloadError("raw connection detail with secrets")


class FakeResponse:
    def __init__(self, body=b"", status=200, headers=None, **kwargs):
        self.content = FakeContent(body, **kwargs)
        self.status = status
        self.headers = headers or {"x-request-id": "req_test"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def release(self):
        return None


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


@pytest.fixture
def request_data():
    return ChatRequest(
        (
            ChatMessage(
                "user",
                (
                    ContentPart("text", "Explain this"),
                    ContentPart("image", mime_type="image/png", data="aW1hZ2U="),
                    ContentPart("file", name="doc.pdf", mime_type="application/pdf", data="cGRm"),
                ),
            ),
        ),
        "Be concise",
        "test-model",
        "low",
    )


def transport(*responses):
    session = FakeSession(responses)
    oauth = type("OAuth", (), {})()
    oauth.access_token = AsyncMock(return_value="test-access-token")
    return ProviderHTTP(session, oauth), session, oauth


async def test_openai_uses_only_public_stateless_streaming_responses(request_data):
    events = encode_events(
        {"type": "response.output_text.delta", "delta": "Hello"},
        {
            "type": "response.completed",
            "response": {
                "model": "test-model",
                "output": [],
                "usage": {
                    "input_tokens": 8,
                    "output_tokens": 4,
                    "total_tokens": 12,
                    "output_tokens_details": {"reasoning_tokens": 1},
                },
            },
        },
    )
    http, session, _ = transport(FakeResponse(events))
    result = [e async for e in OpenAIProvider(http).stream(request_data)]
    assert [e.kind for e in result] == ["text", "completed"]
    assert result[-1].usage.total_tokens == 12
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", "https://api.openai.com/v1/responses")
    body = kwargs["json"]
    assert body["store"] is False and body["stream"] is True
    assert body["reasoning"] == {"effort": "low"}
    assert body["instructions"] == "Be concise"
    assert (
        not {
            "previous_response_id",
            "conversation",
            "tools",
            "temperature",
            "max_output_tokens",
            "background",
        }
        & body.keys()
    )
    assert body["input"][0]["content"][1]["image_url"].startswith("data:image/png;base64,")
    assert body["input"][0]["content"][2]["file_data"].startswith("data:application/pdf;base64,")


async def test_openai_requires_response_completed_even_after_partial_text(request_data):
    http, session, _ = transport(
        FakeResponse(encode_events({"type": "response.output_text.delta", "delta": "Partial"}))
    )
    with pytest.raises(ProviderError, match="without response.completed"):
        async for _ in OpenAIProvider(http).stream(request_data):
            pass
    assert len(session.calls) == 1


async def test_midstream_plan_limit_pauses_all_requests_without_automatic_replay(request_data):
    http, session, _ = transport(
        FakeResponse(
            encode_events(
                {"type": "response.output_text.delta", "delta": "Partial"},
                {
                    "type": "response.failed",
                    "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}},
                },
            )
        )
    )
    provider = OpenAIProvider(http)
    with pytest.raises(ProviderError, match="usage limit"):
        async for _ in provider.stream(request_data):
            pass
    assert http.gate.paused
    with pytest.raises(ProviderError, match="paused"):
        async for _ in provider.stream(request_data):
            pass
    assert len(session.calls) == 1
    provider.retry_usage()
    assert not http.gate.paused


async def test_nonstandard_admission_error_keeps_status_shape_and_request_id(request_data):
    http, _, _ = transport(FakeResponse(b'{"detail":"private diagnostic"}', 403))
    with pytest.raises(ProviderError) as error:
        async for _ in OpenAIProvider(http).stream(request_data):
            pass
    assert error.value.status == 403
    assert error.value.shape == "detail"
    assert error.value.request_id == "req_test"
    assert "private diagnostic" not in str(error.value)


async def test_429_honors_retry_after_and_blocks_new_calls(request_data):
    response = FakeResponse(
        b'{"error":{"status":"RESOURCE_EXHAUSTED"}}', 429, {"Retry-After": "30"}
    )
    http, session, _ = transport(response)
    with pytest.raises(ProviderError) as error:
        async for _ in OpenAIProvider(http).stream(request_data):
            pass
    assert error.value.retry_after == 30
    with pytest.raises(ProviderError, match="retry in"):
        async for _ in OpenAIProvider(http).stream(request_data):
            pass
    assert len(session.calls) == 1


async def test_503_retries_are_bounded_before_stream_opens(request_data):
    http, session, _ = transport(
        *(FakeResponse(b'{"detail":"unavailable"}', 503) for _ in range(3))
    )
    with patch("multiplayer_ai_v2.providers.http.asyncio.sleep", new_callable=AsyncMock):
        with pytest.raises(ProviderError):
            async for _ in OpenAIProvider(http).stream(request_data):
                pass
    assert len(session.calls) == 3


async def test_401_refreshes_once_and_does_not_loop_oauth(request_data):
    http, session, oauth = transport(FakeResponse(b"{}", 401), FakeResponse(b"{}", 401))
    oauth.access_token.side_effect = ["old-access-token", "new-access-token"]
    with pytest.raises(ProviderError):
        async for _ in OpenAIProvider(http).stream(request_data):
            pass
    oauth.access_token.assert_any_await(rejected_token="old-access-token")
    assert len(session.calls) == 2


async def test_connection_failure_after_text_is_never_retried(request_data):
    http, session, _ = transport(
        FakeResponse(
            encode_events({"type": "response.output_text.delta", "delta": "Partial"}),
            break_stream=True,
        )
    )
    with pytest.raises(ProviderError, match="incomplete"):
        async for _ in OpenAIProvider(http).stream(request_data):
            pass
    assert len(session.calls) == 1


async def test_sse_handles_comments_multiline_data_and_split_utf8():
    data = ': heartbeat\r\ndata: {"text":\r\ndata: "😀"}\r\n\r\n'.encode()

    async def chunks():
        for byte in data:
            yield bytes([byte])

    assert [e async for e in sse_json(chunks())] == [{"text": "😀"}]


def test_provider_errors_do_not_invent_reset_times_or_change_billing():
    error = api_error({"error": {"code": "subscription_sharing_usage_limit_exceeded"}})
    assert error.retry_after is None
    assert "No reset time" in str(error)
    gate = RateGate()
    gate.record(error)
    assert gate.paused


def test_top_level_responses_error_events_preserve_limit_code():
    error = api_error(
        {
            "type": "error",
            "code": "subscription_sharing_usage_limit_exceeded",
            "param": "model",
            "message": "private server diagnostic",
        },
        status=200,
    )
    assert error.code == "subscription_sharing_usage_limit_exceeded"
    assert error.param == "model" and error.status == 200
    gate = RateGate()
    gate.record(error)
    assert gate.paused
    assert "private server" not in str(error)


async def test_bounded_body_reader_waits_for_all_network_chunks():
    from multiplayer_ai_v2.http_utils import read_limited

    class ChunkedReader:
        def __init__(self):
            self.chunks = [b'{"exam', b'ple":', b'"value"}', b""]

        async def read(self, size):
            return self.chunks.pop(0)

    assert json.loads(await read_limited(ChunkedReader(), 100)) == {"example": "value"}


async def test_openai_catalog_filters_visibility_and_preserves_server_order():
    body = {
        "models": [
            {"slug": "hidden", "visibility": "hidden"},
            {"slug": "fast", "visibility": "list", "display_name": "Fast model"},
            {"slug": "second", "visibility": "list"},
        ]
    }
    http, session, _ = transport(FakeResponse(json.dumps(body).encode()))
    provider = OpenAIProvider(http)
    assert [m["id"] for m in await provider.models()] == ["fast", "second"]
    assert [m["id"] for m in await provider.models()] == ["fast", "second"]
    assert len(session.calls) == 1
