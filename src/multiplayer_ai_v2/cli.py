import argparse
import asyncio
import logging
import os
import re
import sys
from dataclasses import replace
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

from .auth.credentials import CredentialStore
from .auth.oauth import OAuthManager
from .config import ConfigError, HubConfig, load_config
from .core import ConversationHub
from .models import HubError
from .providers import OpenAIProvider, ProviderRegistry
from .providers.http import ProviderHTTP
from .security import RedactingFormatter, Redactor
from .storage import Database


def build_registry(
    config: HubConfig, session: aiohttp.ClientSession, store: CredentialStore, redactor: Redactor
) -> ProviderRegistry:
    registry = ProviderRegistry()
    managers, transports = {}, {}
    for name, settings in config.providers.items():
        key = settings.kind, settings.account
        # Assistants/providers sharing an account also share refresh serialization,
        # HTTP connections, and usage-limit pauses.
        if key not in managers:
            managers[key] = OAuthManager(settings, store, session, redactor)
            transports[key] = ProviderHTTP(session, managers[key])
        http = transports[key]
        registry.register(name, OpenAIProvider(http))
    return registry


async def run(args: argparse.Namespace) -> int:
    path = args.config.resolve()
    load_dotenv(path.parent / ".env", override=False)
    config = load_config(path)
    redactor = Redactor()
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(redactor))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for logger in ("discord", "aiohttp", "aiohttp.access", "aiohttp.client"):
        logging.getLogger(logger).setLevel(logging.CRITICAL)
    if args.command == "validate":
        print(f"Configuration valid: {len(config.assistants)} conversational assistants.")
        if not all(
            (
                config.discord.allowed_users,
                config.discord.allowed_guilds,
                config.discord.allowed_channels,
            )
        ):
            print("Discord access is disabled until all three allowlists are filled.")
        return 0
    store = CredentialStore(config.credentials_dir)
    async with aiohttp.ClientSession(
        headers={"User-Agent": "PersonalAIConversationHub/0.2"}
    ) as session:
        registry = build_registry(config, session, store, redactor)
        if args.command in ("auth", "login"):
            action = args.action or "status"
            if action == "accounts":
                for key in store.labels():
                    if not key.startswith("openai."):
                        continue
                    record = store.load(key)
                    print(
                        f"{key}: {record.email or 'unverified account'}; "
                        f"{'signed in' if record.access_token else 'signed out'}"
                    )
                return 0
            names = [args.provider] if getattr(args, "provider", None) else list(config.providers)
            for name in names:
                if name not in config.providers:
                    raise HubError("Provider is missing from the configuration")
                settings = config.providers[name]
                if getattr(args, "account", None):
                    settings = replace(settings, account=args.account)
                oauth = OAuthManager(settings, store, session, redactor)
                if action == "login":
                    print(
                        "Continue with ChatGPT "
                        "in the host browser. Waiting for the loopback callback…",
                        flush=True,
                    )
                    status = await oauth.login(port=args.port, consent=args.consent)
                elif action == "logout":
                    revoked = await oauth.logout()
                    print(
                        f"{name}/{settings.account}: local tokens cleared; "
                        + (
                            "remote revocation confirmed."
                            if revoked
                            else "remote revocation was not confirmed. "
                            "Disconnect the app in provider settings."
                        )
                    )
                    continue
                else:
                    status = oauth.status()
                print(f"{name}/{settings.account}: {status.state}. {status.detail}")
            return 0
        if args.command == "models":
            for model in await registry.get(args.provider).models():
                print(f"{model['id']}\t{model['name']}")
            return 0
        if args.command == "doctor":
            missing = False
            for name, settings in config.providers.items():
                status = registry.get(name).auth_status()
                print(f"{name}/{settings.account}: {status.state}")
                missing |= status.state != "signed_in"
            tokens = []
            for assistant in config.assistants:
                token = os.getenv(assistant.token_env, "").strip()
                tokens.append(token)
                print(
                    f"{assistant.id}: Discord token {'set' if token else 'missing'} "
                    f"({assistant.token_env})"
                )
                missing |= not bool(token)
            if len([t for t in tokens if t]) != len(set(t for t in tokens if t)):
                print("Duplicate bot tokens: each assistant needs its own bot.")
                missing = True
            allowed = all(
                (
                    config.discord.allowed_users,
                    config.discord.allowed_guilds,
                    config.discord.allowed_channels,
                )
            )
            print(
                f"Discord allowlists: {'configured' if allowed else 'incomplete (access denied)'}"
            )
            print("Local checks only. No model request or billing change was made.")
            return int(missing or not allowed)
        from .interfaces.discord import serve_discord

        hub = ConversationHub(config, registry, Database(config.database), redactor)
        try:
            await hub.initialize()
            await serve_discord(hub)
        finally:
            await hub.close()
    return 0


def _account(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
        raise argparse.ArgumentTypeError("Account labels must be lowercase identifiers")
    return value


def _login_arguments(parser: argparse.ArgumentParser, *, default_provider: bool = False) -> None:
    if default_provider:
        parser.add_argument(
            "provider",
            nargs="?",
            default="openai",
            help="Configured provider name (default: openai)",
        )
    else:
        parser.add_argument("provider")
    parser.add_argument("--account", type=_account)
    parser.add_argument("--port", type=int, default=0, help="Loopback port; 0 selects a free port")
    parser.add_argument("--consent", action="store_true", help="Explicitly request renewed consent")


def main() -> None:
    parser = argparse.ArgumentParser(description="Personal conversational AI hub")
    parser.add_argument("--config", type=Path, default=Path("assistants.yaml"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate", help="Validate conversational configuration")
    commands.add_parser("doctor", help="Check local setup without model calls")
    commands.add_parser("run", help="Run all Discord assistants")
    models = commands.add_parser("models", help="List the provider's eligible API models")
    models.add_argument("provider")
    login = commands.add_parser("login", help="Sign in to ChatGPT or another configured provider")
    login.set_defaults(action="login")
    _login_arguments(login, default_provider=True)
    auth = commands.add_parser("auth", help="Host-only direct API OAuth")
    actions = auth.add_subparsers(dest="action")
    for action in ("status", "login", "logout"):
        sub = actions.add_parser(action)
        if action == "login":
            _login_arguments(sub)
        else:
            sub.add_argument("provider", nargs=None if action == "logout" else "?")
            sub.add_argument("--account", type=_account)
    actions.add_parser("accounts", help="List locally saved account labels")
    try:
        code = asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        code = 130
    except (HubError, ConfigError) as error:
        print("Error: " + Redactor().redact(str(error)), file=sys.stderr)
        code = 1
    except ExceptionGroup:
        print(
            "A Discord client stopped. Check bot tokens, Message Content Intent, and connectivity.",
            file=sys.stderr,
        )
        code = 1
    except Exception as error:
        print(
            f"Startup failed ({type(error).__name__}); check host configuration.", file=sys.stderr
        )
        code = 1
    raise SystemExit(code)
