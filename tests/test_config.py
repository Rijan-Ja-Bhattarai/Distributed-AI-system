from pathlib import Path

import pytest

from multiplayer_ai_v2.config import ConfigError, load_config

BASE = """
discord:
  allowed_users: [1]
  allowed_guilds: [2]
  allowed_channels: [3]
assistants:
  - id: chatgpt
    token_env: CHATGPT_TOKEN
    provider: openai
"""


def test_example_requires_only_chatgpt():
    cfg = load_config(Path(__file__).parents[1] / "assistants.example.yaml")
    assert {p.kind for p in cfg.providers.values()} == {"openai"}
    assert len(cfg.assistants) == 1
    assert not cfg.discord.create_threads
    assert not hasattr(cfg, "workspace_roots")
    assert not hasattr(cfg.assistants[0], "tools")


@pytest.mark.parametrize(
    "old,new",
    [
        ("allowed_users: [1]", "allowed_users: ['1']"),
        ("allowed_users: [1]", "allowed_users: [true]"),
        ("allowed_users: [1]", "allowed_users: [0]"),
        ("allowed_users: [1]", "allowed_users: [1]\n  allowed_users: [9]"),
        ("provider: openai", "provider: unknown"),
        ("provider: openai", "provider: openai\n    workspace: ./repo"),
        ("provider: openai", "provider: openai\n    tools: [shell]"),
        ("provider: openai", "provider: openai\n    reasoning_effort: invalid"),
        ("provider: openai", "provider: openai\n    model: '../bad model'"),
    ],
)
def test_invalid_or_retired_options_are_rejected(tmp_path, old, new):
    path = tmp_path / "assistants.yaml"
    path.write_text(BASE.replace(old, new), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_old_agent_configuration_has_actionable_migration_error(tmp_path):
    path = tmp_path / "old.yaml"
    path.write_text("agents: []\nworkspace_roots: []\n")
    with pytest.raises(ConfigError, match="retired"):
        load_config(path)


def test_duplicate_bot_identity_is_rejected(tmp_path):
    path = tmp_path / "assistants.yaml"
    path.write_text(BASE + BASE[BASE.index("  - id:") :])
    with pytest.raises(ConfigError, match="unique"):
        load_config(path)


def test_removed_provider_is_rejected_without_falling_back_to_another_account(tmp_path):
    path = tmp_path / "assistants.yaml"
    path.write_text("providers:\n  removed: {kind: gemini}\n" + BASE, encoding="utf-8")
    with pytest.raises(ConfigError, match="Only the openai provider"):
        load_config(path)
