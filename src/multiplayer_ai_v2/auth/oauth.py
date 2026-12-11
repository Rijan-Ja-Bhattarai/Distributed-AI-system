import asyncio
import base64
import hashlib
import hmac
import secrets
import time
import webbrowser
from dataclasses import dataclass, replace
from urllib.parse import urlencode, urlsplit

import aiohttp
import jwt
from aiohttp import web

from ..config import ProviderConfig
from ..http_utils import read_limited
from ..models import AuthStatus, HubError, ProviderError
from ..security import Redactor
from .credentials import Credentials, CredentialStore

RESOURCE = "https://api.openai.com/v1"
DIRECT_SCOPE = "chatgpt.tokens.use.direct"


@dataclass(frozen=True)
class OAuthSpec:
    kind: str
    issuer: str
    discovery: str
    authorize: str
    token: str
    scopes: tuple[str, ...]
    trusted_hosts: frozenset[str]


OPENAI = OAuthSpec(
    "openai",
    "https://auth.openai.com",
    "https://auth.openai.com/.well-known/openid-configuration",
    "https://auth.openai.com/api/accounts/authorize",
    "https://auth.openai.com/api/accounts/oauth/token",
    ("openid", "profile", "email", "offline_access", "resource.invoke", DIRECT_SCOPE),
    frozenset({"auth.openai.com"}),
)
TERMINAL_REFRESH_ERRORS = frozenset(
    {
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    }
)


class OAuthManager:
    def __init__(
        self,
        config: ProviderConfig,
        store: CredentialStore,
        session: aiohttp.ClientSession,
        redactor: Redactor,
    ) -> None:
        self.config, self.store, self.session, self.redactor = config, store, session, redactor
        if config.kind != "openai":
            raise HubError("Only ChatGPT OAuth is supported in this version")
        self.spec = OPENAI
        self.key = f"{config.kind}.{config.account}"
        self._metadata: dict | None = None
        self._jwks: dict | None = None
        self._jwks_time = 0.0

    def _remember(self, record: Credentials | None) -> None:
        if record:
            for value in (record.access_token, record.refresh_token, record.id_token):
                self.redactor.add(value)

    def _trusted_url(self, url: str) -> str:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in self.spec.trusted_hosts
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
        ):
            raise HubError("OAuth discovery returned an untrusted endpoint")
        return url

    async def _json(self, method: str, url: str, *, data: dict | None = None) -> dict:
        try:
            async with self.session.request(
                method,
                self._trusted_url(url),
                data=data,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                raw = await read_limited(response.content, 200_000)
                try:
                    import json

                    body = json.loads(raw)
                except ValueError, UnicodeDecodeError:
                    body = {}
                if response.status != 200:
                    code = body.get("error") if isinstance(body, dict) else None
                    code = (
                        code
                        if isinstance(code, str)
                        and code in (TERMINAL_REFRESH_ERRORS | {"invalid_client", "access_denied"})
                        else "oauth_request_failed"
                    )
                    raise ProviderError(
                        "OAuth request failed; check host sign-in and provider availability",
                        status=response.status,
                        code=code,
                    )
                if not isinstance(body, dict):
                    raise HubError("Invalid OAuth server response")
                return body
        except aiohttp.ClientError, TimeoutError:
            raise HubError(
                "Cannot reach the OAuth server; existing credentials were preserved"
            ) from None

    async def metadata(self) -> dict:
        if self._metadata is None:
            data = await self._json("GET", self.spec.discovery)
            if data.get("issuer") != self.spec.issuer:
                raise HubError("OAuth discovery issuer did not match the provider")
            self._trusted_url(data.get("jwks_uri", ""))
            self._trusted_url(data.get("revocation_endpoint", ""))
            self._metadata = data
        return self._metadata

    async def validate_identity(
        self, token: str, client_id: str, *, nonce: str | None = None, subject: str | None = None
    ) -> dict:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not header.get("kid"):
                raise ValueError
            metadata = await self.metadata()
            if self._jwks is None or time.monotonic() - self._jwks_time > 3600:
                self._jwks = await self._json("GET", metadata["jwks_uri"])
                self._jwks_time = time.monotonic()
            key = next(
                (k for k in self._jwks.get("keys", []) if k.get("kid") == header["kid"]), None
            )
            if key is None:
                self._jwks = await self._json("GET", metadata["jwks_uri"])
                key = next(
                    (k for k in self._jwks.get("keys", []) if k.get("kid") == header["kid"]), None
                )
            if key is None or key.get("use", "sig") != "sig":
                raise ValueError
            claims = jwt.decode(
                token,
                jwt.PyJWK.from_dict(key, algorithm="RS256").key,
                algorithms=["RS256"],
                audience=client_id,
                issuer=self.spec.issuer,
                leeway=15,
                options={"require": ["iss", "aud", "sub", "exp", "iat"]},
            )
            if not isinstance(claims["sub"], str) or not claims["sub"]:
                raise ValueError
            if nonce is not None and not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
                raise ValueError
            if subject is not None and not hmac.compare_digest(claims["sub"], subject):
                raise ValueError
            if (
                isinstance(claims["aud"], list)
                and len(claims["aud"]) > 1
                and claims.get("azp") != client_id
            ):
                raise ValueError
            return claims
        except jwt.PyJWTError, ValueError, TypeError, KeyError:
            raise HubError(
                "ID-token validation failed; the saved account was not replaced"
            ) from None

    def authorization_params(
        self,
        record: Credentials,
        redirect_uri: str,
        state: str,
        nonce: str,
        verifier: str,
        *,
        consent: bool = False,
    ) -> dict:
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        params = {
            "client_id": record.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.spec.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        params.update(resource=RESOURCE, ext_agent_host_id=record.host_id)
        if record.client_id == "dynamic_agent_client":
            params["agent_name_hint"] = "Personal AI Conversation Hub"
        elif record.id_token:
            params["id_token_hint"] = record.id_token
        if consent:
            params["prompt"] = "consent"
        if record.email:
            params["login_hint"] = record.email
        return params

    def callback_client(self, query: dict, pending: Credentials, state: str) -> str:
        if not hmac.compare_digest(str(query.get("state", "")), state):
            raise HubError("OAuth state mismatch")
        if query.get("error"):
            raise HubError("Sign-in was declined; no account was changed")
        if not query.get("code"):
            raise HubError("OAuth callback did not contain an authorization code")
        supplied = query.get("client_id")
        if pending.client_id == "dynamic_agent_client":
            if not isinstance(supplied, str) or not supplied or supplied == "dynamic_agent_client":
                raise HubError("Registration did not return an issued client ID")
            return supplied
        if supplied is not None and supplied != pending.client_id:
            raise HubError("OAuth callback changed the selected client registration")
        return pending.client_id

    async def login(
        self, *, port: int = 0, consent: bool = False, max_wait_seconds: int = 180
    ) -> AuthStatus:
        host_id = await self.store.host_id()
        async with self.store.lock(self.key):
            saved = self.store.load(self.key)
        self._remember(saved)
        client_id = saved.client_id if saved else "dynamic_agent_client"
        if not client_id:
            raise HubError(
                "The saved ChatGPT client registration is invalid; use a new account label"
            )
        pending = replace(saved) if saved else Credentials(client_id, host_id)
        pending.host_id = host_id
        state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
        future = asyncio.get_running_loop().create_future()

        async def callback(request: web.Request) -> web.Response:
            if len(request.query_string) > 16_000 or any(
                len(request.query.getall(key)) != 1 for key in request.query
            ):
                return web.Response(status=400, text="Invalid callback")
            if not hmac.compare_digest(request.query.get("state", ""), state):
                return web.Response(status=400, text="Invalid sign-in state")
            if not future.done():
                future.set_result(dict(request.query))
            return web.Response(
                text="Authorization received. Return to the host application.",
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )

        app = web.Application(client_max_size=16_000)
        app.router.add_get("/auth/callback", callback)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", port).start()
            redirect = f"http://127.0.0.1:{runner.addresses[0][1]}/auth/callback"
            params = self.authorization_params(
                pending, redirect, state, nonce, verifier, consent=consent
            )
            url = self.spec.authorize + "?" + urlencode(params)
            if not await asyncio.to_thread(webbrowser.open, url):
                raise HubError(
                    "Could not open the system browser; run sign-in on a host with a browser"
                )
            try:
                query = await asyncio.wait_for(future, max_wait_seconds)
            except TimeoutError:
                raise HubError("Sign-in timed out; run login again") from None
            issued = self.callback_client(query, pending, state)
            if saved is None:
                # Keep a completed dynamic registration even if code exchange fails. It
                # remains unverified/inactive until a later ID token is validated.
                async with self.store.lock(self.key):
                    current = self.store.load(self.key)
                    if current is not None and current.client_id != issued:
                        raise HubError(
                            "Another sign-in changed this account label; try a new label"
                        )
                    if current is None:
                        self.store.save(self.key, Credentials(issued, host_id))
            form = {
                "grant_type": "authorization_code",
                "client_id": issued,
                "code": query["code"],
                "code_verifier": verifier,
                "redirect_uri": redirect,
            }
            self._extend_form(form)
            body = await self._json("POST", self.spec.token, data=form)
            record = await self._credentials(body, replace(pending, client_id=issued), nonce=nonce)
            async with self.store.lock(self.key):
                current = self.store.load(self.key)
                if current and (
                    current.client_id != record.client_id
                    or (current.subject and current.subject != record.subject)
                ):
                    raise HubError(
                        "Another account is already saved under this label; use a new label"
                    )
                self.store.save(self.key, record)
            return self.status()
        finally:
            await runner.cleanup()

    def _extend_form(self, form: dict) -> None:
        form["resource"] = RESOURCE

    async def _credentials(
        self, body: dict, old: Credentials, *, nonce: str | None = None
    ) -> Credentials:
        access = body.get("access_token")
        refresh = body.get("refresh_token") or (old.refresh_token if nonce is not None else None)
        identity = body.get("id_token") or (old.id_token if nonce is None else None)
        if (
            not all(isinstance(v, str) and v for v in (access, refresh, identity))
            or str(body.get("token_type", "")).lower() != "bearer"
        ):
            raise HubError(
                "Provider did not return renewable OAuth credentials; sign in with offline consent"
            )
        for value in (access, refresh, identity):
            self.redactor.add(value)
        if nonce is not None or body.get("id_token"):
            claims = await self.validate_identity(
                identity, old.client_id, nonce=nonce, subject=old.subject
            )
            subject, email = claims["sub"], claims.get("email")
        else:
            subject, email = old.subject, old.email
        if nonce is not None and "scope" not in body:
            scopes = ()  # A valid identity does not imply plan-usage permission.
        else:
            scope = body.get("scope")
            scopes = tuple(scope.split()) if isinstance(scope, str) else old.scopes
        try:
            expires = float(body["expires_in"])
            earliest = float(body.get("earliest_refresh_at", 0))
            if not 0 < expires <= 86_400 or earliest < 0:
                raise ValueError
        except ValueError, TypeError, KeyError:
            raise HubError("Invalid OAuth token lifetime") from None
        return Credentials(
            old.client_id,
            old.host_id,
            subject,
            email,
            access,
            refresh,
            identity,
            time.time() + expires,
            earliest,
            scopes,
        )

    def status(self) -> AuthStatus:
        record = self.store.load(self.key)
        self._remember(record)
        if not record or not record.access_token:
            return AuthStatus("signed_out", "Run the host auth login command")
        required = {DIRECT_SCOPE, "resource.invoke"}
        if not required <= set(record.scopes):
            return AuthStatus(
                "permission_required",
                "Saved sign-in lacks inference permission; authorize it on the host",
            )
        return AuthStatus(
            "signed_in", "Credentials saved locally; validity is checked on the next request"
        )

    async def access_token(self, *, rejected_token: str | None = None) -> str:
        async with self.store.lock(self.key):
            record = self.store.load(self.key)
            self._remember(record)
            if not record or not record.access_token or not record.refresh_token:
                raise HubError("Sign in to this provider using the host auth login command")
            required = {DIRECT_SCOPE, "resource.invoke"}
            if not required <= set(record.scopes):
                raise HubError(
                    "Inference permission is missing; authorize it with host auth login --consent"
                )
            refresh = record.expires_at <= time.time() + 60 or rejected_token == record.access_token
            if refresh:
                if time.time() < record.earliest_refresh_at:
                    if record.expires_at <= time.time() or rejected_token == record.access_token:
                        raise HubError("Provider token is not yet renewable; retry later")
                else:
                    form = {
                        "grant_type": "refresh_token",
                        "client_id": record.client_id,
                        "refresh_token": record.refresh_token,
                    }
                    self._extend_form(form)
                    try:
                        body = await self._json("POST", self.spec.token, data=form)
                    except ProviderError as error:
                        if error.code in TERMINAL_REFRESH_ERRORS:
                            record.clear_tokens()
                            self.store.save(self.key, record)
                            raise HubError(
                                "OAuth session expired or was revoked; sign in again on the host"
                            ) from None
                        raise
                    record = await self._credentials(body, record)
                    self.store.save(self.key, record)
            if not required <= set(record.scopes):
                raise HubError(
                    "Refreshed sign-in lacks inference permission; authorize it on the host"
                )
            return record.access_token

    async def logout(self) -> bool:
        async with self.store.lock(self.key):
            record = self.store.load(self.key)
            if record is None:
                return True
            self._remember(record)
            revoked = not bool(record.refresh_token)
            if record.refresh_token:
                try:
                    endpoint = (await self.metadata())["revocation_endpoint"]
                except HubError:
                    record.clear_tokens()
                    self.store.save(self.key, record)
                    return False
                form = {"token": record.refresh_token}
                form.update(token_type_hint="refresh_token", client_id=record.client_id)
                for attempt in range(3):
                    try:
                        async with self.session.post(
                            self._trusted_url(endpoint),
                            data=form,
                            allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=15),
                        ) as response:
                            if response.status == 200:
                                revoked = True
                                break
                            if response.status < 500:
                                break
                    except aiohttp.ClientError, TimeoutError:
                        pass
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (2**attempt))
            record.clear_tokens()
            self.store.save(self.key, record)
            return revoked
