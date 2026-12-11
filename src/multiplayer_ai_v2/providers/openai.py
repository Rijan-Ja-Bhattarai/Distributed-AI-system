import time
from collections.abc import AsyncIterator

from ..models import ChatRequest, ProviderError, ProviderEvent, Usage
from .base import Provider
from .http import ProviderHTTP, api_error, sse_json

API = "https://api.openai.com/v1"


class OpenAIProvider(Provider):
    def __init__(self, http: ProviderHTTP) -> None:
        self.http = http
        self._models: list[dict] = []
        self._model_time = 0.0

    def auth_status(self):
        return self.http.oauth.status()

    def usage_status(self) -> str:
        return self.http.usage_status() + " ChatGPT usage: https://chatgpt.com/settings/usage"

    def retry_usage(self) -> None:
        self.http.gate.clear()

    async def models(self) -> list[dict]:
        if not self._models or time.monotonic() - self._model_time > 300:
            result = await self.http.get_json(API + "/models")
            self._models = [
                {"id": m["slug"], "name": m.get("display_name", m["slug"])}
                for m in result.get("models", [])
                if isinstance(m, dict)
                and m.get("visibility") == "list"
                and isinstance(m.get("slug"), str)
            ]
            self._model_time = time.monotonic()
        return self._models

    @staticmethod
    def payload(request: ChatRequest, model: str) -> dict:
        items = []
        for message in request.messages:
            if message.role == "assistant" and message.provider_items:
                items.extend(message.provider_items)
                continue
            content = []
            for part in message.content:
                if part.kind == "text":
                    content.append(
                        {
                            "type": "input_text" if message.role == "user" else "output_text",
                            "text": part.text,
                        }
                    )
                elif part.kind == "image":
                    content.append(
                        {
                            "type": "input_image",
                            "image_url": f"data:{part.mime_type};base64,{part.data}",
                        }
                    )
                elif part.kind == "file":
                    content.append(
                        {
                            "type": "input_file",
                            "filename": part.name,
                            "file_data": f"data:{part.mime_type};base64,{part.data}",
                        }
                    )
            items.append({"role": message.role, "content": content})
        body = {
            "model": model,
            "input": items,
            "instructions": request.instructions,
            "store": False,
            "stream": True,
            "include": ["reasoning.encrypted_content"],
        }
        if request.reasoning_effort is not None:
            body["reasoning"] = {"effort": request.reasoning_effort}
        return body

    async def stream(self, request: ChatRequest) -> AsyncIterator[ProviderEvent]:
        model = request.model
        if model is None:
            models = await self.models()
            if not models:
                raise ProviderError("No eligible ChatGPT models were returned for this account")
            model = models[0]["id"]
        completed, received_text = False, False
        async with self.http.request(
            "POST", API + "/responses", payload=self.payload(request, model)
        ) as response:
            request_id = response.headers.get("x-request-id")
            async for event in sse_json(response.content.iter_chunked(8192)):
                kind = event.get("type")
                if kind in ("response.output_text.delta", "response.refusal.delta"):
                    text = event.get("delta", "")
                    if isinstance(text, str):
                        received_text |= bool(text)
                        yield ProviderEvent("text", text)
                elif kind in ("error", "response.failed"):
                    body = event.get("response", event)
                    error = api_error(body, status=response.status, request_id=request_id)
                    self.http.gate.record(error)
                    raise error
                elif kind == "response.incomplete":
                    raise ProviderError(
                        "The provider ended this reply before completion; "
                        "retry or reduce the conversation context.",
                        request_id=request_id,
                        code="response_incomplete",
                    )
                elif kind == "response.completed":
                    final = event.get("response", {})
                    output = final.get("output", [])
                    if any(
                        not isinstance(item, dict)
                        or item.get("type") not in ("message", "reasoning")
                        for item in output
                    ):
                        raise ProviderError(
                            "The provider returned an unsupported tool item; nothing was executed"
                        )
                    final_text = "".join(
                        p.get("text", p.get("refusal", ""))
                        for item in output
                        if item.get("type") == "message"
                        for p in item.get("content", [])
                        if p.get("type") in ("output_text", "refusal")
                    )
                    if not received_text and final_text:
                        yield ProviderEvent("text", final_text)
                    raw_usage = final.get("usage") or {}
                    input_tokens = int(raw_usage.get("input_tokens", 0))
                    output_tokens = int(raw_usage.get("output_tokens", 0))
                    usage = Usage(
                        input_tokens,
                        output_tokens,
                        int(
                            (raw_usage.get("output_tokens_details") or {}).get(
                                "reasoning_tokens", 0
                            )
                        ),
                        int(raw_usage.get("total_tokens", input_tokens + output_tokens)),
                    )
                    completed = True
                    yield ProviderEvent(
                        "completed",
                        usage=usage,
                        provider_items=tuple(output),
                        model=final.get("model", model),
                        request_id=request_id,
                    )
            if not completed:
                raise ProviderError(
                    "The Responses stream ended without response.completed; "
                    "this reply is incomplete.",
                    request_id=request_id,
                )
