"""Every shipped channel must satisfy the Channel Protocol.

`faff run` validates each configured channel through
`wiring._validate_protocol` before starting it, so a channel missing a
Protocol method is a startup crash, not a latent gap. The per-channel
tests construct their class directly and never check it against the
Protocol, so a missing method is only caught here.
"""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

for _mod in ("telegram", "telegram.ext", "discord"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

from faffmonkey.cli.__main__ import BUILTIN_CHANNELS
from faffmonkey.seams.channel import Channel
from faffmonkey.wiring import WiringError, _import_class, _validate_protocol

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


@pytest.mark.parametrize("name,path", sorted(CONTRIB_CHANNEL_SOURCES.items()))
class TestContribChannelsSatisfyProtocol:
    """contrib/ is the source an extension install copies into extensions/."""

    def test_instance_passes_the_wiring_gate(self, name, path, tmp_path):
        cls = _import_class(path)
        with patch.dict("os.environ", _ENV):
            instance = cls(allowed_users=["1"], workspace=tmp_path / "workspace")
        # The exact call _build_channels makes before starting a channel.
        _validate_protocol(instance, Channel, f"channel({name})")
        assert isinstance(instance, Channel)


class TestChannelMapsAgree:
    def test_builtin_and_contrib_cover_the_same_channels(self):
        assert set(BUILTIN_CHANNELS) == set(CONTRIB_CHANNEL_SOURCES)

    @pytest.mark.parametrize("name,path", sorted(CONTRIB_CHANNEL_SOURCES.items()))
    def test_doctor_uses_the_shared_map(self, name, path, tmp_path, monkeypatch, capsys):
        """Doctor resolves enabled channels through the same map as startup."""
        from faffmonkey.cli.__main__ import _build_channels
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
            channels = _build_channels(config, tmp_path / "workspace", tmp_path)
            assert len(channels) == 1
            import_class.assert_called_once_with(path, workspace=tmp_path)
            import_class.reset_mock()

            assert _check_channels(config, base=tmp_path) == GREEN
            import_class.assert_called_once_with(path, workspace=tmp_path)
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
            # no poll, no is_closed

        with pytest.raises(WiringError, match="missing methods"):
            _validate_protocol(HalfChannel(), Channel, "channel(half)")


@pytest.mark.parametrize("name,path", sorted(CONTRIB_CHANNEL_SOURCES.items()))
class TestContribChannelsCarryInboundImages:
    """Each shipped channel uses shared/inbox/ as its inbound image directory."""

    def test_channel_has_an_inbox(self, name, path, tmp_path):
        cls = _import_class(path)
        with patch.dict("os.environ", _ENV):
            instance = cls(allowed_users=["1"], workspace=tmp_path)
        assert instance._inbox == tmp_path / "shared" / "inbox"
