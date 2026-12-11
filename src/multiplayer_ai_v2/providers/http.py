import asyncio
import codecs
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import aiohttp

from ..auth.oauth import OAuthManager
from ..http_utils import read_limited
from ..models import ProviderError

USAGE_URL = "https://chatgpt.com/settings/usage"


def _safe(value, limit: int = 120) -> str | None:
    return (
        value
        if isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_.\[\]/:-]{1," + str(limit) + "}", value)
        else None
    )


def retry_delay(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, min(float(value.rstrip("s")), 86_400))
    except ValueError:
        try:
            return max(
                0.0, min((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds(), 86_400)
            )
        except ValueError, TypeError, OverflowError:
            return None


def api_error(
    body: dict,
    *,
    status: int | None = None,
    request_id: str | None = None,
    retry_after: float | None = None,
) -> ProviderError:
    error = body.get("error", body if body.get("type") == "error" else {})
    error = error if isinstance(error, dict) else {}
    code = _safe(error.get("code")) or _safe(error.get("status"))
    param = _safe(error.get("param"))
    if retry_after is None:
        for detail in error.get("details", []) if isinstance(error.get("details"), list) else []:
            if isinstance(detail, dict) and str(detail.get("@type", "")).endswith("RetryInfo"):
                retry_after = retry_delay(detail.get("retryDelay"))
    messages = {
        "subscription_sharing_user_not_eligible": (
            "ChatGPT plan usage is unavailable for this account or workspace policy."
        ),
        "subscription_sharing_usage_limit_exceeded": (
            f"ChatGPT app/plan usage limit reached. Check {USAGE_URL}; "
            "use !retry when ready. No reset time was inferred."
        ),
        "subscription_sharing_usage_unavailable": (
            "ChatGPT usage availability could not be checked; retry later."
        ),
        "subscription_sharing_user_unavailable": (
            "ChatGPT account information is temporarily unavailable; retry later."
        ),
        "subscription_sharing_unsupported_capability": (
            "This model or request option is unsupported by ChatGPT plan usage. "
            "Check model and reasoning settings."
        ),
        "subscription_sharing_route_not_supported": (
            "The provider rejected this API route; verify the integration on the host."
        ),
        "subscription_sharing_invalid_user": (
            "The provider could not validate this account. Check host sign-in and permissions."
        ),
        "chatpass_v2_scope_not_authorized": (
            "The ChatGPT grant does not authorize this request; review host OAuth consent."
        ),
        "chatpass_v2_invalid_authorization_context": (
            "The ChatGPT authorization context is invalid; review the host registration."
        ),
    }
    message = messages.get(code)
    if message is None:
        if status == 401 or code == "UNAUTHENTICATED":
            message = (
                "Authentication was rejected. Check the saved account and "
                "granted OAuth permissions on the host."
            )
        elif status == 403 or code == "PERMISSION_DENIED":
            message = (
                "Provider access is restricted. Check account eligibility, "
                "project/region policy, and OAuth permissions."
            )
        elif status == 429 or code == "RESOURCE_EXHAUSTED":
            message = (
                "Provider quota/rate limit reached; retry later. "
                "Check the provider's usage settings."
            )
        elif status in (500, 502, 503, 504) or code in ("UNAVAILABLE", "INTERNAL"):
            message = (
                "The provider is temporarily unavailable; retry later. Your sign-in was preserved."
            )
        else:
            message = (
                "Provider request failed. Check the selected model, "
                "input types, and reasoning setting."
            )
    return ProviderError(
        message,
        status=status,
        code=code,
        param=param,
        request_id=_safe(request_id),
        retry_after=retry_after,
        shape="error"
        if "error" in body or body.get("type") == "error"
        else "detail"
        if "detail" in body
        else "other",
    )


class RateGate:
    def __init__(self) -> None:
        self.paused = False
        self.until = 0.0
        self.headers: dict[str, str] = {}

    def check(self) -> None:
        if self.paused:
            raise ProviderError(
                "ChatGPT plan requests are paused after a usage limit. "
                f"Check {USAGE_URL} and use !retry when ready.",
                status=429,
                code="subscription_sharing_usage_limit_exceeded",
            )
        if time.monotonic() < self.until:
            seconds = max(1, int(self.until - time.monotonic()) + 1)
            raise ProviderError(
                f"Provider rate limit: retry in about {seconds} seconds.",
                status=429,
                retry_after=float(seconds),
            )

    def record(self, error: ProviderError) -> None:
        if error.code == "subscription_sharing_usage_limit_exceeded":
            self.paused = True
        elif error.status == 429 or error.code == "RESOURCE_EXHAUSTED":
            self.until = time.monotonic() + (
                error.retry_after if error.retry_after is not None else 5
            )

    def clear(self) -> None:
        self.paused, self.until = False, 0.0


async def sse_json(chunks: AsyncIterator[bytes]) -> AsyncIterator[dict]:
    """Decode SSE across arbitrary UTF-8/network boundaries; never accept raw logs."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    buffer, data = "", []
    event_bytes, total_bytes = 0, 0

    def parse() -> dict | None:
        joined = "\n".join(data)
        if not joined or joined == "[DONE]":
            return None
        try:
            value = json.loads(joined)
        except ValueError:
            raise ProviderError("The provider sent an invalid stream event") from None
        if not isinstance(value, dict):
            raise ProviderError("The provider sent an invalid stream event")
        return value

    try:
        async for chunk in chunks:
            total_bytes += len(chunk)
            event_bytes += len(chunk)
            if total_bytes > 40_000_000 or event_bytes > 10_000_000:
                raise ProviderError("Provider response exceeded the stream size limit")
            buffer += decoder.decode(chunk)
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.rstrip("\r").removeprefix("\ufeff")
                if not line:
                    value = parse()
                    data, event_bytes = [], len(buffer.encode("utf-8"))
                    if value is not None:
                        yield value
                elif line.startswith("data:"):
                    data.append(line[5:].removeprefix(" "))
        buffer += decoder.decode(b"", final=True)
    except UnicodeError:
        raise ProviderError("The provider sent invalid UTF-8") from None
    if buffer.startswith("data:"):
        data.append(buffer[5:].removeprefix(" ").rstrip("\r"))
    value = parse()
    if value is not None:
        yield value


class ProviderHTTP:
    def __init__(self, session: aiohttp.ClientSession, oauth: OAuthManager) -> None:
        self.session, self.oauth = session, oauth
        self.gate = RateGate()

    @asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        *,
        payload: dict | None = None,
        extra_headers: dict | None = None,
    ):
        self.gate.check()
        token = await self.oauth.access_token()
        auth_retried, retries = False, 0
        while True:
            headers = {
                "Authorization": "Bearer " + token,
                "Accept": "text/event-stream" if payload else "application/json",
            }
            headers.update(extra_headers or {})
            try:
                async with self.session.request(
                    method,
                    url,
                    json=payload,
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60),
                ) as response:
                    self.gate.headers = {
                        key.lower(): value[:80]
                        for key, value in response.headers.items()
                        if key.lower().startswith("x-ratelimit-")
                    }
                    if response.status == 401 and not auth_retried:
                        auth_retried = True
                        response.release()
                        token = await self.oauth.access_token(rejected_token=token)
                        continue
                    if not 200 <= response.status < 300:
                        raw = await read_limited(response.content, 64_000)
                        try:
                            body = json.loads(raw)
                            body = body if isinstance(body, dict) else {}
                        except ValueError, UnicodeError:
                            body = {}
                        error = api_error(
                            body,
                            status=response.status,
                            request_id=response.headers.get("x-request-id"),
                            retry_after=retry_delay(response.headers.get("Retry-After")),
                        )
                        self.gate.record(error)
                        if (
                            response.status in (500, 502, 503, 504)
                            and retries < 2
                            and error.code not in ("subscription_sharing_user_not_eligible",)
                        ):
                            delay = (
                                error.retry_after
                                if error.retry_after is not None
                                else 0.5 * (2**retries)
                            )
                            if delay <= 3:
                                retries += 1
                                await asyncio.sleep(delay)
                                continue
                        raise error
                    yield response
                    return
            except aiohttp.ClientError, TimeoutError:
                # Never replay a request after a stream has opened; it may have been billed.
                raise ProviderError(
                    "The provider connection was interrupted; this reply is incomplete. "
                    "Retry explicitly."
                ) from None

    async def get_json(self, url: str, *, headers: dict | None = None) -> dict:
        async with self.request("GET", url, extra_headers=headers) as response:
            raw = await read_limited(response.content, 2_000_000)
            try:
                value = json.loads(raw)
            except ValueError, UnicodeError:
                raise ProviderError("Invalid provider model catalog") from None
            if not isinstance(value, dict):
                raise ProviderError("Invalid provider model catalog")
            return value

    def usage_status(self) -> str:
        if self.gate.paused:
            return (
                f"ChatGPT plan requests paused. Check {USAGE_URL}; !retry clears the local pause."
            )
        if self.gate.until > time.monotonic():
            return f"Provider cooldown: {int(self.gate.until - time.monotonic()) + 1} seconds."
        return "No local provider cooldown. Actual limits are controlled by the provider."
