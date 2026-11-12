import json
from pathlib import Path

import pytest

from faffmonkey.config import (
    CompactionConfig,
    ConfigError,
    HeartbeatConfig,
    ModelConfig,
    load_config,
    validate_config_schema,
)
from faffmonkey.runtime.loop import INACTIVITY_TIMEOUT

MAIN_MODEL = {
    "provider": "ollama-local", "model": "llama3",
    "base_url": "http://localhost:11434/v1",
}


def _write_config(tmp_path, **extra):
    """Write config.json with a minimal valid models block, plus extra keys.

    Pass models=... to replace the default main-model block outright.
    """
    data = {"models": {"main": dict(MAIN_MODEL)}}
    data.update(extra)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def valid_config_data():
    return {
        "models": {
            "main": {
                "provider": "ollama-local", "model": "llama3",
                "base_url": "http://localhost:11434/v1",
            },
            "cheap": {
                "provider": "ollama-local", "model": "llama3",
                "base_url": "http://localhost:11434/v1",
            },
            "vision": {
                "provider": "ollama-local", "model": "llava",
                "base_url": "http://localhost:11434/v1",
            },
        },
        "routing": {
            "conversation": "main",
            "compaction": "cheap",
            "heartbeat": "cheap",
            "cron_default": "main",
            "image_understanding": "vision",
        },
        "timezone": "UTC",
    }


@pytest.fixture
def config_file(tmp_path, valid_config_data):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(valid_config_data))
    return path


def test_load_valid_config(config_file):
    config = load_config(config_file)
    assert config.models["main"].provider == "ollama-local"
    assert config.models["main"].model == "llama3"
    assert config.models["main"].base_url == "http://localhost:11434/v1"
    assert config.models["main"].api_key == ""
    assert config.routing["conversation"] == "main"
    assert str(config.timezone) == "UTC"


def test_missing_context_window_defaults_to_128000(config_file: Path) -> None:
    """Loaded slots and directly constructed models use the same default window."""
    config = load_config(config_file)
    assert config.resolve_model("conversation").context_window == 128000
    assert ModelConfig(**MAIN_MODEL, api_key="").context_window == 128000


@pytest.mark.parametrize("settings,expected", [({}, 2), ({"retries": 0}, 0), ({"retries": 4}, 4)])
def test_model_retries_defaults_and_overrides(tmp_path: Path, settings: dict, expected: int) -> None:
    """Every slot and fallback independently defaults to two retries or uses its override."""
    models = {slot: {**MAIN_MODEL, **settings} for slot in ("main", "cheap", "vision", "other")}
    config = load_config(_write_config(
        tmp_path, models=models, fallback_models=[MAIN_MODEL, {**MAIN_MODEL, **settings}],
    ))
    assert all(model.retries == expected for model in config.models.values())
    assert [model.retries for model in config.fallback_models] == [2, expected]
    assert ModelConfig(**MAIN_MODEL, api_key="").retries == 2


@pytest.mark.parametrize("slot", ["main", "cheap", "vision", "other", "fallback[1]"])
@pytest.mark.parametrize("value", [-1, 0.0, 2.5, "2", None, True, False, [], {}])
def test_invalid_retries_names_model(tmp_path: Path, slot: str, value: object) -> None:
    """Invalid retry counts fail at config loading and identify the offending model."""
    model = {**MAIN_MODEL, "retries": value}
    settings = (
        {"fallback_models": [MAIN_MODEL, model]}
        if slot == "fallback[1]"
        else {"models": {"main": MAIN_MODEL, slot: model}}
    )
    with pytest.raises(ConfigError) as exc:
        load_config(_write_config(tmp_path, **settings))
    assert f"model {slot!r}: retries must be a non-negative integer" in str(exc.value)


@pytest.mark.parametrize("settings,expected", [({}, 120), ({"max_retry_wait": 1}, 1), ({"max_retry_wait": 600}, 600)])
def test_model_max_retry_wait_defaults_and_overrides(tmp_path: Path, settings: dict, expected: int) -> None:
    """Every slot and fallback has its own wait cap, defaulting to 120 seconds."""
    models = {slot: {**MAIN_MODEL, **settings} for slot in ("main", "cheap", "vision", "other")}
    config = load_config(_write_config(
        tmp_path, models=models, fallback_models=[MAIN_MODEL, {**MAIN_MODEL, **settings}],
    ))
    assert all(model.max_retry_wait == expected for model in config.models.values())
    assert [model.max_retry_wait for model in config.fallback_models] == [120, expected]
    assert ModelConfig(**MAIN_MODEL, api_key="").max_retry_wait == 120


@pytest.mark.parametrize("slot", ["main", "cheap", "vision", "other", "fallback[1]"])
@pytest.mark.parametrize("value", [0, -1, 120.0, 2.5, "120", None, True, False, [], {}])
def test_invalid_max_retry_wait_names_model(tmp_path: Path, slot: str, value: object) -> None:
    """Wait caps must be positive integers; invalid values identify their model."""
    model = {**MAIN_MODEL, "max_retry_wait": value}
    settings = (
        {"fallback_models": [MAIN_MODEL, model]}
        if slot == "fallback[1]"
        else {"models": {"main": MAIN_MODEL, slot: model}}
    )
    with pytest.raises(ConfigError) as exc:
        load_config(_write_config(tmp_path, **settings))
    assert f"model {slot!r}: max_retry_wait must be a positive integer" in str(exc.value)


@pytest.mark.parametrize("settings,expected", [({}, "user"), ({"reminder_role": "user"}, "user"), ({"reminder_role": "system"}, "system")])
def test_model_reminder_role_defaults_and_overrides(tmp_path: Path, settings: dict, expected: str) -> None:
    """Slots and fallback entries independently accept the same reminder roles."""
    model = {**MAIN_MODEL, **settings}
    config = load_config(_write_config(
        tmp_path, models={"main": MAIN_MODEL, "other": model}, fallback_models=[model],
    ))
    assert config.models["main"].reminder_role == "user"
    assert config.models["other"].reminder_role == expected
    assert config.fallback_models[0].reminder_role == expected


@pytest.mark.parametrize("slot", ["main", "other", "fallback[1]"])
@pytest.mark.parametrize("value", ["assistant", "USER", "", None, True, 1, [], {}])
def test_invalid_reminder_role_names_slot(tmp_path: Path, slot: str, value: object) -> None:
    """Every invalid reminder role is a ConfigError identifying its slot."""
    model = {**MAIN_MODEL, "reminder_role": value}
    settings = (
        {"fallback_models": [MAIN_MODEL, model]}
        if slot == "fallback[1]"
        else {"models": {"main": MAIN_MODEL, slot: model}}
    )
    with pytest.raises(ConfigError) as exc:
        load_config(_write_config(tmp_path, **settings))
    assert f"model {slot!r}: reminder_role" in str(exc.value)


@pytest.mark.parametrize("settings, expected", [
    ({}, (1, 24)),
    ({"on_failure": {}}, (1, 24)),
    ({"on_failure": {"alert_after": 3}}, (3, 24)),
    ({"on_failure": {"remind_every_hours": 1}}, (1, 1)),
    ({"on_failure": {"alert_after": 0, "remind_every_hours": 0}}, (0, 0)),
])
def test_failure_policy_defaults_and_overrides(tmp_path, settings, expected):
    """Missing failure settings default individually; zero is a valid opt-out."""
    config = load_config(_write_config(tmp_path, **settings))
    assert (config.on_failure.alert_after, config.on_failure.remind_every_hours) == expected
    assert not validate_config_schema({"on_failure": {}})


@pytest.mark.parametrize("key", ["alert_after", "remind_every_hours"])
@pytest.mark.parametrize("value", [-1, True, "3", 1.5, None])
def test_invalid_failure_policy_value(tmp_path, key, value):
    """Failure settings reject non-integers, booleans and negative values."""
    path = _write_config(tmp_path, on_failure={key: value})
    with pytest.raises(ConfigError, match=f"on_failure.{key} must be a non-negative integer"):
        load_config(path)


@pytest.mark.parametrize("value", [None, [], "never", True])
def test_invalid_failure_policy_object(tmp_path, value):
    """A present failure policy must be a JSON object."""
    with pytest.raises(ConfigError, match="on_failure must be a JSON object"):
        load_config(_write_config(tmp_path, on_failure=value))


def test_missing_config_file(tmp_path):
    with pytest.raises(ConfigError, match="config file not found"):
        load_config(tmp_path / "nonexistent.json")


def test_missing_models(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"timezone": "UTC"}))
    with pytest.raises(ConfigError, match="missing 'models'"):
        load_config(path)


def test_missing_main_model(tmp_path):
    path = _write_config(
        tmp_path,
        models={"cheap": {
            "provider": "ollama-local", "model": "llama3",
            "base_url": "http://localhost:11434/v1",
        }},
    )
    with pytest.raises(ConfigError, match="missing 'main' model slot"):
        load_config(path)


def test_missing_model_provider(tmp_path):
    path = _write_config(tmp_path, models={"main": {"model": "llama3"}})
    with pytest.raises(ConfigError, match="missing 'provider'"):
        load_config(path)


def test_missing_model_name(tmp_path):
    path = _write_config(tmp_path, models={"main": {"provider": "ollama-local"}})
    with pytest.raises(ConfigError, match="missing 'model'"):
        load_config(path)


def test_api_key_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test-key-123")
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "openrouter", "model": "google/gemini-2.5-flash",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_env": "OPENROUTER_API_KEY",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].api_key == "sk-test-key-123"
    assert config.models["main"].base_url == "https://openrouter.ai/api/v1"


def test_api_key_env_not_set(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "openrouter", "model": "google/gemini-2.5-flash",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_env": "OPENROUTER_API_KEY",
            },
        },
    )
    with pytest.raises(ConfigError, match="env var.*not set"):
        load_config(path)


def test_custom_api_key_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVIDER_API_KEY", "custom-key-456")
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "ollama-local",
                "model": "llama3",
                "base_url": "http://localhost:11434/v1",
                "api_key_env": "PROVIDER_API_KEY",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].api_key == "custom-key-456"


def test_resolve_model(config_file):
    config = load_config(config_file)
    model = config.resolve_model("conversation")
    assert model.model == "llama3"
    assert model.provider == "ollama-local"


def test_resolve_model_with_override(config_file):
    config = load_config(config_file)
    model = config.resolve_model("conversation", override="vision")
    assert model.model == "llava"


def test_resolve_model_unknown_task(config_file):
    config = load_config(config_file)
    with pytest.raises(ConfigError, match="no routing"):
        config.resolve_model("unknown_task")


def test_resolve_model_unknown_slot(tmp_path):
    path = _write_config(tmp_path, routing={"conversation": "nonexistent"})
    config = load_config(path)
    with pytest.raises(ConfigError, match="no model configured for slot"):
        config.resolve_model("conversation")


@pytest.mark.parametrize("settings", [{}, {"heartbeat": {}}, {"heartbeat": {"enabled": True}}])
def test_default_heartbeat(tmp_path: Path, settings: dict) -> None:
    """Omitted heartbeat keys retain the documented defaults."""
    config = load_config(_write_config(tmp_path, **settings))
    assert config.heartbeat.active_hours == (9, 22)
    assert config.heartbeat.ack_max_chars == 300
    assert config.heartbeat.enabled is True
    assert config.heartbeat == HeartbeatConfig()


@pytest.mark.parametrize("key,value", [
    ("active_hours", [8, 20]), ("ack_max_chars", 500), ("enabled", False),
])
def test_partial_heartbeat(tmp_path: Path, key: str, value: object) -> None:
    """Each heartbeat override leaves the other keys at their defaults."""
    config = load_config(_write_config(tmp_path, heartbeat={key: value}))
    expected = {"active_hours": (9, 22), "ack_max_chars": 300, "enabled": True}
    expected[key] = tuple(value) if key == "active_hours" else value
    assert config.heartbeat == HeartbeatConfig(**expected)


def test_custom_heartbeat(tmp_path):
    path = _write_config(
        tmp_path,
        heartbeat={
            "active_hours": [8, 20],
            "ack_max_chars": 500,
            "enabled": False,
        },
    )
    config = load_config(path)
    assert config.heartbeat.active_hours == (8, 20)
    assert config.heartbeat.ack_max_chars == 500
    assert config.heartbeat.enabled is False


@pytest.mark.parametrize("settings", [{}, {"compaction": {}}, {"compaction": {"threshold": 0.5}}])
def test_default_compaction(tmp_path: Path, settings: dict) -> None:
    """Omitted compaction keys retain the documented defaults."""
    config = load_config(_write_config(tmp_path, **settings))
    assert config.compaction.threshold == 0.5
    assert config.compaction.protect_last_n == 20
    assert config.compaction.hard_message_limit == 400
    assert config.compaction == CompactionConfig()


@pytest.mark.parametrize("key,value", [
    ("threshold", 0.7), ("protect_last_n", 5), ("hard_message_limit", 100),
])
def test_partial_compaction(tmp_path: Path, key: str, value: object) -> None:
    """Each compaction override leaves the other keys at their defaults."""
    config = load_config(_write_config(tmp_path, compaction={key: value}))
    expected = {"threshold": 0.5, "protect_last_n": 20, "hard_message_limit": 400}
    expected[key] = value
    assert config.compaction == CompactionConfig(**expected)


@pytest.mark.parametrize("value", [0.2, 0, -1, 1, "0.2", None, True, [], {}])
def test_target_ratio_is_ignored(tmp_path: Path, value: object) -> None:
    """Legacy target_ratio values never affect the loaded compaction settings."""
    path = _write_config(tmp_path, compaction={
        "threshold": 0.5, "target_ratio": value,
        "protect_last_n": 20, "hard_message_limit": 400,
    })
    config = load_config(path)
    assert config.compaction == CompactionConfig()
    assert not hasattr(config.compaction, "target_ratio")


@pytest.mark.parametrize("section,key,values,error", [
    ("heartbeat", "active_hours", [None, [], [9], [9, 22, 23], ["9", 22], "9-22"],
     "heartbeat active_hours must be a list of two integers"),
    ("heartbeat", "ack_max_chars", [None, True, 1.5, "300", [], {}],
     "heartbeat ack_max_chars must be an integer"),
    ("heartbeat", "enabled", [None, 0, 1, "true", [], {}],
     "heartbeat enabled must be a boolean"),
    ("heartbeat", "interval_minutes", [30],
     "heartbeat interval_minutes has been removed; the heartbeat job's"
     " cron expression in workspace/config/jobs.json is the schedule"),
    ("compaction", "threshold", [None, False, True, 0, 1, -0.5, 1.5, "0.5", [], {}],
     "compaction threshold must be between 0 and 1 (exclusive)"),
    ("compaction", "protect_last_n", [None, False, True, 0, -1, 1.5, "20", [], {}],
     "compaction protect_last_n must be a positive integer"),
    ("compaction", "hard_message_limit", [None, False, 0, -1, 1.5, "400", [], {}],
     "compaction hard_message_limit must be a positive integer"),
])
def test_heartbeat_and_compaction_errors_are_preserved(
    tmp_path: Path, section: str, key: str, values: list, error: str,
) -> None:
    """Invalid settings retain their exact operator-facing error messages."""
    for value in values:
        path = _write_config(tmp_path, **{section: {key: value}})
        with pytest.raises(ConfigError) as exc:
            load_config(path)
        assert str(exc.value) == error


def test_default_tool_permissions(config_file):
    config = load_config(config_file)
    assert config.tool_permissions["web_search"] == "always"
    assert config.tool_permissions["shell_exec"] == "ask"
    assert config.tool_permissions["skill_invoke"] == "always"


def test_custom_tool_permissions(tmp_path):
    path = _write_config(tmp_path, tools={"shell_exec": "always", "skill_invoke": "ask"})
    config = load_config(path)
    assert config.tool_permissions["shell_exec"] == "always"
    assert config.tool_permissions["skill_invoke"] == "ask"
    assert config.tool_permissions["web_search"] == "always"


def test_a_tools_block_written_before_file_list_existed_still_gets_it(tmp_path):
    """An install's config.json lists the tools it knew at init time. A
    tool added later must default on without the operator editing it."""
    path = _write_config(tmp_path, tools={
        "file_read": "always", "file_write": "always", "web_search": "always",
        "web_fetch": "always", "shell_exec": "ask", "skill_invoke": "always",
    })
    assert load_config(path).tool_permissions["file_list"] == "always"


def test_fallback_models(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setenv("VENICE_API_KEY", "vn-test")
    path = _write_config(
        tmp_path,
        fallback_models=[
            {
                "provider": "openrouter", "model": "google/gemini-2.5-flash",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_env": "OPENROUTER_API_KEY",
            },
            {
                "provider": "venice", "model": "llama-3.1-405b",
                "base_url": "https://api.venice.ai/api/v1",
                "api_key_env": "VENICE_API_KEY",
            },
        ],
    )
    config = load_config(path)
    assert len(config.fallback_models) == 2
    assert config.fallback_models[0].provider == "openrouter"
    assert config.fallback_models[1].provider == "venice"


def test_channel_config(tmp_path):
    path = _write_config(
        tmp_path,
        channels={
            "telegram": {
                "enabled": True,
                "allowed_users": ["123", "456"],
            },
        },
    )
    config = load_config(path)
    assert config.channels["telegram"].enabled is True
    assert config.channels["telegram"].allowed_users == ["123", "456"]


def test_invalid_timezone(tmp_path):
    path = _write_config(tmp_path, timezone="Not/A/Timezone")
    with pytest.raises(ConfigError, match="invalid timezone"):
        load_config(path)


def test_default_routing_applied(tmp_path):
    """Missing routes use defaults, with memory resolving to the main slot."""
    path = _write_config(tmp_path)
    config = load_config(path)
    assert config.routing["conversation"] == "main"
    assert config.routing["compaction"] == "cheap"
    assert config.routing["heartbeat"] == "cheap"
    assert config.routing["cron_default"] == "main"
    assert config.routing["image_understanding"] == "vision"
    assert config.routing["memory"] == "main"
    assert config.resolve_model("memory") is config.models["main"]


def test_memory_routing_override(tmp_path, valid_config_data):
    """A configured memory route overrides the default main slot."""
    valid_config_data["routing"]["memory"] = "vision"
    path = _write_config(tmp_path, **valid_config_data)
    config = load_config(path)
    assert config.routing["memory"] == "vision"
    assert config.resolve_model("memory") is config.models["vision"]


def test_missing_base_url_raises(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {"provider": "custom_provider", "model": "my-model"},
        },
    )
    with pytest.raises(ConfigError, match="missing 'base_url'"):
        load_config(path)


def test_custom_base_url(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "custom",
                "model": "my-model",
                "base_url": "http://my-server:8080/v1",
                "allow_insecure": True,
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].base_url == "http://my-server:8080/v1"
    assert config.models["main"].api_key == ""
    assert config.models["main"].allow_insecure is True


def test_tools_key_not_tool_permissions(tmp_path):
    path = _write_config(
        tmp_path,
        tools={
            "shell_exec": "always",
            "skill_invoke": "always",
            "web_fetch": "never",
        },
    )
    config = load_config(path)
    assert config.tool_permissions["shell_exec"] == "always"
    assert config.tool_permissions["skill_invoke"] == "always"
    assert config.tool_permissions["web_fetch"] == "never"
    assert config.tool_permissions["web_search"] == "always"
    assert config.tool_permissions["file_read"] == "always"


def test_shell_preapproved_from_tools_block(tmp_path):
    path = _write_config(
        tmp_path,
        tools={
            "shell_exec": "ask",
            "shell_preapproved": ["ls *", "cat workspace/*"],
        },
    )
    config = load_config(path)
    assert config.shell_preapproved == ["ls *", "cat workspace/*"]
    assert "shell_preapproved" not in config.tool_permissions


def test_http_remote_base_url_rejected(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "openai",
                "model": "gpt-4",
                "base_url": "http://api.openai.com/v1",
            },
        },
    )
    with pytest.raises(ConfigError, match="http://.*only allowed for localhost"):
        load_config(path)


def test_http_localhost_base_url_accepted(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "ollama-local",
                "model": "llama3",
                "base_url": "http://localhost:11434/v1",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].base_url == "http://localhost:11434/v1"


def test_http_127_base_url_accepted(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "ollama-local",
                "model": "llama3",
                "base_url": "http://127.0.0.1:11434/v1",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].base_url == "http://127.0.0.1:11434/v1"


def test_http_docker_internal_accepted(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "ollama",
                "model": "llama3",
                "base_url": "http://host.docker.internal:11434/v1",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].base_url == "http://host.docker.internal:11434/v1"


def test_http_remote_allowed_with_allow_insecure(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "custom",
                "model": "my-model",
                "base_url": "http://my-server:8080/v1",
                "allow_insecure": True,
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].base_url == "http://my-server:8080/v1"


def test_ftp_base_url_rejected(tmp_path):
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "custom",
                "model": "my-model",
                "base_url": "ftp://files.example.com/v1",
            },
        },
    )
    with pytest.raises(ConfigError, match="must use https:// or http://"):
        load_config(path)


def test_api_key_env_ld_preload_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_PRELOAD", "/tmp/evil.so")
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "custom",
                "model": "my-model",
                "base_url": "http://localhost:1234/v1",
                "api_key_env": "LD_PRELOAD",
            },
        },
    )
    with pytest.raises(ConfigError, match="api_key_env.*must match"):
        load_config(path)


def test_api_key_env_valid_patterns_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "openrouter",
                "model": "llama3",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key_env": "OPENROUTER_API_KEY",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].api_key == "sk-test"


def test_api_key_env_token_suffix_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_TOKEN", "ant-test")
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "custom",
                "model": "model",
                "base_url": "https://api.example.com/v1",
                "api_key_env": "ANTHROPIC_TOKEN",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].api_key == "ant-test"


def test_api_key_env_secret_suffix_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_SECRET", "s3cret")
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "custom",
                "model": "model",
                "base_url": "https://api.example.com/v1",
                "api_key_env": "OPENAI_SECRET",
            },
        },
    )
    config = load_config(path)
    assert config.models["main"].api_key == "s3cret"


def test_api_key_env_path_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    path = _write_config(
        tmp_path,
        models={
            "main": {
                "provider": "custom",
                "model": "my-model",
                "base_url": "http://localhost:1234/v1",
                "api_key_env": "PATH",
            },
        },
    )
    with pytest.raises(ConfigError, match="api_key_env.*must match"):
        load_config(path)


def test_malformed_active_hours_string(tmp_path):
    path = _write_config(tmp_path, heartbeat={"active_hours": "9-22"})
    with pytest.raises(ConfigError, match="active_hours must be a list"):
        load_config(path)


def test_malformed_active_hours_wrong_length(tmp_path):
    path = _write_config(tmp_path, heartbeat={"active_hours": [9]})
    with pytest.raises(ConfigError, match="active_hours must be a list"):
        load_config(path)


def test_malformed_active_hours_non_int(tmp_path):
    path = _write_config(tmp_path, heartbeat={"active_hours": ["nine", "ten"]})
    with pytest.raises(ConfigError, match="active_hours must be a list"):
        load_config(path)


def test_models_not_a_dict(tmp_path):
    path = _write_config(tmp_path, models=[{"provider": "ollama", "model": "llama3"}])
    with pytest.raises(ConfigError, match="'models' must be a JSON object"):
        load_config(path)


def test_fallback_models_not_a_list(tmp_path):
    path = _write_config(tmp_path, fallback_models="not-a-list")
    with pytest.raises(ConfigError, match="'fallback_models' must be a JSON array"):
        load_config(path)


def test_default_timeout_retries_fit_inside_inactivity_window(tmp_path):
    """With default settings a provider that hangs exhausts its retries inside
    one inactivity window, so the turn fails over or reports the failure
    instead of holding every queued message for half an hour."""
    path = _write_config(
        tmp_path,
        models={"main": {
            "provider": "ollama-local", "model": "llama3",
            "base_url": "http://localhost:11434/v1",
        }},
    )
    model = load_config(path).models["main"]
    assert model.timeout * (1 + model.retries) < INACTIVITY_TIMEOUT


def test_timeout_zero_rejected(tmp_path):
    path = _write_config(
        tmp_path,
        models={"main": {
            "provider": "ollama-local", "model": "llama3",
            "base_url": "http://localhost:11434/v1",
            "timeout": 0,
        }},
    )
    with pytest.raises(ConfigError, match="timeout must be a positive integer"):
        load_config(path)


def test_timeout_negative_rejected(tmp_path):
    path = _write_config(
        tmp_path,
        models={"main": {
            "provider": "ollama-local", "model": "llama3",
            "base_url": "http://localhost:11434/v1",
            "timeout": -5,
        }},
    )
    with pytest.raises(ConfigError, match="timeout must be a positive integer"):
        load_config(path)


def test_channel_allowed_users(tmp_path):
    path = _write_config(
        tmp_path,
        channels={
            "telegram": {
                "enabled": True,
                "allowed_users": ["111222333", "444555666"],
            },
            "cli": {
                "enabled": True,
            },
        },
    )
    config = load_config(path)
    assert config.channels["telegram"].allowed_users == ["111222333", "444555666"]
    assert config.channels["cli"].allowed_users == []


class TestValidateConfigSchema:
    def test_valid_keys_no_warnings(self):
        raw = {"models": {}, "routing": {}, "timezone": "UTC"}
        assert validate_config_schema(raw) == []

    def test_unknown_key_warned(self):
        raw = {"models": {}, "evil_payload": "drop tables"}
        warnings = validate_config_schema(raw)
        assert any("evil_payload" in w for w in warnings)

    def test_wrong_type_warned(self):
        raw = {"models": "not a dict"}
        warnings = validate_config_schema(raw)
        assert any("'models' must be a JSON object" in w for w in warnings)

    def test_empty_config_no_warnings(self):
        assert validate_config_schema({}) == []

    def test_embedding_is_known(self, tmp_path, caplog):
        """Operator embedding settings are accepted without unknown-key warnings."""
        embedding = {
            "endpoint": "http://host.docker.internal:11434/api/embed",
            "model": "nomic-embed-text",
            "format": "ollama",
        }
        assert validate_config_schema({"embedding": embedding}) == []
        load_config(_write_config(tmp_path, embedding=embedding))
        assert "unknown config key" not in caplog.text

    @pytest.mark.parametrize("value", [None, [], "ollama", 1, False])
    def test_non_object_embedding_warned(self, value):
        """Embedding settings must be a JSON object."""
        assert validate_config_schema({"embedding": value}) == [
            "'embedding' must be a JSON object",
        ]


class TestAllowInsecureStringRejected:
    def test_string_false_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "http://my-server:8080/v1",
                "allow_insecure": "false",
            }},
        )
        with pytest.raises(ConfigError, match="allow_insecure must be true or false, not a string"):
            load_config(path)

    def test_string_true_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "http://my-server:8080/v1",
                "allow_insecure": "true",
            }},
        )
        with pytest.raises(ConfigError, match="allow_insecure must be true or false, not a string"):
            load_config(path)

    def test_bool_true_accepted(self, tmp_path):
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "http://my-server:8080/v1",
                "allow_insecure": True,
            }},
        )
        config = load_config(path)
        assert config.models["main"].allow_insecure is True


class TestJSONDecodeError:
    def test_invalid_json_raises_config_error(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text("{ not valid json !!!")
        with pytest.raises(ConfigError):
            load_config(path)

    def test_empty_file_raises_config_error(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text("")
        with pytest.raises(ConfigError):
            load_config(path)


class TestSchemaValidationCalledFromLoad:
    def test_unknown_key_logged(self, tmp_path, caplog):
        import logging
        path = _write_config(tmp_path, bogus_key=42)
        with caplog.at_level(logging.WARNING, logger="faffmonkey.config"):
            load_config(path)
        assert any("bogus_key" in r.message for r in caplog.records)


class TestHeartbeatRangeValidation:
    def test_interval_minutes_is_rejected_with_a_pointer_to_the_schedule(self, tmp_path):
        # Heartbeat timing is configured by the job's cron expression.
        path = _write_config(tmp_path, heartbeat={"interval_minutes": 30})
        with pytest.raises(ConfigError, match="cron expression"):
            load_config(path)


class TestCompactionRangeValidation:
    def test_threshold_zero_rejected(self, tmp_path):
        path = _write_config(tmp_path, compaction={"threshold": 0})
        with pytest.raises(ConfigError, match="threshold must be between 0 and 1"):
            load_config(path)

    def test_threshold_one_rejected(self, tmp_path):
        path = _write_config(tmp_path, compaction={"threshold": 1})
        with pytest.raises(ConfigError, match="threshold must be between 0 and 1"):
            load_config(path)

    def test_threshold_negative_rejected(self, tmp_path):
        path = _write_config(tmp_path, compaction={"threshold": -0.5})
        with pytest.raises(ConfigError, match="threshold must be between 0 and 1"):
            load_config(path)

    def test_protect_last_n_negative_rejected(self, tmp_path):
        path = _write_config(tmp_path, compaction={"protect_last_n": -1})
        with pytest.raises(ConfigError, match="protect_last_n must be a positive integer"):
            load_config(path)

    def test_protect_last_n_zero_rejected(self, tmp_path):
        path = _write_config(tmp_path, compaction={"protect_last_n": 0})
        with pytest.raises(ConfigError, match="protect_last_n must be a positive integer"):
            load_config(path)

    def test_protect_last_n_one_accepted(self, tmp_path):
        path = _write_config(tmp_path, compaction={"protect_last_n": 1})
        assert load_config(path).compaction.protect_last_n == 1

    def test_hard_message_limit_zero_rejected(self, tmp_path):
        path = _write_config(tmp_path, compaction={"hard_message_limit": 0})
        with pytest.raises(ConfigError, match="hard_message_limit must be a positive integer"):
            load_config(path)

    def test_hard_message_limit_negative_rejected(self, tmp_path):
        path = _write_config(tmp_path, compaction={"hard_message_limit": -10})
        with pytest.raises(ConfigError, match="hard_message_limit must be a positive integer"):
            load_config(path)


class TestChannelValidation:
    def test_non_dict_channel_rejected(self, tmp_path):
        path = _write_config(tmp_path, channels={"telegram": "enabled"})
        with pytest.raises(ConfigError, match="channel 'telegram' must be a JSON object"):
            load_config(path)

    def test_non_list_allowed_users_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            channels={"telegram": {
                "enabled": True,
                "allowed_users": "123",
            }},
        )
        with pytest.raises(ConfigError, match="allowed_users must be a list"):
            load_config(path)


class TestValidateBaseUrl:
    def test_https_accepted(self):
        from faffmonkey.config import validate_base_url
        assert validate_base_url("https://api.example.com/v1") is None

    def test_http_localhost_accepted(self):
        from faffmonkey.config import validate_base_url
        assert validate_base_url("http://localhost:11434/v1") is None

    def test_http_127_accepted(self):
        from faffmonkey.config import validate_base_url
        assert validate_base_url("http://127.0.0.1:8080/v1") is None

    def test_http_docker_internal_accepted(self):
        from faffmonkey.config import validate_base_url
        assert validate_base_url("http://host.docker.internal:8080/v1") is None

    def test_http_remote_rejected(self):
        from faffmonkey.config import validate_base_url
        err = validate_base_url("http://api.example.com/v1")
        assert err is not None
        assert "localhost" in err

    def test_http_remote_allowed_with_insecure(self):
        from faffmonkey.config import validate_base_url
        assert validate_base_url("http://api.example.com/v1", allow_insecure=True) is None

    def test_ftp_rejected(self):
        from faffmonkey.config import validate_base_url
        err = validate_base_url("ftp://example.com/v1")
        assert err is not None
        assert "https" in err


class TestSearchApiKeyEnvValidation:
    def test_search_api_key_env_arbitrary_env_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            search={
                "provider": "brave",
                "api_key_env": "LD_PRELOAD",
            },
        )
        with pytest.raises(ConfigError, match="search: api_key_env.*must match"):
            load_config(path)

    def test_search_api_key_env_valid_accepted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "bsk-test")
        path = _write_config(
            tmp_path,
            search={
                "provider": "brave",
                "api_key_env": "BRAVE_SEARCH_API_KEY",
            },
        )
        config = load_config(path)
        assert config.search.api_key_env == "BRAVE_SEARCH_API_KEY"

    def test_search_api_key_env_empty_accepted(self, tmp_path):
        path = _write_config(tmp_path, search={"provider": "brave"})
        config = load_config(path)
        assert config.search.api_key_env == ""

    def test_search_api_key_env_path_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            search={
                "provider": "brave",
                "api_key_env": "PATH",
            },
        )
        with pytest.raises(ConfigError, match="search: api_key_env.*must match"):
            load_config(path)


class TestNonStringTimezone:
    def test_integer_timezone_falls_back_to_utc(self, tmp_path, caplog):
        import logging
        path = _write_config(tmp_path, timezone=42)
        with caplog.at_level(logging.ERROR, logger="faffmonkey.config"):
            config = load_config(path)
        assert str(config.timezone) == "UTC"
        assert any("timezone must be a string" in r.message for r in caplog.records)

    def test_list_timezone_falls_back_to_utc(self, tmp_path, caplog):
        import logging
        path = _write_config(tmp_path, timezone=["UTC"])
        with caplog.at_level(logging.ERROR, logger="faffmonkey.config"):
            config = load_config(path)
        assert str(config.timezone) == "UTC"


class TestNonDictSearch:
    def test_string_search_raises(self, tmp_path):
        path = _write_config(tmp_path, search="brave")
        with pytest.raises(ConfigError, match="'search' must be a dict"):
            load_config(path)

    def test_list_search_raises(self, tmp_path):
        path = _write_config(tmp_path, search=["brave"])
        with pytest.raises(ConfigError, match="'search' must be a dict"):
            load_config(path)


class TestAllowedUsersTypeCheck:
    def test_int_element_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            channels={"telegram": {
                "enabled": True,
                "allowed_users": [123, 456],
            }},
        )
        with pytest.raises(ConfigError, match="allowed_users elements must be strings"):
            load_config(path)

    def test_mixed_types_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            channels={"telegram": {
                "enabled": True,
                "allowed_users": ["123", 456],
            }},
        )
        with pytest.raises(ConfigError, match="allowed_users elements must be strings"):
            load_config(path)


class TestSecuritySensitiveUnknownKeys:
    def test_tool_permissions_key_raises(self, tmp_path):
        path = _write_config(tmp_path, tool_permissions={"shell_exec": "always"})
        with pytest.raises(ConfigError, match="security-relevant"):
            load_config(path)

    def test_permissions_key_raises(self, tmp_path):
        path = _write_config(tmp_path, permissions={"shell_exec": "always"})
        with pytest.raises(ConfigError, match="security-relevant"):
            load_config(path)

    def test_benign_unknown_key_only_warned(self, tmp_path, caplog):
        import logging
        path = _write_config(tmp_path, description="my agent")
        with caplog.at_level(logging.WARNING, logger="faffmonkey.config"):
            config = load_config(path)
        assert any("description" in r.message for r in caplog.records)
        assert config.models["main"].provider == "ollama-local"


class TestToolPermissionValidation:
    def test_invalid_permission_string_rejected(self, tmp_path):
        path = _write_config(tmp_path, tools={"shell_exec": "yolo"})
        with pytest.raises(ConfigError, match="tools.shell_exec.*permission must be one of"):
            load_config(path)

    def test_valid_permission_strings_accepted(self, tmp_path):
        path = _write_config(
            tmp_path,
            tools={
                "shell_exec": "always",
                "web_fetch": "ask",
                "file_write": "never",
            },
        )
        config = load_config(path)
        assert config.tool_permissions["shell_exec"] == "always"
        assert config.tool_permissions["web_fetch"] == "ask"
        assert config.tool_permissions["file_write"] == "never"


class TestShellPreapprovedValidation:
    def test_string_instead_of_list_rejected(self, tmp_path):
        path = _write_config(tmp_path, tools={"shell_preapproved": "ls *"})
        with pytest.raises(ConfigError, match="shell_preapproved must be a list of strings"):
            load_config(path)

    def test_list_with_non_string_elements_rejected(self, tmp_path):
        path = _write_config(tmp_path, tools={"shell_preapproved": ["ls *", 42]})
        with pytest.raises(ConfigError, match="shell_preapproved must be a list of strings"):
            load_config(path)

    def test_valid_list_accepted(self, tmp_path):
        path = _write_config(tmp_path, tools={"shell_preapproved": ["ls *", "cat workspace/*"]})
        config = load_config(path)
        assert config.shell_preapproved == ["ls *", "cat workspace/*"]


class TestBaseUrlEmbeddedCredentials:
    def test_userinfo_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "https://user:pass@api.example.com/v1",
            }},
        )
        with pytest.raises(ConfigError, match="embedded credentials"):
            load_config(path)

    def test_username_only_rejected(self, tmp_path):
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "https://admin@api.example.com/v1",
            }},
        )
        with pytest.raises(ConfigError, match="embedded credentials"):
            load_config(path)

    def test_validate_base_url_direct(self):
        from faffmonkey.config import validate_base_url
        err = validate_base_url("https://user:pass@example.com/v1")
        assert err is not None
        assert "credentials" in err


class TestApiKeyEnvSuffixValidation:
    def test_no_suffix_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_CREDENTIALS", "aws-key")
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "https://api.example.com/v1",
                "api_key_env": "AWS_CREDENTIALS",
            }},
        )
        with pytest.raises(ConfigError, match="must match"):
            load_config(path)

    def test_lowercase_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setenv("my_api_key", "k")
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "https://api.example.com/v1",
                "api_key_env": "my_api_key",
            }},
        )
        with pytest.raises(ConfigError, match="must match"):
            load_config(path)

    def test_custom_provider_api_key_accepted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MISTRAL_API_KEY", "mk-test")
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "mistral", "model": "m",
                "base_url": "https://api.mistral.ai/v1",
                "api_key_env": "MISTRAL_API_KEY",
            }},
        )
        config = load_config(path)
        assert config.models["main"].api_key == "mk-test"

    def test_custom_provider_token_accepted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MY_PROVIDER_TOKEN", "tok-test")
        path = _write_config(
            tmp_path,
            models={"main": {
                "provider": "custom", "model": "m",
                "base_url": "https://api.example.com/v1",
                "api_key_env": "MY_PROVIDER_TOKEN",
            }},
        )
        config = load_config(path)
        assert config.models["main"].api_key == "tok-test"


class TestRoutingNonDict:
    def test_list_routing_raises(self, tmp_path):
        path = _write_config(tmp_path, routing=["conversation", "main"])
        with pytest.raises(ConfigError, match="'routing' must be a JSON object"):
            load_config(path)

    def test_string_routing_raises(self, tmp_path):
        path = _write_config(tmp_path, routing="default")
        with pytest.raises(ConfigError, match="'routing' must be a JSON object"):
            load_config(path)


class TestParseModelNonDict:
    def test_integer_model_slot_raises(self, tmp_path):
        path = _write_config(tmp_path, models={"main": 123})
        with pytest.raises(ConfigError, match="model 'main'.*must be a JSON object"):
            load_config(path)

    def test_string_model_slot_raises(self, tmp_path):
        path = _write_config(tmp_path, models={"main": "llama3"})
        with pytest.raises(ConfigError, match="model 'main'.*must be a JSON object"):
            load_config(path)

    def test_list_model_slot_raises(self, tmp_path):
        path = _write_config(tmp_path, models={"main": ["provider", "model"]})
        with pytest.raises(ConfigError, match="model 'main'.*must be a JSON object"):
            load_config(path)


class TestToolsNonDict:
    def test_list_tools_raises(self, tmp_path):
        path = _write_config(tmp_path, tools=["shell_exec", "always"])
        with pytest.raises(ConfigError, match="'tools' must be a JSON object"):
            load_config(path)

    def test_string_tools_raises(self, tmp_path):
        path = _write_config(tmp_path, tools="shell_exec=always")
        with pytest.raises(ConfigError, match="'tools' must be a JSON object"):
            load_config(path)


class TestHeartbeatTypeValidation:
    def test_string_ack_max_chars_rejected(self, tmp_path):
        path = _write_config(tmp_path, heartbeat={"ack_max_chars": "300"})
        with pytest.raises(ConfigError, match="ack_max_chars must be an integer"):
            load_config(path)

    def test_float_ack_max_chars_rejected(self, tmp_path):
        path = _write_config(tmp_path, heartbeat={"ack_max_chars": 300.5})
        with pytest.raises(ConfigError, match="ack_max_chars must be an integer"):
            load_config(path)

    def test_bool_ack_max_chars_rejected(self, tmp_path):
        path = _write_config(tmp_path, heartbeat={"ack_max_chars": True})
        with pytest.raises(ConfigError, match="ack_max_chars must be an integer"):
            load_config(path)

    def test_string_enabled_rejected(self, tmp_path):
        path = _write_config(tmp_path, heartbeat={"enabled": "true"})
        with pytest.raises(ConfigError, match="enabled must be a boolean"):
            load_config(path)

    def test_int_enabled_rejected(self, tmp_path):
        path = _write_config(tmp_path, heartbeat={"enabled": 1})
        with pytest.raises(ConfigError, match="enabled must be a boolean"):
            load_config(path)

    def test_valid_types_accepted(self, tmp_path):
        path = _write_config(tmp_path, heartbeat={"ack_max_chars": 500, "enabled": False})
        config = load_config(path)
        assert config.heartbeat.ack_max_chars == 500
        assert config.heartbeat.enabled is False


class TestTimezoneCharValidation:
    def test_shell_injection_chars_rejected(self, tmp_path):
        path = _write_config(tmp_path, timezone="UTC; rm -rf /")
        with pytest.raises(ConfigError, match="invalid timezone string"):
            load_config(path)

    def test_path_traversal_rejected(self, tmp_path):
        path = _write_config(tmp_path, timezone="../../../etc/passwd")
        with pytest.raises(ConfigError, match="invalid timezone string"):
            load_config(path)

    def test_valid_timezone_with_slash_accepted(self, tmp_path):
        path = _write_config(tmp_path, timezone="America/New_York")
        config = load_config(path)
        assert str(config.timezone) == "America/New_York"


class TestVoiceConfig:
    def test_defaults_when_absent(self, config_file):
        config = load_config(config_file)
        assert config.voice.transcriber == ""
        assert config.voice.synthesiser == ""
        assert config.voice.transcriber_model == "whisper-1"
        assert config.voice.synthesiser_model == "tts-1"
        assert config.voice.synthesiser_voice == "alloy"
        assert config.voice.api_key_env == ""
        assert config.voice.base_url == "https://api.openai.com/v1"

    def test_parses_voice_section(self, tmp_path, valid_config_data):
        valid_config_data["voice"] = {
            "transcriber": "openai",
            "transcriber_module": "extensions.transcriber_openai.OpenAITranscriber",
            "transcriber_model": "gpt-4o-transcribe",
            "synthesiser": "openai",
            "synthesiser_model": "gpt-4o-mini-tts",
            "synthesiser_voice": "nova",
            "api_key_env": "OPENAI_API_KEY",
            "base_url": "https://api.example.com/v1",
        }
        path = tmp_path / "config.json"
        path.write_text(json.dumps(valid_config_data))
        config = load_config(path)
        assert config.voice.transcriber == "openai"
        assert config.voice.transcriber_module == (
            "extensions.transcriber_openai.OpenAITranscriber"
        )
        assert config.voice.transcriber_model == "gpt-4o-transcribe"
        assert config.voice.synthesiser == "openai"
        assert config.voice.synthesiser_model == "gpt-4o-mini-tts"
        assert config.voice.synthesiser_voice == "nova"
        assert config.voice.api_key_env == "OPENAI_API_KEY"
        assert config.voice.base_url == "https://api.example.com/v1"

    def test_voice_not_object_rejected(self, tmp_path, valid_config_data):
        valid_config_data["voice"] = "openai"
        path = tmp_path / "config.json"
        path.write_text(json.dumps(valid_config_data))
        with pytest.raises(ConfigError, match="'voice' must be a JSON object"):
            load_config(path)

    def test_invalid_api_key_env_rejected(self, tmp_path, valid_config_data):
        valid_config_data["voice"] = {"api_key_env": "lowercase_key"}
        path = tmp_path / "config.json"
        path.write_text(json.dumps(valid_config_data))
        with pytest.raises(ConfigError, match="api_key_env"):
            load_config(path)

    def test_non_string_field_rejected(self, tmp_path, valid_config_data):
        valid_config_data["voice"] = {"transcriber": 42}
        path = tmp_path / "config.json"
        path.write_text(json.dumps(valid_config_data))
        with pytest.raises(ConfigError, match="transcriber must be a string"):
            load_config(path)

    def test_insecure_base_url_rejected(self, tmp_path, valid_config_data):
        valid_config_data["voice"] = {"base_url": "http://remote.example.com/v1"}
        path = tmp_path / "config.json"
        path.write_text(json.dumps(valid_config_data))
        with pytest.raises(ConfigError, match="voice:"):
            load_config(path)

    def test_schema_warning_for_non_object_voice(self):
        warnings = validate_config_schema({"voice": []})
        assert "'voice' must be a JSON object" in warnings


class TestGroupPolicy:
    """The setup wizard writes group_policy; the config layer must not drop it."""

    def test_default_is_mention(self, tmp_path):
        path = _write_config(tmp_path, channels={"discord": {"enabled": True}})
        assert load_config(path).channels["discord"].group_policy == "mention"

    def test_configured_value_survives(self, tmp_path):
        path = _write_config(tmp_path, channels={
            "discord": {"enabled": True, "group_policy": "open"},
        })
        assert load_config(path).channels["discord"].group_policy == "open"

    def test_unknown_policy_is_rejected(self, tmp_path):
        path = _write_config(tmp_path, channels={
            "discord": {"enabled": True, "group_policy": "everyone"},
        })
        with pytest.raises(ConfigError, match="group_policy must be one of"):
            load_config(path)


class TestLogLevelConfig:
    def test_missing_key_defaults_to_info(self, tmp_path: Path) -> None:
        """Existing configurations show INFO logs without a new setting."""
        assert load_config(_write_config(tmp_path)).log_level == "INFO"

    @pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR"])
    def test_accepted_levels_are_known_settings(self, tmp_path: Path, level: str) -> None:
        """Each supported logging level survives config loading without schema warnings."""
        assert load_config(_write_config(tmp_path, log_level=level)).log_level == level
        assert validate_config_schema({"log_level": level}) == []

    @pytest.mark.parametrize("value", [
        "verbose", "info", "WARN", "CRITICAL", "NOTSET", "", " INFO ",
        True, False, 0, 20, 20.0, None, [], {},
    ])
    def test_other_values_are_config_errors(self, tmp_path: Path, value: object) -> None:
        """Unsupported names and JSON types name log_level in the config error."""
        with pytest.raises(ConfigError, match="log_level"):
            load_config(_write_config(tmp_path, log_level=value))


class TestGapMarkerConfig:
    def test_missing_key_defaults_to_thirty_minutes(self, tmp_path: Path) -> None:
        """Existing configurations enable markers after thirty minutes."""
        assert load_config(_write_config(tmp_path)).gap_marker_minutes == 30

    @pytest.mark.parametrize("minutes", [0, 1, 35])
    def test_non_negative_integers_are_known_settings(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, minutes: int,
    ) -> None:
        """Zero and positive integer thresholds load without unknown-key warnings."""
        config = load_config(_write_config(tmp_path, gap_marker_minutes=minutes))
        assert config.gap_marker_minutes == minutes
        assert validate_config_schema({"gap_marker_minutes": minutes}) == []
        assert "unknown config key" not in caplog.text

    @pytest.mark.parametrize("value", [True, False, 0.0, 30.0, 1.5, "30", -1, None, [], {}])
    def test_invalid_threshold_is_a_config_error(self, tmp_path: Path, value: object) -> None:
        """Only non-negative JSON integers are accepted as thresholds."""
        with pytest.raises(ConfigError, match="gap_marker_minutes"):
            load_config(_write_config(tmp_path, gap_marker_minutes=value))


class TestDailyNoteConfig:
    def test_defaults_when_absent(self, tmp_path):
        from faffmonkey.config import load_config
        config = load_config(_write_config(tmp_path))
        assert (config.daily_note.every_turns, config.daily_note.every_minutes) == (10, 60)

    def test_block_overrides_per_key(self, tmp_path):
        from faffmonkey.config import load_config
        config = load_config(_write_config(tmp_path, daily_note={"every_minutes": 30}))
        assert (config.daily_note.every_turns, config.daily_note.every_minutes) == (10, 30)

    @pytest.mark.parametrize("bad", [0, -1, True, "10", 1.5])
    def test_rejects_non_positive_intervals(self, tmp_path, bad):
        from faffmonkey.config import ConfigError, load_config
        with pytest.raises(ConfigError):
            load_config(_write_config(tmp_path, daily_note={"every_turns": bad}))


class TestMemoryConfig:
    @pytest.mark.parametrize("extra", [{}, {"memory": {}}, {"memory": {"limits": {}}}])
    def test_defaults_when_absent(self, tmp_path, extra):
        """Missing memory settings retain every operator-facing default."""
        config = load_config(_write_config(tmp_path, **extra))
        assert (config.memory.rollover_at, config.memory.retain_days) == ("04:00", 7)
        assert config.memory.warn_every_days == 1
        assert (config.memory.daily_log_kb, config.memory.list_cleanup_days,
                config.memory.closed_issue_days) == (10, 30, 90)
        assert {
            name: (limit.max_lines, limit.max_line_chars)
            for name, limit in config.memory.limits.items()
        } == {
            "MEMORY.md": (50, 150), "WORLD.md": (30, 120),
            "NOW.md": (10, 160), "CORE.md": (30, 150),
        }

    def test_all_limits_can_be_configured(self, tmp_path):
        """Every file limit and cleanup threshold survives loading operator config."""
        limits = {
            filename: {"max_lines": lines, "max_line_chars": chars}
            for filename, lines, chars in (
                ("MEMORY.md", 7, 80), ("WORLD.md", 12, 99),
                ("NOW.md", 15, 200), ("CORE.md", 40, 220),
            )
        }
        config = load_config(_write_config(tmp_path, memory={
            "limits": limits, "daily_log_kb": 22,
            "list_cleanup_days": 8, "closed_issue_days": 45,
        }))
        assert {
            name: {"max_lines": limit.max_lines, "max_line_chars": limit.max_line_chars}
            for name, limit in config.memory.limits.items()
        } == limits
        assert (config.memory.daily_log_kb, config.memory.list_cleanup_days,
                config.memory.closed_issue_days) == (22, 8, 45)

    @pytest.mark.parametrize("filename, defaults", [
        ("MEMORY.md", (50, 150)), ("WORLD.md", (30, 120)),
        ("NOW.md", (10, 160)), ("CORE.md", (30, 150)),
    ])
    @pytest.mark.parametrize("key", [None, "max_lines", "max_line_chars"])
    def test_partial_limit_keeps_defaults(self, tmp_path, filename, defaults, key):
        """A file entry overrides only the setting it supplies and cannot leak into another load."""
        entry = {key: 5} if key else {}
        config = load_config(_write_config(tmp_path, memory={"limits": {filename: entry}}))
        limit = config.memory.limits[filename]
        assert (limit.max_lines, limit.max_line_chars) == (
            5 if key == "max_lines" else defaults[0],
            5 if key == "max_line_chars" else defaults[1],
        )
        fresh = load_config(_write_config(tmp_path))
        assert (fresh.memory.limits[filename].max_lines,
                fresh.memory.limits[filename].max_line_chars) == defaults

    @pytest.mark.parametrize("key", ["list_cleanup_days", "closed_issue_days"])
    def test_zero_cleanup_days_accepted(self, tmp_path, key):
        """Zero independently disables each cleanup policy."""
        config = load_config(_write_config(tmp_path, memory={key: 0}))
        assert getattr(config.memory, key) == 0

    @pytest.mark.parametrize("days", [0, 1, 7])
    def test_warning_interval(self, tmp_path, days):
        """Warning cadence accepts zero to disable reporting and positive day counts."""
        config = load_config(_write_config(tmp_path, memory={"warn_every_days": days}))
        assert config.memory.warn_every_days == days

    @pytest.mark.parametrize("key", ["daily_log_kb", "list_cleanup_days", "closed_issue_days", "warn_every_days"])
    @pytest.mark.parametrize("bad", [-1, True, False, "7", 7.0, 1.5, None, [], {}])
    def test_rejects_invalid_cleanup_thresholds(self, tmp_path, key, bad):
        """Thresholds accept only JSON integers in their permitted range."""
        with pytest.raises(ConfigError, match=f"memory {key}"):
            load_config(_write_config(tmp_path, memory={key: bad}))

    def test_zero_daily_log_limit_rejected(self, tmp_path):
        """A daily log always needs a positive size allowance."""
        with pytest.raises(ConfigError, match="memory daily_log_kb"):
            load_config(_write_config(tmp_path, memory={"daily_log_kb": 0}))

    @pytest.mark.parametrize("filename", ["MEMORY.md", "WORLD.md", "NOW.md", "CORE.md"])
    @pytest.mark.parametrize("key", ["max_lines", "max_line_chars"])
    @pytest.mark.parametrize("bad", [0, -1, True, False, "10", 10.0, 1.5, None, [], {}])
    def test_rejects_invalid_file_limits(self, tmp_path, filename, key, bad):
        """Every file limit rejects zero, negative values and non-integer JSON types."""
        with pytest.raises(ConfigError, match=f"memory limits[.]{filename}[.]{key}"):
            load_config(_write_config(tmp_path, memory={"limits": {filename: {key: bad}}}))

    @pytest.mark.parametrize("bad", [None, [], "limits", 1, True, False])
    def test_rejects_non_object_limits(self, tmp_path, bad):
        """The limits map must be an object even when an invalid value is falsey."""
        with pytest.raises(ConfigError, match="memory limits must be a JSON object"):
            load_config(_write_config(tmp_path, memory={"limits": bad}))

    @pytest.mark.parametrize("filename", ["MEMORY.md", "WORLD.md", "NOW.md", "CORE.md"])
    @pytest.mark.parametrize("bad", [None, [], "limit", 1, True, False])
    def test_rejects_non_object_file_limit(self, tmp_path, filename, bad):
        """Each recognised file needs an object of limit settings."""
        with pytest.raises(ConfigError, match=f"memory limits[.]{filename} must be a JSON object"):
            load_config(_write_config(tmp_path, memory={"limits": {filename: bad}}))

    @pytest.mark.parametrize("filename", ["OTHER.md", "memory.md", "memory/issues.md", "../CORE.md", ""])
    def test_rejects_unknown_limit_file(self, tmp_path, filename):
        """A limit for an unread file is an operator configuration error."""
        with pytest.raises(ConfigError) as error:
            load_config(_write_config(tmp_path, memory={"limits": {filename: {}}}))
        assert f"memory limits.{filename}" in str(error.value)

    @pytest.mark.parametrize("memory, expected", [
        ({"rollover_at": "05:30"}, ("05:30", 7)),
        ({"retain_days": 14}, ("04:00", 14)),
    ])
    def test_partial_section_keeps_other_default(self, tmp_path, memory, expected):
        """Each memory field can be set without changing the other default."""
        config = load_config(_write_config(tmp_path, memory=memory))
        assert (config.memory.rollover_at, config.memory.retain_days) == expected

    def test_zero_retention_accepted(self, tmp_path):
        """Zero retention days is accepted: it means never delete."""
        config = load_config(_write_config(tmp_path, memory={"retain_days": 0}))
        assert config.memory.retain_days == 0

    @pytest.mark.parametrize("bad", [-1, True, "7", 7.0])
    def test_rejects_invalid_retention(self, tmp_path, bad):
        """Retention days must be a non-negative integer, excluding booleans."""
        with pytest.raises(ConfigError, match="memory retain_days"):
            load_config(_write_config(tmp_path, memory={"retain_days": bad}))

    @pytest.mark.parametrize("bad", ["4:00", "24:00", "04:60", "04:00:00", 400])
    def test_rejects_invalid_rollover_time(self, tmp_path, bad):
        """Rollover time must be a zero-padded 24-hour HH:MM string."""
        with pytest.raises(ConfigError, match="memory rollover_at.*HH:MM"):
            load_config(_write_config(tmp_path, memory={"rollover_at": bad}))

    def test_rejects_non_object_section(self, tmp_path):
        """A memory section must be a JSON object rather than an array."""
        with pytest.raises(ConfigError, match="'memory' must be a JSON object"):
            load_config(_write_config(tmp_path, memory=[]))

    def test_memory_is_known_key(self):
        """A memory object is a recognised top-level config section."""
        assert validate_config_schema({"memory": {}}) == []

    def test_schema_warning_for_non_object_memory(self):
        """Schema validation reports a memory section with the wrong type."""
        assert "'memory' must be a JSON object" in validate_config_schema({"memory": []})
