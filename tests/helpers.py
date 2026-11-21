"""Shared configuration and workspace setup for tests."""

from copy import deepcopy
from pathlib import Path
from zoneinfo import ZoneInfo

from faffmonkey.config import CompactionConfig, Config, HeartbeatConfig, ModelConfig


def make_config(defaults: dict[str, object] | None = None, **overrides: object) -> Config:
    """Copy module defaults per call while preserving explicitly supplied objects."""
    values = {
        "models": {"main": ModelConfig("ollama-local", "llama3", "http://localhost:11434/v1", "")},
        "routing": {"conversation": "main"},
        "fallback_models": [],
        "timezone": ZoneInfo("UTC"),
        "heartbeat": HeartbeatConfig(),
        "compaction": CompactionConfig(),
        "channels": {},
        "tool_permissions": {},
    }
    values.update(deepcopy(defaults or {}))
    values.update(overrides)
    return Config(**values)


def make_workspace(
    tmp_path: Path,
    files: dict[str, str] | None = None,
    *,
    memory_daily: bool = True,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / ("memory/daily" if memory_daily else "memory")).mkdir(parents=True, exist_ok=True)
    (workspace / "skills").mkdir(exist_ok=True)
    (workspace / "config").mkdir(exist_ok=True)
    for name, content in (files or {}).items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
