import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from faffmonkey.types import DEFAULT_MAX_IMAGE_MIB

logger = logging.getLogger(__name__)


def data_root() -> Path:
    """The directory holding workspace/, state/, extensions/ and backups/.

    $FAFF_HOME when set, else ~/.faffmonkey. Inside the container the image
    pins FAFF_HOME=/app, where compose mounts the host's data root. Data
    lives outside the checkout so a deploy that replaces the checkout
    cannot delete it.
    """
    return Path(os.environ.get("FAFF_HOME") or "~/.faffmonkey").expanduser().resolve()


def read_compose_env(path: Path, var: str) -> str:
    """Read the last assignment to var using Compose's basic .env syntax.

    Support export, surrounding whitespace, quotes, quote escapes and inline comments.
    Missing or unreadable files and absent variables return an empty string.
    Decode escaped backslashes and dollars in double quotes. Interpolation,
    other shell escapes, multiline values and colon separators are unsupported.
    """
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return ""
    result = ""
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"^export\s+", "", line)
        key, sep, value = line.partition("=")
        if not sep or key.strip() != var:
            continue
        value = value.strip()
        if value.startswith(("'", '"')):
            quote = value[0]
            chars: list[str] = []
            i = 1
            while i < len(value):
                ch = value[i]
                if ch == quote:
                    break
                if ch == "\\" and i + 1 < len(value):
                    following = value[i + 1]
                    if following == quote or (quote == '"' and following in "\\$"):
                        chars.append(following)
                    else:
                        chars.extend((ch, following))
                    i += 2
                else:
                    chars.append(ch)
                    i += 1
            else:
                continue
            value = "".join(chars)
        else:
            value = value.partition(" #")[0].rstrip()
        result = value
    return result


def apply_compose_env(checkout: Path) -> None:
    """Honour FAFF_HOME from the .env beside docker-compose.yml.

    Compose reads that file for its mounts, so the host CLI must resolve
    the same data root or a setup wizard writes into a different install.
    The shell environment wins; otherwise the last FAFF_HOME assignment
    wins. Expand ~ and resolve relative paths against the checkout.
    """
    if os.environ.get("FAFF_HOME"):
        return
    value = read_compose_env(checkout / ".env", "FAFF_HOME")
    if value:
        os.environ["FAFF_HOME"] = str((checkout / Path(value).expanduser()).resolve())


class ConfigError(Exception):
    pass


_API_KEY_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*_(API_KEY|TOKEN|SECRET)$")
# The single list of hosts allowed over plain http. config.py and
# provider_openai_compat.py must agree, or a config that loads cleanly
# fails on every turn.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "host.docker.internal"})
_TZ_RE = re.compile(r"^[A-Za-z0-9_+/\-]+$")
_HHMM_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def read_json_object(path: Path, label: str) -> dict:
    """Read a JSON object from disk, raising ConfigError instead of a traceback,
    so the setup wizards can stop with a message before writing anything.
    """
    try:
        data = json.loads(path.read_text())
    except OSError as e:
        raise ConfigError(f"{label}: cannot read {path} ({e.strerror})") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"{label}: {path} is not valid JSON ({e})") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{label}: {path} must contain a JSON object")
    return data


def write_json_object(path: Path, data: dict) -> None:
    """Write a JSON object to disk atomically.

    Path.write_text truncates before it writes, so a kill mid-write would
    leave an empty or half-written config that every later faff command
    fails to parse. _append_env_var uses the same pattern for .env.
    """
    import tempfile

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp",
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def validate_base_url(base_url: str, allow_insecure: bool = False) -> str | None:
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("https", "http"):
        return "base_url must use https:// or http://"
    if parsed.username or parsed.password:
        return "base_url must not contain embedded credentials"
    if parsed.scheme == "http" and not allow_insecure:
        host = parsed.hostname or ""
        if host not in LOCAL_HOSTS:
            return (
                "http:// is only allowed for localhost, 127.0.0.1, "
                "or host.docker.internal"
            )
    return None


DEFAULT_CONTEXT_WINDOW = 128000
DEFAULT_MAX_ATTACHMENT_MIB = 20

DEFAULT_ROUTING: dict[str, str] = {
    "conversation": "main",
    "compaction": "cheap",
    "heartbeat": "cheap",
    "cron_default": "main",
    "image_understanding": "vision",
    "memory": "main",
}

DEFAULT_TOOL_PERMISSIONS: dict[str, str] = {
    "web_search": "always",
    "web_fetch": "always",
    "file_read": "always",
    "file_send": "always",
    "image_view": "always",
    "file_list": "always",
    "file_write": "always",
    "file_edit": "always",
    "file_search": "always",
    "file_copy": "always",
    "archive_extract": "always",
    "file_move": "always",
    "file_delete": "always",
    "shell_exec": "ask",
    "skill_invoke": "always",
}


DEFAULT_RETRIES = 2
DEFAULT_MAX_RETRY_WAIT = 120


@dataclass
class ModelConfig:
    provider: str
    model: str
    base_url: str
    api_key: str = field(repr=False)
    module: str = ""
    timeout: int = 120
    allow_insecure: bool = False
    # The bootstrap budget and the compaction threshold are fractions of
    # the model's context window, so each model carries its own.
    context_window: int = DEFAULT_CONTEXT_WINDOW
    reminder_role: str = "user"
    retries: int = DEFAULT_RETRIES
    max_retry_wait: int = DEFAULT_MAX_RETRY_WAIT


@dataclass
class HeartbeatConfig:
    # No interval here: the cron expression on the heartbeat job is the
    # schedule.
    active_hours: tuple[int, int] = (9, 22)
    ack_max_chars: int = 300
    enabled: bool = True


@dataclass
class CompactionConfig:
    threshold: float = 0.75
    protect_last_n: int = 20
    hard_message_limit: int = 400


@dataclass
class DailyNoteConfig:
    """How often the loop asks for a daily-log note.

    Whichever comes first: this many user turns since the last note, or
    this many minutes since it. Nothing fires while nobody is talking.
    """
    every_turns: int = 10
    every_minutes: int = 60


@dataclass
class OnFailureConfig:
    alert_after: int = 1
    remind_every_hours: int = 24


def parse_on_failure(raw: object, defaults: OnFailureConfig | None = None) -> OnFailureConfig:
    if not isinstance(raw, dict):
        raise ConfigError("on_failure must be a JSON object")
    result = replace(defaults) if defaults is not None else OnFailureConfig()
    for key in ("alert_after", "remind_every_hours"):
        value = raw.get(key, getattr(result, key))
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError(f"on_failure.{key} must be a non-negative integer")
        setattr(result, key, value)
    return result


@dataclass
class MemoryFileLimit:
    max_lines: int
    max_line_chars: int


@dataclass
class MemoryConfig:
    """rollover_at is the nightly rollover's local time in config timezone.

    retain_days keeps retired sessions, compacted messages and memory
    backups for this many days; 0 never deletes them.
    """
    rollover_at: str = "04:00"
    retain_days: int = 7
    limits: dict[str, MemoryFileLimit] = field(default_factory=lambda: {
        "MEMORY.md": MemoryFileLimit(50, 150),
        "WORLD.md": MemoryFileLimit(30, 120),
        "NOW.md": MemoryFileLimit(10, 160),
        "CORE.md": MemoryFileLimit(30, 150),
    })
    daily_log_kb: int = 10
    list_cleanup_days: int = 30
    closed_issue_days: int = 90
    warn_every_days: int = 1


@dataclass
class ChannelConfig:
    enabled: bool
    module: str = ""
    allowed_users: list[str] = field(default_factory=list)
    # Discord only, but parsed for every channel so the setup wizard's
    # documented value is not silently dropped on the way through.
    group_policy: str = "mention"


@dataclass
class SearchConfig:
    provider: str = ""
    module: str = ""
    api_key_env: str = ""


@dataclass
class VoiceConfig:
    transcriber: str = ""
    transcriber_module: str = ""
    transcriber_model: str = "whisper-1"
    synthesiser: str = ""
    synthesiser_module: str = ""
    synthesiser_model: str = "tts-1"
    synthesiser_voice: str = "alloy"
    api_key_env: str = ""
    base_url: str = "https://api.openai.com/v1"
    allow_insecure: bool = False


@dataclass
class Config:
    models: dict[str, ModelConfig]
    routing: dict[str, str]
    fallback_models: list[ModelConfig]
    timezone: ZoneInfo
    heartbeat: HeartbeatConfig
    compaction: CompactionConfig
    channels: dict[str, ChannelConfig]
    tool_permissions: dict[str, str]
    shell_preapproved: list[str] = field(default_factory=list)
    daily_note: DailyNoteConfig = field(default_factory=DailyNoteConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    gap_marker_minutes: int = 30
    max_image_mib: int = DEFAULT_MAX_IMAGE_MIB
    max_attachment_mib: int = DEFAULT_MAX_ATTACHMENT_MIB
    on_failure: OnFailureConfig = field(default_factory=OnFailureConfig)
    log_level: str = "INFO"

    def resolve_model(self, task: str, override: str | None = None) -> ModelConfig:
        slot = override or self.routing.get(task)
        if slot is None:
            raise ConfigError(f"no routing for task {task!r}")
        model = self.models.get(slot)
        if model is None:
            raise ConfigError(f"no model configured for slot {slot!r}")
        return model


def _parse_model(raw: dict, label: str) -> ModelConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"model {label!r}: must be a JSON object")
    provider = raw.get("provider")
    if not provider:
        raise ConfigError(f"model {label!r}: missing 'provider'")
    model = raw.get("model")
    if not model:
        raise ConfigError(f"model {label!r}: missing 'model'")

    base_url = raw.get("base_url", "")
    if not base_url:
        raise ConfigError(f"model {label!r}: missing 'base_url'")

    allow_insecure_raw = raw.get("allow_insecure", False)
    if isinstance(allow_insecure_raw, str):
        raise ConfigError(
            f"model {label!r}: allow_insecure must be true or false, not a string"
        )
    allow_insecure = bool(allow_insecure_raw)
    url_err = validate_base_url(base_url, allow_insecure=allow_insecure)
    if url_err is not None:
        raise ConfigError(f"model {label!r}: {url_err}")

    api_key_env = raw.get("api_key_env", "")
    if api_key_env and not _API_KEY_ENV_RE.match(api_key_env):
        raise ConfigError(
            f"model {label!r}: api_key_env {api_key_env!r} must match "
            f"[A-Z][A-Z0-9_]*_(API_KEY|TOKEN|SECRET)"
        )
    api_key = ""
    if api_key_env:
        api_key = os.environ.get(api_key_env, "")
        if not api_key:
            raise ConfigError(
                f"model {label!r}: env var {api_key_env!r} not set"
            )

    timeout = raw.get("timeout", 120)
    # bool subclasses int, so without this check "timeout": true passes
    # as a 1 second timeout.
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise ConfigError(f"model {label!r}: timeout must be a positive integer")

    retries = raw.get("retries", DEFAULT_RETRIES)
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
        raise ConfigError(f"model {label!r}: retries must be a non-negative integer")

    max_retry_wait = raw.get("max_retry_wait", DEFAULT_MAX_RETRY_WAIT)
    if isinstance(max_retry_wait, bool) or not isinstance(max_retry_wait, int) or max_retry_wait <= 0:
        raise ConfigError(f"model {label!r}: max_retry_wait must be a positive integer")

    context_window = raw.get("context_window", DEFAULT_CONTEXT_WINDOW)
    if isinstance(context_window, bool) or not isinstance(context_window, int) or context_window <= 0:
        raise ConfigError(
            f"model {label!r}: context_window must be a positive integer"
        )

    reminder_role = raw.get("reminder_role", "user")
    if reminder_role not in ("user", "system"):
        raise ConfigError(f"model {label!r}: reminder_role must be 'user' or 'system'")

    return ModelConfig(
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        module=raw.get("module", ""),
        timeout=timeout,
        retries=retries,
        max_retry_wait=max_retry_wait,
        allow_insecure=allow_insecure,
        context_window=context_window,
        reminder_role=reminder_role,
    )


def _parse_heartbeat(raw: dict | None) -> HeartbeatConfig:
    defaults = HeartbeatConfig()
    if raw is None:
        return defaults
    hours = raw.get("active_hours", list(defaults.active_hours))
    if (
        not isinstance(hours, list)
        or len(hours) != 2
        or not all(isinstance(h, int) for h in hours)
    ):
        raise ConfigError(
            "heartbeat active_hours must be a list of two integers"
        )
    ack_max_chars = raw.get("ack_max_chars", defaults.ack_max_chars)
    if not isinstance(ack_max_chars, int) or isinstance(ack_max_chars, bool):
        raise ConfigError("heartbeat ack_max_chars must be an integer")
    enabled = raw.get("enabled", defaults.enabled)
    if not isinstance(enabled, bool):
        raise ConfigError("heartbeat enabled must be a boolean")
    return HeartbeatConfig(
        active_hours=(hours[0], hours[1]),
        ack_max_chars=ack_max_chars,
        enabled=enabled,
    )


def _parse_daily_note(raw: dict | None) -> DailyNoteConfig:
    if raw is None:
        return DailyNoteConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'daily_note' must be a JSON object")
    result = DailyNoteConfig()
    for key in ("every_turns", "every_minutes"):
        value = raw.get(key, getattr(result, key))
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ConfigError(f"daily_note {key} must be a positive integer")
        setattr(result, key, value)
    return result


def _parse_memory(raw: dict | None) -> MemoryConfig:
    if raw is None:
        return MemoryConfig()
    if not isinstance(raw, dict):
        raise ConfigError("'memory' must be a JSON object")
    result = MemoryConfig()
    rollover_at = raw.get("rollover_at", result.rollover_at)
    if not isinstance(rollover_at, str) or not _HHMM_RE.fullmatch(rollover_at):
        raise ConfigError("memory rollover_at must be a time in HH:MM form")
    result.rollover_at = rollover_at
    for key in ("retain_days", "daily_log_kb", "list_cleanup_days", "closed_issue_days", "warn_every_days"):
        value = raw.get(key, getattr(result, key))
        minimum = 1 if key == "daily_log_kb" else 0
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            kind = "positive" if minimum else "non-negative"
            raise ConfigError(f"memory {key} must be a {kind} integer")
        setattr(result, key, value)
    limits = raw.get("limits", {})
    if not isinstance(limits, dict):
        raise ConfigError("memory limits must be a JSON object")
    for filename, entry in limits.items():
        if filename not in result.limits:
            raise ConfigError(f"memory limits.{filename} is not a supported file")
        if not isinstance(entry, dict):
            raise ConfigError(f"memory limits.{filename} must be a JSON object")
        limit = result.limits[filename]
        for key in ("max_lines", "max_line_chars"):
            value = entry.get(key, getattr(limit, key))
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ConfigError(f"memory limits.{filename}.{key} must be a positive integer")
            setattr(limit, key, value)
    return result


def _parse_compaction(raw: dict | None) -> CompactionConfig:
    defaults = CompactionConfig()
    if raw is None:
        return defaults
    threshold = raw.get("threshold", defaults.threshold)
    if not isinstance(threshold, (int, float)) or not (0 < threshold < 1):
        raise ConfigError("compaction threshold must be between 0 and 1 (exclusive)")
    protect_last_n = raw.get("protect_last_n", defaults.protect_last_n)
    # 0 would protect no messages, so compaction would summarise the whole
    # history. At least 1 is required.
    if not isinstance(protect_last_n, int) or isinstance(protect_last_n, bool) or protect_last_n < 1:
        raise ConfigError("compaction protect_last_n must be a positive integer")
    hard_message_limit = raw.get("hard_message_limit", defaults.hard_message_limit)
    if not isinstance(hard_message_limit, int) or hard_message_limit <= 0:
        raise ConfigError("compaction hard_message_limit must be a positive integer")
    return CompactionConfig(
        threshold=threshold,
        protect_last_n=protect_last_n,
        hard_message_limit=hard_message_limit,
    )


def _parse_voice(raw: dict | None) -> VoiceConfig:
    if raw is None:
        return VoiceConfig()
    defaults = VoiceConfig()
    for key in (
        "transcriber", "transcriber_module", "transcriber_model",
        "synthesiser", "synthesiser_module", "synthesiser_model",
        "synthesiser_voice", "api_key_env", "base_url",
    ):
        if key in raw and not isinstance(raw[key], str):
            raise ConfigError(f"voice: {key} must be a string")
    api_key_env = raw.get("api_key_env", "")
    if api_key_env and not _API_KEY_ENV_RE.match(api_key_env):
        raise ConfigError(
            f"voice: api_key_env {api_key_env!r} must match "
            f"[A-Z][A-Z0-9_]*_(API_KEY|TOKEN|SECRET)"
        )
    base_url = raw.get("base_url", defaults.base_url)
    allow_insecure_raw = raw.get("allow_insecure", False)
    if isinstance(allow_insecure_raw, str):
        raise ConfigError("voice: allow_insecure must be true or false, not a string")
    allow_insecure = bool(allow_insecure_raw)
    url_err = validate_base_url(base_url, allow_insecure=allow_insecure)
    if url_err is not None:
        raise ConfigError(f"voice: {url_err}")
    return VoiceConfig(
        transcriber=raw.get("transcriber", ""),
        transcriber_module=raw.get("transcriber_module", ""),
        transcriber_model=raw.get("transcriber_model", defaults.transcriber_model),
        synthesiser=raw.get("synthesiser", ""),
        synthesiser_module=raw.get("synthesiser_module", ""),
        synthesiser_model=raw.get("synthesiser_model", defaults.synthesiser_model),
        synthesiser_voice=raw.get("synthesiser_voice", defaults.synthesiser_voice),
        api_key_env=api_key_env,
        base_url=base_url,
        allow_insecure=allow_insecure,
    )


_VALID_GROUP_POLICIES = frozenset({"mention", "open", "dm_only"})


def _parse_channels(raw: dict | None) -> dict[str, ChannelConfig]:
    if raw is None:
        return {}
    result: dict[str, ChannelConfig] = {}
    for name, ch in raw.items():
        if not isinstance(ch, dict):
            raise ConfigError(f"channel {name!r} must be a JSON object")
        allowed_users = ch.get("allowed_users", [])
        if not isinstance(allowed_users, list):
            raise ConfigError(
                f"channel {name!r}: allowed_users must be a list"
            )
        if not all(isinstance(u, str) for u in allowed_users):
            raise ConfigError(
                f"channel {name!r}: allowed_users elements must be strings"
            )
        group_policy = ch.get("group_policy", "mention")
        if group_policy not in _VALID_GROUP_POLICIES:
            raise ConfigError(
                f"channel {name!r}: group_policy must be one of "
                f"{', '.join(sorted(_VALID_GROUP_POLICIES))}"
            )
        enabled = ch.get("enabled", False)
        # Any non-empty string is truthy, so "enabled": "false" would start
        # the channel; LLM-written JSON produces exactly that.
        if not isinstance(enabled, bool):
            raise ConfigError(
                f"channel {name!r}: enabled must be true or false, got {enabled!r}"
            )
        result[name] = ChannelConfig(
            enabled=enabled,
            module=ch.get("module", ""),
            allowed_users=allowed_users,
            group_policy=group_policy,
        )
    return result


_KNOWN_CONFIG_KEYS = frozenset({
    "models", "routing", "fallback_models", "timezone",
    "heartbeat", "compaction", "channels", "tools", "search", "voice",
    "daily_note", "memory", "gap_marker_minutes", "max_image_mib",
    "embedding", "on_failure", "log_level", "max_attachment_mib",
})

_HARD_ERROR_UNKNOWN_KEYS = frozenset({
    "tool_permissions", "permissions",
})


def validate_config_schema(raw: dict) -> list[str]:
    warnings: list[str] = []
    for key in raw:
        if key not in _KNOWN_CONFIG_KEYS:
            warnings.append(f"unknown config key: {key!r}")
    if "models" in raw and not isinstance(raw["models"], dict):
        warnings.append("'models' must be a JSON object")
    if "routing" in raw and not isinstance(raw["routing"], dict):
        warnings.append("'routing' must be a JSON object")
    if "fallback_models" in raw and not isinstance(raw["fallback_models"], list):
        warnings.append("'fallback_models' must be a JSON array")
    if "timezone" in raw and not isinstance(raw["timezone"], str):
        warnings.append("'timezone' must be a string")
    if "heartbeat" in raw and not isinstance(raw["heartbeat"], dict):
        warnings.append("'heartbeat' must be a JSON object")
    if "compaction" in raw and not isinstance(raw["compaction"], dict):
        warnings.append("'compaction' must be a JSON object")
    if "memory" in raw and not isinstance(raw["memory"], dict):
        warnings.append("'memory' must be a JSON object")
    if "embedding" in raw and not isinstance(raw["embedding"], dict):
        warnings.append("'embedding' must be a JSON object")
    if "channels" in raw and not isinstance(raw["channels"], dict):
        warnings.append("'channels' must be a JSON object")
    if "tools" in raw and not isinstance(raw["tools"], dict):
        warnings.append("'tools' must be a JSON object")
    if "search" in raw and not isinstance(raw["search"], dict):
        warnings.append("'search' must be a JSON object")
    if "voice" in raw and not isinstance(raw["voice"], dict):
        warnings.append("'voice' must be a JSON object")
    return warnings


def load_config(path: Path) -> Config:
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")

    with open(path) as f:
        try:
            raw = json.load(f)
        except json.JSONDecodeError as e:
            raise ConfigError(str(e)) from e

    schema_warnings = validate_config_schema(raw)
    for w in schema_warnings:
        logger.warning(w)
    for key in raw:
        if key in _HARD_ERROR_UNKNOWN_KEYS:
            raise ConfigError(
                f"unknown config key {key!r} resembles a security-relevant "
                f"setting; check for typos (did you mean 'tools'?)"
            )

    log_level = raw.get("log_level", "INFO")
    if not isinstance(log_level, str) or log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError("log_level must be one of DEBUG, INFO, WARNING or ERROR")

    raw_models = raw.get("models")
    if not raw_models:
        raise ConfigError("missing 'models' in config")
    if not isinstance(raw_models, dict):
        raise ConfigError("'models' must be a JSON object")
    if "main" not in raw_models:
        raise ConfigError("missing 'main' model slot in config")

    models: dict[str, ModelConfig] = {}
    for slot, model_raw in raw_models.items():
        models[slot] = _parse_model(model_raw, slot)

    raw_routing = raw.get("routing", {})
    if not isinstance(raw_routing, dict):
        raise ConfigError("'routing' must be a JSON object")
    routing = {**DEFAULT_ROUTING, **raw_routing}

    raw_fallbacks = raw.get("fallback_models", [])
    if not isinstance(raw_fallbacks, list):
        raise ConfigError("'fallback_models' must be a JSON array")
    fallback_models: list[ModelConfig] = []
    for i, fb in enumerate(raw_fallbacks):
        fallback_models.append(_parse_model(fb, f"fallback[{i}]"))

    tz_str = raw.get("timezone", "UTC")
    if not isinstance(tz_str, str):
        raise ConfigError("timezone must be a string")
    if not _TZ_RE.match(tz_str):
        raise ConfigError(f"invalid timezone string: {tz_str!r}")
    try:
        timezone = ZoneInfo(tz_str)
    except (KeyError, ValueError):
        raise ConfigError(f"invalid timezone: {tz_str!r}")

    raw_search = raw.get("search", {})
    if not isinstance(raw_search, dict):
        raise ConfigError("'search' must be a dict")
    search_api_key_env = raw_search.get("api_key_env", "")
    if search_api_key_env and not _API_KEY_ENV_RE.match(search_api_key_env):
        raise ConfigError(
            f"search: api_key_env {search_api_key_env!r} must match "
            f"[A-Z][A-Z0-9_]*_(API_KEY|TOKEN|SECRET)"
        )
    search = SearchConfig(
        provider=raw_search.get("provider", ""),
        module=raw_search.get("module", ""),
        api_key_env=search_api_key_env,
    )

    raw_voice = raw.get("voice")
    if raw_voice is not None and not isinstance(raw_voice, dict):
        raise ConfigError("'voice' must be a JSON object")
    voice = _parse_voice(raw_voice)

    raw_tools = raw.get("tools", {})
    if not isinstance(raw_tools, dict):
        raise ConfigError("'tools' must be a JSON object")
    _VALID_TOOL_PERMISSIONS = {"always", "ask", "never"}
    for k, v in raw_tools.items():
        if k == "shell_preapproved":
            continue
        if v not in _VALID_TOOL_PERMISSIONS:
            raise ConfigError(
                f"tools.{k}: permission must be one of "
                f"{sorted(_VALID_TOOL_PERMISSIONS)}, got {v!r}"
            )

    shell_preapproved = raw_tools.get("shell_preapproved", [])
    if not isinstance(shell_preapproved, list) or not all(
        isinstance(s, str) for s in shell_preapproved
    ):
        raise ConfigError("tools.shell_preapproved must be a list of strings")

    gap_marker_minutes = raw.get("gap_marker_minutes", 30)
    if (
        not isinstance(gap_marker_minutes, int)
        or isinstance(gap_marker_minutes, bool)
        or gap_marker_minutes < 0
    ):
        raise ConfigError("gap_marker_minutes must be a non-negative integer")

    max_image_mib = raw.get("max_image_mib", DEFAULT_MAX_IMAGE_MIB)
    if (
        not isinstance(max_image_mib, int)
        or isinstance(max_image_mib, bool)
        or max_image_mib <= 0
    ):
        raise ConfigError("max_image_mib must be a positive integer")

    max_attachment_mib = raw.get("max_attachment_mib", DEFAULT_MAX_ATTACHMENT_MIB)
    if (
        not isinstance(max_attachment_mib, int)
        or isinstance(max_attachment_mib, bool)
        or max_attachment_mib <= 0
    ):
        raise ConfigError("max_attachment_mib must be a positive integer")

    return Config(
        models=models,
        routing=routing,
        fallback_models=fallback_models,
        timezone=timezone,
        heartbeat=_parse_heartbeat(raw.get("heartbeat")),
        compaction=_parse_compaction(raw.get("compaction")),
        channels=_parse_channels(raw.get("channels")),
        tool_permissions={**DEFAULT_TOOL_PERMISSIONS, **{
            k: v for k, v in raw_tools.items()
            if k != "shell_preapproved"
        }},
        shell_preapproved=shell_preapproved,
        search=search,
        voice=voice,
        daily_note=_parse_daily_note(raw.get("daily_note")),
        memory=_parse_memory(raw.get("memory")),
        gap_marker_minutes=gap_marker_minutes,
        max_image_mib=max_image_mib,
        max_attachment_mib=max_attachment_mib,
        on_failure=parse_on_failure(raw.get("on_failure", {})),
        log_level=log_level,
    )
