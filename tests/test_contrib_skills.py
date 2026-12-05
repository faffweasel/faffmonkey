"""Offline tests for contrib skill scripts (no network)."""

import base64
import email.policy
import hashlib
import importlib
import importlib.util
import itertools
import json
import os
import re
import resource
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from zoneinfo import ZoneInfo

import pytest

_CONTRIB_SKILLS = Path(__file__).resolve().parent.parent / "contrib" / "skills"


def _import_script(skill: str, module: str):
    """Import a skill script afresh, so it reads the current environment."""
    sys.path.insert(0, str(_CONTRIB_SKILLS / skill / "scripts"))
    try:
        return importlib.reload(importlib.import_module(module))
    finally:
        sys.path.pop(0)


def _run(skill: str, script: str, args: list[str], env: dict[str, str]):
    cmd = [sys.executable, str(_CONTRIB_SKILLS / skill / "scripts" / script)]
    cmd.extend(args)
    # Without WORKSPACE a script falls back to its own grandparent, which
    # here is contrib/, and a skill that seeds its config writes into the
    # checkout.
    with tempfile.TemporaryDirectory() as scratch:
        full_env = {"PATH": "/usr/bin:/bin", "WORKSPACE": scratch, **env}
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=30, env=full_env,
        )


class TestSelfie:
    @pytest.fixture
    def selfie_env(self, tmp_path: Path) -> dict[str, str]:
        workspace = tmp_path / "workspace"
        data = workspace / "skills-data" / "selfie"
        data.mkdir(parents=True)
        photo = workspace / "reference.png"
        photo.write_bytes(bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c02"
            "0000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082"
        ))
        (data / "selfie-config.json").write_text(json.dumps({
            "appearance": {
                "faceAnchor": "same face with round glasses",
                "bodyAnchor": "same broad build and proportions",
                "defaultClothing": "casual everyday clothes",
                "defaultExpression": "relaxed, natural smile",
            },
            "referenceImages": {"portrait": "${WORKSPACE}/reference.png"},
        }))
        fake = tmp_path / "fake edit.py"
        fake.write_text(
            "import argparse\n"
            "import json\n"
            "from pathlib import Path\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--input', required=True)\n"
            "parser.add_argument('--prompt', required=True)\n"
            "parser.add_argument('--output', required=True)\n"
            "args = parser.parse_args()\n"
            "Path(__file__).with_name('edit-args.json').write_text(json.dumps(vars(args)))\n"
            "Path(args.output).write_bytes(b'generated image')\n"
            "print(f'MEDIA: {args.output}')\n"
        )
        return {
            "WORKSPACE": str(workspace),
            "IMAGE_EDIT_CMD": shlex.join([sys.executable, str(fake)]),
        }

    @pytest.mark.parametrize(("media_prefix", "command_uses_prefix"), [
        (None, False),
        ("MEDIA-" + "b" * 32 + ":", False),
        ("MEDIA-" + "b" * 32 + ":", True),
    ])
    def test_command_path_is_reemitted_with_run_prefix(
        self, tmp_path, selfie_env, media_prefix, command_uses_prefix,
    ):
        """Command paths survive either wire format and acquire the caller's prefix."""
        if media_prefix is not None:
            selfie_env["MEDIA_PREFIX"] = media_prefix
        prefix = media_prefix or "MEDIA:"
        command_prefix = prefix if command_uses_prefix else "MEDIA:"
        fake = tmp_path / "fake edit.py"
        fake.write_text(fake.read_text().replace(
            "print(f'MEDIA: {args.output}')",
            f"print({command_prefix!r} + ' corrected.webp')",
        ))

        result = _run("selfie", "selfie.py", ["--prompt", "at a desk"], selfie_env)

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"{prefix} corrected.webp"

    @pytest.mark.parametrize("absolute", [False, True])
    def test_output_inside_workspace(self, tmp_path, selfie_env, absolute):
        """The edit command receives the reference and an output inside the workspace."""
        workspace = Path(selfie_env["WORKSPACE"])
        output = workspace / "memory" / "dreams" / "selfie.png"
        argument = str(output) if absolute else str(output.relative_to(workspace))
        result = _run("selfie", "selfie.py", ["--prompt", "at a desk", "--output", argument], selfie_env)
        assert result.returncode == 0, result.stderr
        args = json.loads((tmp_path / "edit-args.json").read_text())
        assert args["input"] == str(workspace / "reference.png")
        assert args["output"] == str(output)
        assert output.read_bytes() == b"generated image"
        assert result.stdout.strip() == f"MEDIA: {output}"
        assert args["prompt"].startswith(
            "same face with round glasses. same broad build and proportions. "
        )
        assert not list(workspace.rglob("preferences.json"))

    @pytest.mark.parametrize(("mood", "suffix"), [
        (None, "-at-a-desk-tea-books.png"),
        (" \t ", "-at-a-desk-tea-books.png"),
        ("Quietly Hopeful / Curious!", "-quietly-hopeful-curious-at-a-desk-tea-books.png"),
    ])
    def test_default_output_under_shared_selfies(self, tmp_path, selfie_env, mood, suffix):
        """Default filenames slugify an explicit mood and scene under shared/selfies."""
        command = ["--prompt", "At a desk, tea & books!"]
        if mood is not None:
            command.extend(["--mood", mood])
        result = _run("selfie", "selfie.py", command, selfie_env)
        assert result.returncode == 0, result.stderr
        args = json.loads((tmp_path / "edit-args.json").read_text())
        output = Path(args["output"])
        assert output.parent == Path(selfie_env["WORKSPACE"]) / "shared" / "selfies"
        datetime.strptime(output.name[:17], "%Y-%m-%d-%H%M%S")
        assert output.name[17:] == suffix
        assert output.read_bytes() == b"generated image"
        assert result.stdout.strip() == f"MEDIA: {output}"

    def test_repeated_default_output_keeps_both_selfies(self, selfie_env):
        """Repeated selfies of the same scene keep separate files under shared/selfies."""
        first = _run("selfie", "selfie.py", ["--prompt", "at a desk"], selfie_env)
        assert first.returncode == 0, first.stderr
        first_path = Path(first.stdout.strip().removeprefix("MEDIA: "))

        second = _run("selfie", "selfie.py", ["--prompt", "at a desk"], selfie_env)
        assert second.returncode == 0, second.stderr
        second_path = Path(second.stdout.strip().removeprefix("MEDIA: "))

        assert first_path != second_path
        assert first_path.parent == second_path.parent == (
            Path(selfie_env["WORKSPACE"]) / "shared" / "selfies"
        )
        assert first_path.is_file()
        assert second_path.is_file()

    @pytest.mark.parametrize("escape", ["absolute", "parent", "symlink", "symlink_directory"])
    @pytest.mark.parametrize("existing", [False, True])
    def test_outside_output_refused_without_writes(self, tmp_path, selfie_env, escape, existing):
        """Escaping paths cannot run the editor or create or overwrite files."""
        workspace = Path(selfie_env["WORKSPACE"])
        target = tmp_path / "workspace-other" / "selfie.png"
        if existing:
            target.parent.mkdir()
            target.write_bytes(b"keep this image")
        if escape == "absolute":
            output = str(target)
        elif escape == "parent":
            output = "../workspace-other/selfie.png"
        elif escape == "symlink":
            (workspace / "link.png").symlink_to(target)
            output = "link.png"
        else:
            (workspace / "linked-dir").symlink_to(target.parent, target_is_directory=True)
            output = "linked-dir/selfie.png"
        before = set(tmp_path.rglob("*"))
        result = _run("selfie", "selfie.py", ["--prompt", "at a desk", "--output", output], selfie_env)
        assert result.returncode == 1
        assert "output path must be inside WORKSPACE" in result.stderr
        assert "MEDIA:" not in result.stdout
        assert not (tmp_path / "edit-args.json").exists()
        assert set(tmp_path.rglob("*")) == before
        if existing:
            assert target.read_bytes() == b"keep this image"
        else:
            assert not target.exists()

    def test_invalid_output_does_not_seed_config(self, tmp_path, selfie_env):
        """Output validation precedes even first-run configuration writes."""
        workspace = tmp_path / "empty-workspace"
        workspace.mkdir()
        selfie_env["WORKSPACE"] = str(workspace)
        result = _run("selfie", "selfie.py", ["--prompt", "at a desk", "--output", "../outside.png"], selfie_env)
        assert result.returncode == 1
        assert "output path must be inside WORKSPACE" in result.stderr
        assert list(workspace.iterdir()) == []
        assert not (tmp_path / "outside.png").exists()
        assert not (tmp_path / "edit-args.json").exists()

    @pytest.mark.parametrize(("prompt", "default", "override", "clothing"), [
        ("at a desk, wearing a yellow raincoat", "casual everyday clothes", None, "a yellow raincoat"),
        ("at a desk", "", None, None),
        ("at a desk", None, None, None),
    ])
    def test_clothing_precedence(self, tmp_path, selfie_env, prompt, default, override, clothing):
        """Explicit clothing wins, then prompt clothing, then the usual outfit."""
        config_path = Path(selfie_env["WORKSPACE"]) / "skills-data" / "selfie" / "selfie-config.json"
        config = json.loads(config_path.read_text())
        if default is None:
            del config["appearance"]["defaultClothing"]
        else:
            config["appearance"]["defaultClothing"] = default
        config_path.write_text(json.dumps(config))
        command = ["--prompt", prompt]
        if override:
            command.extend(["--clothing", override])
        result = _run("selfie", "selfie.py", command, selfie_env)
        assert result.returncode == 0, result.stderr
        edit = json.loads((tmp_path / "edit-args.json").read_text())["prompt"]
        expected = "same face with round glasses. same broad build and proportions. "
        if clothing:
            expected += f"{clothing}. "
        expected += prompt
        assert edit.startswith(expected)

    def test_uses_selfie_config_with_another_skill_data(self, tmp_path, selfie_env):
        """A caller's SKILL_DATA cannot replace selfie's identity configuration."""
        other_data = Path(selfie_env["WORKSPACE"]) / "skills-data" / "dreaming"
        other_data.mkdir()
        selfie_env["SKILL_DATA"] = str(other_data)
        result = _run("selfie", "selfie.py", ["--prompt", "at a desk"], selfie_env)
        assert result.returncode == 0, result.stderr
        args = json.loads((tmp_path / "edit-args.json").read_text())
        assert args["input"] == str(Path(selfie_env["WORKSPACE"]) / "reference.png")
        assert "same broad build and proportions" in args["prompt"]
        assert list(other_data.iterdir()) == []

    def test_missing_references_refused_without_output(self, tmp_path, selfie_env):
        """Missing configured references cannot run the editor or create shared output."""
        workspace = Path(selfie_env["WORKSPACE"])
        config_path = workspace / "skills-data" / "selfie" / "selfie-config.json"
        config = json.loads(config_path.read_text())
        config["referenceImages"] = {}
        config_path.write_text(json.dumps(config))
        result = _run("selfie", "selfie.py", ["--prompt", "at a desk"], selfie_env)
        assert result.returncode == 1
        assert "no reference image found" in result.stderr
        assert not (tmp_path / "edit-args.json").exists()
        assert not (workspace / "shared").exists()

    @pytest.mark.parametrize(("shot", "missing", "chosen"), [
        (None, None, "portrait"),
        ("close-up", None, "portrait"),
        ("full-body", None, "body"),
        ("wide", None, "body"),
        (None, "portrait", "body"),
        ("close-up", "portrait", "body"),
        ("full-body", "body", "portrait"),
        ("wide", "body", "portrait"),
    ])
    def test_reference_selection_and_fallback(self, tmp_path, selfie_env, shot, missing, chosen):
        """Shots choose the matching reference and fall back to the other existing photo."""
        workspace = Path(selfie_env["WORKSPACE"])
        config_path = workspace / "skills-data" / "selfie" / "selfie-config.json"
        config = json.loads(config_path.read_text())
        for kind in ("portrait", "body"):
            photo = workspace / f"{kind}.png"
            if kind != missing:
                photo.write_bytes(b"\x89PNG\r\n\x1a\n")
            config["referenceImages"][kind] = str(photo)
        config_path.write_text(json.dumps(config))
        command = ["--prompt", "at a desk"]
        if shot:
            command.extend(["--shot", shot])
        result = _run("selfie", "selfie.py", command, selfie_env)
        assert result.returncode == 0, result.stderr
        args = json.loads((tmp_path / "edit-args.json").read_text())
        assert args["input"] == str(workspace / f"{chosen}.png")

    @pytest.mark.parametrize(("mood", "default", "expression"), [
        ("quietly hopeful", "relaxed, natural smile", "quietly hopeful expression"),
        (None, "  a crooked smile  ", "  a crooked smile  "),
        ("", "relaxed, natural smile", "relaxed, natural smile"),
        (" \t ", "relaxed, natural smile", "relaxed, natural smile"),
        (None, "", ""),
        (None, None, ""),
    ])
    def test_expression_uses_mood_or_config_without_scene_guessing(
        self, tmp_path, selfie_env, mood, default, expression,
    ):
        """Only explicit mood text or the configured default adds an expression."""
        config_path = Path(selfie_env["WORKSPACE"]) / "skills-data" / "selfie" / "selfie-config.json"
        config = json.loads(config_path.read_text())
        if default is None:
            del config["appearance"]["defaultExpression"]
        else:
            config["appearance"]["defaultExpression"] = default
        config_path.write_text(json.dumps(config))
        command = ["--prompt", "sitting by a window, warm light"]
        if mood is not None:
            command.extend(["--mood", mood])
        result = _run("selfie", "selfie.py", command, selfie_env)
        assert result.returncode == 0, result.stderr
        edit = json.loads((tmp_path / "edit-args.json").read_text())["prompt"]
        expected = (
            "same face with round glasses. same broad build and proportions. "
            "casual everyday clothes. sitting by a window, warm light"
        )
        if expression:
            expected += f", {expression}"
        expected += ". close-up, head and shoulders. Only one person"
        assert edit == expected
        assert f"generating selfie (close-up, {expression or 'no expression'})" in result.stderr

    @pytest.mark.parametrize("note", ["", " (your current outfit)"])
    def test_clothing_sources_override_current_state(self, tmp_path, selfie_env, note):
        """Clothing follows explicit choice, scene, current outfit, then the usual outfit."""
        workspace = Path(selfie_env["WORKSPACE"])
        (workspace / "NOW.md").write_text(
            "Where: the kitchen (since noon)\n"
            f"Wearing{note}: a moss-green cardigan (wool) (since breakfast)\n"
            "Wearing tomorrow: a silver cape (since noon)\n"
            "Wearingness: a silver cape (since noon)\n"
        )
        for prompt, clothing, expected in [
            ("at a desk", None, "a moss-green cardigan (wool)"),
            ("at a desk, wearing a yellow raincoat", None, "a yellow raincoat"),
            ("at a desk, wearing a yellow raincoat", "a blue suit", "a blue suit"),
            ("at a desk, wearing a yellow raincoat", "", "a yellow raincoat"),
            ("at a desk", " \t ", "a moss-green cardigan (wool)"),
            ("at a desk, wearing   , reading", None, "a moss-green cardigan (wool)"),
        ]:
            command = ["--prompt", prompt]
            if clothing is not None:
                command.extend(["--clothing", clothing])
            result = _run("selfie", "selfie.py", command, selfie_env)
            assert result.returncode == 0, result.stderr
            edit = json.loads((tmp_path / "edit-args.json").read_text())["prompt"]
            assert edit.startswith(
                "same face with round glasses. same broad build and proportions. "
                f"{expected}. {prompt}"
            )
            assert "since breakfast" not in edit

    @pytest.mark.parametrize("note", ["", " (how you feel right now)"])
    def test_mood_sources_override_current_state_without_changing_filename_source(self, tmp_path, selfie_env, note):
        """Current mood supplies the expression, while only an explicit mood enters the filename."""
        (Path(selfie_env["WORKSPACE"]) / "NOW.md").write_text(
            f"Mood{note}: quietly hopeful (after tea) (since morning)\n"
            "Mood tomorrow: furious (since noon)\n"
            "Moodiness: furious (since noon)\n"
        )
        for mood, expression, suffix in [
            (None, "quietly hopeful (after tea) expression", "-at-a-desk.png"),
            (" \t ", "quietly hopeful (after tea) expression", "-at-a-desk.png"),
            ("delighted but sleepy", "delighted but sleepy expression", "-delighted-but-sleepy-at-a-desk.png"),
        ]:
            command = ["--prompt", "at a desk"]
            if mood is not None:
                command.extend(["--mood", mood])
            result = _run("selfie", "selfie.py", command, selfie_env)
            assert result.returncode == 0, result.stderr
            args = json.loads((tmp_path / "edit-args.json").read_text())
            assert f"at a desk, {expression}. close-up, head and shoulders" in args["prompt"]
            assert "since morning" not in args["prompt"]
            assert re.fullmatch(
                re.escape(suffix.removesuffix(".png")) + r"(?:-\d+)?\.png",
                Path(args["output"]).name[17:],
            )
            assert f"generating selfie (close-up, {expression})" in result.stderr

    @pytest.mark.parametrize("content,scene", [
        ("Wearing: a red scarf (since dawn)\nMood: wistful (since noon)\n",
         "a red scarf. at a desk, wistful expression"),
        ("Mood: wistful (since noon)\n", "casual everyday clothes. at a desk, wistful expression"),
        ("Wearing: a red scarf (since dawn)\n", "a red scarf. at a desk, relaxed, natural smile"),
        ("", "casual everyday clothes. at a desk, relaxed, natural smile"),
        ("Wearing:\nMood:\n", "casual everyday clothes. at a desk, relaxed, natural smile"),
        ("Wearing: \t \nMood: \t \n", "casual everyday clothes. at a desk, relaxed, natural smile"),
        ("Wearing: (since dawn)\nMood: (since noon)\n",
         "casual everyday clothes. at a desk, relaxed, natural smile"),
    ], ids=["both", "mood-only", "clothing-only", "empty-file", "empty-values",
            "whitespace-values", "timestamps-only"])
    def test_current_state_falls_back_when_file_lines_or_values_disappear(
        self, tmp_path, selfie_env, content, scene,
    ):
        """Each current-state value falls back independently when its line has no value."""
        (Path(selfie_env["WORKSPACE"]) / "NOW.md").write_text(content)
        result = _run("selfie", "selfie.py", ["--prompt", "at a desk"], selfie_env)
        assert result.returncode == 0, result.stderr
        edit = json.loads((tmp_path / "edit-args.json").read_text())["prompt"]
        assert edit == (
            "same face with round glasses. same broad build and proportions. "
            f"{scene}. close-up, head and shoulders. Only one person"
        )

    @pytest.mark.parametrize("prompt,mood,clothing,expression", [
        ("at a desk", None, "casual everyday clothes", "relaxed, natural smile"),
        ("at a desk, wearing a blue coat", "reflective", "a blue coat", "reflective expression"),
    ])
    def test_no_now_ignores_outfit_and_mood(self, tmp_path, selfie_env, prompt, mood, clothing, expression):
        """Ignoring current state leaves explicit choices, scene clothing and configured defaults."""
        (Path(selfie_env["WORKSPACE"]) / "NOW.md").write_text(
            "Wearing: a red scarf (since dawn)\nMood: wistful (since noon)\n"
        )
        command = ["--prompt", prompt, "--no-now"]
        if mood:
            command.extend(["--mood", mood])
        result = _run("selfie", "selfie.py", command, selfie_env)
        assert result.returncode == 0, result.stderr
        edit = json.loads((tmp_path / "edit-args.json").read_text())["prompt"]
        assert edit == (
            "same face with round glasses. same broad build and proportions. "
            f"{clothing}. {prompt}, {expression}. close-up, head and shoulders. Only one person"
        )


def _write_location(workspace: Path, lat: float, lng: float) -> None:
    config = workspace / "config"
    config.mkdir()
    (config / "location.json").write_text(json.dumps(
        {"current": {"city": "Hanoi", "lat": lat, "lng": lng}}
    ))


# What OpenWeatherMap returns for lat 0, lng 0 at 10:05 UTC in late August.
_NULL_ISLAND = {
    "coord": {"lon": 0, "lat": 0},
    "weather": [{"description": "scattered clouds"}],
    "main": {"temp": 21.1, "feels_like": 21.3, "humidity": 79, "pressure": 1013},
    "wind": {"speed": 4.5, "deg": 225},
    "dt": 1756461900,
    "sys": {},
    "timezone": 0,
    "name": "",
}


class TestAqi:
    def test_search_requires_a_keyword(self):
        """Station searches must not silently choose a city."""
        result = _run("aqi", "aqi.py", ["search"], {"AQICN_API_KEY": ""})
        assert result.returncode == 1
        assert result.stdout.strip() == "Usage: aqi.py search <keyword>"

    def _current(self, monkeypatch, tmp_path, config, body):
        _write_location(tmp_path, 38.722, -9.139)
        skill_data = tmp_path / "skills-data" / "aqi"
        skill_data.mkdir(parents=True)
        if config:
            (skill_data / "config.json").write_text(json.dumps(config))
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("SKILL_DATA", str(skill_data))
        monkeypatch.setenv("AQICN_API_KEY", "test-key")
        monkeypatch.setattr(sys, "argv", ["aqi.py", "current"])
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            with pytest.raises(SystemExit) as exited:
                runpy.run_path(str(_CONTRIB_SKILLS / "aqi" / "scripts" / "aqi.py"), run_name="__main__")
        urlopen.assert_called_once()
        return exited.value.code, urlopen.call_args.args[0].full_url

    @pytest.mark.parametrize("pinned", [False, True])
    def test_current_displays_one_station(self, monkeypatch, tmp_path, capsys, pinned):
        """Current selects the pin or nearest station and reports its own reading."""
        config = {"pinned_station": {"uid": 4321, "name": "Riverside Park"}} if pinned else None
        code, url = self._current(monkeypatch, tmp_path, config, {"status": "ok", "data": {
            "aqi": 101, "dominentpol": "pm25",
            "city": {"name": "Riverside Park"}, "time": {"s": "2026-08-23 14:00"},
        }})
        assert code == 0
        endpoint = "@4321" if pinned else "geo:38.722;-9.139"
        assert url == f"https://api.waqi.info/feed/{endpoint}/?token=test-key"
        output = capsys.readouterr().out
        assert "Riverside Park: AQI 101" in output
        assert "Measured: 2026-08-23 14:00" in output
        assert ("[pinned station]" in output) is pinned
        assert "Range:" not in output and "avg" not in output

    def test_failed_pin_does_not_select_another_station(self, monkeypatch, tmp_path, capsys):
        """An unavailable pinned station stays pinned and its error is reported."""
        config = {"pinned_station": {"uid": 4321, "name": "Riverside Park"}, "watch_threshold": 180}
        _, url = self._current(
            monkeypatch, tmp_path, config, {"status": "error", "data": "station unavailable"},
        )
        assert "/feed/@4321/" in url
        assert "station unavailable" in capsys.readouterr().out
        assert json.loads((tmp_path / "skills-data" / "aqi" / "config.json").read_text()) == config

    def test_pin_and_unpin_keep_other_settings(self, tmp_path, monkeypatch):
        """Pinning and unpinning change only the pin in the skill's configuration."""
        data_dir = tmp_path / "skills-data" / "aqi"
        data_dir.mkdir(parents=True)
        config_path = data_dir / "config.json"
        settings = {"watch_threshold": 180, "other_setting": {"enabled": True}}
        config_path.write_text(json.dumps(settings))
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("SKILL_DATA", str(data_dir))
        aqi = _import_script("aqi", "aqi")
        aqi.save_pin({"uid": 4321, "name": "Riverside Park"})
        assert json.loads(config_path.read_text()) == {
            **settings, "pinned_station": {"uid": 4321, "name": "Riverside Park"},
        }
        aqi.save_pin(None)
        assert json.loads(config_path.read_text()) == settings

    def test_read_error_preserves_pin_config(self, tmp_path):
        """Unpin refuses unreadable configuration without losing other settings."""
        config_path = tmp_path / "skills-data" / "aqi" / "config.json"
        config_path.parent.mkdir(parents=True)
        original = b'{"watch_threshold": 180}'
        config_path.write_bytes(original)
        original_mode = config_path.stat().st_mode
        config_path.chmod(0o200)
        try:
            result = _run("aqi", "aqi.py", ["unpin"], {"WORKSPACE": str(tmp_path)})
        finally:
            config_path.chmod(original_mode)

        assert result.returncode == 1
        assert result.stdout == (
            f"Error: cannot read {config_path}: [Errno 13] Permission denied: '{config_path}'\n"
        )
        assert result.stderr == ""
        assert config_path.read_bytes() == original

    def test_pin_refuses_a_station_it_cannot_read(self, tmp_path):
        data_dir = tmp_path / "skills-data" / "aqi"
        env = {"AQICN_API_KEY": "", "WORKSPACE": str(tmp_path), "SKILL_DATA": str(data_dir)}
        result = _run("aqi", "aqi.py", ["pin", "4321"], env)
        assert result.returncode == 1
        assert "not pinned" in result.stdout
        assert not (data_dir / "config.json").exists()
        result = _run("aqi", "aqi.py", ["pin", "riverside"], env)
        assert result.returncode == 1 and "must be a number" in result.stdout

    def test_aqi_description_levels(self):
        aqi = _import_script("aqi", "aqi")
        assert aqi.aqi_description(30) == "Good"
        assert aqi.aqi_description(75) == "Moderate"
        assert aqi.aqi_description(120) == "Unhealthy for sensitive groups"
        assert aqi.aqi_description(180) == "Unhealthy"
        assert aqi.aqi_description(250) == "Very unhealthy"
        assert aqi.aqi_description(400) == "Hazardous"
        assert aqi.aqi_description(None) == "unknown"


class TestTimezone:
    def test_parse_time_formats(self):
        tz = _import_script("timezone", "tz")
        assert tz.parse_time("15:00") == (15, 0)
        assert tz.parse_time("3pm") == (15, 0)
        assert tz.parse_time("3:30pm") == (15, 30)
        assert tz.parse_time("9:30am") == (9, 30)
        assert tz.parse_time("12am") == (0, 0)
        assert tz.parse_time("12pm") == (12, 0)
        assert tz.parse_time("15") == (15, 0)
        assert tz.parse_time("3p") == (15, 0)
        assert tz.parse_time("nonsense") is None

    def test_alias_resolution_dst_aware(self):
        tz = _import_script("timezone", "tz")
        aliases = tz.DEFAULT_ALIASES
        assert str(tz.resolve_tz("gmt", aliases)) == "Europe/London"
        assert str(tz.resolve_tz("hanoi", aliases)) == "Asia/Bangkok"
        assert str(tz.resolve_tz("Europe/Paris", aliases)) == "Europe/Paris"
        assert tz.resolve_tz("not-a-zone-xyz", aliases) is None

    def test_custom_aliases_from_workspace(self, tmp_path, monkeypatch):
        config = tmp_path / "skills-data" / "timezone"
        config.mkdir(parents=True)
        (config / "aliases.json").write_text(json.dumps(
            {"_comment": "test", "office": "Asia/Singapore"}
        ))
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        aliases = _import_script("timezone", "tz").load_aliases()
        assert aliases["office"] == "Asia/Singapore"
        assert "_comment" not in aliases
        assert aliases["london"] == "Europe/London"

    @pytest.mark.parametrize("location,expected", [
        ({"city": "Porto", "timezone": "Europe/Lisbon"}, "Europe/Lisbon"), (None, "Europe/London"),
    ])
    def test_local_tz_prefers_location_json(self, tmp_path, monkeypatch, location, expected):
        if location:
            (tmp_path / "config").mkdir()
            (tmp_path / "config" / "location.json").write_text(json.dumps({"current": location}))
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("TZ", "Europe/London")
        assert _import_script("timezone", "tz").local_tz_name() == expected


_RSS_SAMPLE = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Test Feed</title>
<item><title>First post</title><link>https://ex.com/1</link>
<description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;</description>
<pubDate>Mon, 03 Aug 2026 10:00:00 +0000</pubDate>
<guid>guid-1</guid></item>
<item><title>Second post</title><link>https://ex.com/2</link>
<guid>guid-2</guid></item>
</channel></rss>"""

_ATOM_SAMPLE = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom Feed</title>
<entry><title>Atom entry</title><link href="https://ex.com/a"/>
<id>atom-1</id><updated>2026-08-03T10:00:00Z</updated>
<summary>Entry summary</summary></entry>
</feed>"""


class TestDigestEngine:
    @pytest.fixture
    def digest_env(self, monkeypatch, tmp_path: Path) -> dict[str, str]:
        env = {"WORKSPACE": str(tmp_path), "SKILL_DATA": str(tmp_path / "digest-data")}
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        data = Path(env["SKILL_DATA"])
        data.mkdir()
        (data / "digests.json").write_text(json.dumps({
            "digests": [{"name": "News"}, {"name": "Other"}],
        }))
        return env

    def _import(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        return _import_script("digest-engine", "feed_fetch")

    def test_parses_rss(self, monkeypatch, tmp_path):
        ff = self._import(monkeypatch, tmp_path)
        items = ff.parse_feed(_RSS_SAMPLE, source_url="https://ex.com/feed")
        assert len(items) == 2
        assert items[0]["title"] == "First post"
        assert items[0]["guid"] == "guid-1"
        assert items[0]["description"] == "Hello world"
        assert items[0]["date"] == datetime(2026, 8, 3, 10, tzinfo=timezone.utc)
        assert items[0]["feed"] == "Test Feed"

    def test_parses_atom(self, monkeypatch, tmp_path):
        ff = self._import(monkeypatch, tmp_path)
        items = ff.parse_feed(_ATOM_SAMPLE, source_url="https://ex.com/atom")
        assert len(items) == 1
        assert items[0]["title"] == "Atom entry"
        assert items[0]["link"] == "https://ex.com/a"
        assert items[0]["guid"] == "atom-1"
        assert items[0]["date"] == datetime(2026, 8, 3, 10, tzinfo=timezone.utc)
        assert items[0]["description"] == "Entry summary"

    @pytest.mark.parametrize("variant", [
        "https://example.com/live?topic=ai",
        "http://example.com/live?topic=ai",
        "https://EXAMPLE.COM/live?topic=ai",
        "https://www.example.com/live?topic=ai",
        "https://example.com/live?topic=ai#latest",
        "https://example.com/live/?topic=ai",
        "https://example.com/live?topic=ai&utm_source=search",
        "https://example.com/live?utm_medium=digest&topic=ai&utm_campaign=news",
        "http://WWW.Example.COM/live/?topic=ai&utm_content=updated#today",
    ])
    def test_search_page_is_returned_only_once(self, digest_env, variant: str) -> None:
        """Cosmetic URL variants cannot resurface a page on a later search check."""
        url = "https://example.com/live?topic=ai"
        assert self._check(digest_env, url) == [url]
        assert self._check(digest_env, variant) == ["No unseen URLs."]

    @staticmethod
    def _check(env, *urls, digest="News"):
        result = _run("digest-engine", "feed_fetch.py", ["--digest", digest, "--check-urls", *urls], env)
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()

    def test_search_check_preserves_order_and_remembers_every_result(self, digest_env) -> None:
        """All supplied results are remembered before the agent chooses what makes the cut."""
        urls = ["https://example.com/z", "https://example.com/a", "https://example.com/m"]
        assert self._check(digest_env, *urls) == urls
        assert self._check(digest_env, *urls[1:]) == ["No unseen URLs."]

    @pytest.mark.parametrize("query", ["?page=2", "?preview="])
    def test_non_tracking_query_distinguishes_pages(self, digest_env, query: str) -> None:
        """Non-tracking query parameters identify a different page."""
        url = "https://example.com/live"
        self._check(digest_env, url)
        assert self._check(digest_env, url + query) == [url + query]

    def test_updated_feed_item_cannot_resurface_its_page(
        self, monkeypatch, tmp_path: Path, digest_env,
    ) -> None:
        """Changing a feed ID, title and publication date cannot resurface its link."""
        ff = self._import(monkeypatch, tmp_path)
        original = ff.parse_feed(_ATOM_SAMPLE)
        ff.save_seen("News", ff.mark_seen({}, original))
        updated = ff.parse_feed(_ATOM_SAMPLE.replace(b"atom-1", b"atom-2")
                                .replace(b"Atom entry", b"Updated entry")
                                .replace(b"2026-08-03", b"2026-11-05"))
        assert ff.filter_unseen(updated, ff.load_seen("News")) == ([], 1)

    def test_feed_id_blocks_a_changed_link_and_records_the_new_url(
        self, monkeypatch, tmp_path: Path, digest_env,
    ) -> None:
        """A stable feed ID suppresses a changed link, which is also remembered for later runs."""
        ff = self._import(monkeypatch, tmp_path)
        original = {"guid": "stable-id", "link": "https://example.com/live?tracking=one"}
        ff.save_seen("News", ff.mark_seen({}, [original]))
        updated = {**original, "link": "https://example.com/live?tracking=two"}
        seen = ff.load_seen("News")
        assert ff.filter_unseen([updated], seen) == ([], 1)

        ff.save_seen("News", ff.mark_seen(seen, [updated]))
        changed_id = {**updated, "guid": "changed-id"}
        assert ff.filter_unseen([changed_id], ff.load_seen("News")) == ([], 1)

    @pytest.mark.parametrize("feed_first", [False, True])
    def test_feed_and_search_share_page_records(
        self, monkeypatch, tmp_path: Path, digest_env, feed_first: bool,
    ) -> None:
        """A page seen through either source is suppressed when the other source offers it."""
        ff = self._import(monkeypatch, tmp_path)
        items = ff.parse_feed(_ATOM_SAMPLE)
        url = "http://WWW.EX.com/a/?utm_source=search#latest"
        if feed_first:
            ff.save_seen("News", ff.mark_seen({}, items))
        assert self._check(digest_env, url) == (["No unseen URLs."] if feed_first else [url])
        assert ff.filter_unseen(items, ff.load_seen("News")) == ([], 1)

    def test_digests_do_not_share_url_records(self, digest_env) -> None:
        """A page remembered by one digest remains new to another digest, whatever the name's case."""
        url = "https://example.com/live"
        for digest, expected in (("NEWS", url), ("Other", url), ("news", "No unseen URLs.")):
            assert self._check(digest_env, url, digest=digest) == [expected]

    @pytest.mark.parametrize("with_guid", [False, True])
    def test_item_hash_seen_file_still_filters_its_items(
        self, monkeypatch, tmp_path: Path, digest_env, with_guid: bool,
    ) -> None:
        """Stored GUID and title+link hashes remain effective alongside URL records."""
        ff =self._import(monkeypatch, tmp_path)
        item = {"title": "A page", "link": "https://example.com/live"}
        key = "A page|https://example.com/live"
        if with_guid:
            item["guid"] = "stable-id"
            key = "stable-id"
        today = datetime.now(timezone.utc).date().isoformat()
        path = Path(digest_env["SKILL_DATA"]) / "seen" / "news.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({hashlib.sha256(key.encode()).hexdigest()[:16]: {
            "title": "A page", "first_seen": today, "last_seen": today,
        }}))
        seen = ff.load_seen("News")
        assert ff.filter_unseen([item], seen) == ([], 1)
        ff.save_seen("News", ff.mark_seen(seen, [item]))
        assert ff.filter_unseen([item], ff.load_seen("News")) == ([], 1)

    def test_linkless_feed_items_keep_id_dedup(self, monkeypatch, tmp_path, digest_env) -> None:
        """A feed item without a link is remembered by its ID despite a changed title."""
        ff = self._import(monkeypatch, tmp_path)
        ff.save_seen("News", ff.mark_seen({}, [{"guid": "one", "title": "Original"}]))
        items = [{"guid": "one", "title": "Updated"}, {"guid": "two", "title": "Original"}]
        assert ff.filter_unseen(items, ff.load_seen("News")) == ([items[1]], 1)

    @pytest.mark.parametrize("age", [90, 91])
    def test_url_and_item_records_expire_together(
        self, monkeypatch, tmp_path: Path, digest_env, age: int,
    ) -> None:
        """URL and item records have the same 90-day retention on both reads and writes."""
        ff = self._import(monkeypatch, tmp_path)
        items = [{"link": "https://example.com/live"}, {"guid": "linkless"}]
        seen = ff.mark_seen({}, items)
        date = (datetime.now(timezone.utc) - timedelta(days=age)).date().isoformat()
        for record in seen.values():
            record["first_seen"] = record["last_seen"] = date
        path = Path(digest_env["SKILL_DATA"]) / "seen" / "news.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(seen))
        expected = seen if age == 90 else {}
        assert ff.load_seen("News") == expected
        ff.save_seen("News", seen)
        assert json.loads(path.read_text()) == expected
        assert ff.filter_unseen(items, ff.load_seen("News")) == (([], 2) if age == 90 else (items, 0))

    def test_reset_clears_item_and_url_records(self, monkeypatch, tmp_path, digest_env) -> None:
        """Reset makes both stored feed IDs and search URLs eligible again."""
        ff = self._import(monkeypatch, tmp_path)
        item = {"guid": "linkless"}
        ff.save_seen("News", ff.mark_seen({}, [item]))
        url = "https://example.com/live"
        self._check(digest_env, url)
        result = _run("digest-engine", "feed_fetch.py", ["--reset", "News"], digest_env)
        assert result.returncode == 0, result.stderr
        assert ff.load_seen("News") == {}
        assert self._check(digest_env, url) == [url]

    def test_duplicate_pages_in_one_batch_are_returned_once(self, digest_env) -> None:
        """One batch cannot surface several variants of the same page."""
        urls = ["https://example.com/live", "http://www.example.com/live/#today"]
        assert self._check(digest_env, *urls) == urls[:1]

    @pytest.mark.parametrize("urls", [[], ["https://example.com/live"]])
    @pytest.mark.parametrize("extra_args", [[], ["--list"], ["--seen-stats"]])
    def test_search_check_refuses_an_unconfigured_digest(
        self, digest_env, urls: list[str], extra_args: list[str],
    ) -> None:
        """An unknown digest name cannot create a separate URL history."""
        result = _run("digest-engine", "feed_fetch.py", [
            "--digest", "Newz", "--check-urls", *urls, *extra_args,
        ], digest_env)
        assert result.returncode == 1
        assert result.stdout.splitlines() == ["No digest named: Newz"]
        assert not (Path(digest_env["SKILL_DATA"]) / "seen").exists()

    def test_invalid_search_url_cannot_partially_record_a_batch(self, digest_env) -> None:
        """Invalid input is rejected before any URL in its batch is recorded."""
        result = _run("digest-engine", "feed_fetch.py", [
            "--digest", "News", "--check-urls", "https://example.com/live", "not-a-url",
        ], digest_env)
        assert result.returncode == 2
        assert "invalid web search URL" in result.stderr
        assert not (Path(digest_env["SKILL_DATA"]) / "seen").exists()

    def test_invalid_days_fall_back_to_default(self, monkeypatch, tmp_path, capsys):
        """A days value that is not a positive integer warns and uses the seven-day default."""
        ff = self._import(monkeypatch, tmp_path)
        for bad in ("2", 0, -1, True, 1.5):
            assert ff.digest_days({"name": "d", "days": bad}) == 7
            assert "must be a positive integer" in capsys.readouterr().err

    def test_digest_days_bounds_the_fetch(self, monkeypatch, tmp_path):
        """A digest's window and its override change which dated items are fetched."""
        ff =self._import(monkeypatch, tmp_path)
        monkeypatch.setattr(ff, "fetch_feed", lambda url: _RSS_SAMPLE)
        digest = {"name": "d", "sources": {"rss": ["https://ex.com/feed"]}}
        with patch.object(ff, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 8, 6, 10, tzinfo=timezone.utc)
            default = ff.fetch_digest_feeds(digest)
            narrow = ff.fetch_digest_feeds({**digest, "days": 2})
            overridden = ff.fetch_digest_feeds({**digest, "days": 2}, days=4)
        assert [item["title"] for item in default] == ["First post", "Second post"]
        assert [item["title"] for item in narrow] == ["Second post"]
        assert [item["title"] for item in overridden] == ["First post", "Second post"]


class TestSkillDataConfigLocations:
    """Single-consumer settings are read from their skill's data directory."""

    def test_github_deps_reads_skills_data(self, tmp_path):
        sd = tmp_path / "skills-data" / "github-deps"
        sd.mkdir(parents=True)
        (sd / "repos.json").write_text(json.dumps({
            "repos": [{"owner": "x", "repo": "y", "label": "XY"}],
        }))
        result = _run(
            "github-deps", "github_releases.py", ["--list"],
            {"WORKSPACE": str(tmp_path)},
        )
        assert result.returncode == 0
        assert "XY" in result.stdout
        assert "x/y" in result.stdout

    @pytest.mark.parametrize("skill,script,reader,filename,empty", [
        ("calendar", "cal.py", "load_config", "calendars.json", []),
        ("digest-engine", "feed_fetch.py", "load_digests", "digests.json", []),
        ("github-deps", "github_releases.py", "load_repos", "repos.json", []),
        ("reminders", "remind.py", "load_reminders", "reminders.json", {"reminders": []}),
        ("timezone", "tz.py", "load_aliases", "aliases.json", None),
    ])
    def test_missing_skill_data_uses_defaults(
        self, tmp_path, monkeypatch, capsys, skill, script, reader, filename, empty,
    ):
        """Missing skill data uses each reader's default; digest-engine and github-deps name the file they expected."""
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.delenv("SKILL_DATA", raising=False)
        namespace = runpy.run_path(str(_CONTRIB_SKILLS / skill / "scripts" / script))
        if skill == "timezone":
            empty = namespace["DEFAULT_ALIASES"]
        assert namespace[reader]() == empty
        if skill in ("digest-engine", "github-deps"):
            path = tmp_path / "skills-data" / skill / filename
            assert capsys.readouterr().err == f"Config not found: {path}\n"


class TestGithubDeps:
    @pytest.mark.parametrize("unreadable_date", ["not-a-date", ""])
    def test_check_repo_release_records(self, monkeypatch, tmp_path, unreadable_date):
        """Recent and undated releases retain complete, ordered records; old ones are excluded."""
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        gh = _import_script("github-deps", "github_releases")
        tag = "https://github.com/example/widget/releases/tag/v"
        feed = '<feed xmlns="http://www.w3.org/2005/Atom">' + "".join(
            f"<entry><title>Release v{version}</title><updated>{updated}</updated>"
            f'<link href="{tag}{version}"/><author><name>{author}</name></author></entry>'
            for version, updated, author in [
                ("2.0.0", "2026-11-10T15:30:00Z", "Alice"), ("1.9.0", "2026-11-01T15:30:00Z", "Bob"),
                ("2.1.0", "2026-11-09T15:30:00Z", "Dana"), ("2.0.1", unreadable_date, "Carol"),
            ]
        ) + "</feed>"
        with (
            patch.object(gh, "fetch_atom", return_value=feed.encode()) as fetch,
            patch.object(gh, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = datetime(2026, 11, 11, 12, tzinfo=timezone.utc)
            releases = gh.check_repo("example", "widget", "Widget", days=3)

        fetch.assert_called_once_with("https://github.com/example/widget/releases.atom")

        def record(version, change_type, date, author):
            return {
                "label": "Widget", "owner": "example", "repo": "widget",
                "title": f"Release v{version}", "version": version, "change_type": change_type,
                "date": date, "link": f"{tag}{version}", "author": author,
            }
        assert releases == [
            record("2.0.0", "major", "2026-11-10", "Alice"),
            record("2.1.0", "minor", "2026-11-09", "Dana"),
            {**record("2.0.1", "patch", "unknown", "Carol"), "warning": "Could not parse date"},
        ]


class TestOpenRouterImage:
    def _import_generate(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("SKILL_DATA", str(tmp_path / "sd"))
        return _import_script("openrouter-image-simple", "generate")

    @pytest.mark.parametrize("media_prefix,args,relative_output", [
        (None, ["--output", "out/img.png"], "out/img.png"),
        ("MEDIA-" + "b" * 32 + ":", [], "shared/media/openrouter/2026-11-10-123456.png"),
    ], ids=["explicit-output", "dated-default"])
    def test_generate_writes_image_and_media_line(
        self, monkeypatch, tmp_path, capsys, media_prefix, args, relative_output,
    ):
        """The CLI saves generated bytes, their prompt record and an authenticated media line."""
        gen = self._import_generate(monkeypatch, tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["generate.py", "--prompt", "a cat", *args])
        monkeypatch.setenv("OPENROUTER_API_KEY", "key")
        if media_prefix is None:
            monkeypatch.delenv("MEDIA_PREFIX", raising=False)
        else:
            monkeypatch.setenv("MEDIA_PREFIX", media_prefix)
        image = "data:image/png;base64," + base64.b64encode(b"PNGDATA").decode()
        payload = {"choices": [{"message": {"images": [{"image_url": {"url": image}}]}}]}
        out_path = tmp_path / relative_output
        with (
            patch.object(gen.urllib.request, "urlopen") as urlopen,
            patch.object(gen.dt, "datetime", wraps=datetime) as clock,
        ):
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(payload).encode()
            clock.now.return_value = datetime(2026, 11, 10, 12, 34, 56)
            gen.main()

        urlopen.assert_called_once()
        request = urlopen.call_args.args[0]
        assert json.loads(request.data) == {
            "model": "google/gemini-3.1-flash-image",
            "messages": [{"role": "user", "content": "a cat"}],
            "modalities": ["image", "text"],
        }
        assert out_path.read_bytes() == b"PNGDATA"
        lines = capsys.readouterr().out.splitlines()
        assert lines[-1] == f"{media_prefix or 'MEDIA:'} {args[-1] if args else out_path}"
        assert [json.loads(line) for line in (out_path.parent / "prompts.jsonl").read_text().splitlines()] == [{
            "time": "2026-11-10T12:34:56", "file": out_path.name,
            "model": "google/gemini-3.1-flash-image", "prompt": "a cat",
        }]

    def test_config_overrides_default_model(self, monkeypatch, tmp_path):
        """Config comes from the skill's own data directory, never an inherited SKILL_DATA."""
        own = tmp_path / "skills-data" / "openrouter-image-simple"
        own.mkdir(parents=True)
        (own / "config.json").write_text(json.dumps({
            "generation": {"model": "custom/model-x", "aliases": {"c": "custom/model-x"}},
        }))
        decoy = tmp_path / "sd"
        decoy.mkdir()
        (decoy / "config.json").write_text(json.dumps({
            "generation": {"model": "wrong/decoy-model"},
        }))
        gen = self._import_generate(monkeypatch, tmp_path)  # sets SKILL_DATA=sd
        assert gen.DEFAULT_MODEL == "custom/model-x"
        assert gen.resolve_model("c") == "custom/model-x"
        assert gen.resolve_model("unaliased/id") == "unaliased/id"


class TestVeniceMedia:
    def _load_venice_script(self, monkeypatch, tmp_path, script="venice-image"):
        # The script loads its config at import and seeds skills-data under
        # whatever workspace it resolves; never let that be the checkout.
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        _import_script("venice-ai-media", "venice_common")
        path = _CONTRIB_SKILLS / "venice-ai-media" / "scripts" / f"{script}.py"
        spec = importlib.util.spec_from_file_location(script.replace("-", "_") + "_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    @pytest.mark.parametrize("mode, custom_dir", [
        ("single", False), ("batch", False), ("batch", True),
        ("random", False), ("random", True),
    ])
    def test_image_cli_settings_and_files(self, monkeypatch, tmp_path, capsys, mode, custom_dir):
        """Every generation mode preserves CLI settings, batch limits and output bytes."""
        mod = self._load_venice_script(monkeypatch, tmp_path)
        monkeypatch.setenv("MEDIA_PREFIX", "MEDIA-" + "b" * 32 + ":")
        capsys.readouterr()
        args = [
            "venice-image", "--no-validate", "--model", "custom-image",
            "--width", "640", "--height", "384", "--format", "png",
            "--cfg-scale", "6.25", "--seed", "0", "--negative-prompt", "avoid blur",
            "--style-preset", "cinematic", "--resolution", "2K", "--aspect-ratio", "3:2",
            "--safe-mode", "--hide-watermark", "--embed-exif", "--lora-strength", "0",
            "--enable-web-search", "--steps", "23",
        ]
        out_dir = tmp_path / "shared" / "media" / "venice-image"
        if custom_dir:
            out_dir = tmp_path / "chosen" / "batch"
            args += ["--out-dir", str(out_dir)]
        if mode == "single":
            out_dir = tmp_path / "chosen" / "single"
            args += ["--output", str(out_dir / "result.jpg"), "--out-dir", str(tmp_path / "ignored")]
        prompts = ["A bright fox!"] if mode != "random" else ["A bright fox!", "Blue moon"]
        if mode != "random":
            args += ["--prompt", prompts[0]]
        args += ["--count", "2" if mode == "random" else "5"]
        monkeypatch.setattr(sys, "argv", args)
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        batches = [[b"first"]]
        if mode == "batch":
            batches = [[b"first", b"second", b"third", b"fourth"], [b"fifth"]]
        elif mode == "random":
            batches = [[b"first", b"second"], [b"third"]]
        with (
            patch.object(mod, "pick_prompts", return_value=prompts) as pick,
            patch.object(mod.dt, "datetime", wraps=datetime) as clock,
            patch("urllib.request.urlopen") as urlopen,
        ):
            clock.now.return_value = datetime(2026, 11, 10, 12, 34, 56)
            urlopen.return_value.__enter__.return_value.read.side_effect = [
                json.dumps({"images": [base64.b64encode(data).decode() for data in batch]}).encode()
                for batch in batches
            ]
            assert mod.main() == 0
        if mode == "random":
            pick.assert_called_once_with(2)
        else:
            pick.assert_not_called()
        expected = {
            "model": "custom-image", "width": 640, "height": 384,
            "format": "jpeg" if mode == "single" else "png",
            "cfg_scale": 6.25, "seed": 0, "negative_prompt": "avoid blur",
            "style_preset": "cinematic", "resolution": "2K", "aspect_ratio": "3:2",
            "safe_mode": True, "hide_watermark": True, "embed_exif_metadata": True,
            "lora_strength": 0, "enable_web_search": True, "steps": 23,
        }
        assert urlopen.call_count == len(batches)
        for index, call in enumerate(urlopen.call_args_list):
            request = call.args[0]
            assert request.full_url == "https://api.venice.ai/api/v1/image/generate"
            assert request.get_method() == "POST"
            assert request.get_header("Authorization") == "Bearer test-key"
            assert request.get_header("Content-type") == "application/json"
            assert call.kwargs == {"timeout": 120}
            payload = {**expected, "prompt": prompts[index] if mode == "random" else prompts[0]}
            if mode == "batch" and index == 0:
                payload["variants"] = 4
            assert json.loads(request.data) == payload
        stamp = "20261110-123456"
        if mode == "single":
            names = ["result.jpg"]
        elif mode == "batch":
            names = [f"{stamp}-{i:03d}-a-bright-fox.png" for i in range(1, 6)]
        else:
            names = [f"{stamp}-001-1-a-bright-fox.png", f"{stamp}-002-2-a-bright-fox.png",
                     f"{stamp}-003-blue-moon.png"]
        assert sorted(path.name for path in out_dir.iterdir()) == sorted([*names, "prompts.jsonl"])
        for name, data in zip(names, [data for batch in batches for data in batch], strict=True):
            assert (out_dir / name).read_bytes() == data
        entries = [json.loads(line) for line in (out_dir / "prompts.jsonl").read_text().splitlines()]
        assert [entry["file"] for entry in entries] == names
        assert all(entry["model"] == "custom-image" for entry in entries)
        assert [entry["prompt"] for entry in entries] == (
            [prompts[0], prompts[0], prompts[1]] if mode == "random" else prompts * len(names)
        )
        output = capsys.readouterr()
        assert output.err == ""
        assert [line for line in output.out.splitlines() if line.startswith("MEDIA-")] == [
            f"MEDIA-{'b' * 32}: {out_dir / names[0]}"
        ]
        assert not (tmp_path / "ignored").exists()

    def _video_api(self, out_dir, retrievals, completion=b'{"success": true}'):
        replies = {
            "queue": iter([(b'{"queue_id": "paid-video"}', "application/json")]),
            "retrieve": iter(retrievals),
            "complete": iter([(completion, "application/json")]),
        }
        requests = []
        saved_at_complete = []

        def urlopen(request, **kwargs):
            endpoint = request.full_url.removeprefix("https://api.venice.ai/api/v1/video/")
            requests.append((endpoint, json.loads(request.data)))
            if endpoint == "complete":
                saved_at_complete.append([path.read_bytes() for path in out_dir.glob("*.mp4")])
            body, content_type = next(replies[endpoint])
            if isinstance(body, Exception):
                raise body
            response = BytesIO(body)
            response.headers = {"Content-Type": content_type}
            return response

        return urlopen, requests, saved_at_complete

    @pytest.mark.parametrize("args, endpoints, saved, suffixes", [
        (["--prompt", "A fox", "--image", "https://example.com/fox.png", "--no-validate"],
         ["queue", "retrieve", "retrieve", "complete"], [[b"video-bytes"]], [".json", ".mp4"]),
        (["--retrieve", "paid-video"],
         ["retrieve", "retrieve", "complete"], [[b"video-bytes"]], [".mp4"]),
        (["--retrieve", "paid-video", "--no-delete"],
         ["retrieve", "retrieve"], [], [".mp4"]),
    ], ids=["new-video", "retrieve", "retrieve-no-delete"])
    def test_video_is_saved_before_server_deletion(
        self, monkeypatch, tmp_path, capsys, args, endpoints, saved, suffixes,
    ):
        """A new video and a --retrieve download stay on Venice until saved, and are deleted there after unless --no-delete."""
        mod = self._load_venice_script(monkeypatch, tmp_path, "venice-video")
        capsys.readouterr()
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        monkeypatch.setenv("MEDIA_PREFIX", "MEDIA-" + "b" * 32 + ":")
        out_dir = tmp_path / "videos"
        monkeypatch.setattr(sys, "argv", [
            "venice-video", "--model", "custom-video", "--out-dir", str(out_dir),
            "--poll-interval", "0", *args,
        ])
        urlopen, requests, saved_at_complete = self._video_api(out_dir, [
            (b'{"status": "PROCESSING"}', "application/json"),
            (b"video-bytes", "video/mp4"),
        ])
        with patch("urllib.request.urlopen", side_effect=urlopen):
            assert mod.main() == 0

        assert [endpoint for endpoint, _ in requests] == endpoints
        assert [payload for endpoint, payload in requests if endpoint == "retrieve"] == [
            {"model": "custom-video", "queue_id": "paid-video", "delete_media_on_completion": False},
        ] * 2
        assert [payload for endpoint, payload in requests if endpoint == "complete"] == [
            {"model": "custom-video", "queue_id": "paid-video"} for _ in saved
        ]
        assert saved_at_complete == saved
        video, = out_dir.glob("*.mp4")
        assert sorted(path.name for path in out_dir.iterdir()) == [
            f"{video.stem}{suffix}" for suffix in suffixes
        ]
        assert video.read_bytes() == b"video-bytes"
        output = capsys.readouterr()
        assert output.err == ""
        assert f"Video saved: {video}" in output.out
        assert "Size:" in output.out
        assert f"MEDIA-{'b' * 32}: {video}\n" in output.out

    def test_failed_video_save_keeps_server_copy(self, monkeypatch, tmp_path, capsys):
        """A destination that cannot be created leaves the paid video retrievable."""
        mod = self._load_venice_script(monkeypatch, tmp_path, "venice-video")
        capsys.readouterr()
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        out_dir = tmp_path / "occupied"
        out_dir.write_text("existing file")
        monkeypatch.setattr(sys, "argv", [
            "venice-video", "--model", "custom-video", "--no-validate",
            "--prompt", "A fox", "--image", "https://example.com/fox.png", "--out-dir", str(out_dir),
        ])
        urlopen, requests, _ = self._video_api(out_dir, [(b"video-bytes", "video/mp4")])
        with patch("urllib.request.urlopen", side_effect=urlopen):
            assert mod.main() == 1

        assert [endpoint for endpoint, _ in requests] == ["queue", "retrieve"]
        output = capsys.readouterr()
        assert output.err.startswith("Error saving video: ")
        assert output.err.endswith(
            ". The video is kept on Venice; download it with --retrieve paid-video --model custom-video\n"
        )

    def test_video_timeout_names_retrieval_command(self, monkeypatch, tmp_path, capsys):
        """A poll timeout gives the --retrieve command for the queued video."""
        mod = self._load_venice_script(monkeypatch, tmp_path, "venice-video")
        capsys.readouterr()
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        out_dir = tmp_path / "videos"
        monkeypatch.setattr(sys, "argv", [
            "venice-video", "--model", "custom-video", "--no-validate",
            "--prompt", "A fox", "--image", "https://example.com/fox.png", "--out-dir", str(out_dir),
            "--timeout", "1", "--poll-interval", "0",
        ])
        urlopen, requests, _ = self._video_api(out_dir, [])
        with (
            patch("urllib.request.urlopen", side_effect=urlopen),
            patch.object(mod.time, "time", side_effect=itertools.count(0, 2)),
        ):
            assert mod.main() == 1

        assert [endpoint for endpoint, _ in requests] == ["queue"]
        output = capsys.readouterr()
        assert output.err == (
            "Timeout after 1s. The video may still finish on Venice; download it later "
            "with --retrieve paid-video --model custom-video\n"
        )

    @pytest.mark.parametrize("completion, reason", [
        (b'{"success": false}', "server did not report success"),
        (OSError("connection lost"), "Venice API unreachable: connection lost"),
    ], ids=["unsuccessful-response", "request-error"])
    def test_video_cleanup_failure_still_attaches_saved_video(
        self, monkeypatch, tmp_path, capsys, completion, reason,
    ):
        """A failed server cleanup warns without failing a saved download."""
        mod = self._load_venice_script(monkeypatch, tmp_path, "venice-video")
        capsys.readouterr()
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        monkeypatch.setenv("MEDIA_PREFIX", "MEDIA-" + "b" * 32 + ":")
        out_dir = tmp_path / "videos"
        monkeypatch.setattr(sys, "argv", [
            "venice-video", "--model", "custom-video", "--no-validate",
            "--prompt", "A fox", "--image", "https://example.com/fox.png", "--out-dir", str(out_dir),
        ])
        urlopen, requests, _ = self._video_api(out_dir, [(b"video-bytes", "video/mp4")], completion)
        with patch("urllib.request.urlopen", side_effect=urlopen):
            assert mod.main() == 0

        assert [endpoint for endpoint, _ in requests] == ["queue", "retrieve", "complete"]
        video, = out_dir.glob("*.mp4")
        output = capsys.readouterr()
        assert f"MEDIA-{'b' * 32}: {video}\n" in output.out
        assert output.err == (
            f"Warning: could not delete the video from Venice ({reason}). "
            "Delete it with --complete paid-video --model custom-video\n"
        )

    @pytest.mark.parametrize("command", ["edit", "upscale"])
    @pytest.mark.parametrize("source, destination, suffix, result, extension", [
        pytest.param("url", "default", ".jpg", b"\xff\xd8\xffresult", ".jpg", id="url-default-jpeg"),
        pytest.param("file", "out-dir", "", b"\x89PNG\r\n\x1a\nresult", ".png", id="file-out-dir-no-suffix"),
        pytest.param("file", "output", ".jpg", b"\xff\xd8\xffresult", ".jpg", id="file-output-jpeg"),
        pytest.param("file", "both", ".png", b"RIFF1234WEBPresult", ".webp", id="file-both-changed-format"),
    ])
    def test_edit_upscale_cli_settings_and_files(
        self, monkeypatch, tmp_path, capsys, command, source, destination, suffix, result, extension,
    ):
        """Source formats retain their wire fields and explicit output choices take precedence."""
        mod = self._load_venice_script(monkeypatch, tmp_path, f"venice-{command}")
        capsys.readouterr()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        image = tmp_path / "identity" / f"portrait{suffix}"
        image.parent.mkdir()
        image.write_bytes(b"source-image-bytes")
        url = "https://example.com/" + "long-image-name-" * 4 + "portrait.png"
        args = [f"venice-{command}"]
        if source == "url":
            args += ["--url", url]
        else:
            args += ["--input", str(image)] if command == "edit" else [str(image)]
        prompt = "Change the lighting and preserve all of the details in the original portrait. " * 2
        if command == "edit":
            args += ["--no-validate", "--model", "custom-edit", "--prompt", prompt,
                     "--aspect-ratio", "16:9", "--safe-mode"]
            fields = {"model": "custom-edit", "prompt": prompt, "aspect_ratio": "16:9", "safe_mode": True}
            prefix = "edited"
        else:
            args += ["--scale", "3", "--enhance", "--enhance-prompt", prompt,
                     "--enhance-creativity", "0.65", "--replication", "0.8"]
            fields = {"scale": 3, "enhance": True, "enhancePrompt": prompt,
                      "enhanceCreativity": 0.65, "replication": 0.8}
            prefix = "upscaled-3x"
        out_dir = tmp_path / "shared" / "media" / f"venice-{command}"
        if destination in ("out-dir", "both"):
            args += ["--out-dir", str(tmp_path / "chosen" / "directory")]
            out_dir = tmp_path / "chosen" / "directory"
        name = f"{prefix}-20261110-123456{extension}"
        if source == "file":
            name = f"portrait-{name}"
        if destination in ("output", "both"):
            args += ["--output", str(tmp_path / "chosen" / "file" / "result.png")]
            out_dir = tmp_path / "chosen" / "file"
            name = f"result{extension}"
        monkeypatch.setattr(sys, "argv", args)
        with (
            patch.object(mod.dt, "datetime", wraps=datetime) as clock,
            patch("urllib.request.urlopen") as urlopen,
        ):
            clock.now.return_value = datetime(2026, 11, 10, 12, 34, 56)
            urlopen.return_value.__enter__.return_value.read.side_effect = (
                [image.read_bytes(), result] if command == "upscale" and source == "url" else [result]
            )
            assert mod.main() == 0
        if command == "upscale" and source == "url":
            assert urlopen.call_count == 2
            download = urlopen.call_args_list[0]
            assert download.args[0].full_url == url
            assert download.args[0].get_method() == "GET"
            assert download.kwargs == {"timeout": 60}
        else:
            urlopen.assert_called_once()
        call = urlopen.call_args_list[-1]
        request = call.args[0]
        assert request.full_url == f"https://api.venice.ai/api/v1/image/{command}"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer test-key"
        assert call.kwargs == {"timeout": 180}
        if source == "url":
            assert request.get_header("Content-type") == "application/json"
            expected_image = url if command == "edit" else base64.b64encode(image.read_bytes()).decode()
            assert json.loads(request.data) == {**fields, "image": expected_image}
        else:
            content_type = request.get_header("Content-type")
            assert content_type.startswith("multipart/form-data; boundary=")
            message = BytesParser(policy=email.policy.default).parsebytes(
                f"Content-Type: {content_type}\r\n\r\n".encode() + request.data
            )
            parts = list(message.iter_parts())
            actual = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                      for part in parts}
            expected = {key: (str(value).lower() if isinstance(value, bool) else str(value)).encode()
                        for key, value in fields.items()}
            assert actual == {**expected, "image": image.read_bytes()}
            assert parts[0].get_filename() == image.name
            assert parts[0].get_content_type() == {
                ".jpg": "image/jpeg", ".png": "image/png", "": "application/octet-stream",
            }[suffix]
        out_path = out_dir / name
        assert out_path.read_bytes() == result
        assert list(image.parent.iterdir()) == [image]
        expected_files = [name, "prompts.jsonl"] if command == "edit" else [name]
        assert sorted(path.name for path in out_dir.iterdir()) == sorted(expected_files)
        if destination == "both":
            assert not (tmp_path / "chosen" / "directory").exists()
        output = capsys.readouterr()
        assert output.err == ""
        label = url[:60] + "..." if source == "url" else image.name
        progress = (f"Editing: {label}\n  Model: custom-edit\n  Prompt: {prompt[:80]}...\n"
                    if command == "edit" else f"Upscaling: {label}\n  Scale: 3x\n  Enhance: True\n")
        assert output.out == (f"{progress}\nSaved: {out_path}\nSize: {len(result) / 1024:.1f}KB\n"
                              f"\nMEDIA: {out_path}\n")

    @pytest.mark.parametrize("command", ["edit", "upscale"])
    @pytest.mark.parametrize("case, message", [
        ("neither", "Either image path or --url is required"),
        ("both", "Provide either image path or --url, not both"),
        ("invalid-url", "URL must start with http:// or https://"),
        ("missing-file", "Image not found: missing.png"),
    ])
    def test_edit_upscale_source_validation(self, monkeypatch, tmp_path, capsys, command, case, message):
        """Invalid sources fail with a usage error before any request or output setup."""
        mod = self._load_venice_script(monkeypatch, tmp_path, f"venice-{command}")
        capsys.readouterr()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        args = [f"venice-{command}", "--output", str(tmp_path / "unused" / "output.png")]
        if command == "edit":
            args += ["--prompt", "Change lighting", "--model", "custom-edit", "--no-validate"]
        args += {
            "neither": [], "both": ["missing.png", "--url", "https://example.com/image.png"],
            "invalid-url": ["--url", "ftp://example.com/image.png"], "missing-file": ["missing.png"],
        }[case]
        monkeypatch.setattr(sys, "argv", args)
        with patch("urllib.request.urlopen") as urlopen:
            assert mod.main() == 2
        urlopen.assert_not_called()
        output = capsys.readouterr()
        assert output.out == ""
        assert output.err == f"Error: {message}\n"
        assert not (tmp_path / "unused").exists()

    @pytest.mark.parametrize("command", ["edit", "upscale"])
    @pytest.mark.parametrize("source", ["url", "file"])
    def test_edit_upscale_request_failure(self, monkeypatch, tmp_path, capsys, command, source):
        """A transport failure prints one error, returns failure and saves no image."""
        mod = self._load_venice_script(monkeypatch, tmp_path, f"venice-{command}")
        capsys.readouterr()
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        image = tmp_path / "input.png"
        image.write_bytes(b"source bytes")
        out_path = tmp_path / "output" / "result.png"
        args = [f"venice-{command}", "--output", str(out_path)]
        if command == "edit":
            args += ["--prompt", "Change lighting", "--model", "custom-edit", "--no-validate"]
        args += ["--url", "https://example.com/image.png"] if source == "url" else [str(image)]
        monkeypatch.setattr(sys, "argv", args)
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = image.read_bytes()
            urlopen.side_effect = (
                [urlopen.return_value, URLError("offline")]
                if command == "upscale" and source == "url" else URLError("offline")
            )
            assert mod.main() == 1
        output = capsys.readouterr()
        assert output.err == "Error: Venice API unreachable: <urlopen error offline>\n"
        assert "MEDIA:" not in output.out
        assert list(out_path.parent.iterdir()) == []

    @pytest.mark.parametrize("sizing,expected_sizing", [
        ([], {}), (["--aspect-ratio", "16:9"], {"aspect_ratio": "16:9"}),
    ], ids=["model-default", "aspect-ratio"])
    def test_sizing_params_sent_only_when_requested(self, monkeypatch, tmp_path, sizing, expected_sizing):
        """Width, height and aspect ratio are sent only when given; a
        default width and height breaks every aspect-ratio model."""
        mod = self._load_venice_script(monkeypatch, tmp_path)
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        monkeypatch.setattr(sys, "argv", [
            "venice-image", "--prompt", "p", "--output", str(tmp_path / "image.webp"),
            "--no-validate", *sizing,
        ])
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"images": ["aW1hZ2U="]}'
            assert mod.main() == 0
        urlopen.assert_called_once()
        payload = json.loads(urlopen.call_args.args[0].data)
        assert {key: value for key, value in payload.items()
                if key in ("width", "height", "aspect_ratio")} == expected_sizing
        assert (tmp_path / "image.webp").read_bytes() == b"image"

    _SOURCE = {"image": [], "edit": ["--url", "https://example.com/image.png"]}
    _REPLY = {"image": b'{"images": ["iVBORw0KGgo="]}', "edit": b"\x89PNG\r\n\x1a\n"}

    @pytest.mark.parametrize("section, configured, flag, expected", [
        ("image", {}, [], True),
        ("image", {"safe_mode": False}, [], False),
        ("image", {"safe_mode": True}, [], True),
        ("image", {"safe_mode": False}, ["--safe-mode"], True),
        ("image", {"safe_mode": True}, ["--no-safe-mode"], False),
        ("edit", {"safe_mode": True}, [], True),
        ("edit", {"safe_mode": True}, ["--no-safe-mode"], False),
        ("edit", {"safe_mode": False}, ["--safe-mode"], True),
    ])
    def test_safe_mode_and_model_on_wire(self, monkeypatch, tmp_path, section, configured, flag, expected):
        """Every request sends the safe mode resolved from config and flag, and the model field."""
        config_dir = tmp_path / "skills-data" / "venice-ai-media"
        config_dir.mkdir(parents=True)
        (config_dir / "config.json").write_text(json.dumps({section: {"model": "test-model", **configured}}))
        mod = self._load_venice_script(monkeypatch, tmp_path, f"venice-{section}")
        monkeypatch.setattr(sys, "argv", [
            f"venice-{section}", "--no-validate", *flag, "--prompt", "Change the lighting",
            "--output", str(tmp_path / "output.png"), *self._SOURCE[section],
        ])
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = self._REPLY[section]
            assert mod.main() == 0
        urlopen.assert_called_once()
        payload = json.loads(urlopen.call_args.args[0].data)
        assert payload["safe_mode"] is expected
        assert payload["model"] == "test-model"
        assert "modelId" not in payload

    @pytest.mark.parametrize("section", ["image", "edit"])
    @pytest.mark.parametrize("invalid", ["false", "true", 0, 1, None, [], {}])
    def test_invalid_safe_mode_rejected_before_auth(self, tmp_path, section, invalid):
        """Safe-mode config must be a JSON boolean, even with a CLI override."""
        config_dir = tmp_path / "skills-data" / "venice-ai-media"
        config_dir.mkdir(parents=True)
        (config_dir / "config.json").write_text(json.dumps({
            section: {"model": "test-model", "safe_mode": invalid},
        }))
        result = _run(
            "venice-ai-media", f"venice-{section}.py",
            ["--prompt", "Change the lighting", "--no-safe-mode", "--no-validate"],
            {"WORKSPACE": str(tmp_path), "VENICE_API_KEY": ""},
        )
        assert result.returncode == 2
        assert f"{section}.safe_mode must be a boolean" in result.stderr
        assert "VENICE_API_KEY" not in result.stderr
        assert "Traceback" not in result.stderr

    def test_failed_batch_run_leaves_no_empty_folder(self, monkeypatch, tmp_path):
        """A failed generation must not leave an empty timestamped folder under shared/media."""
        mod = self._load_venice_script(monkeypatch, tmp_path)

        def boom(**kwargs):
            raise RuntimeError("model rejected the request")
        monkeypatch.setattr(mod, "generate_image", boom)
        monkeypatch.setattr(mod, "require_api_key", lambda: "k")
        monkeypatch.setattr(sys, "argv", ["venice-image.py", "--prompt", "x", "--count", "1", "--no-validate"])
        assert mod.main() == 1
        assert not (tmp_path / "shared" / "media" / "venice-image").exists()

    def test_seed_config_supplies_defaults_without_user_config(self, monkeypatch, tmp_path):
        """A fresh install copies the skill's seed/config.json into skills-data and reads that copy."""
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.delenv("SKILL_DATA", raising=False)
        cfg = _import_script("venice-ai-media", "venice_common").load_config()
        assert cfg == json.loads((_CONTRIB_SKILLS / "venice-ai-media" / "seed" / "config.json").read_text())
        copied = tmp_path / "skills-data" / "venice-ai-media" / "config.json"
        assert json.loads(copied.read_text()) == cfg

    def test_seed_is_never_read_once_the_copy_exists(self, monkeypatch, tmp_path):
        """Config set in the installed skill's own directory marks the skill
        modified and is lost on reinstall; only the skills-data copy
        counts."""
        skill = tmp_path / "skills" / "venice-ai-media"
        shutil.copytree(_CONTRIB_SKILLS / "venice-ai-media", skill)
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.delenv("SKILL_DATA", raising=False)
        spec = importlib.util.spec_from_file_location(
            "venice_common_under_test", skill / "scripts" / "venice_common.py",
        )
        venice_common = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(venice_common)
        venice_common.load_config()
        (skill / "seed" / "config.json").write_text(json.dumps({
            "edit": {"model": "seedream-v5-pro-edit"},
        }))
        assert venice_common.load_config()["edit"]["model"] == "firered-image-edit-1.1"

    def test_config_ignores_foreign_skill_data_env(self, monkeypatch, tmp_path):
        """venice-edit run as another skill's IMAGE_EDIT_CMD subprocess
        inherits that skill's SKILL_DATA; its config must still come from
        its own skills-data directory."""
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        for skill, model in (("selfie", "wrong/decoy"), ("venice-ai-media", "operator/custom-edit")):
            (tmp_path / "skills-data" / skill).mkdir(parents=True)
            (tmp_path / "skills-data" / skill / "config.json").write_text(json.dumps({"edit": {"model": model}}))
        monkeypatch.setenv("SKILL_DATA", str(tmp_path / "skills-data" / "selfie"))
        cfg = _import_script("venice-ai-media", "venice_common").load_config()
        assert cfg["edit"]["model"] == "operator/custom-edit"


class TestWeather:
    def _import(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("SKILL_DATA", str(tmp_path / "sd"))
        monkeypatch.setenv("OPENWEATHERMAP_API_KEY", "test-key")
        return _import_script("weather", "weather")

    def test_geocode_parses_top_result(self, monkeypatch, tmp_path):
        w = self._import(monkeypatch, tmp_path)
        monkeypatch.setattr(
            w, "_fetch",
            lambda path, params: [{"name": "Paris", "country": "FR",
                                   "lat": 48.85, "lon": 2.35},
                                  {"name": "Paris", "country": "US", "lat": 33.66, "lon": -95.56}],
        )
        assert w.geocode("paris") == (48.85, 2.35, "Paris, FR")

    def test_format_current(self, monkeypatch, tmp_path):
        w = self._import(monkeypatch, tmp_path)
        data = {
            "main": {"temp": 12.3, "feels_like": 8.1, "humidity": 70,
                     "pressure": 1013},
            "weather": [{"description": "light rain"}],
            "wind": {"speed": 5.2, "deg": 90},
            "visibility": 8000,
            "sys": {"sunrise": 1700000000, "sunset": 1700040000},
            "timezone": 0,
        }
        out = w.format_current(data, "Testville")
        assert "12.3C (feels like 8.1C)" in out
        assert "light rain" in out
        assert "5.2 m/s E" in out
        assert "8.0 km" in out
        assert "OpenWeatherMap" in out

    def test_forecast_day_grouping(self, monkeypatch, tmp_path):
        """Forecasts group and sort by local day, retaining each day's extremes."""
        w = self._import(monkeypatch, tmp_path)
        entries = [{
            "dt": datetime(2026, 11, 22, hour, minute, tzinfo=timezone.utc).timestamp(),
            "main": {"temp": temp}, "weather": [{"description": description}], "pop": pop,
        } for hour, minute, temp, description, pop in [
            (23, 0, 21, "clear sky", 0.2), (21, 59, 20, "clouds", 0.4),
            (22, 0, 11, "rain", 0.6), (21, 0, 10, "clear sky", 0.1),
        ]]
        assert w.group_forecast({"city": {"timezone": 7200}, "list": entries}) == [
            ("2026-11-22 (Sunday)", {
                "high": 20, "low": 10, "conditions": {"clouds": 1, "clear sky": 1}, "rain_prob": 0.4,
                "precipitation": "rain",
            }),
            ("2026-11-23 (Monday)", {
                "high": 21, "low": 11, "conditions": {"clear sky": 1, "rain": 1}, "rain_prob": 0.6,
                "precipitation": "rain",
            }),
        ]

    @pytest.mark.parametrize("script, args", [("weather.py", ["now"]), ("run.py", [])])
    def test_named_place_without_coordinates_explains_what_is_missing(
        self, tmp_path, script, args,
    ):
        """Both weather commands and the rain sensor identify an incomplete location."""
        config = tmp_path / "config"
        config.mkdir()
        (config / "location.json").write_text(json.dumps({
            "current": {"city": "Lisbon", "country": "Portugal"},
        }))

        result = _run(script=script, skill="weather", args=args, env={"WORKSPACE": str(tmp_path)})

        assert result.returncode == 1
        assert "Lisbon" in result.stderr
        assert "coordinates are missing" in result.stderr
        assert "no config/location.json configured" not in result.stderr
        assert not (tmp_path / "readings/weather.jsonl").exists()

    @pytest.mark.parametrize("contents", [None, "not json"])
    def test_missing_or_unreadable_location_keeps_unconfigured_message(self, tmp_path, contents):
        """An unavailable config file still reports that no location is configured."""
        if contents is not None:
            config = tmp_path / "config"
            config.mkdir()
            (config / "location.json").write_text(contents)

        result = _run("weather", "weather.py", ["now"], {"WORKSPACE": str(tmp_path)})

        assert result.returncode == 1
        assert result.stderr.strip() == "Error: no city given and no config/location.json configured"

    def test_current_output_names_the_point_owm_used(self, monkeypatch, tmp_path):
        w = self._import(monkeypatch, tmp_path)
        lines = w.format_current(_NULL_ISLAND, "Hanoi").splitlines()
        assert lines[0] == "Current weather — Hanoi"
        assert lines[1] == "  Observed: 10:05 local at unnamed point (0, 0)"


class TestReminders:
    def _import(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.delenv("SKILL_DATA", raising=False)
        (tmp_path / "config").mkdir(exist_ok=True)
        return _import_script("reminders", "remind")

    # Wednesday 5 August 2026, 14:00 Bangkok.
    _NOW = datetime(2026, 8, 5, 14, tzinfo=ZoneInfo("Asia/Bangkok"))
    _LONDON = ZoneInfo("Europe/London")

    @pytest.mark.parametrize(("text", "now", "fire", "recurring"), [
        ("in 2 hours", None, "2026-08-05T16:00+07:00", None),
        ("in 30 minutes", None, "2026-08-05T14:30+07:00", None),
        ("in 3 days", datetime(2026, 3, 28, 10, tzinfo=_LONDON), "2026-03-31T10:00+01:00", None),
        ("in 3 hours", datetime(2026, 3, 28, 23, 30, tzinfo=_LONDON), "2026-03-29T02:30+00:00", None),
        ("tomorrow 9am", None, "2026-08-06T09:00+07:00", None),
        ("tonight 8pm", None, "2026-08-05T20:00+07:00", None),
        ("tomorrow", None, "2026-08-06T09:00+07:00", None),
        ("next friday 3pm", None, "2026-08-07T15:00+07:00", None),
        ("wednesday 9am", None, "2026-08-12T09:00+07:00", None),
        ("2026-08-20 14:00", None, "2026-08-20T14:00+07:00", None),
        ("9am", None, "2026-08-06T09:00+07:00", None),
        ("15:30", None, "2026-08-05T15:30+07:00", None),
        ("every monday 10am", None, "2026-08-10T10:00+07:00", "0 10 * * 1"),
        ("every day 9am", None, "2026-08-06T09:00+07:00", "0 9 * * *"),
    ])
    def test_parse_when(self, monkeypatch, tmp_path, text, now, fire, recurring):
        """A phrase resolves to the next matching instant, keeping wall-clock days across DST."""
        r = self._import(monkeypatch, tmp_path)
        actual, rec = r.parse_when(text, now or self._NOW)
        assert actual.timestamp() == datetime.fromisoformat(fire).timestamp()
        assert rec == recurring

    @pytest.mark.parametrize("text", ["2026-08-01 14:00", "today 9am"])
    def test_parse_when_rejects_the_past(self, monkeypatch, tmp_path, text):
        with pytest.raises(ValueError):
            self._import(monkeypatch, tmp_path).parse_when(text, self._NOW)

    def test_add_list_remove_round_trip(self, monkeypatch, tmp_path, capsys):
        r = self._import(monkeypatch, tmp_path)
        monkeypatch.setenv("TZ", "UTC")
        assert r.cmd_add("call mum", "in 2 hours") == 0
        assert r.cmd_add("standup", "every monday 10am") == 0

        data = r.load_reminders()
        assert [x["id"] for x in data["reminders"]] == ["rem_001", "rem_002"]
        assert data["reminders"][1]["recurring"] == "0 10 * * 1"
        path = tmp_path / "skills-data" / "reminders" / "reminders.json"
        assert json.loads(path.read_text()) == data
        capsys.readouterr()
        assert r.cmd_list() == 0
        assert 'rem_001: "call mum"' in capsys.readouterr().out

        assert r.cmd_remove("rem_001") == 0
        assert r.cmd_remove("rem_999") == 1
        assert r.load_reminders()["reminders"] == [data["reminders"][1]]

    def test_check_fires_and_advances(self, monkeypatch, tmp_path, capsys):
        """Due reminders fire once, recurring ones advance exactly and future ones stay pending."""
        r = self._import(monkeypatch, tmp_path)
        monkeypatch.setenv("TZ", "UTC")
        now = datetime(2026, 8, 5, 14, tzinfo=timezone.utc)
        past = "2026-08-05T13:55:00+00:00"
        future = {"id": "rem_003", "text": "later", "fire_at": "2026-08-05T15:00:00+00:00"}
        r.save_reminders({"reminders": [
            {"id": "rem_001", "text": "one shot", "fire_at": past,
             "recurring": None, "created": past, "delivered": False},
            {"id": "rem_002", "text": "daily", "fire_at": past,
             "recurring": "0 9 * * *", "created": past, "delivered": False},
            future,
        ]})

        with patch.object(r, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            assert r.cmd_check() == 0
            assert capsys.readouterr().out.splitlines() == ["REMINDER: one shot", "REMINDER: daily"]
            assert r.load_reminders()["reminders"] == [{
                "id": "rem_002", "text": "daily", "fire_at": "2026-08-06T09:00:00+00:00",
                "recurring": "0 9 * * *", "created": past, "delivered": False,
            }, future]
            tray = tmp_path / "triggers"
            assert sorted(path.name for path in tray.iterdir()) == ["reminders-rem_001.json", "reminders-rem_002.json"]
            assert json.loads((tray / "reminders-rem_001.json").read_text()) == {
                "at": "2026-08-05T14:00:00+00:00", "source": "reminders", "kind": "occasion",
                "text": "Reminder due: one shot",
            }
            saved = r.REMINDERS_FILE.read_bytes()
            assert r.cmd_check() == 0
            assert capsys.readouterr().out.strip() == "NO_REPLY"
            assert r.REMINDERS_FILE.read_bytes() == saved

    def test_failed_write_preserves_reminders(self, tmp_path):
        """A failed check save leaves pending reminders intact."""
        reminders_path = tmp_path / "skills-data" / "reminders" / "reminders.json"
        reminders_path.parent.mkdir(parents=True)
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="seconds")
        original = (json.dumps({"reminders": [
            {"id": "rem_001", "text": "keep me", "fire_at": future},
        ]}, indent=2) + "\n").encode("utf-8")
        reminders_path.write_bytes(original)

        def limit_file_size() -> None:
            limit = len(original) // 2
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

        result = subprocess.run(
            [sys.executable, str(_CONTRIB_SKILLS / "reminders" / "scripts" / "remind.py"), "check"],
            capture_output=True, text=True, timeout=30,
            env={"PATH": "/usr/bin:/bin", "WORKSPACE": str(tmp_path)},
            preexec_fn=limit_file_size,
        )

        assert result.returncode == 1
        assert "OSError: [Errno 27] File too large" in result.stderr
        assert reminders_path.read_bytes() == original

    def test_read_error_preserves_reminders(self, tmp_path):
        """Check refuses an unreadable reminders file without losing pending reminders."""
        reminders_path = tmp_path / "skills-data" / "reminders" / "reminders.json"
        reminders_path.parent.mkdir(parents=True)
        original = json.dumps({"reminders": [
            {"id": "rem_001", "text": "keep me", "fire_at": "2020-01-01T09:00:00+00:00"},
        ]}).encode("utf-8")
        reminders_path.write_bytes(original)
        original_mode = reminders_path.stat().st_mode
        reminders_path.chmod(0o200)
        try:
            result = _run("reminders", "remind.py", ["check"], {"WORKSPACE": str(tmp_path)})
        finally:
            reminders_path.chmod(original_mode)

        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == (
            f"Cannot read {reminders_path}: [Errno 13] Permission denied: '{reminders_path}'\n"
        )
        assert reminders_path.read_bytes() == original

    def test_timezone_from_location_json(self, monkeypatch, tmp_path):
        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "config" / "location.json").write_text(json.dumps(
            {"current": {"timezone": "Asia/Bangkok"}}
        ))
        r = self._import(monkeypatch, tmp_path)
        monkeypatch.setenv("TZ", "Europe/London")
        assert str(r.local_tz()) == "Asia/Bangkok"


_ICS_SAMPLE = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
SUMMARY:Team standup
DTSTART;TZID=Europe/London:20260805T100000
DTEND;TZID=Europe/London:20260805T103000
LOCATION:Zoom
END:VEVENT
BEGIN:VEVENT
SUMMARY:Holiday
DTSTART;VALUE=DATE:20260805
DTEND;VALUE=DATE:20260806
END:VEVENT
BEGIN:VEVENT
SUMMARY:Daily check
DTSTART:20260801T090000Z
DTEND:20260801T091500Z
RRULE:FREQ=DAILY;COUNT=10
END:VEVENT
BEGIN:VEVENT
SUMMARY:Long summary that fold
 s across lines
DTSTART:20260805T120000Z
END:VEVENT
END:VCALENDAR
"""


def _record(summary, start, end, all_day, location="", description=""):
    return {
        "summary": summary, "location": location, "description": description,
        "start": start, "end": end, "all_day": all_day, "calendar": "P",
    }


_RECORDS = {
    "holiday": _record("Holiday", "2026-08-03T00:00:00+00:00", "2026-08-08T00:00:00+00:00", True),
    "sailing": _record("Sailing", "2026-08-05T00:00:00+00:00", "2026-08-06T00:00:00+00:00", True,
                       "Harbour", "Sailing lesson"),
    "morning": _record("Morning meeting", "2026-08-05T09:30:00+00:00", "2026-08-05T10:30:00+00:00", False),
    "dinner": _record("Dinner", "2026-08-06T19:00:00+00:00", "2026-08-06T21:00:00+00:00", False),
}


class TestCalendar:
    def _import(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("SKILL_DATA", str(tmp_path / "skills-data" / "calendar"))
        monkeypatch.setenv("TZ", "UTC")
        return _import_script("calendar", "cal")

    def _window(self, day: str):
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=ZoneInfo("UTC"))
        return start, start + timedelta(days=1)

    def _events_for_ics(self, cal, text, day, tz="UTC"):
        with (
            patch.object(cal, "load_config", return_value=[{"name": "P"}]),
            patch.object(cal, "fetch_calendar", return_value=text),
            patch.object(cal, "local_tz", return_value=ZoneInfo(tz)),
        ):
            return cal.events_in_window(*self._window(day))

    @pytest.mark.parametrize(("start", "exception", "tz", "hour", "all_day"), [
        pytest.param(";TZID=Europe/London:20260803T100000",
                     ";TZID=Europe/London:20260804T100000", "UTC", 9, False, id="tzid"),
        pytest.param(":20260803T090000Z", ":20260804T090000Z",
                     "UTC", 9, False, id="utc"),
        pytest.param(";TZID=Europe/London:20260803T100000", ":20260804T090000Z",
                     "UTC", 9, False, id="tzid-to-utc"),
        pytest.param(":20260803T090000Z", ";TZID=Europe/London:20260804T100000",
                     "UTC", 9, False, id="utc-to-tzid"),
        pytest.param(":20260803T160000", ":20260804T090000Z",
                     "Asia/Bangkok", 9, False, id="floating-to-utc"),
        pytest.param(":20260803T090000Z", ":20260804T160000",
                     "Asia/Bangkok", 9, False, id="utc-to-floating"),
        pytest.param(";VALUE=DATE:20260803", ";VALUE=DATE:20260804",
                     "UTC", 0, True, id="all-day"),
    ])
    def test_exdate_omits_only_named_start(
        self, monkeypatch, tmp_path, start, exception, tz, hour, all_day,
    ):
        """EXDATE removes the named instant or date while keeping its neighbours."""
        cal = self._import(monkeypatch, tmp_path)
        text = (
            "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:daily@example.test\n"
            f"DTSTART{start}\nRRULE:FREQ=DAILY;COUNT=3\nEXDATE{exception}\n"
            "SUMMARY:Daily\nEND:VEVENT\nEND:VCALENDAR\n"
        )
        listed = {
            day: self._events_for_ics(cal, text, f"2026-08-{day:02}", tz)
            for day in (3, 4, 5)
        }
        assert listed[4] == []
        for day in (3, 5):
            assert len(listed[day]) == 1
            event = listed[day][0]
            assert event["summary"] == "Daily"
            assert event["all_day"] is all_day
            assert event["start"].astimezone(timezone.utc) == datetime(
                2026, 8, day, hour, tzinfo=timezone.utc,
            )

    def test_exdate_multiple_lines_and_values(self, monkeypatch, tmp_path):
        """Every EXDATE value applies, including folded lists and repeated lines."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:daily@example.test
DTSTART:20260803T090000Z
RRULE:FREQ=DAILY;COUNT=5
EXDATE:20260804T090000Z,
 20260805T090000Z
EXDATE;TZID=Europe/London:20260806T100000
SUMMARY:Daily
END:VEVENT
END:VCALENDAR
"""
        listed = {
            day: self._events_for_ics(cal, text, f"2026-08-{day:02}")
            for day in range(3, 8)
        }
        assert [day for day, events in listed.items() if events] == [3, 7]
        assert len(listed[3]) == len(listed[7]) == 1

    @pytest.mark.parametrize(("start", "recurrence_id", "tz", "all_day"), [
        pytest.param(";TZID=Europe/London:20260803T100000",
                     ";TZID=Europe/London:20260804T100000", "UTC", False, id="tzid"),
        pytest.param(":20260803T090000Z", ":20260804T090000Z",
                     "UTC", False, id="utc"),
        pytest.param(";TZID=Europe/London:20260803T100000", ":20260804T090000Z",
                     "UTC", False, id="tzid-to-utc"),
        pytest.param(":20260803T090000Z", ";TZID=Europe/London:20260804T100000",
                     "UTC", False, id="utc-to-tzid"),
        pytest.param(":20260803T160000", ":20260804T090000Z",
                     "Asia/Bangkok", False, id="floating-to-utc"),
        pytest.param(":20260803T090000Z", ":20260804T160000",
                     "Asia/Bangkok", False, id="utc-to-floating"),
        pytest.param(";VALUE=DATE:20260803", ";VALUE=DATE:20260804",
                     "UTC", True, id="all-day"),
    ])
    @pytest.mark.parametrize("new_day,replacement_first", [
        (2, True), (7, False),
    ], ids=["earlier-replacement-first", "later-master-first"])
    def test_recurrence_id_moves_to_another_day(
        self, monkeypatch, tmp_path, start, recurrence_id, tz, all_day,
        new_day, replacement_first,
    ):
        """A moved instance uses its own fields and never extends the master's COUNT."""
        cal = self._import(monkeypatch, tmp_path)
        master = (
            "BEGIN:VEVENT\nUID:daily@example.test\n"
            f"DTSTART{start}\nRRULE:FREQ=DAILY;COUNT=3\n"
            "SUMMARY:Original\nLOCATION:Old room\nEND:VEVENT\n"
        )
        moved_start = (
            f";VALUE=DATE:202608{new_day:02}" if all_day
            else f":202608{new_day:02}T120000Z"
        )
        moved_end = (
            f";VALUE=DATE:202608{new_day + 2:02}" if all_day
            else f":202608{new_day:02}T143000Z"
        )
        replacement = (
            "BEGIN:VEVENT\nUID:daily@example.test\n"
            f"RECURRENCE-ID{recurrence_id}\nDTSTART{moved_start}\nDTEND{moved_end}\n"
            "SUMMARY:Rescheduled\nLOCATION:New room\nEND:VEVENT\n"
        )
        blocks = replacement + master if replacement_first else master + replacement
        text = f"BEGIN:VCALENDAR\nVERSION:2.0\n{blocks}END:VCALENDAR\n"
        assert self._events_for_ics(cal, text, "2026-08-04", tz) == []
        moved = self._events_for_ics(cal, text, f"2026-08-{new_day:02}", tz)
        assert len(moved) == 1
        assert moved[0]["summary"] == "Rescheduled"
        assert moved[0]["location"] == "New room"
        assert moved[0]["all_day"] is all_day
        assert moved[0]["start"].astimezone(timezone.utc) == datetime(
            2026, 8, new_day, 0 if all_day else 12, tzinfo=timezone.utc,
        )
        assert moved[0]["end"].astimezone(timezone.utc) == (
            datetime(2026, 8, new_day + 2, tzinfo=timezone.utc) if all_day
            else datetime(2026, 8, new_day, 14, 30, tzinfo=timezone.utc)
        )
        for day in (3, 5):
            originals = [
                e for e in self._events_for_ics(cal, text, f"2026-08-{day:02}", tz)
                if e["summary"] == "Original"
            ]
            assert len(originals) == 1
        assert self._events_for_ics(cal, text, "2026-08-06", tz) == []

    def test_recurrence_id_moves_within_day(self, monkeypatch, tmp_path):
        """A same-day move appears once at the replacement's time and duration."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:daily@example.test
DTSTART:20260803T090000Z
DTEND:20260803T100000Z
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:Original
LOCATION:Old room
END:VEVENT
BEGIN:VEVENT
UID:daily@example.test
RECURRENCE-ID:20260804T090000Z
DTSTART:20260804T150000Z
DTEND:20260804T173000Z
SUMMARY:Rescheduled
LOCATION:New room
END:VEVENT
END:VCALENDAR
"""
        listed = self._events_for_ics(cal, text, "2026-08-04")
        assert len(listed) == 1
        assert listed[0]["start"] == datetime(2026, 8, 4, 15, tzinfo=timezone.utc)
        assert listed[0]["end"] == datetime(2026, 8, 4, 17, 30, tzinfo=timezone.utc)
        assert listed[0]["summary"] == "Rescheduled"
        assert listed[0]["location"] == "New room"

    def test_recurrence_id_leaves_other_uid(self, monkeypatch, tmp_path):
        """A replacement cannot suppress a different series at the same instant."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:first@example.test
DTSTART:20260803T090000Z
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:First
END:VEVENT
BEGIN:VEVENT
UID:second@example.test
DTSTART:20260803T090000Z
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:Second
END:VEVENT
BEGIN:VEVENT
UID:first@example.test
RECURRENCE-ID:20260804T090000Z
DTSTART:20260807T150000Z
SUMMARY:Moved first
END:VEVENT
END:VCALENDAR
"""
        listed = self._events_for_ics(cal, text, "2026-08-04")
        assert [event["summary"] for event in listed] == ["Second"]
        assert listed[0]["start"] == datetime(2026, 8, 4, 9, tzinfo=timezone.utc)

    def test_cancelled_recurrence_id_omits_occurrence(self, monkeypatch, tmp_path):
        """A cancelled override removes only its named occurrence from the series."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:daily@example.test
DTSTART:20260803T090000Z
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:Daily
END:VEVENT
BEGIN:VEVENT
UID:daily@example.test
RECURRENCE-ID:20260804T090000Z
DTSTART:20260804T150000Z
SUMMARY:Cancelled meeting
STATUS:CANCELLED
END:VEVENT
END:VCALENDAR
"""
        assert self._events_for_ics(cal, text, "2026-08-04") == []
        listed = self._events_for_ics(cal, text, "2026-08-05")
        assert [event["summary"] for event in listed] == ["Daily"]
        assert listed[0]["start"] == datetime(2026, 8, 5, 9, tzinfo=timezone.utc)

    def test_recurrence_id_without_master_is_ordinary_event(self, monkeypatch, tmp_path):
        """An unmatched RECURRENCE-ID retains its event at its own DTSTART."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:unrelated@example.test
DTSTART:20260803T090000Z
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:Unrelated
END:VEVENT
BEGIN:VEVENT
UID:missing@example.test
RECURRENCE-ID:20260804T090000Z
DTSTART:20260807T150000Z
DTEND:20260807T173000Z
SUMMARY:Standalone
LOCATION:Library
END:VEVENT
END:VCALENDAR
"""
        listed = self._events_for_ics(cal, text, "2026-08-07")
        assert len(listed) == 1
        assert listed[0]["summary"] == "Standalone"
        assert listed[0]["location"] == "Library"
        assert listed[0]["start"] == datetime(2026, 8, 7, 15, tzinfo=timezone.utc)
        assert listed[0]["end"] == datetime(2026, 8, 7, 17, 30, tzinfo=timezone.utc)
        unrelated = self._events_for_ics(cal, text, "2026-08-04")
        assert len(unrelated) == 1
        assert unrelated[0]["summary"] == "Unrelated"

    _EVENTS = {
        "holiday": "SUMMARY:Holiday\nDTSTART;VALUE=DATE:20260803\nDTEND;VALUE=DATE:20260808\n",
        "sailing": (
            "SUMMARY:Sailing\nDTSTART;VALUE=DATE:20260805\nDTEND;VALUE=DATE:20260806\n"
            "LOCATION:Harbour\nDESCRIPTION:Sailing lesson\n"
        ),
        "morning": "SUMMARY:Morning meeting\nDTSTART:20260805T093000Z\nDTEND:20260805T103000Z\n",
        "afternoon": "SUMMARY:Afternoon meeting\nDTSTART:20260805T150000Z\nDTEND:20260805T160000Z\n",
        "dinner": "SUMMARY:Dinner\nDTSTART:20260806T190000Z\nDTEND:20260806T210000Z\n",
        "overnight": "SUMMARY:Night shift\nDTSTART:20260804T233000Z\nDTEND:20260805T003000Z\n",
        "long-shift": "SUMMARY:Night shift\nDTSTART:20260804T230000Z\nDTEND:20260805T110000Z\n",
        "ended": "SUMMARY:Ended meeting\nDTSTART:20260805T090000Z\nDTEND:20260805T100000Z\n",
        "day-off": "SUMMARY:Day off\nDTSTART;VALUE=DATE:20260805\nDTEND;VALUE=DATE:20260806\n",
        "day-off-no-end": "SUMMARY:Day off\nDTSTART;VALUE=DATE:20260805\n",
        "lunch": "SUMMARY:Lunch\nDTSTART:20260807T120000Z\nDTEND:20260807T130000Z\n",
        "ongoing": "SUMMARY:Ongoing holiday\nDTSTART;VALUE=DATE:20260803\nDTEND;VALUE=DATE:20260809\n",
        "upcoming": "SUMMARY:Upcoming holiday\nDTSTART;VALUE=DATE:20260807\nDTEND;VALUE=DATE:20260809\n",
    }

    def _print_window(self, monkeypatch, tmp_path, capsys, names, args, now=None):
        cal = self._import(monkeypatch, tmp_path)
        fixed_now = now or datetime(2026, 8, 5, 10, tzinfo=ZoneInfo("UTC"))
        text = "BEGIN:VCALENDAR\nVERSION:2.0\n" + "".join(
            f"BEGIN:VEVENT\n{self._EVENTS[name]}END:VEVENT\n" for name in names
        ) + "END:VCALENDAR\n"

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now.astimezone(tz)

        # A fixed window lets relative commands use the same ICS dates.
        with (
            patch.object(sys, "argv", ["cal.py", *args]),
            patch.object(cal, "datetime", FixedDatetime),
            patch.object(cal, "load_config", return_value=[{"name": "P"}]),
            patch.object(cal, "fetch_calendar", return_value=text),
        ):
            assert cal.main() == 0
        return capsys.readouterr().out

    _WED = "Wednesday 05 August:\n"
    _HOLIDAY = "Wednesday 05 August:\n  [all day, to Fri 07] Holiday (P)\n"
    _SAILING = "  [all day] Sailing (P)\n    Location: Harbour\n"
    _AFTERNOON = "Next:\nWednesday 05 August:\n  [15:00-16:00] Afternoon meeting (P)\n"

    @pytest.mark.parametrize(("names", "args", "now", "expected"), [
        pytest.param(["holiday"], ["today"], None, _HOLIDAY, id="ongoing-today"),
        pytest.param(["holiday"], ["tomorrow"], datetime(2026, 8, 4, 10, tzinfo=timezone.utc), _HOLIDAY,
                     id="ongoing-tomorrow"),
        pytest.param(["holiday"], ["on", "2026-08-05"], datetime(2026, 8, 1, 10, tzinfo=timezone.utc), _HOLIDAY,
                     id="ongoing-on-date"),
        pytest.param(["holiday"], ["week"], None, _HOLIDAY, id="ongoing-week-once"),
        pytest.param(["overnight"], ["on", "2026-08-05"], None, _WED + "  [23:30-00:30] Night shift (P)\n",
                     id="overnight-second-day"),
        pytest.param(["day-off"], ["on", "2026-08-05"], None, _WED + "  [all day] Day off (P)\n",
                     id="single-all-day"),
        pytest.param(["day-off-no-end"], ["on", "2026-08-05"], None, _WED + "  [all day] Day off (P)\n",
                     id="single-all-day-default-end"),
        pytest.param(["lunch"], ["week"], None, "Friday 07 August:\n  [12:00-13:00] Lunch (P)\n",
                     id="week-own-start-day"),
        pytest.param(["ongoing", "upcoming"], ["next"], None, (
            "Now:\n" + _WED + "  [all day, to Sat 08] Ongoing holiday (P)\n"
            "Next:\nFriday 07 August:\n  [all day, to Sat 08] Upcoming holiday (P)\n"
        ), id="next-last-day"),
        pytest.param(["holiday", "sailing", "dinner"], ["next"], None, (
            "Now:\n" + _HOLIDAY + _SAILING + "Next:\nThursday 06 August:\n  [19:00-21:00] Dinner (P)\n"
        ), id="next-sailing-and-dinner"),
        pytest.param(["holiday", "sailing"], ["next"], None, "Now:\n" + _HOLIDAY + _SAILING,
                     id="next-sailing-only"),
        pytest.param(["morning", "afternoon"], ["next"], None,
                     "Now:\n" + _WED + "  [09:30-10:30] Morning meeting (P)\n" + _AFTERNOON,
                     id="next-running-and-later-meeting"),
        pytest.param(["afternoon"], ["next"], None, _AFTERNOON, id="next-later-meeting-only"),
        pytest.param(["holiday"], ["next"], None, "Now:\n" + _HOLIDAY, id="next-earlier-all-day-start"),
        pytest.param([], ["next"], None, "No upcoming events.\n", id="next-empty"),
        pytest.param(["morning", "afternoon", "long-shift", "ended"], ["next"], None, (
            "Now:\n" + _WED + "  [23:00-11:00] Night shift (P)\n  [09:30-10:30] Morning meeting (P)\n"
            + _AFTERNOON
        ), id="next-running-overnight-and-ended"),
    ])
    def test_printed_window(self, monkeypatch, tmp_path, capsys, names, args, now, expected):
        """Each event appears once, under its own or the requested day, with its own times;
        Now and Next omit empty parts and ended events."""
        assert self._print_window(monkeypatch, tmp_path, capsys, names, args, now) == expected

    @pytest.mark.parametrize(("names", "args", "now", "expected"), [
        pytest.param(["holiday"], ["on", "2026-08-05", "--json"], None, [_RECORDS["holiday"]],
                     id="window-keeps-original-dates"),
        pytest.param([], ["next", "--json"], None, {"now": [], "next": None}, id="next-empty"),
        pytest.param(["holiday", "sailing"], ["next", "--json"], None,
                     {"now": [_RECORDS["holiday"], _RECORDS["sailing"]], "next": None}, id="next-none"),
        pytest.param(["holiday", "sailing", "dinner"], ["next", "--json"], None,
                     {"now": [_RECORDS["holiday"], _RECORDS["sailing"]], "next": _RECORDS["dinner"]},
                     id="next-dinner"),
        pytest.param(["sailing", "morning"], ["next", "--json"], datetime(2026, 8, 5, tzinfo=timezone.utc),
                     {"now": [_RECORDS["sailing"]], "next": _RECORDS["morning"]}, id="all-day-starting-now"),
        pytest.param(["sailing", "morning"], ["next", "--json"], datetime(2026, 8, 5, 9, 30, tzinfo=timezone.utc),
                     {"now": [_RECORDS["sailing"], _RECORDS["morning"]], "next": None}, id="timed-starting-now"),
    ])
    def test_json_window(self, monkeypatch, tmp_path, capsys, names, args, now, expected):
        """JSON keeps each occurrence's full original fields; an event starting now is only in Now."""
        assert json.loads(self._print_window(monkeypatch, tmp_path, capsys, names, args, now)) == expected

    @pytest.mark.parametrize(("start", "rule", "day", "present"), [
        pytest.param("20230101", "FREQ=DAILY", "2026-11-19", True, id="daily"),
        pytest.param("20230101", "FREQ=DAILY;INTERVAL=3", "2026-11-19", False, id="interval-off-day"),
        pytest.param("20230101", "FREQ=DAILY;INTERVAL=3", "2026-11-20", True, id="interval-on-day"),
        pytest.param("20230101", "FREQ=DAILY;COUNT=1419", "2026-11-19", True, id="count-last-occurrence"),
        pytest.param("20230101", "FREQ=DAILY;COUNT=1419", "2026-11-20", False, id="count-does-not-extend"),
        pytest.param("20230101", "FREQ=DAILY;UNTIL=20261119T090000Z", "2026-11-19", True, id="until-inclusive"),
        pytest.param("20230101", "FREQ=DAILY;UNTIL=20261119T085959Z", "2026-11-19", False,
                     id="until-before-occurrence"),
        pytest.param("20230101", "FREQ=DAILY;UNTIL=20261118", "2026-11-19", False, id="until-date-exhausted"),
        pytest.param("20000106", "FREQ=WEEKLY", "2026-11-19", True, id="weekly-no-by"),
        pytest.param("19000119", "FREQ=MONTHLY", "2026-11-19", True, id="monthly-no-by"),
        pytest.param("19000120", "FREQ=MONTHLY;BYMONTHDAY=-12", "2026-11-19", True, id="monthly-negative-day"),
        pytest.param("10001119", "FREQ=YEARLY", "2026-11-19", True, id="yearly-no-by"),
        pytest.param("10000119", "FREQ=YEARLY;BYMONTH=11", "2026-11-19", True, id="yearly-bymonth"),
        pytest.param("20250101", "FREQ=DAILY;INTERVAL=3;COUNT=230", "2026-11-19", True, id="interval-count-last"),
        pytest.param("20250101", "FREQ=DAILY;INTERVAL=3;COUNT=229", "2026-11-19", False, id="interval-count-exhausted"),
        pytest.param("20250101", "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH;COUNT=99", "2026-11-19", True,
                     id="partial-first-week-count-last"),
        pytest.param("20250101", "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH;COUNT=98", "2026-11-19", False,
                     id="partial-first-week-count-exhausted"),
    ])
    def test_long_running_rrule(self, monkeypatch, tmp_path, start, rule, day, present):
        """Series age never hides an occurrence, and rule limits stay anchored to DTSTART."""
        cal = self._import(monkeypatch, tmp_path)
        text = (
            "BEGIN:VEVENT\nSUMMARY:Recurring\n"
            f"DTSTART;TZID=Europe/London:{start}T090000\nRRULE:{rule}\nEND:VEVENT\n"
        )
        events = self._events_for_ics(cal, text, day, "Europe/London")
        expected = [f"{day}T09:00:00+00:00"] if present else []
        assert [event["start"].isoformat() for event in events] == expected

    def test_long_running_rrule_exceptions(self, monkeypatch, tmp_path):
        """Exceptions remove only their named starts and never extend COUNT in an old series."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:daily@example.test
SUMMARY:Daily
DTSTART;TZID=Europe/London:20230101T090000
RRULE:FREQ=DAILY;COUNT=1420
EXDATE:20261119T090000Z
END:VEVENT
BEGIN:VEVENT
UID:daily@example.test
SUMMARY:Moved
RECURRENCE-ID:20261120T090000Z
DTSTART;TZID=Europe/London:20261121T110000
END:VEVENT
END:VCALENDAR
"""
        listed = {
            day: self._events_for_ics(cal, text, f"2026-11-{day}", "Europe/London")
            for day in (18, 19, 20, 21, 22)
        }
        assert [event["summary"] for event in listed[18]] == ["Daily"]
        assert listed[19] == []
        assert listed[20] == []
        assert [event["summary"] for event in listed[21]] == ["Moved"]
        assert listed[21][0]["start"].isoformat() == "2026-11-21T11:00:00+00:00"
        assert listed[22] == []

    _LONDON = ZoneInfo("Europe/London")
    _DAY = datetime(2026, 11, 19, tzinfo=_LONDON)

    def _expand(self, monkeypatch, tmp_path, vevent, start=_DAY, end=_DAY + timedelta(days=1), *, max_steps=32):
        """Expand one London VEVENT, failing past max_steps period steps or at the window's end."""
        cal = self._import(monkeypatch, tmp_path)
        event = cal.parse_ics(vevent, self._LONDON)[0]
        advance = cal._advance
        steps = 0

        def counted_advance(current, freq, interval):
            nonlocal steps
            steps += 1
            assert steps <= max_steps, "Expansion exceeded the expected period steps"
            assert cal._as_dt(current, self._LONDON) < end
            return advance(current, freq, interval)

        with patch.object(cal, "_advance", side_effect=counted_advance):
            occurrences = cal.expand_event(event, start, end, self._LONDON)
        return [occ["start"].isoformat() for occ in occurrences], steps

    @pytest.mark.parametrize(("start", "rule", "skipped"), [
        pytest.param("00010118", "FREQ=MONTHLY;BYDAY=3TH;COUNT=999999", True,
                     id="ancient-monthly-count"),
        pytest.param("19500119", "FREQ=MONTHLY;BYDAY=3TH;COUNT=999", False,
                     id="monthly-922-periods"),
        pytest.param("00011115", "FREQ=YEARLY;BYMONTH=11;BYDAY=3TH;COUNT=999999", True,
                     id="ancient-yearly-count"),
        pytest.param("19501116", "FREQ=YEARLY;BYMONTH=11;BYDAY=3TH;COUNT=999", False,
                     id="yearly-76-periods"),
        pytest.param("00010118", "FREQ=MONTHLY;BYDAY=3TH", False,
                     id="ancient-monthly-no-count"),
        pytest.param("19430715", "FREQ=MONTHLY;BYDAY=3TH;COUNT=999999", False,
                     id="monthly-exactly-1000-periods"),
        pytest.param("19430617", "FREQ=MONTHLY;BYDAY=3TH;COUNT=999999", True,
                     id="monthly-1001-periods"),
        pytest.param("10260101", "FREQ=YEARLY;BYMONTH=11;BYDAY=3TH;COUNT=999999", False,
                     id="yearly-exactly-1000-periods"),
        pytest.param("10250101", "FREQ=YEARLY;BYMONTH=11;BYDAY=3TH;COUNT=999999", True,
                     id="yearly-1001-periods"),
    ])
    def test_counted_calendar_rrule_history_limit(
        self, monkeypatch, tmp_path, capsys, start, rule, skipped,
    ):
        """Only COUNT walks beyond 1000 periods before the requested period skip the event."""
        starts, steps = self._expand(monkeypatch, tmp_path, (
            "BEGIN:VEVENT\nSUMMARY:Counted meeting\n"
            f"DTSTART;TZID=Europe/London:{start}T090000\nRRULE:{rule}\nEND:VEVENT\n"
        ), max_steps=1001)
        assert starts == ([] if skipped else ["2026-11-19T09:00:00+00:00"])
        warning = capsys.readouterr().err
        if skipped:
            assert steps <= 1000
            assert len(warning.splitlines()) == 1
            assert rule in warning and "Counted meeting" in warning and "skipping" in warning
        else:
            assert warning == ""

    def test_count_history_limit_discards_overlapping_history(self, monkeypatch, tmp_path, capsys):
        """Skipping an event discards all of its occurrences, including overlapping history."""
        starts, steps = self._expand(monkeypatch, tmp_path, (
            "BEGIN:VEVENT\nSUMMARY:Long meeting\nDTSTART;TZID=Europe/London:19430617T090000\n"
            "DTEND;TZID=Europe/London:29991231T090000\n"
            "RRULE:FREQ=MONTHLY;BYDAY=3TH;COUNT=999999\nEND:VEVENT\n"
        ), max_steps=1000)
        assert starts == []
        assert steps <= 1000
        assert "skipping" in capsys.readouterr().err

    def test_count_history_limit_leaves_requested_window_unrestricted(self, monkeypatch, tmp_path, capsys):
        """The history limit never truncates occurrences inside the requested window."""
        starts, _ = self._expand(monkeypatch, tmp_path, (
            "BEGIN:VEVENT\nDTSTART;TZID=Europe/London:20000101T090000\n"
            "RRULE:FREQ=MONTHLY;BYMONTHDAY=1;COUNT=1002\nEND:VEVENT\n"
        ), datetime(2000, 1, 1, tzinfo=self._LONDON), datetime(2083, 7, 1, tzinfo=self._LONDON), max_steps=1002)
        assert len(starts) == 1002
        assert starts[0] == "2000-01-01T09:00:00+00:00"
        assert starts[-1] == "2083-06-01T09:00:00+01:00"
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(("rule", "recent_rule", "present"), [
        pytest.param("FREQ=DAILY", "FREQ=DAILY", True, id="daily"),
        pytest.param("FREQ=DAILY;COUNT=999999999", "FREQ=DAILY;COUNT=999260748", True,
                     id="daily-large-count"),
        pytest.param("FREQ=DAILY;COUNT=739939", "FREQ=DAILY;COUNT=688", True,
                     id="daily-count-last"),
        pytest.param("FREQ=DAILY;COUNT=739938", "FREQ=DAILY;COUNT=687", False,
                     id="daily-count-exhausted"),
        pytest.param("FREQ=DAILY;INTERVAL=3", "FREQ=DAILY;INTERVAL=3", True,
                     id="daily-interval"),
        pytest.param("FREQ=WEEKLY;BYDAY=MO,TH", "FREQ=WEEKLY;BYDAY=MO,TH", True,
                     id="weekly"),
        pytest.param("FREQ=WEEKLY;BYDAY=MO,TH;COUNT=211412",
                     "FREQ=WEEKLY;BYDAY=MO,TH;COUNT=197", True, id="weekly-count-last"),
        pytest.param("FREQ=WEEKLY;BYDAY=MO,TH;COUNT=211411",
                     "FREQ=WEEKLY;BYDAY=MO,TH;COUNT=196", False, id="weekly-count-exhausted"),
    ])
    def test_rrule_steps_independent_of_series_age(
        self, monkeypatch, tmp_path, rule, recent_rule, present,
    ):
        """Equivalent overlap windows take the same steps regardless of series age or COUNT."""
        results = [
            self._expand(monkeypatch, tmp_path, (
                f"BEGIN:VEVENT\nDTSTART;TZID=Europe/London:{start}T090000\nRRULE:{selected}\nEND:VEVENT\n"
            ))
            for start, selected in (("00010101", rule), ("20250101", recent_rule))
        ]
        expected = ["2026-11-19T09:00:00+00:00"] if present else []
        assert results[0] == (expected, results[1][1])
        assert results[1][0] == expected

    @pytest.mark.parametrize("rule", [
        "FREQ=MONTHLY;BYMONTHDAY=19", "FREQ=MONTHLY;BYDAY=3TH",
        "FREQ=MONTHLY;BYDAY=TH;BYSETPOS=3",
        "FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=19", "FREQ=YEARLY;BYMONTH=11;BYDAY=3TH",
        "FREQ=YEARLY;BYMONTH=11;BYDAY=TH;BYSETPOS=3",
    ])
    def test_uncounted_calendar_rrule_skips_history(self, monkeypatch, tmp_path, rule):
        """Calendar periods without COUNT jump to the overlap window even from year one."""
        starts, steps = self._expand(monkeypatch, tmp_path, (
            f"BEGIN:VEVENT\nDTSTART;TZID=Europe/London:00010101T090000\nRRULE:{rule}\nEND:VEVENT\n"
        ))
        assert starts == ["2026-11-19T09:00:00+00:00"]
        assert steps <= 3

    def test_rrule_steps_stop_at_window_end(self, monkeypatch, tmp_path):
        """Long durations retain overlapping starts without expanding periods after the window."""
        results = [
            self._expand(monkeypatch, tmp_path, (
                "BEGIN:VEVENT\nDTSTART;TZID=Europe/London:20261101T090000\n"
                f"DTEND;TZID=Europe/London:{end}T090000\nRRULE:FREQ=DAILY\nEND:VEVENT\n"
            ))
            for end in ("29991231", "20261231")
        ]
        expected = [f"2026-11-{day:02}T09:00:00+00:00" for day in range(1, 20)]
        assert results[0] == (expected, results[1][1])
        assert results[1][0] == expected

    @pytest.mark.parametrize(("start", "end", "expected"), [
        (";TZID=Europe/London:20250101T090000", ";TZID=Europe/London:20250103T090000",
         ["2026-11-17T09:00:00+00:00", "2026-11-18T09:00:00+00:00",
          "2026-11-19T09:00:00+00:00"]),
        (";VALUE=DATE:20250101", ";VALUE=DATE:20250103",
         ["2026-11-18T00:00:00+00:00", "2026-11-19T00:00:00+00:00"]),
    ])
    def test_rrule_skip_retains_overlapping_starts(
        self, monkeypatch, tmp_path, start, end, expected,
    ):
        """Skipping history retains earlier overlapping starts and excludes ends at the boundary."""
        starts, _ = self._expand(monkeypatch, tmp_path, (
            f"BEGIN:VEVENT\nDTSTART{start}\nDTEND{end}\nRRULE:FREQ=DAILY\nEND:VEVENT\n"
        ))
        assert starts == expected

    @pytest.mark.parametrize(("rule", "start", "end", "expected"), [
        pytest.param("FREQ=MONTHLY;BYDAY=2TU", "20261110", "2027-02-01",
                     ["2026-11-10", "2026-12-08", "2027-01-12"], id="second-tuesday"),
        pytest.param("FREQ=MONTHLY;BYDAY=TU;BYSETPOS=2", "20261110", "2027-02-01",
                     ["2026-11-10", "2026-12-08", "2027-01-12"], id="second-tuesday-setpos"),
        pytest.param("FREQ=MONTHLY;BYDAY=-1FR", "20261127", "2027-01-01",
                     ["2026-11-27", "2026-12-25"], id="last-friday"),
        pytest.param("FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1",
                     "20261130", "2027-03-01",
                     ["2026-11-30", "2026-12-31", "2027-01-29", "2027-02-26"],
                     id="last-weekday"),
        pytest.param("FREQ=MONTHLY;BYDAY=5TU", "20261229", "2027-04-01",
                     ["2026-12-29", "2027-03-30"], id="missing-fifth-tuesday"),
        pytest.param("FREQ=MONTHLY;BYDAY=TU;BYSETPOS=5", "20261229", "2027-04-01",
                     ["2026-12-29", "2027-03-30"], id="setpos-out-of-range"),
        pytest.param("FREQ=MONTHLY;BYDAY=TU;BYSETPOS=-5", "20261201", "2027-04-01",
                     ["2026-12-01", "2027-03-02"], id="negative-setpos-out-of-range"),
        pytest.param("FREQ=MONTHLY;BYMONTHDAY=-1", "20261130", "2027-03-01",
                     ["2026-11-30", "2026-12-31", "2027-01-31", "2027-02-28"],
                     id="last-day"),
        pytest.param("FREQ=MONTHLY;BYMONTHDAY=31", "20270131", "2027-06-01",
                     ["2027-01-31", "2027-03-31", "2027-05-31"], id="missing-day-31"),
        pytest.param("FREQ=MONTHLY;BYMONTHDAY=15,2,2", "20261102", "2027-02-01",
                     ["2026-11-02", "2026-11-15", "2026-12-02", "2026-12-15",
                      "2027-01-02", "2027-01-15"], id="multiple-month-days"),
        pytest.param("FREQ=MONTHLY;BYMONTHDAY=-31", "20270101", "2027-06-01",
                     ["2027-01-01", "2027-03-01", "2027-05-01"],
                     id="missing-negative-month-day"),
        pytest.param("FREQ=MONTHLY;BYDAY=-1SU,1SU,1SU", "20261129", "2027-02-01",
                     ["2026-11-29", "2026-12-06", "2026-12-27", "2027-01-03", "2027-01-31"],
                     id="ordinal-list-no-start-before-dtstart"),
        pytest.param("FREQ=MONTHLY;BYDAY=SU;BYSETPOS=-1,1,1", "20261129", "2027-02-01",
                     ["2026-11-29", "2026-12-06", "2026-12-27", "2027-01-03", "2027-01-31"],
                     id="setpos-list-no-start-before-dtstart"),
        pytest.param("FREQ=YEARLY;BYMONTH=6", "20260613", "2028-01-01",
                     ["2026-06-13", "2027-06-13"], id="yearly-bymonth-alone"),
        pytest.param("FREQ=YEARLY;BYMONTH=1,2,3", "20260131", "2027-02-01",
                     ["2026-01-31", "2026-03-31", "2027-01-31"],
                     id="yearly-bymonth-missing-day-31"),
        pytest.param("FREQ=YEARLY;BYMONTH=11;BYDAY=4TH", "20261126", "2028-01-01",
                     ["2026-11-26", "2027-11-25"], id="yearly-fourth-thursday"),
        pytest.param("FREQ=YEARLY;BYMONTH=9;BYMONTHDAY=-1", "20260930", "2028-01-01",
                     ["2026-09-30", "2027-09-30"], id="yearly-last-month-day"),
        pytest.param("FREQ=YEARLY;BYMONTH=12,11,11;BYDAY=2TU", "20261110", "2028-01-01",
                     ["2026-11-10", "2026-12-08", "2027-11-09", "2027-12-14"],
                     id="yearly-multiple-months"),
        pytest.param("FREQ=YEARLY;BYMONTH=11,12;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1",
                     "20261231", "2028-01-01",
                     ["2026-12-31", "2027-12-31"], id="yearly-setpos-whole-year"),
        pytest.param("FREQ=YEARLY;BYMONTH=11,12;BYDAY=TU;BYSETPOS=1,-1",
                     "20261103", "2028-01-01",
                     ["2026-11-03", "2026-12-29", "2027-11-02", "2027-12-28"],
                     id="yearly-first-and-last-tuesday"),
        pytest.param("FREQ=YEARLY;BYMONTH=12,11,11;BYDAY=TU;BYSETPOS=-1,1,1",
                     "20261103", "2028-01-01",
                     ["2026-11-03", "2026-12-29", "2027-11-02", "2027-12-28"],
                     id="yearly-setpos-date-order"),
        pytest.param("FREQ=YEARLY;BYMONTH=11;BYDAY=TH;BYSETPOS=4",
                     "20261126", "2028-01-01", ["2026-11-26", "2027-11-25"],
                     id="yearly-single-month-setpos"),
        pytest.param("FREQ=YEARLY;BYMONTH=11,12;BYDAY=TU;BYSETPOS=6",
                     "20261208", "2028-01-01", ["2026-12-08", "2027-12-07"],
                     id="yearly-position-beyond-one-month"),
        pytest.param("FREQ=YEARLY;BYMONTH=2,9;BYMONTHDAY=-1", "20260930", "2028-01-01",
                     ["2026-09-30", "2027-02-28", "2027-09-30"],
                     id="yearly-no-month-before-dtstart"),
        pytest.param("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29", "20240229", "2033-01-01",
                     ["2024-02-29", "2028-02-29", "2032-02-29"], id="yearly-leap-day"),
        pytest.param("FREQ=DAILY", "20261110", "2026-11-13",
                     ["2026-11-10", "2026-11-11", "2026-11-12"], id="daily-no-by"),
        pytest.param("FREQ=WEEKLY", "20261110", "2026-11-25",
                     ["2026-11-10", "2026-11-17", "2026-11-24"], id="weekly-no-by"),
        pytest.param("FREQ=MONTHLY", "20270131", "2027-06-01",
                     ["2027-01-31", "2027-03-31", "2027-05-31"], id="monthly-no-by"),
        pytest.param("FREQ=YEARLY", "20240229", "2033-01-01",
                     ["2024-02-29", "2028-02-29", "2032-02-29"], id="yearly-no-by"),
    ])
    @pytest.mark.parametrize("all_day", [False, True], ids=["timed", "all-day"])
    def test_supported_rrule_dates(
        self, monkeypatch, tmp_path, capsys, rule, start, end, expected, all_day,
    ):
        """Supported rules yield calendar dates in order, without duplicates or invalid days."""
        cal = self._import(monkeypatch, tmp_path)
        tz = ZoneInfo("Europe/London")
        dtstart = f";VALUE=DATE:{start}" if all_day else f";TZID=Europe/London:{start}T090000"
        text = f"BEGIN:VEVENT\nSUMMARY:Recurring\nDTSTART{dtstart}\nRRULE:{rule}\nEND:VEVENT\n"
        event = cal.parse_ics(text, tz)[0]
        window_start = datetime(int(start[:4]), 1, 1, tzinfo=tz)
        window_end = datetime.fromisoformat(end).replace(tzinfo=tz)
        occurrences = cal.expand_event(event, window_start, window_end, tz)
        assert [occ["start"].date().isoformat() for occ in occurrences] == expected
        assert all(occ["start"].hour == (0 if all_day else 9) for occ in occurrences)
        assert all(occ["start"].tzinfo == tz and occ["all_day"] is all_day for occ in occurrences)
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(("rule", "start", "window_start", "end", "expected"), [
        pytest.param("FREQ=MONTHLY;INTERVAL=2;BYDAY=2TU", "20261110", "2026-11-01", "2027-02-01",
                     ["2026-11-10", "2027-01-12"], id="month-interval"),
        pytest.param("FREQ=MONTHLY;COUNT=2;BYDAY=2TU", "20261110", "2026-11-01", "2027-02-01",
                     ["2026-11-10", "2026-12-08"], id="month-count"),
        pytest.param("FREQ=MONTHLY;COUNT=2;BYDAY=2TU", "20261110", "2026-12-01", "2027-02-01",
                     ["2026-12-08"], id="count-from-dtstart-before-window"),
        pytest.param("FREQ=MONTHLY;UNTIL=20261208T090000Z;BYDAY=TU;BYSETPOS=2",
                     "20261110", "2026-11-01", "2027-02-01",
                     ["2026-11-10", "2026-12-08"], id="until-inclusive"),
        pytest.param("FREQ=MONTHLY;UNTIL=20261208T085959Z;BYDAY=2TU",
                     "20261110", "2026-11-01", "2027-02-01", ["2026-11-10"],
                     id="until-before-occurrence"),
        pytest.param("FREQ=MONTHLY;UNTIL=20261208;BYMONTHDAY=8",
                     "20261108", "2026-11-01", "2027-02-01",
                     ["2026-11-08", "2026-12-08"], id="until-date"),
        pytest.param("FREQ=MONTHLY;COUNT=2;BYDAY=5TU", "20261229", "2026-12-01", "2027-05-01",
                     ["2026-12-29", "2027-03-30"], id="empty-month-does-not-count"),
        pytest.param("FREQ=MONTHLY;INTERVAL=2;COUNT=3;BYMONTHDAY=31",
                     "20261231", "2026-12-01", "2027-10-01",
                     ["2026-12-31", "2027-08-31"], id="empty-month-keeps-interval-anchor"),
        pytest.param("FREQ=YEARLY;INTERVAL=2;BYMONTH=9;BYMONTHDAY=-1",
                     "20260930", "2026-01-01", "2030-01-01",
                     ["2026-09-30", "2028-09-30"], id="year-interval"),
        pytest.param("FREQ=YEARLY;COUNT=3;BYMONTH=11,12;BYDAY=2TU",
                     "20261110", "2026-01-01", "2029-01-01",
                     ["2026-11-10", "2026-12-08", "2027-11-09"], id="year-count-occurrences"),
        pytest.param("FREQ=YEARLY;UNTIL=20271130T090000Z;BYMONTH=11,12;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1",
                     "20261231", "2026-01-01", "2029-01-01",
                     ["2026-12-31"], id="year-until-before-selected-day"),
        pytest.param("FREQ=YEARLY;UNTIL=20271231T090000Z;BYMONTH=11,12;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1",
                     "20261231", "2026-01-01", "2029-01-01",
                     ["2026-12-31", "2027-12-31"], id="year-setpos-until-inclusive"),
        pytest.param("FREQ=YEARLY;COUNT=3;BYMONTH=11,12;BYDAY=TU;BYSETPOS=1,-1",
                     "20261103", "2026-01-01", "2029-01-01",
                     ["2026-11-03", "2026-12-29", "2027-11-02"], id="year-setpos-count"),
        pytest.param("FREQ=YEARLY;BYMONTH=11,12;BYDAY=TU;BYSETPOS=1,-1;COUNT=2",
                     "20261229", "2026-01-01", "2029-01-01",
                     ["2026-12-29", "2027-11-02"], id="year-setpos-before-dtstart-filter"),
        pytest.param("FREQ=MONTHLY;INTERVAL=2;COUNT=10;BYDAY=1SU,-1SU",
                     "19970907", "1997-09-01", "1998-07-01",
                     ["1997-09-07", "1997-09-28", "1997-11-02", "1997-11-30", "1998-01-04",
                      "1998-01-25", "1998-03-01", "1998-03-29", "1998-05-03", "1998-05-31"],
                     id="rfc-5545-first-and-last-sunday"),
        pytest.param("FREQ=MONTHLY;BYMONTHDAY=15,30;COUNT=5",
                     "20070115", "2007-01-01", "2007-05-01",
                     ["2007-01-15", "2007-01-30", "2007-02-15", "2007-03-15", "2007-03-30"],
                     id="rfc-5545-invalid-date"),
        pytest.param("FREQ=YEARLY;COUNT=10;BYMONTH=6,7", "19970610", "1997-01-01", "2003-01-01",
                     [f"{year}-{month}-10" for year in range(1997, 2002) for month in ("06", "07")],
                     id="rfc-5545-yearly-bymonth-count"),
    ])
    def test_rrule_limits_and_intervals(
        self, monkeypatch, tmp_path, rule, start, window_start, end, expected,
    ):
        """Intervals stay anchored to DTSTART and limits count occurrences before filtering."""
        starts, _ = self._expand(
            monkeypatch, tmp_path,
            f"BEGIN:VEVENT\nDTSTART;TZID=Europe/London:{start}T090000\nRRULE:{rule}\nEND:VEVENT\n",
            datetime.fromisoformat(window_start).replace(tzinfo=self._LONDON),
            datetime.fromisoformat(end).replace(tzinfo=self._LONDON), max_steps=1000,
        )
        assert [start[:10] for start in starts] == expected

    def test_monthly_setpos_keeps_local_time_across_clock_change(self, monkeypatch, tmp_path):
        """A monthly wall-clock time keeps its timezone while its UTC offset changes."""
        cal = self._import(monkeypatch, tmp_path)
        tz = ZoneInfo("America/New_York")
        text = (
            "BEGIN:VEVENT\nDTSTART;TZID=America/New_York:19970904T090000\n"
            "RRULE:FREQ=MONTHLY;COUNT=3;BYDAY=TU,WE,TH;BYSETPOS=3\nEND:VEVENT\n"
        )
        event = cal.parse_ics(text, tz)[0]
        occurrences = cal.expand_event(
            event, datetime(1997, 9, 1, tzinfo=tz), datetime(1997, 12, 1, tzinfo=tz), tz,
        )
        assert [occ["start"].isoformat() for occ in occurrences] == [
            "1997-09-04T09:00:00-04:00", "1997-10-07T09:00:00-04:00", "1997-11-06T09:00:00-05:00",
        ]
        assert all(occ["start"].tzinfo == tz for occ in occurrences)

    def test_timed_recurrence_keeps_elapsed_duration_across_clock_change(
        self, monkeypatch, tmp_path,
    ):
        """Timed occurrences keep their elapsed duration and show real local end times."""
        cal = self._import(monkeypatch, tmp_path)
        tz = ZoneInfo("America/New_York")
        text = (
            "BEGIN:VEVENT\nDTSTART;TZID=America/New_York:20260307T013000\n"
            "DTEND;TZID=America/New_York:20260307T023000\n"
            "RRULE:FREQ=DAILY;COUNT=2\nEND:VEVENT\n"
        )
        event = cal.parse_ics(text, tz)[0]
        occurrences = cal.expand_event(
            event, datetime(2026, 3, 7, tzinfo=tz), datetime(2026, 3, 9, tzinfo=tz), tz,
        )
        assert [(occ["start"].isoformat(), occ["end"].isoformat()) for occ in occurrences] == [
            ("2026-03-07T01:30:00-05:00", "2026-03-07T02:30:00-05:00"),
            ("2026-03-08T01:30:00-05:00", "2026-03-08T03:30:00-04:00"),
        ]

    def test_monthly_timed_exdate_and_recurrence_id(self, monkeypatch, tmp_path):
        """Timed monthly exceptions match instants after a clock change without extending COUNT."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:monthly@example.test
SUMMARY:Monthly
DTSTART;TZID=Europe/London:20270209T090000
RRULE:FREQ=MONTHLY;BYDAY=2TU;COUNT=4
EXDATE:20270413T080000Z
END:VEVENT
BEGIN:VEVENT
UID:monthly@example.test
RECURRENCE-ID:20270511T080000Z
DTSTART;TZID=Europe/London:20270512T110000
DTEND;TZID=Europe/London:20270512T113000
SUMMARY:Moved
END:VEVENT
END:VCALENDAR
"""
        listed = {
            day: self._events_for_ics(cal, text, day, "Europe/London")
            for day in ("2027-02-09", "2027-03-09", "2027-04-13", "2027-05-11",
                        "2027-05-12", "2027-06-08")
        }
        assert [len(events) for events in listed.values()] == [1, 1, 0, 0, 1, 0]
        moved = listed["2027-05-12"][0]
        assert moved["summary"] == "Moved"
        assert moved["start"].isoformat() == "2027-05-12T11:00:00+01:00"
        assert moved["end"].isoformat() == "2027-05-12T11:30:00+01:00"

    @pytest.mark.parametrize("rule", [
        "FREQ=DAILY", "FREQ=WEEKLY;BYDAY=MO", "FREQ=MONTHLY;BYDAY=2TU",
        "FREQ=YEARLY;BYMONTH=11;BYDAY=4TH",
    ])
    def test_wkst_accepted_without_effect(self, monkeypatch, tmp_path, capsys, rule):
        """WKST is accepted for every supported frequency without changing its dates."""
        cal = self._import(monkeypatch, tmp_path)
        tz = ZoneInfo("UTC")
        results = []
        for suffix in ("", ";WKST=SU"):
            text = (
                "BEGIN:VEVENT\nSUMMARY:Recurring\nDTSTART:20261102T090000Z\n"
                f"RRULE:{rule};COUNT=4{suffix}\nEND:VEVENT\n"
            )
            event = cal.parse_ics(text, tz)[0]
            results.append(cal.expand_event(
                event, datetime(2026, 11, 1, tzinfo=tz), datetime(2030, 1, 1, tzinfo=tz), tz,
            ))
        assert len(results[0]) == 4
        assert results[0] == results[1]
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("rule", [
        "FREQ=HOURLY", "FREQ=MONTHLY;BYDAY=2TU;BYHOUR=9", "FREQ=DAILY;BYDAY=MO",
        "BYHOUR=9;BYDAY=2TU;FREQ=MONTHLY",
        "FREQ=MONTHLY;BYDAY=2TU;INTERVAL=0", "FREQ=MONTHLY;BYDAY=2TU;INTERVAL=x",
        "FREQ=MONTHLY;BYDAY=2TU;COUNT=0", "FREQ=MONTHLY;BYDAY=2TU;COUNT=x",
        "FREQ=MONTHLY;BYDAY=2TU;UNTIL=x",
        "FREQ=MONTHLY;BYDAY=1MO,TU", "FREQ=MONTHLY;BYDAY=TU",
        "FREQ=YEARLY;BYDAY=2TU", "FREQ=WEEKLY;BYDAY=2TU", "FREQ=WEEKLY;BYMONTHDAY=5",
        "FREQ=MONTHLY;BYDAY=2TU;BYSETPOS=2", "FREQ=MONTHLY;BYMONTHDAY=5;BYDAY=1MO",
        "FREQ=MONTHLY;BYMONTH=6;BYDAY=2TU", "FREQ=YEARLY;BYMONTH=6;BYDAY=TU",
        "FREQ=YEARLY;BYMONTH=6;BYDAY=2TU;BYMONTHDAY=9", "FREQ=DAILY;X-UNKNOWN=1",
        "FREQ=MONTHLY;BYMONTHDAY=0", "FREQ=MONTHLY;BYMONTHDAY=32",
        "FREQ=MONTHLY;BYDAY=0TU", "FREQ=MONTHLY;BYDAY=54TU", "FREQ=MONTHLY;BYDAY=2XX",
        "FREQ=MONTHLY;BYDAY=TU;BYSETPOS=0", "FREQ=MONTHLY;BYDAY=TU;BYSETPOS=367",
        "FREQ=YEARLY;BYMONTH=13;BYMONTHDAY=1", "FREQ=MONTHLY;BYMONTHDAY=last",
        "FREQ=WEEKLY;BYDAY=MO,XX", "FREQ=MONTHLY;BYDAY=", "FREQ=MONTHLY;BYMONTHDAY=",
    ])
    def test_unsupported_rrule_skipped(self, monkeypatch, tmp_path, capsys, rule):
        """Unsupported parts, combinations and values skip the event with an identifying warning."""
        cal = self._import(monkeypatch, tmp_path)
        text = (
            "BEGIN:VEVENT\nSUMMARY:Odd\n"
            "DTSTART:20260805T070000Z\n"
            f"RRULE:{rule}\n"
            "END:VEVENT\n"
        )
        event = cal.parse_ics(text, ZoneInfo("UTC"))[0]
        occ = cal.expand_event(
            event, *self._window("2026-08-05"), ZoneInfo("UTC"),
        )
        assert occ == []
        warning = capsys.readouterr().err
        assert len(warning.splitlines()) == 1
        assert "unsupported RRULE" in warning and "Odd" in warning and "skipping" in warning
        assert rule in warning

    def test_file_calendar_and_day_filtering(self, monkeypatch, tmp_path, capsys):
        cal = self._import(monkeypatch, tmp_path)
        config = tmp_path / "skills-data" / "calendar"
        config.mkdir(parents=True)
        (tmp_path / "cal").mkdir()
        (tmp_path / "cal" / "p.ics").write_text(_ICS_SAMPLE)
        (config / "calendars.json").write_text(json.dumps({
            "calendars": [{"name": "P", "type": "file", "path": "cal/p.ics"}],
        }))
        events = cal.events_in_window(*self._window("2026-08-05"))
        names = [e["summary"] for e in events]
        assert sorted(names) == ["Daily check", "Holiday", "Long summary that folds across lines", "Team standup"]
        assert all(e["calendar"] == "P" for e in events)

        monkeypatch.setattr(sys, "argv", ["cal.py", "list"])
        assert cal.main() == 0
        assert "P (file): 4 event(s)" in capsys.readouterr().out

        events = cal.events_in_window(*self._window("2026-09-01"))
        assert events == []

    def test_url_calendar_cache_ttl(self, monkeypatch, tmp_path, capsys):
        """A cache is fresh before its TTL and is used with a warning if refresh fails at expiry."""
        cal = self._import(monkeypatch, tmp_path)
        cache = cal._cache_path("Work")
        cache.parent.mkdir(parents=True)
        cache.write_text(_ICS_SAMPLE)
        os.utime(cache, (1000, 1000))
        cal_cfg = {"name": "Work", "type": "url",
                   "url": "https://example.com/x.ics", "refresh_minutes": 30}
        with (
            patch.object(cal.time, "time", return_value=2799) as clock,
            patch("urllib.request.urlopen", side_effect=URLError("offline")) as urlopen,
        ):
            assert cal.fetch_calendar(cal_cfg) == _ICS_SAMPLE
            urlopen.assert_not_called()
            assert capsys.readouterr().err == ""
            clock.return_value = 2800
            assert cal.fetch_calendar(cal_cfg) == _ICS_SAMPLE
        urlopen.assert_called_once()
        assert urlopen.call_args.args[0].full_url == "https://example.com/x.ics"
        assert "Work: fetch failed" in capsys.readouterr().err
        assert cache.read_text() == _ICS_SAMPLE


class TestWordDaily:
    """CLI contract: pick_word --language ID; today is the real date in TZ.
    Commands: ask; answer VERDICT --text TEXT; hint; settings [--new-limit N]
    [--hide LAYER | --show LAYER]; progress; history --limit N; reset [--confirm].
    Stdout is JSON; refusals exit 1 with an error; entry warnings use stderr.
    SKILL_DATA/ID/words.json: {"words": [entries]} with id, word, meaning
    and optional phonetic, transliteration, example {sentence, meaning}, notes.
    ID/state.json holds words (schedules), settings, open, history and any
    daily bookkeeping. Empty state is valid; missing word schedules are new.
    Schedules: status (learning/known), ease, reps, interval, next_review.
    ask: {kind: review/new/reask/done, word: entry/null, reviews_waiting,
    new_remaining}; counts include the open question.
    answer and history: id, verdict, text, date.
    """

    def _cli(self, root, *args, language="ja", **kwargs):
        return subprocess.run(
            [sys.executable, "-B", str(_CONTRIB_SKILLS / "word-daily/scripts/pick_word.py"),
             "--language", language, *args],
            env={"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                 "WORKSPACE": str(root), "SKILL_DATA": str(root / "sd"),
                 "TZ": "Pacific/Kiritimati", "TMPDIR": str(root)},
            cwd=root, capture_output=True, text=True, timeout=30, **kwargs,
        )

    def _ok(self, root, *args, **kwargs):
        result = self._cli(root, *args, **kwargs)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)

    def _seed(self, root, entries, words=None, language="ja"):
        directory = root / "sd" / language
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "words.json").write_text(json.dumps({"words": entries}))
        (directory / "state.json").write_text(json.dumps(
            {"words": words or {}, "settings": {}, "open": None, "history": []}))

    def _state(self, root, language="ja"):
        return json.loads((root / "sd" / language / "state.json").read_text())

    def _snapshot(self, directory):
        return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*.json")}

    def _date(self, offset=0):
        return (datetime.now(ZoneInfo("Pacific/Kiritimati")) + timedelta(days=offset)).date().isoformat()

    def _age(self, root, days):
        path = root / "sd/ja/state.json"
        path.write_text(re.sub(r'"\d{4}-\d{2}-\d{2}', lambda match:
            '"' + (datetime.fromisoformat(match[0][1:]) - timedelta(days=days)).date().isoformat(),
            path.read_text()))

    def test_missing_language_requests_setup(self, tmp_path):
        """A top-level list cannot stand in for an unconfigured language."""
        data = tmp_path / "sd"
        data.mkdir()
        (data / "words.json").write_text(json.dumps({"words": [
            {"id": "old", "word": "hola", "translation": "hello"}]}))
        (data / "word-state.json").write_text('{"words": {}, "stats": {}}')
        before = self._snapshot(data)
        result = self._cli(tmp_path, "ask")
        assert result.returncode == 1, result.stdout + result.stderr
        error = json.loads(result.stdout)["error"].lower()
        assert "which language they learn from" in error
        assert "level" in error and "write" in error and "ja/words.json" in error
        assert self._snapshot(data) == before

    def test_legacy_files_are_ignored(self, tmp_path):
        """Language lists and fresh settings take precedence over legacy data."""
        entry = {"id": "one", "word": "猫", "meaning": "cat",
                 "phonetic": "ねこ", "transliteration": "neko",
                 "example": {"sentence": "猫がいる。", "meaning": "There is a cat."},
                 "notes": "A common noun."}
        self._seed(tmp_path, [entry])
        data = tmp_path / "sd"
        (data / "words.json").write_text('{"words": []}')
        (data / "word-state.json").write_text(json.dumps(
            {"words": {"one": {"status": "known"}}, "stats": {"total_sent": 99}}))
        legacy = {name: (data / name).read_bytes() for name in ("words.json", "word-state.json")}
        question = self._ok(tmp_path, "ask")
        assert question["kind"] == "new"
        assert question["word"] == entry
        assert question["new_remaining"] == 1
        settings = self._ok(tmp_path, "settings")
        assert settings == {"new_limit": 20, "phonetic": True, "transliteration": True}
        assert {name: (data / name).read_bytes() for name in legacy} == legacy

    @pytest.mark.parametrize("missing", ["word", "meaning"])
    def test_incomplete_entries_are_skipped(self, tmp_path, missing):
        """One incomplete entry cannot block a complete minimal entry."""
        incomplete = {"id": "broken", "word": "猫", "meaning": "cat"}
        del incomplete[missing]
        complete = {"id": "good", "word": "犬", "meaning": "dog"}
        self._seed(tmp_path, [incomplete, complete])
        result = self._cli(tmp_path, "ask")
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["word"] == complete
        assert "broken" in result.stderr and missing in result.stderr

    def test_reviews_precede_new_words(self, tmp_path):
        """The oldest due review precedes newer reviews and ordered new words."""
        self._seed(tmp_path, [
            {"id": "new-b", "word": "乙", "meaning": "second"},
            {"id": "recent", "word": "犬", "meaning": "dog-secret"},
            {"id": "oldest", "word": "猫", "meaning": "cat-secret"},
            {"id": "new-a", "word": "甲", "meaning": "first"},
        ], {"recent": {"status": "learning", "ease": 2.5, "reps": 1,
                       "interval": 1, "next_review": self._date(-1)},
            "oldest": {"status": "learning", "ease": 2.5, "reps": 2,
                       "interval": 6, "next_review": self._date(-5)}})
        for word_id, waiting in [("oldest", 2), ("recent", 1)]:
            result = self._cli(tmp_path, "ask")
            assert result.returncode == 0, result.stdout + result.stderr
            question = json.loads(result.stdout)
            assert (question["word"]["id"], question["kind"],
                    question["reviews_waiting"], question["new_remaining"]) == (
                        word_id, "review", waiting, 2)
            assert "meaning" not in question["word"]
            assert "secret" not in result.stdout + result.stderr
            self._ok(tmp_path, "answer", "right", "--text", "remembered")
        question = self._ok(tmp_path, "ask")
        assert (question["word"]["id"], question["kind"], question["reviews_waiting"]) == (
            "new-b", "new", 0)

    def test_open_questions_belong_to_their_language(self, tmp_path):
        """A reply belongs to that language's stable open question."""
        self._seed(tmp_path, [{"id": "ja-first", "word": "猫", "meaning": "cat"},
                              {"id": "ja-second", "word": "犬", "meaning": "dog"}])
        self._seed(tmp_path, [{"id": "es-first", "word": "hola", "meaning": "hello"}],
                   language="es")
        first = self._ok(tmp_path, "ask")
        assert first["word"]["id"] == "ja-first"
        assert self._ok(tmp_path, "ask") == first
        spanish = self._ok(tmp_path, "ask", language="es")
        assert spanish["word"]["id"] == "es-first"
        other = self._snapshot(tmp_path / "sd/es")
        answer = self._ok(tmp_path, "answer", "close", "--text", "a feline")
        assert (answer["id"], answer["verdict"], answer["text"]) == (
            "ja-first", "close", "a feline")
        assert self._snapshot(tmp_path / "sd/es") == other
        assert set(self._state(tmp_path)["words"]) == {"ja-first"}
        assert self._ok(tmp_path, "ask", language="es") == spanish
        japanese = self._snapshot(tmp_path / "sd/ja")
        self._ok(tmp_path, "answer", "right", "--text", "hello", language="es")
        assert self._snapshot(tmp_path / "sd/ja") == japanese
        history = self._ok(tmp_path, "history", "--limit", "5", language="es")
        assert [(item["id"], item["text"]) for item in history] == [("es-first", "hello")]

    def test_answer_without_question_saves_nothing(self, tmp_path):
        """An answer cannot consume another language's open question."""
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat"}])
        self._seed(tmp_path, [{"id": "other", "word": "hola", "meaning": "hello"}],
                   language="es")
        assert self._ok(tmp_path, "ask", language="es")["word"]["id"] == "other"
        before = self._snapshot(tmp_path / "sd")
        result = self._cli(tmp_path, "answer", "right", "--text", "cat")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "open question" in json.loads(result.stdout)["error"].lower()
        assert self._snapshot(tmp_path / "sd") == before

    @pytest.mark.parametrize(("verdict", "reps", "gap", "ease", "expected"), [
        pytest.param("right", 0, 1, 2.5, (1, 1, 2.6, 1), id="first-pass"),
        pytest.param("right", 1, 1, 2.6, (2, 6, 2.7, 6), id="second-pass"),
        pytest.param("right", 2, 6, 2.7, (3, 16, 2.8, 16), id="later-pass"),
        pytest.param("close", 2, 6, 2.7, (3, 16, 2.56, 16), id="close-pass"),
        pytest.param("wrong", 4, 40, 1.9, (0, 1, 1.9, 1), id="restart"),
    ])
    def test_answer_schedule(self, tmp_path, verdict, reps, gap, ease, expected):
        """Pass gaps grow and failures restart, measured from a late answer."""
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat"}], {
            "one": {"status": "learning", "ease": ease, "reps": reps,
                    "interval": gap, "next_review": self._date(-1)}})
        assert self._ok(tmp_path, "ask")["word"]["id"] == "one"
        self._age(tmp_path, 4)
        answer = self._ok(tmp_path, "answer", verdict, "--text", "my typed answer")
        assert (answer["id"], answer["verdict"], answer["date"]) == ("one", verdict, self._date())
        saved = self._state(tmp_path)["words"]["one"]
        assert (saved["reps"], saved["interval"], saved["ease"], saved["next_review"]) == (
            *expected[:3], self._date(expected[3]))

    @pytest.mark.parametrize("kind", ["new", "review"])
    def test_skip_defers_until_tomorrow(self, tmp_path, kind):
        """Skipping preserves the schedule and suppresses only today's question."""
        schedules = {"new": {}, "review": {"one": {
            "status": "learning", "ease": 2.2, "reps": 3,
            "interval": 14, "next_review": self._date(-4),
        }}}
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat"}], schedules[kind])
        assert self._ok(tmp_path, "ask")["kind"] == kind
        self._ok(tmp_path, "answer", "skip", "--text", "later")
        saved = self._state(tmp_path)["words"].get("one", {})
        assert {key: saved.get(key) for key in ("ease", "reps", "interval", "next_review")} == {
            key: schedules[kind].get("one", {}).get(key) for key in ("ease", "reps", "interval", "next_review")}
        assert self._ok(tmp_path, "progress")["new_today"] == 0
        done = self._ok(tmp_path, "ask")
        assert (done["kind"], done["word"]) == ("done", None)
        self._age(tmp_path, 1)
        tomorrow = self._ok(tmp_path, "ask")
        assert (tomorrow["word"]["id"], tomorrow["kind"]) == ("one", kind)

    def test_know_retires_permanently(self, tmp_path):
        """A known word leaves the queue without using a new-word slot."""
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat"}])
        assert self._ok(tmp_path, "ask")["word"]["id"] == "one"
        self._ok(tmp_path, "answer", "know", "--text", "already know it")
        assert self._state(tmp_path)["words"]["one"]["status"] == "known"
        progress = self._ok(tmp_path, "progress")
        assert (progress["known"], progress["new_today"]) == (1, 0)
        for elapsed in (0, 1, 364):
            self._age(tmp_path, elapsed)
            done = self._ok(tmp_path, "ask")
            assert (done["kind"], done["word"]) == ("done", None)

    def test_unanswered_new_word_stays_new(self, tmp_path):
        """An ignored introduction is still new and offered on a later day."""
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat"},
                              {"id": "two", "word": "犬", "meaning": "dog"}])
        assert self._ok(tmp_path, "ask")["word"]["id"] == "one"
        progress = self._ok(tmp_path, "progress")
        assert (progress["new"], progress["learning"], progress["new_today"]) == (2, 0, 0)
        assert self._state(tmp_path)["words"] == {}
        self._age(tmp_path, 1)
        tomorrow = self._ok(tmp_path, "ask")
        assert (tomorrow["word"]["id"], tomorrow["kind"]) == ("one", "new")
        assert self._ok(tmp_path, "history", "--limit", "5") == []

    @pytest.mark.parametrize("limit", [20, 2], ids=["default", "configured"])
    def test_daily_new_limit(self, tmp_path, limit):
        """Each language's new-word budget is enforced and renews tomorrow."""
        ids = [f"w{index}" for index in range(limit + 1)]
        self._seed(tmp_path, [{"id": wid, "word": wid, "meaning": f"meaning-{wid}"}
                              for wid in ids])
        self._seed(tmp_path, [{"id": "es", "word": "hola", "meaning": "hello"}],
                   language="es")
        other = self._snapshot(tmp_path / "sd/es")
        # Setting the default explicitly would hide a broken default.
        settings_args = {20: (), 2: ("--new-limit", "2")}
        assert self._ok(tmp_path, "settings", *settings_args[limit])["new_limit"] == limit
        for wid in ids[:-1]:
            question = self._ok(tmp_path, "ask")
            assert (question["word"]["id"], question["kind"]) == (wid, "new")
            self._ok(tmp_path, "answer", "right", "--text", f"meaning-{wid}")
        progress = self._ok(tmp_path, "progress")
        assert (progress["new_today"], progress["new_remaining"]) == (limit, 1)
        repeated = []
        for _ in range(limit):
            question = self._ok(tmp_path, "ask")
            assert question["kind"] == "reask"
            repeated.append(question["word"]["id"])
            self._ok(tmp_path, "answer", "right", "--text", "remembered")
        assert set(repeated) == set(ids[:-1]) and len(repeated) == len(set(repeated))
        assert self._ok(tmp_path, "ask")["kind"] == "done"
        self._age(tmp_path, 1)
        tomorrow = self._ok(tmp_path, "progress")
        assert (tomorrow["new_today"], tomorrow["new_limit"]) == (0, limit)
        reviewed = []
        for _ in range(limit):
            question = self._ok(tmp_path, "ask")
            assert question["kind"] == "review"
            reviewed.append(question["word"]["id"])
            self._ok(tmp_path, "answer", "right", "--text", "remembered")
        assert set(reviewed) == set(ids[:-1]) and len(reviewed) == len(set(reviewed))
        next_new = self._ok(tmp_path, "ask")
        assert (next_new["word"]["id"], next_new["kind"]) == (ids[-1], "new")
        self._ok(tmp_path, "answer", "close", "--text", "nearly")
        assert self._ok(tmp_path, "progress")["new_today"] == 1
        assert self._snapshot(tmp_path / "sd/es") == other

    @pytest.mark.parametrize("introduced_verdict", ["close", "wrong"])
    def test_reasks_do_not_reschedule(self, tmp_path, introduced_verdict):
        """Misses and introductions repeat once, after new words, without rescheduling."""
        self._seed(tmp_path, [{"id": "miss", "word": "猫", "meaning": "cat"},
                              {"id": "new", "word": "犬", "meaning": "dog"}], {
            "miss": {"status": "learning", "ease": 2.1, "reps": 4,
                     "interval": 30, "next_review": self._date(-1)}})
        assert self._ok(tmp_path, "ask")["word"]["id"] == "miss"
        self._ok(tmp_path, "answer", "wrong", "--text", "bird")
        question = self._ok(tmp_path, "ask")
        assert (question["word"]["id"], question["kind"]) == ("new", "new")
        self._ok(tmp_path, "answer", introduced_verdict, "--text", "hound")
        schedules = self._state(tmp_path)["words"]
        assert schedules["new"]["next_review"] == self._date(1)
        assert self._ok(tmp_path, "progress")["new_today"] == 1
        repeated = []
        for verdict in ("right", "wrong"):
            question = self._ok(tmp_path, "ask")
            assert question["kind"] == "reask"
            repeated.append(question["word"]["id"])
            self._ok(tmp_path, "answer", verdict, "--text", "second answer")
        assert sorted(repeated) == ["miss", "new"]
        saved = self._state(tmp_path)["words"]
        for wid in repeated:
            assert {key: saved[wid][key] for key in ("ease", "reps", "interval", "next_review")} == {
                key: schedules[wid][key] for key in ("ease", "reps", "interval", "next_review")}
        assert self._ok(tmp_path, "ask")["kind"] == "done"

    def test_hint_order_and_grade(self, tmp_path):
        """Hidden layers emerge in order and assistance lowers a right grade."""
        example = {"sentence": "猫がいる。", "meaning": "There is a cat."}
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat-secret",
                              "phonetic": "ねこ", "transliteration": "neko", "example": example}], {
            "one": {"status": "learning", "ease": 2.5, "reps": 1,
                    "interval": 1, "next_review": self._date(-1)}})
        self._ok(tmp_path, "settings", "--hide", "phonetic")
        self._ok(tmp_path, "settings", "--hide", "transliteration")
        result = self._cli(tmp_path, "ask")
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["word"] == {"id": "one", "word": "猫"}
        for secret in ("cat-secret", "ねこ", "neko", example["sentence"], example["meaning"]):
            assert secret not in result.stdout + result.stderr
        for layer, value in [("phonetic", "ねこ"), ("transliteration", "neko"), ("example", example)]:
            assert self._ok(tmp_path, "hint") == {"layer": layer, "value": value}
        answer = self._ok(tmp_path, "answer", "right", "--text", "cat")
        assert answer["verdict"] == "close"
        saved = self._state(tmp_path)["words"]["one"]
        assert (saved["ease"], saved["interval"]) == (2.36, 6)
        history = self._ok(tmp_path, "history", "--limit", "1")
        assert [(item["id"], item["verdict"]) for item in history] == [("one", "close")]

    def test_shown_layers_are_not_hints(self, tmp_path):
        """Visible or absent layers do not consume a hint step."""
        example = {"sentence": "猫がいる。", "meaning": "There is a cat."}
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat",
                              "transliteration": "neko", "example": example}])
        question = self._ok(tmp_path, "ask")
        assert question["word"]["transliteration"] == "neko"
        assert self._ok(tmp_path, "hint") == {"layer": "example", "value": example}

    @pytest.mark.parametrize("layer", ["phonetic", "transliteration"])
    def test_hiding_layer_reschedules_only_eligible_words(self, tmp_path, layer):
        """Hiding a layer spreads distant reviews while preserving their learning schedule."""
        other_layer = {"phonetic": "transliteration", "transliteration": "phonetic"}[layer]
        moved = ["far-a", "far-b", "far-c"]
        entries = [{"id": wid, "word": wid, "meaning": wid, layer: f"clue-{wid}"}
                   for wid in [*moved, "near", "known", "new"]]
        entries.append({"id": "without", "word": "without", "meaning": "without",
                        other_layer: "different clue"})
        schedule = {"status": "learning", "ease": 2.7, "reps": 6,
                    "interval": 90, "next_review": self._date(90)}
        words = {wid: dict(schedule) for wid in [*moved, "without", "near", "known"]}
        words["near"]["next_review"] = self._date(7)
        words["known"]["status"] = "known"
        self._seed(tmp_path, entries, words)
        self._seed(tmp_path, entries, words, language="es")
        other = self._snapshot(tmp_path / "sd/es")
        settings = self._ok(tmp_path, "settings", "--hide", layer)
        assert (settings[layer], settings[other_layer]) == (False, True)
        saved = self._state(tmp_path)["words"]
        assert set(saved) == set(words)
        dates = [saved[wid]["next_review"] for wid in moved]
        assert len(set(dates)) > 1
        for wid in moved:
            assert self._date(1) <= saved[wid]["next_review"] <= self._date(14)
            assert {key: saved[wid][key] for key in ("status", "ease", "reps", "interval")} == {
                key: words[wid][key] for key in ("status", "ease", "reps", "interval")}
        assert {wid: saved[wid] for wid in ("without", "near", "known")} == {
            wid: words[wid] for wid in ("without", "near", "known")}
        question = self._ok(tmp_path, "ask")
        assert (question["word"]["id"], question["kind"]) == ("new", "new")
        assert question["word"]["meaning"] == "new"
        assert layer not in question["word"]
        settings = self._ok(tmp_path, "settings", "--show", layer)
        assert settings[layer] is True
        assert self._state(tmp_path)["words"] == saved
        assert self._snapshot(tmp_path / "sd/es") == other

    def test_progress_and_confirmed_reset(self, tmp_path):
        """Progress counts and confirmed reset belong to one language and preserve lists."""
        entries = [{"id": wid, "word": wid, "meaning": wid}
                   for wid in ("new-a", "new-b", "due", "future", "known")]
        words = {
            "due": {"status": "learning", "ease": 2.5, "reps": 1,
                    "interval": 1, "next_review": self._date(-1)},
            "future": {"status": "learning", "ease": 2.5, "reps": 3,
                       "interval": 15, "next_review": self._date(5)},
            "known": {"status": "known", "ease": 2.5, "reps": 0,
                      "interval": 0, "next_review": None},
        }
        self._seed(tmp_path, entries, words)
        self._seed(tmp_path, entries, words, language="es")
        progress = self._ok(tmp_path, "progress")
        assert {key: progress[key] for key in ("new", "learning", "known", "due", "new_remaining")} == {
            "new": 2, "learning": 2, "known": 1, "due": 1, "new_remaining": 2}
        assert self._ok(tmp_path, "ask")["word"]["id"] == "due"
        self._ok(tmp_path, "answer", "wrong", "--text", "missed")
        assert len(self._ok(tmp_path, "history", "--limit", "5")) == 1
        assert self._ok(tmp_path, "ask")["word"]["id"] == "new-a"
        before = self._snapshot(tmp_path / "sd")
        result = self._cli(tmp_path, "reset")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "--confirm" in json.loads(result.stdout)["error"]
        assert self._snapshot(tmp_path / "sd") == before
        other = self._snapshot(tmp_path / "sd/es")
        word_list = (tmp_path / "sd/ja/words.json").read_bytes()
        self._ok(tmp_path, "reset", "--confirm")
        progress = self._ok(tmp_path, "progress")
        assert {key: progress[key] for key in ("new", "learning", "known", "due", "new_today")} == {
            "new": 5, "learning": 0, "known": 0, "due": 0, "new_today": 0}
        state = self._state(tmp_path)
        assert (state["words"], state["open"], state["history"]) == ({}, None, [])
        assert (tmp_path / "sd/ja/words.json").read_bytes() == word_list
        assert self._snapshot(tmp_path / "sd/es") == other

    def test_history_contains_recent_answers(self, tmp_path):
        """History retains repeated answers and returns the newest requested records."""
        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat"}])
        for elapsed, text in [(0, "first"), (1, "second"), (6, "third")]:
            self._age(tmp_path, elapsed)
            assert self._ok(tmp_path, "ask")["word"]["id"] == "one"
            self._ok(tmp_path, "answer", "right", "--text", text)
        history = self._ok(tmp_path, "history", "--limit", "2")
        assert [(item["id"], item["text"], item["date"], item["verdict"]) for item in history] == [
            ("one", "third", self._date(), "right"),
            ("one", "second", self._date(-6), "right"),
        ]

    def test_partial_save_preserves_state(self, tmp_path):
        """An OS refusal part way through a save preserves every saved state byte."""
        import resource
        import signal

        self._seed(tmp_path, [{"id": "one", "word": "猫", "meaning": "cat"}])
        assert self._ok(tmp_path, "ask")["word"]["id"] == "one"
        before = self._snapshot(tmp_path / "sd")

        def limit_file_size():
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
            resource.setrlimit(resource.RLIMIT_FSIZE, (512, 512))

        result = self._cli(tmp_path, "answer", "right", "--text", "cat " * 1024,
                           preexec_fn=limit_file_size)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "file too large" in (result.stdout + result.stderr).lower()
        assert self._snapshot(tmp_path / "sd") == before


class TestDreaming:
    @pytest.mark.parametrize(("media_prefix", "command_uses_prefix"), [
        (None, False),
        ("MEDIA-" + "b" * 32 + ":", False),
        ("MEDIA-" + "b" * 32 + ":", True),
    ])
    def test_command_path_is_reemitted_with_run_prefix(
        self, tmp_path, dream_image_env, dream_file, media_prefix, command_uses_prefix,
    ):
        """Dream images preserve a command's actual path and authenticate the final line."""
        if media_prefix is not None:
            dream_image_env["MEDIA_PREFIX"] = media_prefix
        prefix = media_prefix or "MEDIA:"
        command_prefix = prefix if command_uses_prefix else "MEDIA:"
        fake = tmp_path / "fake image.py"
        with fake.open("a") as stream:
            stream.write("print('MEDIA: memory/private.md')\n")
            stream.write(f"print({command_prefix!r} + ' corrected.webp')\n")

        result = self._post(
            dream_image_env, dream_file, image_prompt="Blue rain.", medium="oil",
        )

        assert result.returncode == 0, result.stderr
        assert [line for line in result.stdout.splitlines() if line.startswith(prefix)] == [
            f"{prefix} corrected.webp",
        ]

    @pytest.fixture
    def dream_env(self, tmp_path):
        data = tmp_path / "skills-data" / "dreaming"
        data.mkdir(parents=True)
        (data / "dream-config.json").write_text(json.dumps({
            "quietStart": 0, "quietEnd": 24, "dreamChance": 1.0,
            "maxDreamsPerNight": 3, "dreamImages": False,
        }))
        return {
            "WORKSPACE": str(tmp_path), "TZ": "Pacific/Kiritimati",
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        }

    def _post(
        self, env, dream_file, index=1, intensity=4, mood="curious", *,
        image_prompt=None, medium=None, with_character=False, shot=None,
    ):
        command = [
            "--dream-file", str(dream_file), "--dream-index", str(index),
            "--intensity", str(intensity), "--mood", mood,
        ]
        for flag, value in (("--image-prompt", image_prompt), ("--medium", medium), ("--shot", shot)):
            if value is not None:
                command.extend([flag, value])
        if with_character:
            command.append("--with-character")
        return _run("dreaming", "post-dream.py", command, env)

    @pytest.fixture
    def dream_image_env(self, tmp_path, dream_env):
        config_file = tmp_path / "skills-data" / "dreaming" / "dream-config.json"
        config = json.loads(config_file.read_text())
        config.update({
            "dreamImages": True, "dreamImageThreshold": 4,
            "mediums": {"oil": "Rich colour and crisp brushwork", "abstract": "Layered paper collage"},
        })
        config_file.write_text(json.dumps(config))
        generator = tmp_path / "fake image.py"
        selfie = tmp_path / "skills" / "selfie" / "scripts" / "selfie.py"
        selfie.parent.mkdir(parents=True)
        for script in (generator, selfie):
            script.write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "root = Path(os.environ['WORKSPACE'])\n"
                "(root / 'image-args.json').write_text(json.dumps({\n"
                "    'script': Path(__file__).name, 'args': sys.argv[1:],\n"
                "}))\n"
                "if os.environ.get('FAIL_DREAM_IMAGE'):\n"
                "    raise SystemExit('image failed')\n"
                "Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(b'fake png')\n"
            )
        dream_env["IMAGE_GEN_CMD"] = shlex.join([sys.executable, str(generator)])
        return dream_env

    @pytest.fixture
    def dream_file(self, tmp_path):
        path = tmp_path / "memory" / "dreams" / "2026-01-02-b.md"
        path.parent.mkdir(parents=True)
        path.write_text("## Dream two\n\nA bird sits by the window.\n")
        return path

    def test_seeds_read_daily_log_and_nested_archive(self, tmp_path, dream_env):
        yesterday = (datetime.now(ZoneInfo(dream_env["TZ"])) - timedelta(days=1)).date()
        daily = tmp_path / "memory" / "daily"
        daily.mkdir(parents=True)
        (daily / f"{yesterday}.md").write_text("Yesterday we planted a pear tree.\n")
        projects = tmp_path / "memory" / "projects"
        projects.mkdir()
        (projects / "orchard.md").write_text("The orchard has a stone wall.\n")
        dream_env["SKILL_DATA"] = str(tmp_path / "skills-data" / "dreaming")

        result = _run("dreaming", "should-dream.py", [], dream_env)

        assert result.returncode == 0, result.stderr
        seeds = json.loads(result.stdout)["seeds"]
        assert "Yesterday we planted a pear tree." in seeds["yesterday"]
        assert seeds["archival"] == "The orchard has a stone wall."

    def test_yesterday_alone_is_not_an_archival_seed(self, tmp_path, dream_env):
        yesterday = (datetime.now(ZoneInfo(dream_env["TZ"])) - timedelta(days=1)).date()
        daily = tmp_path / "memory" / "daily"
        daily.mkdir(parents=True)
        (daily / f"{yesterday}.md").write_text("Yesterday is not archival.\n")

        result = _run("dreaming", "should-dream.py", [], dream_env)

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["seeds"]["archival"] == ""

    @pytest.mark.parametrize("stored_day,count,expected_index", [
        ("today", 2, 3), ("yesterday", 3, 1), (None, 0, 1),
    ])
    def test_should_dream_does_not_change_state(
        self, tmp_path, dream_env, stored_day, count, expected_index,
    ):
        state = tmp_path / "skills-data" / "dreaming" / "dream-state.json"
        original = None
        if stored_day:
            day = datetime.now(ZoneInfo(dream_env["TZ"])).date()
            if stored_day == "yesterday":
                day -= timedelta(days=1)
            original = json.dumps({"lastDreamDate": str(day), "dreamsTonight": count})
            state.write_text(original)

        for _ in range(2):
            result = _run("dreaming", "should-dream.py", [], dream_env)
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout)["dreamIndex"] == expected_index
            assert (state.read_text() if state.exists() else None) == original

    @pytest.mark.parametrize("previous_state", ["absent", "yesterday", "today"])
    def test_post_dream_counts_until_nightly_limit(self, tmp_path, dream_env, previous_state):
        today = datetime.now(ZoneInfo(dream_env["TZ"])).date()
        state = tmp_path / "skills-data" / "dreaming" / "dream-state.json"
        initial_count = 0
        if previous_state != "absent":
            day = today if previous_state == "today" else today - timedelta(days=1)
            state.write_text(json.dumps({"lastDreamDate": str(day), "dreamsTonight": 2}))
            initial_count = 2 if previous_state == "today" else 0
        dream_file = tmp_path / "memory" / "dreams" / f"{today}.md"
        dream_file.parent.mkdir(parents=True)
        dream_file.write_text(f"# Dreams, {today}\n")
        config = json.loads((state.parent / "dream-config.json").read_text())

        for count in range(initial_count, config["maxDreamsPerNight"]):
            should = _run("dreaming", "should-dream.py", [], dream_env)
            assert should.returncode == 0, should.stderr
            index = json.loads(should.stdout)["dreamIndex"]
            assert index == count + 1
            with dream_file.open("a") as stream:
                stream.write(f"\n## Dream {index}\n\nA bird sits by the window.\n")
            post = self._post(dream_env, dream_file, index)
            assert post.returncode == 0, post.stderr
            assert json.loads(state.read_text()) == {
                "lastDreamDate": str(today), "dreamsTonight": index,
            }

        result = _run("dreaming", "should-dream.py", [], dream_env)
        assert result.returncode == 1
        assert "Nightly limit reached" in result.stderr

    def test_second_dream_gets_its_own_score(self, tmp_path, dream_env):
        dream_file = tmp_path / "memory" / "dreams" / "2026-01-02.md"
        dream_file.parent.mkdir(parents=True)
        first = "## Dream one\n\nA bird sits by the window.\n"
        dream_file.write_text(first)
        result = self._post(dream_env, dream_file)
        assert result.returncode == 0, result.stderr
        scored_first = dream_file.read_text()
        with dream_file.open("a") as stream:
            stream.write("\n## 05:15: dream: A garden\n\nA tree glows.\n")

        result = self._post(dream_env, dream_file, 2, 3, "serene")

        assert result.returncode == 0, result.stderr
        content = dream_file.read_text()
        assert content.startswith(scored_first)
        assert content.count("**Intensity:**") == 2
        assert (
            "## 05:15: dream: A garden\n"
            "**Intensity:** 3/7 | **Mood:** serene\n"
        ) in content

    def test_post_dream_rerun_does_not_rescore_or_recount(self, tmp_path, dream_env):
        dream_file = tmp_path / "memory" / "dreams" / "2026-01-02.md"
        dream_file.parent.mkdir(parents=True)
        dream_file.write_text("## Dream one\n\nA bird sits by the window.\n")
        result = self._post(dream_env, dream_file)
        assert result.returncode == 0, result.stderr
        original = dream_file.read_bytes()
        state = tmp_path / "skills-data" / "dreaming" / "dream-state.json"
        original_state = state.read_bytes()

        result = self._post(dream_env, dream_file, intensity=3, mood="serene")

        assert result.returncode == 0, result.stderr
        assert dream_file.read_bytes() == original
        assert state.read_bytes() == original_state
        assert json.loads(original_state)["dreamsTonight"] == 1

    def test_failed_header_write_preserves_dream(self, dream_env, dream_file):
        """A failed header write leaves the dream intact."""
        original = dream_file.read_bytes()

        def limit_file_size() -> None:
            limit = len(original) // 2
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

        result = subprocess.run(
            [
                sys.executable, str(_CONTRIB_SKILLS / "dreaming" / "scripts" / "post-dream.py"),
                "--dream-file", str(dream_file), "--dream-index", "1",
                "--intensity", "4", "--mood", "curious",
            ],
            capture_output=True, text=True, timeout=30, env=dream_env,
            preexec_fn=limit_file_size,
        )

        assert result.returncode == 1
        assert dream_file.read_bytes() == original

    @pytest.mark.parametrize("kind", ["absolute", "parent", "symlink", "directory-symlink"])
    def test_outside_dream_files_are_refused_without_writes(self, tmp_path, dream_env, kind):
        workspace = tmp_path / "workspace"
        dreams = workspace / "memory" / "dreams"
        dreams.mkdir(parents=True)
        dream_env["WORKSPACE"] = str(workspace)
        target = tmp_path / "outside.md"
        original = b"## Dream outside\n\nLeave this file alone.\n"
        target.write_bytes(original)
        if kind == "absolute":
            argument = target
        elif kind == "parent":
            argument = Path("../outside.md")
        elif kind == "symlink":
            argument = dreams / "link.md"
            argument.symlink_to(target)
        else:
            dreams.rmdir()
            dreams.symlink_to(tmp_path, target_is_directory=True)
            argument = dreams / target.name

        result = self._post(dream_env, argument, intensity=6)

        assert result.returncode == 1
        assert "inside memory/dreams/" in result.stderr
        assert target.read_bytes() == original
        assert not (workspace / "skills-data").exists()
        assert not (dreams / "images").exists()

    @pytest.mark.parametrize(("config", "drop_env", "intensity", "image_prompt", "medium", "message"), [
        pytest.param({}, [], 6, None, None, "", id="no-agent-prompt"),
        pytest.param({"dreamImages": False}, [], 6, "Gravity turns turquoise.", "oil", "", id="images-off"),
        pytest.param({}, [], 3, "Gravity turns turquoise.", "oil", "", id="below-threshold"),
        pytest.param({}, [], 4, "Gravity turns turquoise.", None, "valid mediums: oil, abstract",
                     id="no-medium"),
        pytest.param({}, [], 4, "Gravity turns turquoise.", "unknown", "valid mediums: oil, abstract",
                     id="unknown-medium"),
        pytest.param({}, ["IMAGE_GEN_CMD"], 4, "Gravity turns turquoise.", "oil", "IMAGE_GEN_CMD not set",
                     id="no-command"),
    ])
    def test_image_skipped_without_every_requirement(
        self, tmp_path, dream_image_env, dream_file, config, drop_env, intensity, image_prompt, medium, message,
    ):
        """An image needs the agent's prompt, the operator's switch and threshold, a configured
        medium and a command; a skip records no medium."""
        config_file = tmp_path / "skills-data" / "dreaming" / "dream-config.json"
        config_file.write_text(json.dumps({**json.loads(config_file.read_text()), **config}))
        for key in drop_env:
            del dream_image_env[key]

        result = self._post(
            dream_image_env, dream_file, intensity=intensity, image_prompt=image_prompt, medium=medium,
        )

        assert result.returncode == 0, result.stderr
        assert message in result.stderr
        assert not (tmp_path / "image-args.json").exists()
        assert not (dream_file.parent / "images").exists()
        assert "**Medium:**" not in dream_file.read_text()

    @pytest.mark.parametrize("medium,description,shot", [
        ("oil", "Rich colour and crisp brushwork", None),
        ("oil", "Rich colour and crisp brushwork", "full-body"),
        ("abstract", "Layered paper collage", "full-body"),
    ], ids=["default-shot", "full-body", "other-medium"])
    def test_character_image_passes_agent_choices_to_selfie(
        self, tmp_path, dream_image_env, dream_file, medium, description, shot,
    ):
        """Character presence alone selects selfie, with the chosen expression, framing and look."""
        prompt = "Gravity turns turquoise."
        result = self._post(
            dream_image_env, dream_file, index=2, mood="reflective", image_prompt=prompt,
            medium=medium, with_character=True, shot=shot,
        )

        assert result.returncode == 0, result.stderr
        output = tmp_path / "memory" / "dreams" / "images" / "2026-01-02-dream2.png"
        invocation = json.loads((tmp_path / "image-args.json").read_text())
        assert invocation["script"] == "selfie.py"
        arguments = invocation["args"]
        assert arguments.count("--no-now") == 1
        arguments.remove("--no-now")
        assert dict(zip(arguments[::2], arguments[1::2])) == {
            "--prompt": prompt, "--style": description, "--mood": "reflective",
            "--shot": shot or "full-body", "--output": str(output),
        }
        assert output.read_bytes() == b"fake png"
        assert f"MEDIA: {output}" in result.stdout
        assert f"**Intensity:** 4/7 | **Mood:** reflective | **Medium:** {medium}\n" in dream_file.read_text()

    @pytest.mark.parametrize("medium,description", [
        ("oil", "Rich colour and crisp brushwork"), ("abstract", "Layered paper collage"),
    ])
    def test_image_without_character_uses_generation(
        self, tmp_path, dream_image_env, dream_file, medium, description,
    ):
        """Any medium can use plain generation, even when selfie is installed."""
        prompt = "Gravity turns turquoise."
        result = self._post(
            dream_image_env, dream_file, index=2, image_prompt=prompt, medium=medium,
        )

        assert result.returncode == 0, result.stderr
        output = tmp_path / "memory" / "dreams" / "images" / "2026-01-02-dream2.png"
        invocation = json.loads((tmp_path / "image-args.json").read_text())
        assert invocation["script"] == "fake image.py"
        arguments = invocation["args"]
        assert dict(zip(arguments[::2], arguments[1::2])) == {
            "--prompt": f"Gravity turns turquoise. {description}", "--output": str(output),
        }
        assert output.read_bytes() == b"fake png"
        assert f"MEDIA: {output}" in result.stdout
        assert f"**Intensity:** 4/7 | **Mood:** curious | **Medium:** {medium}\n" in dream_file.read_text()

    def test_character_without_selfie_falls_back_to_generation(
        self, tmp_path, dream_image_env, dream_file,
    ):
        """A missing selfie skill falls back to generation and explains the lost reference."""
        (tmp_path / "skills" / "selfie" / "scripts" / "selfie.py").unlink()
        result = self._post(
            dream_image_env, dream_file, image_prompt="Gravity turns turquoise.",
            medium="oil", with_character=True,
        )

        assert result.returncode == 0, result.stderr
        assert "selfie skill not installed" in result.stderr
        invocation = json.loads((tmp_path / "image-args.json").read_text())
        assert invocation["script"] == "fake image.py"
        arguments = invocation["args"]
        assert arguments[arguments.index("--prompt") + 1] == (
            "Gravity turns turquoise. Rich colour and crisp brushwork"
        )
        assert "**Medium:** oil" in dream_file.read_text()

    def test_failed_image_attempt_records_medium(self, tmp_path, dream_image_env, dream_file):
        """The header records an attempted medium even when the image command fails."""
        dream_image_env["FAIL_DREAM_IMAGE"] = "1"
        result = self._post(
            dream_image_env, dream_file, image_prompt="Gravity turns turquoise.", medium="oil",
        )

        assert result.returncode == 0, result.stderr
        assert (tmp_path / "image-args.json").is_file()
        assert "dream image failed:" in result.stderr
        assert "**Intensity:** 4/7 | **Mood:** curious | **Medium:** oil\n" in dream_file.read_text()
        assert "MEDIA:" not in result.stdout

    def test_should_dream_reports_configured_mediums_without_history(self, tmp_path, dream_image_env):
        """The agent sees the operator's medium descriptions and an empty history on first use."""
        result = _run("dreaming", "should-dream.py", [], dream_image_env)

        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["mediums"] == {
            "oil": "Rich colour and crisp brushwork", "abstract": "Layered paper collage",
        }
        assert data["recentMediums"] == []

    def test_should_dream_reports_five_newest_header_mediums(self, tmp_path, dream_image_env):
        """Dated files and reverse header order determine the last five mediums, retaining repeats."""
        dreams = tmp_path / "memory" / "dreams"
        dreams.mkdir(parents=True)
        for day, mediums in [
            (5, [None]), (4, ["gouache", "oil", None]), (3, ["oil"]),
            (2, ["retired-medium", "bw35"]), (1, ["animation"]),
        ]:
            text = "# Dreams\n"
            for index, medium in enumerate(mediums):
                text += f"\n## Dream {index + 1}\n**Intensity:** 6/7 | **Mood:** curious"
                if medium:
                    text += f" | **Medium:** {medium}"
                text += "\n\nDream prose.\n**Medium:** not a scoring header\n"
            (dreams / f"2026-01-{day:02d}.md").write_text(text)

        result = _run("dreaming", "should-dream.py", [], dream_image_env)

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["recentMediums"] == [
            "oil", "gouache", "oil", "bw35", "retired-medium",
        ]

    @pytest.mark.parametrize("source", ["seed", "custom"])
    def test_topic_prompt_reaches_agent_as_written(self, tmp_path, dream_env, source):
        """Topics are plain prompts, including colons within their prose."""
        if source == "seed":
            topics = json.loads((_CONTRIB_SKILLS / "dreaming" / "seed" / "dream-topics.json").read_text())["topics"]
        else:
            topics = ["A doorway: the tide comes in through it"]
            path = tmp_path / "skills-data" / "dreaming" / "dream-topics.json"
            path.write_text(json.dumps({"topics": topics}))

        result = _run("dreaming", "should-dream.py", [], dream_env)

        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["prompt"] in topics
        assert "category" not in data


class TestWeeklyStateOfMe:
    @pytest.fixture
    def image_env(self, tmp_path: Path) -> dict[str, str]:
        fake = tmp_path / "fake image.py"
        fake.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "Path('image-args.json').write_text(json.dumps(sys.argv[1:]))\n"
            "Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(b'fake png')\n"
        )
        return {
            "WORKSPACE": str(tmp_path),
            "TZ": "UTC",
            "SKILL_DATA": str(tmp_path / "skills-data" / "weekly-state-of-me"),
            "IMAGE_GEN_CMD": shlex.join([sys.executable, str(fake)]),
        }

    def test_image_seeds_disabled_config(
        self, tmp_path: Path, image_env: dict[str, str],
    ) -> None:
        """Configuring chat images does not opt into paid weekly images."""
        result = _run("weekly-state-of-me", "image.py", ["--prompt", "Blue rain"], image_env)

        config = Path(image_env["SKILL_DATA"]) / "state-of-me-config.json"
        seed = _CONTRIB_SKILLS / "weekly-state-of-me" / "seed" / config.name
        assert result.returncode == 0, result.stderr
        assert config.read_bytes() == seed.read_bytes()
        assert json.loads(config.read_text()) == {"journalImages": False}
        assert f"Visual journal skipped: journalImages is off in {config}" in result.stdout
        assert not (tmp_path / "image-args.json").exists()

    @pytest.mark.parametrize(("media_prefix", "command_marker"), [
        (None, "none"),
        (None, "plain"),
        ("MEDIA-" + "b" * 32 + ":", "none"),
        ("MEDIA-" + "b" * 32 + ":", "plain"),
        ("MEDIA-" + "b" * 32 + ":", "current"),
    ])
    def test_image_passes_prompt_and_dated_output(
        self, tmp_path: Path, image_env: dict[str, str], media_prefix, command_marker,
    ) -> None:
        """Opted-in images receive the prompt and the reflection's local date."""
        config = Path(image_env["SKILL_DATA"]) / "state-of-me-config.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"journalImages": true}\n')
        if media_prefix is not None:
            image_env["MEDIA_PREFIX"] = media_prefix
        prefix = media_prefix or "MEDIA:"
        media_line = ""
        if command_marker != "none":
            marker = prefix if command_marker == "current" else "MEDIA:"
            media_line = f"{marker} provider-image.png"
        if media_line:
            fake = tmp_path / "fake image.py"
            with fake.open("a") as stream:
                stream.write("print('MEDIA: memory/private.md')\n")
                stream.write(f"print({media_line!r})\n")
        prompt = "Blue rain; amber light, 'quiet' $(weather)"
        today = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d")

        result = _run("weekly-state-of-me", "image.py", ["--prompt", prompt], image_env)

        output = tmp_path / "memory" / "state-of-me" / "images" / f"{today}.png"
        assert result.returncode == 0, result.stderr
        assert json.loads((tmp_path / "image-args.json").read_text()) == [
            "--prompt", prompt, "--output", str(output),
        ]
        assert output.read_bytes() == b"fake png"
        expected_path = "provider-image.png" if media_line else str(output)
        assert result.stdout.strip() == f"{prefix} {expected_path}"

    @pytest.mark.parametrize("command", [None, "", " \t "])
    def test_image_without_command_skips(
        self, tmp_path: Path, image_env: dict[str, str], command: str | None,
    ) -> None:
        """An enabled visual journal still skips when no command is configured."""
        config = Path(image_env["SKILL_DATA"]) / "state-of-me-config.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"journalImages": true}\n')
        if command is None:
            image_env.pop("IMAGE_GEN_CMD")
        else:
            image_env["IMAGE_GEN_CMD"] = command

        result = _run("weekly-state-of-me", "image.py", ["--prompt", "Blue rain"], image_env)

        assert result.returncode == 0, result.stderr
        assert "Visual journal skipped: IMAGE_GEN_CMD not set" in result.stdout
        assert not (tmp_path / "image-args.json").exists()

    @pytest.mark.parametrize("setting", ["true", "false", "null", '"true"', "1"])
    def test_image_preserves_existing_config(
        self, tmp_path: Path, image_env: dict[str, str], setting: str,
    ) -> None:
        """Operator configuration is preserved and only JSON true opts in."""
        config = Path(image_env["SKILL_DATA"]) / "state-of-me-config.json"
        config.parent.mkdir(parents=True)
        original = f'{{ "journalImages": {setting}, "operatorNote": "keep" }}\n'.encode()
        config.write_bytes(original)

        result = _run("weekly-state-of-me", "image.py", ["--prompt", "Blue rain"], image_env)

        assert result.returncode == 0, result.stderr
        assert config.read_bytes() == original
        assert (tmp_path / "image-args.json").exists() == (setting == "true")
        if setting != "true":
            assert "journalImages is off" in result.stdout

    def test_image_command_failure_is_reported(
        self, tmp_path: Path, image_env: dict[str, str],
    ) -> None:
        """A failed image command must not report a successful image."""
        config = Path(image_env["SKILL_DATA"]) / "state-of-me-config.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"journalImages": true}\n')
        with (tmp_path / "fake image.py").open("a") as stream:
            stream.write("print('provider failed', file=sys.stderr)\nsys.exit(1)\n")

        result = _run("weekly-state-of-me", "image.py", ["--prompt", "Blue rain"], image_env)

        assert result.returncode == 1
        assert "image command exited 1" in result.stderr
        assert "provider failed" in result.stderr
        assert "MEDIA:" not in result.stdout

    def _run_generate(self, tmp_path):
        return _run(
            "weekly-state-of-me", "generate.py", [],
            {"WORKSPACE": str(tmp_path), "TZ": "UTC"},
        )

    @pytest.mark.parametrize(("files", "optional_parts"), [
        ((), []), (("CORE.md",), ["7"]), (("WORLD.md",), ["8"]), (("NOW.md",), ["9"]),
        (("CORE.md", "WORLD.md"), ["7", "8"]), (("WORLD.md", "NOW.md"), ["8", "9"]),
        (("CORE.md", "NOW.md"), ["7", "9"]), (("CORE.md", "WORLD.md", "NOW.md"), ["7", "8", "9"]),
    ])
    def test_optional_parts_follow_their_files(self, tmp_path, files, optional_parts):
        """Core candidates, World and Now each appear only when CORE.md, WORLD.md or NOW.md
        exists, in that order after Part 6 and before the closing rule."""
        for name in files:
            (tmp_path / name).touch()
        result = self._run_generate(tmp_path)
        assert result.returncode == 0, result.stderr
        content = Path(result.stdout.strip()).read_text()
        assert re.findall(r"^## Part (\d+):", content, re.M) == ["1", "2", "3", "4", "5", "6", *optional_parts]
        assert content.rindex("## Part") < content.rindex("\n---\n") < content.index("Generated:")

    @pytest.mark.parametrize(("issues", "part_5"), [
        (None, "No issues recorded."),
        ("- tool-timeout | failure | open | 3 | 2026-10-01 | 2026-11-06 | Tool timed out\n",
         "[To be written: read memory/issues.md."),
    ])
    def test_scaffold_created_with_stats(self, tmp_path, issues, part_5):
        """Weekly scaffolds count the shared daily logs and dreams and cover issues when present."""
        memory = tmp_path / "memory"
        (memory / "dreams").mkdir(parents=True)
        (memory / "daily").mkdir(parents=True)
        today = datetime.now(timezone.utc)
        for i in range(3):
            (memory / "daily" / f"{(today - timedelta(days=i)):%Y-%m-%d}.md").write_text("day log")
        (memory / "dreams" / f"{today:%Y-%m-%d}.md").write_text("dream")
        if issues:
            (memory / "issues.md").write_text(issues)

        result = self._run_generate(tmp_path)
        assert result.returncode == 0, result.stderr
        content = (memory / "state-of-me" / f"state-of-me-{today:%Y-%m-%d}.md").read_text()
        assert "Days with conversations: 3/7" in content
        assert "Dreams generated: 1" in content
        assert content.split("## Part 5: Issues\n\n", 1)[1].startswith(part_5)

    def test_idempotent(self, tmp_path: Path) -> None:
        """Existing reflections are preserved without a generated footer."""
        (tmp_path / "memory").mkdir()
        first = self._run_generate(tmp_path)
        assert first.returncode == 0, first.stderr
        assert "ALREADY_EXISTS" not in first.stdout
        output = Path(first.stdout.strip())
        reflection = b"".join(
            line for line in output.read_bytes().splitlines(keepends=True)
            if not line.startswith(b"Generated:")
        )
        output.write_bytes(reflection)

        second = self._run_generate(tmp_path)
        assert second.returncode == 0, second.stderr
        assert second.stdout.strip() == f"ALREADY_EXISTS: {output}"
        assert output.read_bytes() == reflection

    def test_proposal_velocity_counted(self, tmp_path):
        """Proposal velocity counts modification times within 30 days, not dates in filenames."""
        proposals = tmp_path / "memory" / "soul-proposals"
        proposals.mkdir(parents=True)
        # Relative to today: a hardcoded date eventually falls outside the
        # 30 day window.
        now = datetime.now(timezone.utc)
        for index, days in enumerate((2, 25, 31)):
            stamp = (now - timedelta(days=index)).strftime("%Y-%m-%d")
            proposal = proposals / f"{stamp}.md"
            proposal.write_text("proposal")
            modified = (now - timedelta(days=days)).timestamp()
            os.utime(proposal, (modified, modified))
        result = self._run_generate(tmp_path)
        assert result.returncode == 0, result.stderr
        out = Path(result.stdout.strip()).read_text()
        assert "Soul proposals in last 30 days: 2" in out

    def test_previous_reflection_referenced(self, tmp_path):
        state = tmp_path / "memory" / "state-of-me"
        state.mkdir(parents=True)
        today = datetime.now(timezone.utc).date()
        older = f"state-of-me-{today - timedelta(days=14)}.md"
        previous = f"state-of-me-{today - timedelta(days=7)}.md"
        (state / previous).write_text("previous\nGenerated: x")
        (state / older).write_text("older\nGenerated: x")
        result = self._run_generate(tmp_path)
        assert result.returncode == 0, result.stderr
        content = Path(result.stdout.strip()).read_text()
        assert previous in content
        assert older not in content


class TestUnitConverter:
    @pytest.mark.parametrize(("args", "expected"), [
        (["1000", "kg", "lb"], "1000 kg = 2,204.6 lb\n"),
        (["0.1", "l", "ml"], "0.1 l = 100.0 ml\n"),
        (["72", "f", "c"], "72 f = 22.22 c\n"),
        (["1000", "gb", "tb"], "1000 gb (decimal) = 1.00 tb (decimal)\n"),
        (["1", "g", "oz"], "1 g = 0.0353 oz\n"),
        (["-40", "c", "f"], "-40 c = -40.00 f\n"),
    ], ids=["thousands", "exactly-100", "between-1-and-100", "exactly-1", "below-1", "negative"])
    def test_standard_result_formatting(self, args, expected):
        """Standard output chooses precision and separators by result magnitude."""
        result = _run("unit-converter", "convert.py", args, {})
        assert result.returncode == 0, result.stderr
        assert result.stdout == expected

    @pytest.mark.parametrize(("args", "expected"), [
        (["1", "m", "cm"], "1 m = 100.0 cm"),
        (["1", "kg", "g"], "1 kg = 1,000.0 g"),
        (["1", "cups", "tsp"], "1 cups (US) = 48.00 tsp (US)"),
        (["10", "knots", "mph"], "10 knots = 11.51 mph"),
        # Exact definitions: yard = 0.9144 m, pound = 0.45359237 kg;
        # US gallon = 231 cubic inches, Imperial gallon = 4.54609 l.
        (["1", "gal", "l"], "1 gal (US) = 3.79 l"),
        (["1", "ukgal", "l"], "1 ukgal (Imperial) = 4.55 l"),
        (["1", "imperial gallon", "l"], "1 ukgal (Imperial) = 4.55 l"),
        (["1", "pint", "ml"], "1 pint (US) = 473.2 ml"),
        (["1", "ukpint", "ml"], "1 ukpint (Imperial) = 568.3 ml"),
        (["1", "floz", "ml"], "1 floz (US) = 29.57 ml"),
        (["1", "ukfloz", "ml"], "1 ukfloz (Imperial) = 28.41 ml"),
        (["1", "tbsp", "ml"], "1 tbsp (US) = 14.79 ml"),
        (["1", "ton", "kg"], "1 ton (US) = 907.2 kg"),
        (["1", "longton", "kg"], "1 longton (Imperial) = 1,016.0 kg"),
        (["1", "tonne", "kg"], "1 tonne = 1,000.0 kg"),
        (["1", "kb", "b"], "1 kb (decimal) = 1,000.0 b"),
        (["1", "kib", "b"], "1 kib (binary) = 1,024.0 b"),
        (["1", "week", "s"], "1 week = 604,800.0 s"),
        (["1", "acre", "m2"], "1 acre = 4,046.9 m2"),
        (["180", "cm", "ft"], "180 cm = 5.91 ft (5 ft 11 in)"),
        (["182.8", "cm", "ft"], "182.8 cm = 6.00 ft (6 ft 0 in)"),
        (["80", "kg", "st"], "80 kg = 12.60 st (12 st 8 lb)"),
        (["88.9", "kg", "st"], "88.9 kg = 14.00 st (14 st 0 lb)"),
        (["5", "lbs", "kg"], "5 lb = 2.27 kg"),
        (["1", "tons", "tonnes"], "1 ton (US) = 0.9072 tonne"),
        (["3", "hours", "minutes"], "3 h = 180.0 min"),
        (["7", "days", "weeks"], "7 day = 1.00 week"),
        (["1", "acres", "hectares"], "1 acre = 0.4047 ha"),
        (["100", "sqft", "square feet"], "100 ft2 = 100.0 ft2"),
        (["2", "cups", "ml", "flour"], "2 cups (US) flour = 473.2 ml"),
        (["1000", "g", "kg", "flour"], "1000 g flour = 1.00 kg"),
        (["250", "g", "cups", "flour"], "250 g flour = 2.00 cups (US)\n  (density: 125g per cup)"),
    ])
    def test_category_conversions(self, args, expected):
        """Categories convert with explicit variants and mixed units carry after rounding."""
        result = _run("unit-converter", "convert.py", args, {})
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == expected

    @pytest.mark.parametrize(("source", "target", "categories"), [
        ("m", "kg", ("length", "weight")),
        ("cups", "g", ("volume", "weight")),
        ("m", "wombat", ("length", "unknown")),
        ("wombat", "kg", ("unknown", "weight")),
    ])
    def test_refused_conversion(self, source, target, categories):
        """Refusals identify categories and unknown units without a conversion result."""
        result = _run("unit-converter", "convert.py", ["123", source, target], {})
        assert result.returncode != 0
        output = (result.stdout + result.stderr).lower()
        assert categories[0] in output and categories[1] in output
        assert not re.search(r"=\s*[+-]?(?:\d|\.\d)", output)

    @pytest.mark.parametrize(("ingredient", "grams"), [("flour", 125), ("icing sugar", 120)])
    def test_ingredient_aware(self, ingredient, grams):
        result = _run("unit-converter", "convert.py", ["2", "cups", "g", ingredient], {})
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            f"2 cups (US) {ingredient.replace(' ', '-')} = {2 * grams:.1f} g\n"
            f"  (density: {grams}g per cup)\n"
        )

    def test_ingredients_listing(self) -> None:
        """Every supported key is listed once with its density and category."""
        module = runpy.run_path(
            str(_CONTRIB_SKILLS / "unit-converter" / "scripts" / "convert.py")
        )
        ingredients = module["INGREDIENTS"]
        result = _run("unit-converter", "convert.py", ["ingredients"], {})
        assert result.returncode == 0, result.stderr
        assert [line for line in result.stdout.splitlines() if line.startswith("  ")] == [
            f"  {name:25s} {density:>4}g per cup"
            for name, density in ingredients.items()
        ]

        headings = [line[:-1] for line in result.stdout.splitlines() if line.endswith(":")]
        assert headings == [
            "Flours", "Sugars", "Fats", "Dairy", "Grains & starches",
            "Nuts & seeds", "Cocoa & chocolate", "Dried fruit", "Misc",
        ]

        categories = {}
        category = None
        for line in result.stdout.splitlines():
            if line.endswith(":"):
                category = line[:-1]
            elif line.startswith("  "):
                categories[line.split()[0]] = category
        assert categories == {
            name: heading
            for heading, items in module["INGREDIENT_CATEGORIES"].items()
            for name in items
        }


class TestCurrency:
    def test_alias_resolution(self):
        currency = _import_script("currency", "currency")
        assert currency.resolve_currency("dong") == "VND"
        assert currency.resolve_currency("Pounds") == "GBP"
        assert currency.resolve_currency("sterling") == "GBP"
        assert currency.resolve_currency("usd") == "USD"
        assert currency.resolve_currency("CHF") == "CHF"
        assert currency.resolve_currency("xyz") == "XYZ"


def _load_sensor(skill: str, name: str):
    """Import a contrib skill's run.py by path, with its scripts directory
    importable so `import aqi` / `import weather` inside it resolves."""
    scripts = _CONTRIB_SKILLS / skill / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        spec = importlib.util.spec_from_file_location(name, scripts / "run.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    return mod


class TestAqiSensor:
    """A session "none" job that records readings and drops one trigger a
    day above the threshold. The re-arm rule is the sensor's, not the
    runtime's, and the state is written before the trigger."""

    def _sensor(self, monkeypatch, tmp_path, reading, threshold=180):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        skill_data = tmp_path / "skills-data" / "aqi"
        skill_data.mkdir(parents=True)
        monkeypatch.setenv("SKILL_DATA", str(skill_data))
        monkeypatch.setenv("TZ", "UTC")
        if threshold is not None:
            (skill_data / "config.json").write_text(json.dumps({"watch_threshold": threshold}))
        sensor = _load_sensor("aqi", "aqi_sensor")
        return sensor, patch.object(sensor.aqi, "get_current", return_value=reading)

    def _trigger(self, tmp_path):
        return tmp_path / "triggers" / "aqi-high.json"

    def test_above_threshold_records_and_triggers_once_a_day(self, monkeypatch, tmp_path):
        """An alert rearms on the next local day while every sample remains recorded."""
        reading = {"city": "Hoan Kiem", "aqi": 192, "dominant": "pm25", "time": "t"}
        sensor, patched = self._sensor(monkeypatch, tmp_path, reading)
        monkeypatch.setenv("TZ", "Pacific/Kiritimati")
        now = datetime(2026, 11, 23, 1, tzinfo=ZoneInfo("Pacific/Kiritimati"))
        with patched, patch.object(sensor, "datetime", wraps=datetime) as clock:
            instants = iter([now, now, now + timedelta(days=1)])
            clock.now.side_effect = lambda tz: next(instants).astimezone(tz)
            assert sensor.main() == 0
            item = json.loads(self._trigger(tmp_path).read_text())
            assert item["kind"] == "alert" and item["source"] == "aqi"
            assert "AQI 192" in item["text"] and "180" in item["text"]
            self._trigger(tmp_path).unlink()
            assert sensor.main() == 0
            assert not self._trigger(tmp_path).exists()
            assert sensor.main() == 0
            assert self._trigger(tmp_path).exists()
        lines = (tmp_path / "readings" / "aqi.jsonl").read_text().splitlines()
        assert [json.loads(line)["at"] for line in lines] == [
            "2026-11-23T01:00:00+14:00", "2026-11-23T01:00:00+14:00", "2026-11-24T01:00:00+14:00",
        ]
        assert json.loads(lines[-1])["data"] == {
            "aqi": 192, "level": "Unhealthy", "city": "Hoan Kiem", "dominant": "pm25",
        }
        state = json.loads((tmp_path / "skills-data" / "aqi" / "watch.json").read_text())
        assert state["last_alerted"] == "2026-11-24"

    @pytest.mark.parametrize("threshold,value", [
        (180, 90), (180, 180), (200, 192), (None, 400),
    ], ids=["below", "equal", "configured-threshold", "no-threshold"])
    def test_below_threshold_records_only(self, monkeypatch, tmp_path, threshold, value):
        """Only readings strictly above a configured threshold may alert."""
        sensor, patched = self._sensor(
            monkeypatch, tmp_path, {"city": "X", "aqi": value, "dominant": "pm25"}, threshold=threshold,
        )
        with patched:
            assert sensor.main() == 0
        assert not self._trigger(tmp_path).exists()
        assert len((tmp_path / "readings" / "aqi.jsonl").read_text().splitlines()) == 1

    def test_unpinned_sensor_records_nearest_station(self, monkeypatch, tmp_path):
        """The unattended sensor uses the same nearest-station selection as current."""
        _write_location(tmp_path, 38.722, -9.139)
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("SKILL_DATA", str(tmp_path / "skills-data" / "aqi"))
        monkeypatch.setenv("TZ", "UTC")
        sensor = _load_sensor("aqi", "aqi_sensor")
        feed = {"status": "ok", "data": {
            "aqi": 101, "dominentpol": "pm25", "city": {"name": "Riverside Park"},
        }}
        with patch.object(sensor.aqi, "_fetch", return_value=feed) as fetch:
            assert sensor.main() == 0
        fetch.assert_called_once_with("https://api.waqi.info/feed/geo:38.722;-9.139/")
        reading = json.loads((tmp_path / "readings" / "aqi.jsonl").read_text())
        assert reading["data"]["aqi"] == 101 and reading["data"]["city"] == "Riverside Park"

    def test_read_error_preserves_readings(self, monkeypatch, tmp_path, capsys):
        """Unreadable readings stop the sensor before it changes watch state or alerts."""
        sensor, patched = self._sensor(
            monkeypatch, tmp_path, {"city": "Hoan Kiem", "aqi": 192, "dominant": "pm25"},
        )
        readings_path = tmp_path / "readings" / "aqi.jsonl"
        readings_path.parent.mkdir(parents=True)
        original = (json.dumps({
            "at": datetime.now(timezone.utc).isoformat(), "summary": "earlier AQI reading",
        }) + "\n").encode("utf-8")
        readings_path.write_bytes(original)
        original_mode = readings_path.stat().st_mode
        readings_path.chmod(0o200)
        try:
            with patched:
                result = sensor.main()
        finally:
            readings_path.chmod(original_mode)

        assert result == 1
        output = capsys.readouterr()
        assert output.err == (
            f"error: cannot read {readings_path}: [Errno 13] Permission denied: '{readings_path}'\n"
        )
        assert output.out == ""
        assert readings_path.read_bytes() == original
        assert not (tmp_path / "skills-data" / "aqi" / "watch.json").exists()
        assert not self._trigger(tmp_path).exists()

    def test_error_result_fails_the_run(self, monkeypatch, tmp_path, capsys):
        sensor, patched = self._sensor(monkeypatch, tmp_path, {"error": "No location configured"})
        with patched:
            assert sensor.main() == 1
        assert "No location configured" in capsys.readouterr().err
        assert not (tmp_path / "readings").exists()


class TestWeatherSensor:
    """Rain is a transition, not a level: warn on dry-to-wet, re-arm on
    wet-to-dry, so a showery day is one warning per shower."""

    def _sensor(self, monkeypatch, tmp_path):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        skill_data = tmp_path / "skills-data" / "weather"
        skill_data.mkdir(parents=True)
        monkeypatch.setenv("SKILL_DATA", str(skill_data))
        monkeypatch.setenv("TZ", "UTC")
        return _load_sensor("weather", "weather_sensor")

    def _run(self, sensor, pop):
        forecast = {"city": {"timezone": 0}, "list": [
            {"dt": int(time.time()) + 3600, "pop": pop, "weather": [{"description": "light rain"}]},
        ]}
        current = {
            "main": {"temp": 35, "feels_like": 39, "humidity": 78},
            "weather": [{"description": "broken clouds"}], "wind": {"speed": 3},
        }
        with (
            patch.object(sensor.weather, "resolve_target", return_value=(1.0, 2.0, "Testville")),
            patch.object(sensor.weather, "get_current", return_value=current),
            patch.object(sensor.weather, "get_forecast", return_value=forecast),
        ):
            return sensor.main()

    def _trigger(self, tmp_path):
        return tmp_path / "triggers" / "weather-rain.json"

    def test_reading_records_the_point_owm_used(self, monkeypatch, tmp_path):
        """Weather readings retain the API's observed location and time alongside
        the configured target."""
        sensor = self._sensor(monkeypatch, tmp_path)
        with (
            patch.object(sensor.weather, "resolve_target", return_value=(21.028, 105.854, "Hanoi")),
            patch.object(sensor.weather, "get_current", return_value=_NULL_ISLAND),
            patch.object(sensor.weather, "get_forecast", return_value={"city": {"timezone": 0}, "list": []}),
        ):
            assert sensor.main() == 0
        reading = json.loads((tmp_path / "readings" / "weather.jsonl").read_text().strip())
        assert reading["data"]["place"] == "unnamed point (0, 0)"
        assert reading["data"]["observed"] == "10:05"
        assert "at Hanoi (observed 10:05 at unnamed point (0, 0))" in reading["summary"]

    def test_read_error_preserves_readings(self, monkeypatch, tmp_path, capsys):
        """Unreadable readings stop the sensor before it changes watch state or alerts."""
        sensor = self._sensor(monkeypatch, tmp_path)
        readings_path = tmp_path / "readings" / "weather.jsonl"
        readings_path.parent.mkdir(parents=True)
        original = (json.dumps({
            "at": datetime.now(timezone.utc).isoformat(), "summary": "earlier weather reading",
        }) + "\n").encode("utf-8")
        readings_path.write_bytes(original)
        original_mode = readings_path.stat().st_mode
        readings_path.chmod(0o200)
        try:
            result = self._run(sensor, 0.7)
        finally:
            readings_path.chmod(original_mode)

        assert result == 1
        output = capsys.readouterr()
        assert output.err == (
            f"error: cannot read {readings_path}: [Errno 13] Permission denied: '{readings_path}'\n"
        )
        assert output.out == ""
        assert readings_path.read_bytes() == original
        assert not (tmp_path / "skills-data" / "weather" / "watch.json").exists()
        assert not self._trigger(tmp_path).exists()

    def test_rain_ahead_triggers_once_per_transition(self, monkeypatch, tmp_path):
        sensor = self._sensor(monkeypatch, tmp_path)
        state = tmp_path / "skills-data" / "weather" / "watch.json"

        assert self._run(sensor, 0.7) == 0
        reading = json.loads((tmp_path / "readings" / "weather.jsonl").read_text())
        assert "broken clouds" in reading["summary"] and "35C" in reading["summary"]
        assert "70% chance of rain" in reading["summary"]
        assert reading["data"]["rain_likely"] is True
        assert json.loads(self._trigger(tmp_path).read_text())["source"] == "weather"
        assert json.loads(state.read_text())["last_state"] == "wet"
        self._trigger(tmp_path).unlink()

        assert self._run(sensor, 0.7) == 0
        assert not self._trigger(tmp_path).exists()

        assert self._run(sensor, 0.1) == 0
        assert json.loads(state.read_text())["last_state"] == "dry"
        assert not self._trigger(tmp_path).exists()

        assert self._run(sensor, 0.8) == 0
        assert self._trigger(tmp_path).exists()
        item = json.loads(self._trigger(tmp_path).read_text())
        assert item["kind"] == "alert" and "80%" in item["text"]

    def test_snow_slot_labels_the_alert_reading_and_forecast(self, monkeypatch, tmp_path):
        """A snow slot labels its precipitation chance as snow in every output."""
        sensor = self._sensor(monkeypatch, tmp_path)
        now = datetime(2026, 11, 22, 12, tzinfo=timezone.utc)
        forecast = {"city": {"timezone": 0}, "list": [{
            "dt": int((now + timedelta(hours=3)).timestamp()), "pop": 0.8,
            "main": {"temp": -2},
            "weather": [{"main": "Snow", "description": "light snow"}],
        }]}
        with (
            patch.object(sensor, "datetime", wraps=datetime) as clock,
            patch.object(sensor.weather, "resolve_target", return_value=(1.0, 2.0, "Testville")),
            patch.object(sensor.weather, "get_current", return_value=_NULL_ISLAND),
            patch.object(sensor.weather, "get_forecast", return_value=forecast),
        ):
            clock.now.return_value = now
            assert sensor.main() == 0

        trigger = json.loads(self._trigger(tmp_path).read_text())
        assert trigger["text"] == (
            "Snow likely within 3h: 80% chance of snow around 15:00 (light snow)"
        )
        reading = json.loads((tmp_path / "readings" / "weather.jsonl").read_text())
        assert reading["data"]["rain_outlook"] == "80% chance of snow around 15:00 (light snow)"
        assert sensor.weather.format_forecast(forecast, "Testville").splitlines()[1] == (
            "  2026-11-22 (Sunday): -2--2C, light snow, snow 80%"
        )

    @pytest.mark.parametrize("offset,wet", [
        (-10801, False), (-10800, True), (10800, True), (10801, False),
    ], ids=["past-slot-expired", "past-slot-boundary", "horizon-boundary", "beyond-horizon"])
    def test_slots_beyond_the_lookahead_do_not_count(self, monkeypatch, tmp_path, offset, wet):
        """Rain slots include both window boundaries and exclude the adjacent seconds."""
        sensor = self._sensor(monkeypatch, tmp_path)
        now = datetime(2026, 11, 22, 12, tzinfo=timezone.utc).timestamp()
        forecast = {"city": {"timezone": 0}, "list": [
            {"dt": int(now) + offset, "pop": 0.9, "weather": [{"description": "rain"}]},
        ]}
        actual, phrase, _ = sensor.rain_outlook(forecast, now, 3, 0.5)
        assert actual is wet
        assert ("90% chance of rain" in phrase) is wet
