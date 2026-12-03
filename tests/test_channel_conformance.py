"""Every shipped channel must satisfy the Channel Protocol.

`faff run` validates each configured channel through
`wiring._validate_protocol` before starting it, so a channel missing a
Protocol method is a startup crash, not a latent gap.
"""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

for _mod in ("telegram", "telegram.ext", "discord"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

from faffmonkey.seams.channel import Channel
from faffmonkey.wiring import BUILTIN_CHANNELS, WiringError, _import_class, _validate_protocol

# The contrib sources the BUILTIN_CHANNELS extensions are installed from.
# TestChannelMapsAgree checks that both name the same channels.
CONTRIB_CHANNEL_SOURCES: dict[str, str] = {
    "telegram": "contrib.channel_telegram.TelegramChannel",
    "discord": "contrib.channel_discord.DiscordChannel",
}

_ENV = {
    "TELEGRAM_BOT_TOKEN": "test-token",
    "DISCORD_BOT_TOKEN": "test-token",
}


class TestChannelMapsAgree:
    def test_builtin_and_contrib_cover_the_same_channels(self):
        assert set(BUILTIN_CHANNELS) == set(CONTRIB_CHANNEL_SOURCES)

    @pytest.mark.parametrize("name,path", sorted(CONTRIB_CHANNEL_SOURCES.items()))
    def test_doctor_uses_the_shared_map(self, name, path, tmp_path, monkeypatch, capsys):
        """Doctor resolves enabled channels through the same map as startup."""
        from faffmonkey.wiring import _build_channels
        from faffmonkey.cli.doctor import GREEN, _check_channels
        from faffmonkey.config import load_config

        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({
            "models": {"main": {
                "provider": "test", "model": "test",
                "base_url": "http://localhost:11434/v1",
            }},
            "channels": {name: {"enabled": True, "allowed_users": ["1"]}},
        }))
        config = load_config(config_path)
        monkeypatch.setitem(BUILTIN_CHANNELS, name, path)

        with patch.dict("os.environ", _ENV), patch(
            "faffmonkey.wiring._import_class", wraps=_import_class,
        ) as import_class:
            channels = _build_channels(config, tmp_path / "workspace", tmp_path, state_dir=tmp_path / "state")
            assert {name for name, _ in channels} == {"cli", name}
            assert len(channels) == 2
            import_class.assert_any_call(path, workspace=tmp_path)
            import_class.reset_mock()

            assert _check_channels(config, base=tmp_path) == GREEN
            import_class.assert_any_call(path, workspace=tmp_path)
        assert f"{path} -- loaded" in capsys.readouterr().out


class TestGateActuallyRejects:
    def test_missing_method_is_caught(self):
        """Guards the guard: prove _validate_protocol fails on a gap."""
        class HalfChannel:
            def start(self) -> None: ...
            def stop(self) -> None: ...
            def receive(self): ...
            def send(self, message) -> None: ...
            def is_allowed(self, sender_id: str) -> bool: ...
            # A configured extension must expose its closed state.

        with pytest.raises(WiringError, match="missing methods"):
            _validate_protocol(HalfChannel(), Channel, "channel(half)")
