import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    pass


class UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader: UniqueLoader, node: yaml.MappingNode) -> dict:
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in result:
            raise ConfigError("YAML mapping keys must be unique strings")
        result[key] = loader.construct_object(value_node)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


@dataclass(frozen=True)
class DiscordConfig:
    allowed_users: frozenset[int]
    allowed_guilds: frozenset[int]
    allowed_channels: frozenset[int]
    create_threads: bool = False
    max_attachment_bytes: int = 10_000_000
    max_attachments: int = 6
    stream_interval_seconds: float = 1.0


@dataclass(frozen=True)
class ProviderConfig:
    kind: str = "openai"
    account: str = "personal"


@dataclass(frozen=True)
class AssistantConfig:
    id: str
    name: str
    token_env: str
    provider: str
    system_prompt: str = "Be a helpful conversational assistant."
    model: str | None = None
    reasoning_effort: str | None = None
    allowed_channels: frozenset[int] | None = None


@dataclass(frozen=True)
class HubConfig:
    database: Path
    credentials_dir: Path
    discord: DiscordConfig
    assistants: tuple[AssistantConfig, ...]
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    request_timeout_seconds: int = 120
    max_history_turns: int = 20
    max_context_bytes: int = 20_000_000


def _section(value: Any, keys: set[str], label: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise ConfigError(f"{label} must be a mapping")
    if value.keys() - keys:
        raise ConfigError(f"Unknown key in {label}; see assistants.example.yaml")
    return value


def _positive(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ConfigError(f"{label} must be a positive integer")
    return value


def _text(value: Any, label: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()) or "\0" in value:
        raise ConfigError(f"{label} must be a string")
    return value


def _identifier(value: Any, label: str) -> str:
    value = _text(value, label)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
        raise ConfigError(f"{label} must be a lowercase identifier")
    return value


def _env(value: Any, label: str) -> str:
    value = _text(value, label)
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
        raise ConfigError(f"{label} must name an environment variable")
    return value


def _ids(value: Any, label: str) -> frozenset[int]:
    if not isinstance(value, list):
        raise ConfigError(f"{label} must be a list of numeric Discord IDs")
    return frozenset(_positive(v, label) for v in value)


def load_config(path: Path) -> HubConfig:
    path = path.resolve()
    try:
        if path.stat().st_size > 1_000_000:
            raise ConfigError("Configuration is too large")
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
    except (OSError, yaml.YAMLError, RecursionError) as exc:
        raise ConfigError("Cannot read configuration; check the path and YAML syntax") from exc
    if isinstance(raw, dict) and ("agents" in raw or "workspace_roots" in raw):
        raise ConfigError(
            "This is the retired coding-agent configuration. Use assistants.example.yaml"
        )
    cfg = _section(
        raw,
        {
            "database",
            "credentials_dir",
            "discord",
            "providers",
            "assistants",
            "request_timeout_seconds",
            "max_history_turns",
            "max_context_bytes",
        },
        "configuration",
    )
    d = _section(
        cfg.get("discord", {}),
        {
            "allowed_users",
            "allowed_guilds",
            "allowed_channels",
            "create_threads",
            "max_attachment_bytes",
            "max_attachments",
            "stream_interval_seconds",
        },
        "discord",
    )
    create_threads = d.get("create_threads", False)
    interval = d.get("stream_interval_seconds", 1.0)
    if type(create_threads) is not bool:
        raise ConfigError("create_threads must be true or false")
    if type(interval) not in (int, float) or not 0.5 <= interval <= 10:
        raise ConfigError("stream_interval_seconds must be between 0.5 and 10")
    discord = DiscordConfig(
        _ids(d.get("allowed_users", []), "allowed_users"),
        _ids(d.get("allowed_guilds", []), "allowed_guilds"),
        _ids(d.get("allowed_channels", []), "allowed_channels"),
        create_threads,
        _positive(d.get("max_attachment_bytes", 10_000_000), "max_attachment_bytes"),
        _positive(d.get("max_attachments", 6), "max_attachments"),
        float(interval),
    )
    providers = {}
    p_raw = cfg.get("providers", {"openai": {"kind": "openai"}})
    if not isinstance(p_raw, dict) or not p_raw:
        raise ConfigError("Configure at least one provider")
    for name, value in p_raw.items():
        _identifier(name, "provider name")
        p = _section(
            value,
            {"kind", "account"},
            "provider",
        )
        kind = p.get("kind", name)
        if kind != "openai":
            raise ConfigError("Only the openai provider is supported in this version")
        providers[name] = ProviderConfig(
            kind,
            _identifier(p.get("account", "personal"), "account label"),
        )
    assistants_raw = cfg.get("assistants", [])
    if not isinstance(assistants_raw, list) or not assistants_raw:
        raise ConfigError("Configure at least one assistant")
    assistants, ids, tokens = [], set(), set()
    for data in assistants_raw:
        a = _section(
            data,
            {
                "id",
                "name",
                "token_env",
                "provider",
                "model",
                "reasoning_effort",
                "system_prompt",
                "allowed_channels",
            },
            "assistant",
        )
        aid = _identifier(a.get("id"), "assistant ID")
        token = _env(a.get("token_env"), "token_env")
        if aid in ids or token in tokens:
            raise ConfigError("Each assistant needs a unique ID and bot token variable")
        ids.add(aid)
        tokens.add(token)
        provider = _text(a.get("provider"), "provider")
        if provider not in providers:
            raise ConfigError("Assistant references an unconfigured provider")
        model = a.get("model")
        if model is not None:
            _text(model, "model")
            if not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,150}", model):
                raise ConfigError("Invalid model identifier")
        effort = a.get("reasoning_effort")
        if effort is not None and effort not in (
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
        ):
            raise ConfigError("Unsupported reasoning effort")
        assistants.append(
            AssistantConfig(
                aid,
                _text(a.get("name", aid), "name"),
                token,
                provider,
                _text(
                    a.get("system_prompt", "Be a helpful conversational assistant."),
                    "system_prompt",
                    empty=True,
                ),
                model,
                effort,
                _ids(a["allowed_channels"], "assistant allowed_channels")
                if "allowed_channels" in a
                else None,
            )
        )
    return HubConfig(
        (path.parent / _text(cfg.get("database", "./data/ai-hub.sqlite3"), "database")).resolve(),
        (
            path.parent / _text(cfg.get("credentials_dir", "./data/auth"), "credentials_dir")
        ).resolve(),
        discord,
        tuple(assistants),
        providers,
        _positive(cfg.get("request_timeout_seconds", 120), "request_timeout_seconds"),
        _positive(cfg.get("max_history_turns", 20), "max_history_turns"),
        _positive(cfg.get("max_context_bytes", 20_000_000), "max_context_bytes"),
    )
