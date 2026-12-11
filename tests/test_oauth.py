import asyncio
import json
import os
import time
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import aiohttp
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from multiplayer_ai_v2.auth.credentials import Credentials, CredentialStore
from multiplayer_ai_v2.auth.oauth import DIRECT_SCOPE, OAuthManager
from multiplayer_ai_v2.config import ProviderConfig
from multiplayer_ai_v2.models import HubError, ProviderError
from multiplayer_ai_v2.security import Redactor


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def oauth(tmp_path, signing_key):
    manager = OAuthManager(
        ProviderConfig("openai"), CredentialStore(tmp_path / "auth"), AsyncMock(), Redactor()
    )
    key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    key.update(kid="test-key", use="sig")
    manager._metadata = {
        "issuer": manager.spec.issuer,
        "jwks_uri": "https://auth.openai.com/.well-known/jwks.json",
        "revocation_endpoint": "https://auth.openai.com/api/accounts/oauth/revoke",
    }
    manager._jwks = {"keys": [key]}
    manager._jwks_time = time.monotonic()
    return manager


def identity(
    signing_key, *, nonce="test-nonce", client_id="oaiapp_test", subject="user-1", **overrides
):
    claims = {
        "iss": "https://auth.openai.com",
        "aud": client_id,
        "sub": subject,
        "exp": int(time.time()) + 3600,
        "iat": int(time.time()),
        "nonce": nonce,
        "email": "person@example.com",
    }
    claims.update(overrides)
    return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "test-key"})


async def saved_record(manager, signing_key, *, expired=False):
    record = Credentials(
        "oaiapp_test",
        await manager.store.host_id(),
        "user-1",
        "person@example.com",
        "old-access-token",
        "old-refresh-token",
        identity(signing_key),
        time.time() - 5 if expired else time.time() + 3600,
        0,
        tuple(manager.spec.scopes),
    )
    manager.store.save(manager.key, record)
    return record


async def test_host_id_and_protected_credentials_survive_restart(oauth, signing_key):
    record = await saved_record(oauth, signing_key)
    other = CredentialStore(oauth.store.directory)
    assert await other.host_id() == record.host_id
    assert other.load(oauth.key).refresh_token == "old-refresh-token"
    data = (oauth.store.directory / (oauth.key + ".dat")).read_bytes()
    if os.name == "nt":
        assert b"old-refresh-token" not in data
        assert data.startswith(b"AHDPAPI1")
    else:
        assert (oauth.store.directory / (oauth.key + ".dat")).stat().st_mode & 0o077 == 0
    assert "old-refresh" not in repr(record)


def test_unreadable_credentials_are_not_reported_as_signed_out(oauth):
    path = Mock()
    path.stat.side_effect = PermissionError("private file")
    with patch.object(oauth.store, "_path", return_value=path):
        with pytest.raises(HubError, match="Cannot access saved OAuth credentials"):
            oauth.status()


def test_authorization_uses_documented_dynamic_client_pkce_host_and_scopes(oauth):
    pending = Credentials("dynamic_agent_client", "urn:uuid:11111111-1111-4111-8111-111111111111")
    params = oauth.authorization_params(
        pending, "http://127.0.0.1:5555/auth/callback", "state", "nonce", "verifier"
    )
    assert params["client_id"] == "dynamic_agent_client"
    assert params["resource"] == "https://api.openai.com/v1"
    assert params["code_challenge_method"] == "S256"
    assert params["ext_agent_host_id"] == pending.host_id
    assert DIRECT_SCOPE in params["scope"]
    returning = replace(pending, client_id="oaiapp_test", id_token="retained-id-token")
    params = oauth.authorization_params(
        returning, "http://127.0.0.1:5555/auth/callback", "s", "n", "v"
    )
    assert "agent_name_hint" not in params
    assert params["id_token_hint"] == "retained-id-token"


@pytest.mark.parametrize(
    "query,message",
    [
        ({"state": "wrong", "code": "code", "client_id": "oaiapp_test"}, "state"),
        ({"state": "expected", "error": "access_denied"}, "declined"),
        ({"state": "expected", "code": "code"}, "issued client"),
    ],
)
def test_invalid_callbacks_cannot_register_an_account(oauth, query, message):
    with pytest.raises(HubError, match=message):
        oauth.callback_client(query, Credentials("dynamic_agent_client", "host"), "expected")


def test_returning_callback_cannot_replace_client_registration(oauth):
    with pytest.raises(HubError, match="changed"):
        oauth.callback_client(
            {"state": "s", "code": "code", "client_id": "attacker"},
            Credentials("oaiapp_selected", "host"),
            "s",
        )


@pytest.mark.parametrize(
    "overrides,nonce,subject",
    [
        ({"aud": "wrong-client"}, "test-nonce", None),
        ({"iss": "https://attacker.example"}, "test-nonce", None),
        ({"exp": 1}, "test-nonce", None),
        ({}, "wrong-nonce", None),
        ({}, "test-nonce", "other-user"),
    ],
)
async def test_identity_signature_claims_nonce_and_account_are_validated(
    oauth, signing_key, overrides, nonce, subject
):
    token = identity(signing_key, **overrides)
    with pytest.raises(HubError, match="validation failed"):
        await oauth.validate_identity(token, "oaiapp_test", nonce=nonce, subject=subject)


async def test_concurrent_refresh_rotates_once_and_reloads_saved_credentials(oauth, signing_key):
    original = await saved_record(oauth, signing_key, expired=True)
    oauth._json = AsyncMock(
        return_value={
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )
    tokens = await asyncio.gather(*(oauth.access_token() for _ in range(12)))
    assert set(tokens) == {"new-access-token"}
    oauth._json.assert_awaited_once()
    form = oauth._json.call_args.kwargs["data"]
    assert form["client_id"] == original.client_id
    assert form["refresh_token"] == original.refresh_token
    assert form["resource"] == "https://api.openai.com/v1"
    assert "scope" not in form
    assert oauth.store.load(oauth.key).refresh_token == "new-refresh-token"
    assert "new-access-token" not in oauth.redactor.redact("new-access-token")


@pytest.mark.parametrize("code", ["invalid_grant", "refresh_token_reused", "refresh_token_expired"])
async def test_terminal_refresh_errors_clear_tokens_but_keep_registration(oauth, signing_key, code):
    record = await saved_record(oauth, signing_key, expired=True)
    oauth._json = AsyncMock(side_effect=ProviderError("safe OAuth error", code=code, status=400))
    with pytest.raises(HubError, match="expired or was revoked"):
        await oauth.access_token()
    saved = oauth.store.load(oauth.key)
    assert saved.client_id == record.client_id
    assert saved.host_id == record.host_id
    assert saved.access_token is saved.refresh_token is saved.id_token is None


async def test_transient_refresh_failure_preserves_tokens(oauth, signing_key):
    await saved_record(oauth, signing_key, expired=True)
    oauth._json = AsyncMock(side_effect=ProviderError("temporary", status=503))
    with pytest.raises(ProviderError):
        await oauth.access_token()
    assert oauth.store.load(oauth.key).refresh_token == "old-refresh-token"


async def test_refresh_cannot_silently_drop_plan_permission_and_invoke_model(oauth, signing_key):
    await saved_record(oauth, signing_key, expired=True)
    oauth._json = AsyncMock(
        return_value={
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "openid profile email",
        }
    )
    with pytest.raises(HubError, match="lacks inference permission"):
        await oauth.access_token()
    assert oauth.store.load(oauth.key).subject == "user-1"


async def test_signout_clears_local_tokens_even_if_discovery_is_offline(oauth, signing_key):
    await saved_record(oauth, signing_key)
    oauth.metadata = AsyncMock(side_effect=HubError("offline"))
    assert await oauth.logout() is False
    record = oauth.store.load(oauth.key)
    assert record.access_token is record.refresh_token is record.id_token is None
    assert record.client_id == "oaiapp_test"


async def test_missing_plan_permission_stops_inference_without_discarding_identity(
    oauth, signing_key
):
    record = await saved_record(oauth, signing_key)
    record.scopes = ("openid", "profile", "email")
    oauth.store.save(oauth.key, record)
    assert oauth.status().state == "permission_required"
    with pytest.raises(HubError, match="permission is missing"):
        await oauth.access_token()
    assert oauth.store.load(oauth.key).subject == "user-1"


async def test_loopback_login_validates_state_and_stores_issued_registration(oauth, signing_key):
    capture = {}
    loop = asyncio.get_running_loop()

    async def send_callback(params):
        async with aiohttp.ClientSession() as client:
            async with client.get(
                params["redirect_uri"], params={"state": "wrong", "code": "bad"}
            ) as response:
                assert response.status == 400
            async with client.get(
                params["redirect_uri"],
                params={"state": params["state"], "code": "the-code", "client_id": "oaiapp_test"},
            ) as response:
                assert response.status == 200

    def browser(url):
        capture.update({key: values[0] for key, values in parse_qs(urlsplit(url).query).items()})
        capture["callback_task"] = asyncio.run_coroutine_threadsafe(send_callback(capture), loop)
        return True

    async def token_response(method, url, *, data):
        assert url == "https://auth.openai.com/api/accounts/oauth/token"
        assert data["client_id"] == "oaiapp_test"
        assert data["redirect_uri"] == capture["redirect_uri"]
        assert data["grant_type"] == "authorization_code"
        return {
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "id_token": identity(signing_key, nonce=capture["nonce"]),
            "expires_in": 3600,
            "token_type": "Bearer",
            "scope": " ".join(oauth.spec.scopes),
        }

    oauth._json = token_response
    with patch("multiplayer_ai_v2.auth.oauth.webbrowser.open", side_effect=browser):
        status = await oauth.login()
    await asyncio.wrap_future(capture["callback_task"])
    assert status.state == "signed_in"
    record = oauth.store.load(oauth.key)
    assert record.subject == "user-1" and record.client_id == "oaiapp_test"
    assert record.host_id == await oauth.store.host_id()
