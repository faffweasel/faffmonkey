"""What a setup wizard is for: producing a config the runtime can start on.

Asserting the sequence of input() calls and the keys written does not
prove the only property that matters: the result loads through the real
parser and wires up. A wizard that writes a config faff refuses to start
on has failed, however many prompts it got right.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli.init import _find_project_root
from faffmonkey.config import load_config, read_compose_env

from tests.e2e.scripted_provider import message

REPO_ROOT = _find_project_root()


@pytest.fixture
def install(install_factory):
    """A real install whose wizards find the repo's contrib/ directory."""
    with install_factory([message("ok")]) as inst:
        with patch(
            "faffmonkey.cli.setup_provider._find_project_root",
            return_value=REPO_ROOT,
        ), patch(
            "faffmonkey.cli.setup_provider._mirror_requirements",
        ):
            yield inst


def _wired(install):
    """Parse and wire exactly as `faff run` does."""
    from faffmonkey.wiring import wire
    load_config(install.config_path)
    return wire(install.state, workspace=install.base)


class TestProviderWizard:
    def test_the_config_it_writes_loads_and_wires(self, install, monkeypatch):
        (install.state / ".env").write_text("OPENROUTER_API_KEY=test-key\n")
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        inputs = iter(["3", "some-model", ""])

        with patch(
            "builtins.input", side_effect=inputs,
        ), patch(
            "faffmonkey.cli.setup_provider._test_connection", return_value=True,
        ), patch(
            "faffmonkey.cli.setup_provider.detect_context_window", return_value=128000,
        ):
            from faffmonkey.cli.setup_provider import run_setup_provider
            run_setup_provider(install.state)

        # Compose loads the saved key when creating the runtime container.
        monkeypatch.setenv(
            "OPENROUTER_API_KEY", read_compose_env(install.state / ".env", "OPENROUTER_API_KEY"),
        )
        config = load_config(install.config_path)
        assert config.models["main"].model == "some-model"
        assert config.resolve_model("conversation").model == "some-model"
        _wired(install)


class TestSearchWizard:
    def test_the_config_it_writes_loads_and_resolves_the_seam(
        self, install, monkeypatch,
    ):
        (install.state / ".env").write_text("BRAVE_API_KEY=test-key\n")
        monkeypatch.delenv("BRAVE_API_KEY", raising=False)

        with patch(
            "faffmonkey.cli.setup_search._read_input",
            side_effect=lambda prompt, default="": default or "1",
        ):
            from faffmonkey.cli.setup_search import run_setup_search
            run_setup_search(install.state, base_dir=install.base)

        # Compose loads the saved key when creating the runtime container.
        monkeypatch.setenv(
            "BRAVE_API_KEY", read_compose_env(install.state / ".env", "BRAVE_API_KEY"),
        )
        runtime = _wired(install)
        # The wizard's module string has to name a class that exists.
        from faffmonkey.seams.search_provider import SearchProvider
        assert isinstance(runtime.search_provider, SearchProvider)
        assert type(runtime.search_provider).__name__ == "BraveSearchProvider"


class TestVoiceWizard:
    def test_the_config_it_writes_loads_and_resolves_both_seams(
        self, install, monkeypatch,
    ):
        (install.state / ".env").write_text("OPENAI_API_KEY=test-key\n")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with patch("builtins.input", return_value=""):
            from faffmonkey.cli.setup_voice import run_setup_voice
            run_setup_voice(install.state, base_dir=install.base)

        # Compose loads the saved key when creating the runtime container.
        monkeypatch.setenv(
            "OPENAI_API_KEY", read_compose_env(install.state / ".env", "OPENAI_API_KEY"),
        )
        runtime = _wired(install)
        assert type(runtime.transcriber).__name__ == "OpenAITranscriber"
        assert type(runtime.synthesiser).__name__ == "OpenAISynthesiser"


@pytest.mark.parametrize("channel", ["telegram", "discord"])
class TestChannelWizards:
    """Both channels, one contract, checked in one place so they cannot drift."""

    def _run(self, channel, install, user_id="12345"):
        module = f"faffmonkey.cli.setup_{channel}"
        inputs = iter(["", user_id])
        with patch("builtins.input", side_effect=inputs), \
             patch(f"{module}.getpass.getpass", return_value="a-token"), \
             patch(f"{module}._validate_token", return_value=True):
            run = getattr(
                __import__(module, fromlist=["run"]), f"run_setup_{channel}",
            )
            run(install.state, base_dir=install.base)

    def test_the_config_it_writes_loads(self, channel, install):
        self._run(channel, install)

        config = load_config(install.config_path)
        assert config.channels[channel].enabled is True
        assert config.channels[channel].allowed_users == ["12345"]

    def test_the_channel_resolves_to_a_real_class(self, channel, install, monkeypatch):
        """A wizard's installed extension builds a channel accepted by startup."""
        import sys

        from faffmonkey.cli.__main__ import _build_channels
        from faffmonkey.seams.channel import Channel

        monkeypatch.setenv(f"{channel.upper()}_BOT_TOKEN", "test-token")
        with patch.dict(sys.modules), patch.object(sys, "path", list(sys.path)):
            for mod in ("telegram", "telegram.ext", "discord"):
                sys.modules.setdefault(mod, MagicMock())
            for mod in list(sys.modules):
                if mod == "extensions" or mod.startswith("extensions."):
                    del sys.modules[mod]

            self._run(channel, install)

            assert (install.base / "extensions" / f"channel_{channel}.py").is_file()
            config = load_config(install.config_path)
            assert config.channels[channel].module in ("", None)
            channels = _build_channels(config, install.workspace, install.base)
            assert len(channels) == 1
            name, instance = channels[0]
            assert name == channel
            assert isinstance(instance, Channel)

    def test_it_refuses_to_write_over_a_broken_config(self, channel, install):
        """Every wizard runs the schema check before writing; the channel wizards are not exempt."""
        install.write_config({"models": {"main": {"provider": "p"}}, "tool_permisions": {}})

        with pytest.raises(SystemExit):
            self._run(channel, install)

    def test_a_non_numeric_user_id_is_reprompted(self, channel, install):
        module = f"faffmonkey.cli.setup_{channel}"
        inputs = iter(["", "not-a-number", "999"])
        with patch("builtins.input", side_effect=inputs), \
             patch(f"{module}.getpass.getpass", return_value="a-token"), \
             patch(f"{module}._validate_token", return_value=True):
            run = getattr(
                __import__(module, fromlist=["run"]), f"run_setup_{channel}",
            )
            run(install.state, base_dir=install.base)

        config = load_config(install.config_path)
        assert config.channels[channel].allowed_users == ["999"]

    def test_a_bad_token_aborts_before_anything_is_written(
        self, channel, install,
    ):
        env_path = install.state / ".env"
        env_path.write_text("EXISTING_API_KEY=keepme\n")
        before = json.loads(install.config_path.read_text())

        module = f"faffmonkey.cli.setup_{channel}"
        inputs = iter(["", "12345"])
        with patch("builtins.input", side_effect=inputs), \
             patch(f"{module}.getpass.getpass", return_value="bad"), \
             patch(f"{module}._validate_token", return_value=False):
            run = getattr(
                __import__(module, fromlist=["run"]), f"run_setup_{channel}",
            )
            with pytest.raises(SystemExit):
                run(install.state, base_dir=install.base)

        assert json.loads(install.config_path.read_text()) == before
        # The token must not reach .env, and what was there must survive.
        assert env_path.read_text() == "EXISTING_API_KEY=keepme\n"
