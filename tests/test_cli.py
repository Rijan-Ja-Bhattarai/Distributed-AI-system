import sys
from unittest.mock import AsyncMock, patch

import pytest

from multiplayer_ai_v2.cli import main
from multiplayer_ai_v2.models import AuthStatus


@pytest.mark.parametrize(
    "arguments,provider,account,port,consent",
    [
        (["login"], "openai", "personal", 0, False),
        (["login", "work"], "openai", "work", 0, False),
        (["auth", "login", "openai"], "openai", "personal", 0, False),
        (["auth", "login", "work"], "openai", "work", 0, False),
        (
            ["login", "openai", "--account", "second", "--port", "1455", "--consent"],
            "openai",
            "second",
            1455,
            True,
        ),
    ],
)
def test_login_commands_reach_selected_oauth_provider_without_network(
    tmp_path,
    arguments,
    provider,
    account,
    port,
    consent,
):
    config = tmp_path / "assistants.yaml"
    config.write_text(
        "providers:\n  openai: {kind: openai}\n  work: {kind: openai, account: work}\n"
        "assistants:\n  - id: chatgpt\n    provider: openai\n    token_env: CHATGPT_TOKEN\n",
        encoding="utf-8",
    )
    with (
        patch.object(sys, "argv", ["ai-hub", "--config", str(config), *arguments]),
        patch("multiplayer_ai_v2.cli.OAuthManager") as manager,
        patch("aiohttp.ClientSession._request", new_callable=AsyncMock) as request,
    ):
        manager.return_value.login = AsyncMock(return_value=AuthStatus("signed_in", "Saved"))
        with pytest.raises(SystemExit) as result:
            main()
        assert result.value.code == 0
        settings = manager.call_args.args[0]
        assert settings.kind == provider
        assert settings.account == account
        manager.return_value.login.assert_awaited_once_with(port=port, consent=consent)
        request.assert_not_awaited()
