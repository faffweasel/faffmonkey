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
import threading
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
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

    @pytest.mark.parametrize("prompt,clothing", [
        ("in a cafe with my laptop", "a moss-green cardigan"),
        ("in a park on top of a hill", "a moss-green cardigan"),
        ("in a red top", "red top"),
        ("in the matching tops", "matching tops"),
        ("in a sundress", "sundress"),
    ], ids=["laptop", "top-of", "top", "tops", "sundress"])
    def test_scene_clothing_overrides_only_for_garments(self, tmp_path, selfie_env, prompt, clothing):
        """Scenes keep the current outfit unless they describe clothing."""
        (Path(selfie_env["WORKSPACE"]) / "NOW.md").write_text("Wearing: a moss-green cardigan\n")
        result = _run("selfie", "selfie.py", ["--prompt", prompt], selfie_env)
        assert result.returncode == 0, result.stderr
        edit = json.loads((tmp_path / "edit-args.json").read_text())["prompt"]
        assert edit == (
            "same face with round glasses. same broad build and proportions. "
            f"{clothing}. {prompt}, relaxed, natural smile. "
            "close-up, head and shoulders. Only one person"
        )

    @pytest.mark.parametrize("content,scene", [
        ("Wearing: a red scarf (since dawn)\n", "a red scarf. at a desk, relaxed, natural smile"),
        ("", "casual everyday clothes. at a desk, relaxed, natural smile"),
        ("Wearing:\n", "casual everyday clothes. at a desk, relaxed, natural smile"),
        ("Wearing: \t \n", "casual everyday clothes. at a desk, relaxed, natural smile"),
        ("Wearing: (since dawn)\n",
         "casual everyday clothes. at a desk, relaxed, natural smile"),
    ], ids=["clothing-only", "empty-file", "empty-values",
            "whitespace-values", "timestamps-only"])
    def test_current_state_falls_back_when_file_lines_or_values_disappear(
        self, tmp_path, selfie_env, content, scene,
    ):
        """Current clothing falls back when its line has no value."""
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
    def test_no_now_ignores_outfit(self, tmp_path, selfie_env, prompt, mood, clothing, expression):
        """Ignoring current clothing leaves explicit choices, scene clothing and configured defaults."""
        (Path(selfie_env["WORKSPACE"]) / "NOW.md").write_text(
            "Wearing: a red scarf (since dawn)\n"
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


class TestAqi:
    @pytest.mark.parametrize(("args", "address"), [
        (["Ho", "Chi", "Minh", "City"], "/feed/Ho%20Chi%20Minh%20City/?token=test-key"),
        (["Ho", "Chi", "Minh", "City", "forecast"], "/feed/Ho%20Chi%20Minh%20City/?token=test-key"),
        (["search", "Ho", "Chi", "Minh"], "/search/?keyword=Ho%20Chi%20Minh&token=test-key"),
    ])
    def test_multiword_name_request(self, monkeypatch, args, address):
        """City, forecast and search requests include every word of the name."""
        monkeypatch.setenv("AQICN_API_KEY", "test-key")
        monkeypatch.setattr(sys, "argv", ["aqi.py", *args])
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{"status":"error","data":"unavailable"}'
            runpy.run_path(str(_CONTRIB_SKILLS / "aqi" / "scripts" / "aqi.py"), run_name="__main__")
        urlopen.assert_called_once()
        assert urlopen.call_args.args[0].full_url == f"https://api.waqi.info{address}"

    def test_search_requires_a_keyword(self):
        """Station searches must not silently choose a city."""
        result = _run("aqi", "aqi.py", ["search"], {"AQICN_API_KEY": ""})
        assert result.returncode == 1
        assert result.stdout.strip() == "Usage: aqi.py search <keyword>"

    def _current(self, monkeypatch, tmp_path, config, *bodies):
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
            urlopen.return_value.__enter__.return_value.read.side_effect = [
                json.dumps(body).encode() for body in bodies
            ]
            with pytest.raises(SystemExit) as exited:
                runpy.run_path(str(_CONTRIB_SKILLS / "aqi" / "scripts" / "aqi.py"), run_name="__main__")
        assert urlopen.call_count == len(bodies)
        return exited.value.code, [call.args[0].full_url for call in urlopen.call_args_list]

    @pytest.mark.parametrize("pinned", [False, True])
    def test_current_displays_one_station(self, monkeypatch, tmp_path, capsys, pinned):
        """Current selects the pin within reach of the location, or the nearest station, and reports its own reading."""
        config = {"pinned_station": {"uid": 4321, "name": "Riverside Park"}} if pinned else None
        code, urls = self._current(monkeypatch, tmp_path, config, {"status": "ok", "data": {
            "aqi": 101, "dominentpol": "pm25",
            "city": {"name": "Riverside Park", "geo": [38.75, -9.15]}, "time": {"s": "2026-08-23 14:00"},
        }})
        assert code == 0
        endpoint = "@4321" if pinned else "geo:38.722;-9.139"
        assert urls == [f"https://api.waqi.info/feed/{endpoint}/?token=test-key"]
        output = capsys.readouterr().out
        assert "Riverside Park: AQI 101" in output
        assert "Measured: 2026-08-23 14:00" in output
        assert ("[pinned station]" in output) is pinned
        assert "Range:" not in output and "avg" not in output

    def test_pin_far_from_location_reads_nearest_station(self, monkeypatch, tmp_path, capsys):
        """A pinned station more than 50 km from the configured location gives way to the nearest station."""
        config = {"pinned_station": {"uid": 4321, "name": "Hanoi UNIS"}}
        code, urls = self._current(
            monkeypatch, tmp_path, config,
            {"status": "ok", "data": {"aqi": 190, "city": {"name": "Hanoi UNIS", "geo": [21.07, 105.82]}}},
            {"status": "ok", "data": {"aqi": 42, "city": {"name": "Lisbon Avenida", "geo": [38.72, -9.14]}}},
        )
        assert code == 0
        assert urls[1] == "https://api.waqi.info/feed/geo:38.722;-9.139/?token=test-key"
        output = capsys.readouterr().out
        assert "Lisbon Avenida: AQI 42" in output
        assert "Pinned station Hanoi UNIS is" in output and "km away" in output
        assert "AQI 190" not in output and "[pinned station]" not in output
        assert json.loads((tmp_path / "skills-data" / "aqi" / "config.json").read_text()) == config

    def test_failed_pin_does_not_select_another_station(self, monkeypatch, tmp_path, capsys):
        """An unavailable pinned station stays pinned and its error is reported."""
        config = {"pinned_station": {"uid": 4321, "name": "Riverside Park"}, "watch_threshold": 180}
        _, urls = self._current(
            monkeypatch, tmp_path, config, {"status": "error", "data": "station unavailable"},
        )
        assert "/feed/@4321/" in urls[0]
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
    def _main(self, monkeypatch, capsys, tmp_path, args, instant):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.delenv("SKILL_DATA", raising=False)
        monkeypatch.setattr(sys, "argv", ["tz.py", *args])
        code = 0
        with patch("datetime.datetime", Clock):
            try:
                runpy.run_path(str(_CONTRIB_SKILLS / "timezone" / "scripts" / "tz.py"),
                               run_name="__main__")
            except SystemExit as exited:
                code = exited.code
        captured = capsys.readouterr()
        return code, captured.out + captured.err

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

    def test_city_aliases_and_iana_names(self):
        tz = _import_script("timezone", "tz")
        aliases = tz.DEFAULT_ALIASES
        assert str(tz.resolve_tz("hanoi", aliases)) == "Asia/Bangkok"
        assert str(tz.resolve_tz("Europe/Paris", aliases)) == "Europe/Paris"
        assert tz.resolve_tz("not-a-zone-xyz", aliases) is None

    def test_conversion_uses_date_in_source_zone(self, monkeypatch, capsys, tmp_path):
        """A dated conversion uses that day's offsets and preserves midnight crossings."""
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            "00:30", "london", "nyc", "--date", "2026-03-20",
        ], datetime(2026, 7, 15, 12, tzinfo=timezone.utc))

        assert code == 0, output
        destination = re.search(r"^\*\*nyc:\*\* (.+)$", output, re.M)
        assert destination is not None, output
        assert destination[1].startswith("20:30 "), output
        assert "19 March" in destination[1], output
        assert "[-1 day]" in destination[1], output

    def test_diff_uses_requested_date(self, monkeypatch, capsys, tmp_path):
        """Diff uses the first zone's requested date during staggered clock changes."""
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            "diff", "london", "nyc", "--date", "2026-03-20",
        ], datetime(2026, 7, 15, 12, tzinfo=timezone.utc))

        assert code == 0, output
        assert "Difference: nyc is -4h from london" in output
        assert "20 March" in output

    @pytest.mark.parametrize("args", [
        ["12:00", "london", "utc"], ["diff", "london", "utc"],
    ], ids=["conversion", "diff"])
    def test_invalid_date_is_refused(self, monkeypatch, capsys, tmp_path, args):
        """Both date-taking commands refuse impossible calendar dates."""
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            *args, "--date", "2026-02-30",
        ], datetime(2026, 7, 15, 12, tzinfo=timezone.utc))

        assert code != 0, output
        assert "date" in output.lower()

    def test_missing_hour_is_refused(self, monkeypatch, capsys, tmp_path):
        """A source time skipped by the spring clock change cannot be converted."""
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            "01:30", "london", "utc", "--date", "2026-03-29",
        ], datetime(2026, 3, 29, 12, tzinfo=timezone.utc))

        assert code != 0, output
        assert re.search(r"does not exist|nonexistent|non-existent", output, re.I), output
        assert "**utc:**" not in output

    def test_repeated_hour_converts_both_occurrences(self, monkeypatch, capsys, tmp_path):
        """Both instants of an autumn repeated hour are converted with distinct labels."""
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            "01:30", "london", "utc", "--date", "2026-10-25",
        ], datetime(2026, 10, 25, 12, tzinfo=timezone.utc))

        assert code == 0, output
        assert sorted(re.findall(r"^\*\*utc:\*\* (\d{2}:\d{2})", output, re.M)) == [
            "00:30", "01:30",
        ], output
        assert "BST" in output and "GMT" in output

    @pytest.mark.parametrize("month,regional", [
        (1, {"uk": "12:00", "nyc": "07:00", "sydney": "23:00"}),
        (7, {"uk": "13:00", "nyc": "08:00", "sydney": "22:00"}),
    ], ids=["january", "july"])
    def test_abbreviations_have_fixed_offsets(self, monkeypatch, capsys, tmp_path, month, regional):
        """Abbreviations keep fixed offsets while city and country aliases follow DST."""
        expected = {
            "gmt": "12:00", "bst": "13:00", "est": "07:00", "edt": "08:00",
            "cst": "06:00", "pst": "04:00", "pdt": "05:00", "cet": "13:00",
            "aest": "22:00", **regional,
        }
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            "12:00", "utc", *expected,
        ], datetime(2026, month, 15, 12, tzinfo=timezone.utc))

        assert code == 0, output
        times = dict(re.findall(r"^\*\*([^*]+):\*\* (\d{2}:\d{2})", output, re.M))
        assert times == {"utc": "12:00", **expected}, output

    def test_multi_word_iana_city_without_alias(self, monkeypatch, capsys, tmp_path):
        """A quoted city name resolves without an entry in the alias table."""
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            "12:00", "utc", "ho chi minh",
        ], datetime(2026, 7, 15, 12, tzinfo=timezone.utc))

        assert code == 0, output
        assert "**ho chi minh:** 19:00" in output

    @pytest.mark.parametrize("source,target,hours,day", [
        ("Pacific/Auckland", "Pacific/Honolulu", "+1h", "-1 day"),
        ("Pacific/Honolulu", "Pacific/Auckland", "-1h", "+1 day"),
    ], ids=["previous-day", "next-day"])
    def test_diff_across_date_line(self, monkeypatch, capsys, tmp_path, source, target, hours, day):
        """Date-line neighbours have a small clock difference and a separate day difference."""
        code, output = self._main(monkeypatch, capsys, tmp_path, [
            "diff", source, target,
        ], datetime(2026, 1, 15, 12, tzinfo=timezone.utc))

        assert code == 0, output
        assert f"Difference: {target} is {hours} from {source}" in output
        assert day in output
        assert "Good overlap" in output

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

    @pytest.mark.parametrize("prepare,error_pattern", [
        pytest.param(lambda path: path.write_text("{broken"), r"aliases\.json", id="invalid-json"),
        pytest.param(lambda path: path.write_text("[]"), r"aliases\.json", id="non-object"),
        pytest.param(lambda path: path.mkdir(), r"aliases\.json", id="directory"),
        pytest.param(
            lambda path: path.write_text('{"office": "Europe/Berln"}'),
            r"aliases\.json.*\boffice\b", id="unknown-zone",
        ),
        pytest.param(
            lambda path: path.write_text('{"holiday": "Europe/Berln"}'),
            r"aliases\.json.*\bholiday\b", id="unused-unknown-zone",
        ),
        pytest.param(
            lambda path: path.write_text('{"holiday": "../Europe/Berlin"}'),
            r"aliases\.json.*\bholiday\b", id="unused-invalid-zone-name",
        ),
    ])
    def test_broken_aliases_stop_cli(self, tmp_path, prepare, error_pattern):
        """Broken alias files identify the file and invalid entry even when unused."""
        path = tmp_path / "skills-data" / "timezone" / "aliases.json"
        path.parent.mkdir(parents=True)
        prepare(path)

        result = _run("timezone", "tz.py", ["12:00", "utc", "office"], {
            "WORKSPACE": str(tmp_path), "TZ": "UTC",
        })

        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        assert "Traceback" not in output
        assert re.search(error_pattern, output), output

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
        """Cosmetic URL variants cannot resurface a page recorded as told."""
        url = "https://example.com/live?topic=ai"
        assert self._check(digest_env, url) == [url]
        self._told(digest_env)
        assert self._check(digest_env, variant) == ["No unseen URLs."]

    @staticmethod
    def _check(env, *urls, digest="News"):
        result = _run("digest-engine", "feed_fetch.py", ["--digest", digest, "--check-urls", *urls], env)
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()

    @staticmethod
    def _told(env, digest="News"):
        result = _run("digest-engine", "feed_fetch.py", ["--told", digest], env)
        assert result.returncode == 0, result.stderr

    def test_fetch_and_search_record_only_when_told(self, tmp_path, digest_env) -> None:
        """Fetching and checking preserve candidates until told records the feed and all URL batches."""
        feed_url = "https://example.com/feed-item"
        feed = tmp_path / "feed.xml"
        feed.write_text(
            f"<rss><channel><item><title>Feed item</title><link>{feed_url}</link>"
            "<guid>feed-item</guid></item></channel></rss>"
        )
        (Path(digest_env["SKILL_DATA"]) / "digests.json").write_text(json.dumps({
            "digests": [{"name": "News", "sources": {"rss": [feed.as_uri()]}}],
        }))
        result = _run("digest-engine", "feed_fetch.py", ["--digest", "News"], digest_env)
        assert result.returncode == 0, result.stderr
        assert feed_url in result.stdout
        result = _run("digest-engine", "feed_fetch.py", ["--digest", "News", "--json"], digest_env)
        assert result.returncode == 0, result.stderr
        fetched = json.loads(result.stdout)
        assert [item["link"] for item in fetched["rss_items"]] == [feed_url]
        assert fetched["seen_filtered"] == 0

        urls = ["https://example.com/z", "https://example.com/a", "https://example.com/m"]
        assert self._check(digest_env, *urls[:2]) == urls[:2]
        assert self._check(digest_env, *urls[:2]) == urls[:2]
        assert self._check(digest_env, urls[2]) == urls[2:]
        self._told(digest_env)

        result = _run("digest-engine", "feed_fetch.py", ["--digest", "News", "--json"], digest_env)
        assert result.returncode == 0, result.stderr
        told = json.loads(result.stdout)
        assert told["rss_items"] == []
        assert told["seen_filtered"] == 1
        assert self._check(digest_env, *urls) == ["No unseen URLs."]

    def test_digest_json_reports_failed_feeds_and_keeps_working_items(
        self, tmp_path: Path, digest_env,
    ) -> None:
        """Digest JSON names fetch and parse failures while retaining successful items."""
        working = tmp_path / "working.xml"
        working.write_text(
            "<rss><channel><item><title>Working item</title>"
            "<link>https://example.com/item</link></item></channel></rss>"
        )
        missing = tmp_path / "missing.xml"
        invalid = tmp_path / "invalid.xml"
        invalid.write_text("This is not XML.")
        (Path(digest_env["SKILL_DATA"]) / "digests.json").write_text(json.dumps({
            "digests": [{"name": "News", "sources": {
                "rss": [working.as_uri(), missing.as_uri(), invalid.as_uri()],
            }}],
        }))

        result = _run("digest-engine", "feed_fetch.py", ["--digest", "News", "--json"], digest_env)

        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert [item["link"] for item in output["rss_items"]] == ["https://example.com/item"]
        failed = output["failed"]
        assert sorted(entry["url"] for entry in failed) == sorted([missing.as_uri(), invalid.as_uri()])
        for entry in failed:
            assert entry["error"].strip()

    @pytest.mark.parametrize("query", ["?page=2", "?preview="])
    def test_non_tracking_query_distinguishes_pages(self, digest_env, query: str) -> None:
        """Non-tracking query parameters identify a different page."""
        url = "https://example.com/live"
        self._check(digest_env, url)
        self._told(digest_env)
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
        self._told(digest_env)
        assert ff.filter_unseen(items, ff.load_seen("News")) == ([], 1)

    def test_digests_do_not_share_url_records(self, digest_env) -> None:
        """A page remembered by one digest remains new to another digest, whatever the name's case."""
        url = "https://example.com/live"
        for digest, expected in (("NEWS", url), ("Other", url), ("news", "No unseen URLs.")):
            assert self._check(digest_env, url, digest=digest) == [expected]
            self._told(digest_env, digest=digest)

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
        self._told(digest_env)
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
        monkeypatch.setattr(ff, "fetch_feed", lambda url, failed=None: _RSS_SAMPLE)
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

    @pytest.mark.parametrize("skill,script,reader,filename,empty", [
        ("calendar", "cal.py", "load_config", "calendars.json", []),
        ("digest-engine", "feed_fetch.py", "load_digests", "digests.json", []),
        ("reminders", "remind.py", "load_reminders", "reminders.json", {"reminders": []}),
        ("timezone", "tz.py", "load_aliases", "aliases.json", None),
    ])
    def test_missing_skill_data_uses_defaults(
        self, tmp_path, monkeypatch, capsys, skill, script, reader, filename, empty,
    ):
        """Missing skill data uses each reader's default; digest-engine names the expected file."""
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.delenv("SKILL_DATA", raising=False)
        namespace = runpy.run_path(str(_CONTRIB_SKILLS / skill / "scripts" / script))
        if skill == "timezone":
            empty = namespace["DEFAULT_ALIASES"]
        assert namespace[reader]() == empty
        if skill == "digest-engine":
            path = tmp_path / "skills-data" / skill / filename
            assert capsys.readouterr().err == f"Config not found: {path}\n"


class TestGithubDeps:
    def _config(self, monkeypatch, tmp_path, prereleases=False):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.delenv("SKILL_DATA", raising=False)
        data = tmp_path / "skills-data" / "github-deps"
        data.mkdir(parents=True, exist_ok=True)
        (data / "repos.json").write_text(json.dumps({"repos": [
            {"owner": "x", "repo": "widget", "label": "Widget", "prereleases": prereleases},
            {"owner": "x", "repo": "other", "label": "Other"},
        ]}))

    def _release(self, tag, body="", prerelease=False, repo="widget"):
        return {"tag_name": tag, "name": f"Release {tag}", "body": body,
                "html_url": f"https://github.com/x/{repo}/releases/tag/{tag}",
                "prerelease": prerelease, "draft": False, "published_at": "2020-01-01T00:00:00Z"}

    def _command(self, capsys, replies, *argv):
        def respond(request, **kwargs):
            assert request.get_method() == "GET"
            endpoints = {f"https://api.github.com/repos/x/{repo}/releases": body
                         for repo, body in replies.items()}
            body = endpoints[request.full_url]
            if isinstance(body, Exception):
                raise body
            return BytesIO(json.dumps(body).encode())

        gh = _import_script("github-deps", "github_releases")
        with patch("urllib.request.urlopen", side_effect=respond):
            gh.main(list(argv))
        return capsys.readouterr().out

    def test_check_reports_each_release_until_told(self, monkeypatch, tmp_path, capsys):
        """Check is silent until seeded, then reports only untold releases with bounded notes."""
        self._config(monkeypatch, tmp_path)
        old = self._release("v1.0.0", "already told notes")
        replies = {"widget": [old], "other": [self._release("v8.0.0-rc1", "hidden", True, "other")]}
        assert self._command(capsys, replies, "check") == ""
        self._command(capsys, replies, "told")
        prefix = "INTRO\n" + "a" * 1993 + "\n"
        extra = "BREAKING API\nsecurity fix\nCVE-2026-1234\nmigration guide\ndeprecation notice\n"
        extra = (extra + "security ").ljust(1000, "z")
        notes = prefix + "ordinary tail omitted\n" + extra + "OVERFLOW\n"
        newest = self._release("v2.0.0", notes)
        preview = self._release("v3.0.0-rc1", "preview notes", True)
        replies["widget"] = [preview, newest, self._release("v1.5.0"), old]
        out = self._command(capsys, replies, "check")
        assert out.count("Widget") == 1
        assert all(text in out for text in ("v1.0.0", "v1.5.0", "v2.0.0", newest["html_url"], prefix, extra))
        assert "no notes" in out.lower()
        assert not any(text in out for text in ("Other", "hidden", "v8.0.0-rc1", "v3.0.0-rc1", "preview notes",
                                               "already told notes", "ordinary tail omitted", "OVERFLOW"))
        assert re.search(r"\b(major|minor|patch)\b", out.lower()) is None
        repeated = self._command(capsys, replies, "check")
        assert all(text in repeated for text in ("Widget", "v1.0.0", "v2.0.0", "v1.5.0", prefix, extra))
        self._command(capsys, replies, "told")
        assert self._command(capsys, replies, "check") == ""
        self._config(monkeypatch, tmp_path, prereleases=True)
        out = self._command(capsys, replies, "check")
        assert all(text in out for text in ("Widget", "v2.0.0", "v3.0.0-rc1", "preview notes", preview["html_url"]))
        assert prefix not in out
        self._command(capsys, replies, "told")
        assert self._command(capsys, replies, "check") == ""
        replies["widget"] = [self._release("v5.0.0", "latest notes"), self._release("v4.0.0", "gap notes")]
        out = self._command(capsys, replies, "check")
        assert all(text in out for text in ("v3.0.0-rc1", "v5.0.0", "latest notes", "gap notes"))
        self._command(capsys, replies, "told")
        assert self._command(capsys, replies, "check") == ""

    def test_show_and_list_do_not_acknowledge(self, monkeypatch, tmp_path, capsys):
        """On-demand reads leave the scheduled report and its acknowledgement unchanged."""
        self._config(monkeypatch, tmp_path, prereleases=True)
        replies = {"widget": [self._release("v1.0.0", "first notes")], "other": []}
        out = self._command(capsys, replies, "show", "Widget")
        assert all(text in out for text in ("Widget", "v1.0.0", "first notes", replies["widget"][0]["html_url"]))
        assert "v1.0.0" not in self._command(capsys, replies, "list")
        assert self._command(capsys, replies, "check") == ""
        self._command(capsys, replies, "told")
        out = self._command(capsys, replies, "show", "Widget")
        assert "v1.0.0" in out and re.search(r"nothing new|no new|up.to.date", out.lower())
        out = self._command(capsys, replies, "list")
        assert all(text in out for text in ("Widget", "x/widget", "Other", "x/other", "v1.0.0"))
        assert re.search(r"\b(true|on|yes|enabled)\b", out.lower())
        assert re.search(r"\b(false|off|no|disabled)\b", out.lower())
        replies["widget"].insert(0, self._release("v2.0.0", "second notes"))
        shown = self._command(capsys, replies, "show", "Widget")
        expected = ("Widget", "v1.0.0", "v2.0.0", "second notes", replies["widget"][0]["html_url"])
        assert all(text in shown for text in expected)
        assert "first notes" not in shown and "Other" not in shown
        out = self._command(capsys, replies, "check")
        assert all(text in out for text in expected)
        replies["unlisted"] = [self._release("v9.0.0", "ad hoc notes", repo="unlisted")]
        out = self._command(capsys, replies, "show", "x/unlisted")
        assert all(text in out for text in ("x/unlisted", "v9.0.0", "ad hoc notes", replies["unlisted"][0]["html_url"]))
        repeated = self._command(capsys, replies, "show", "x/unlisted")
        assert all(text in repeated for text in ("x/unlisted", "v9.0.0", "ad hoc notes"))
        out = self._command(capsys, replies, "check")
        assert all(text in out for text in expected)
        assert "ad hoc notes" not in out and "x/unlisted" not in out

    @pytest.mark.parametrize("failure,error", [
        (HTTPError("https://api.github.com", 429, "Too Many Requests", {}, None), "429"),
        (URLError("offline"), "offline"),
        ({"message": "unexpected object"}, "list"),
    ], ids=["rate-limit", "network", "non-list"])
    def test_failed_repo_is_retried_after_told(self, monkeypatch, tmp_path, capsys, failure, error):
        """A failed fetch preserves its baseline while successful repos advance independently."""
        self._config(monkeypatch, tmp_path)
        old = self._release("v1.0.0", "old notes")
        other_old = self._release("v1.0.0", "old notes", repo="other")
        replies = {"widget": [old], "other": [other_old]}
        self._command(capsys, replies, "check")
        self._command(capsys, replies, "told")
        new = self._release("v2.0.0", "successful notes", repo="other")
        replies.update(widget=failure, other=[new, other_old])
        out = self._command(capsys, replies, "check")
        assert "x/widget" in out and error in out.lower()
        assert all(text in out for text in ("Other", "v1.0.0", "v2.0.0", "successful notes", new["html_url"]))
        replies["other"] = [self._release("v3.0.0", "arrived after check", repo="other"), new, other_old]
        self._command(capsys, replies, "told")
        replies["other"] = [new, other_old]
        out = self._command(capsys, replies, "check")
        assert "x/widget" in out and error in out.lower()
        assert "Other" not in out and "successful notes" not in out
        replies["widget"] = [self._release("v4.0.0", "recovered notes"), old]
        out = self._command(capsys, replies, "check")
        assert all(text in out for text in ("Widget", "v1.0.0", "v4.0.0", "recovered notes"))
        assert "Other" not in out
        self._command(capsys, replies, "told")
        assert self._command(capsys, replies, "check") == ""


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
        prompt = "A bright fox!"
        args += ["--prompt", prompt, "--count", "5"]
        monkeypatch.setattr(sys, "argv", args)
        monkeypatch.setenv("VENICE_API_KEY", "test-key")
        batches = [[b"first"]]
        if mode == "batch":
            batches = [[b"first", b"second", b"third", b"fourth"], [b"fifth"]]
        with (
            patch.object(mod.dt, "datetime", wraps=datetime) as clock,
            patch("urllib.request.urlopen") as urlopen,
        ):
            clock.now.return_value = datetime(2026, 11, 10, 12, 34, 56)
            urlopen.return_value.__enter__.return_value.read.side_effect = [
                json.dumps({"images": [base64.b64encode(data).decode() for data in batch]}).encode()
                for batch in batches
            ]
            assert mod.main() == 0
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
            payload = {**expected, "prompt": prompt}
            if mode == "batch" and index == 0:
                payload["variants"] = 4
            assert json.loads(request.data) == payload
        stamp = "20261110-123456"
        if mode == "single":
            names = ["result.jpg"]
        else:
            names = [f"{stamp}-{i:03d}-a-bright-fox.png" for i in range(1, 6)]
        assert sorted(path.name for path in out_dir.iterdir()) == sorted([*names, "prompts.jsonl"])
        for name, data in zip(names, [data for batch in batches for data in batch], strict=True):
            assert (out_dir / name).read_bytes() == data
        entries = [json.loads(line) for line in (out_dir / "prompts.jsonl").read_text().splitlines()]
        assert [entry["file"] for entry in entries] == names
        assert all(entry["model"] == "custom-image" for entry in entries)
        assert [entry["prompt"] for entry in entries] == [prompt] * len(names)
        output = capsys.readouterr()
        assert output.err == ""
        assert [line for line in output.out.splitlines() if line.startswith("MEDIA-")] == [
            f"MEDIA-{'b' * 32}: {out_dir / name}" for name in names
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
        original_config = venice_common.load_config()
        (skill / "seed" / "config.json").write_text(json.dumps({
            "edit": {"model": "changed-seed-model"},
        }))
        assert venice_common.load_config() == original_config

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
    def _command(
        self, monkeypatch, tmp_path, capsys, command,
        *, meteo=None, openweathermap=None, requests=None,
        current=None, failures=None, city="kiritimati",
        instant=datetime(2026, 12, 5, 21, tzinfo=timezone.utc),
    ):
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.delenv("OPENWEATHERMAP_API_KEY", raising=False)
        if openweathermap is not None:
            monkeypatch.setenv("OPENWEATHERMAP_API_KEY", "test-key")
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.setattr(sys, "argv", ["weather.py", command, *([city] if city else [])])
        w = _import_script("weather", "weather")
        dates = [f"2026-12-{day:02d}" for day in range(6, 13)]
        data = {
            "latitude": 1.875, "longitude": -157.375,
            "timezone": "Pacific/Kiritimati", "utc_offset_seconds": 50400,
            "current": {
                "time": "2026-12-06T11:00", "interval": 900,
                "temperature_2m": 27.3, "apparent_temperature": 30.1,
                "relative_humidity_2m": 74, "wind_speed_10m": 5.2,
                "wind_gusts_10m": 9.4, "weather_code": 3,
            },
            "hourly": {
                "time": [f"{day}T{hour:02d}:00" for day in dates for hour in range(24)],
                "temperature_2m": [round(20 + i / 10, 1) for i in range(168)],
                "apparent_temperature": [round(22 + i / 10, 1) for i in range(168)],
                "precipitation_probability": [i % 24 for i in range(168)],
                "wind_gusts_10m": [round(3 + i / 10, 1) for i in range(168)],
                "uv_index": [i % 12 / 10 for i in range(168)],
                "weather_code": [0, 61] * 84,
            },
            "daily": {
                "time": dates,
                "temperature_2m_min": [19, 18, 17, 16, 15, 14, 13],
                "temperature_2m_max": [31, 32, 33, 34, 35, 36, 37],
                "apparent_temperature_min": [21, 20, 19, 18, 17, 16, 15],
                "apparent_temperature_max": [35, 36, 37, 38, 39, 40, 41],
                "precipitation_probability_max": [95, 85, 75, 65, 55, 45, 35],
                "precipitation_sum": [12.4, 8.3, 4.2, 2.1, 1.2, 0.3, 0],
                "wind_gusts_10m_max": [15.6, 16.7, 17.8, 18.9, 19.1, 20.2, 21.3],
                "uv_index_max": [8.7, 7.6, 6.5, 5.4, 4.3, 3.2, 2.1],
                "weather_code": [95, 3, 0, 45, 63, 71, 2],
            },
        }
        data.update(meteo or {})
        geocoding = {"results": [{
            "name": "Kiritimati", "country": "Kiribati", "latitude": 1.8721,
            "longitude": -157.4278, "timezone": "Pacific/Kiritimati",
        }]}
        queries = []

        def geocode_reply(query):
            assert query["name"] == ["kiritimati"]
            assert query["count"] == ["1"]
            return geocoding

        def forecast_reply(query):
            assert query["latitude"] == ["1.8721"]
            assert query["longitude"] == ["-157.4278"]
            assert query["timezone"] == ["auto"]
            assert query["wind_speed_unit"] == ["ms"]
            queries.append(query)
            return data

        def cross_check_reply(query):
            for field, value in {
                "lat": ["1.8721"], "lon": ["-157.4278"],
                "units": ["metric"], "appid": ["test-key"],
            }.items():
                assert query[field] == value
            if requests is not None:
                requests.append(query)
            return openweathermap

        endpoints = {
            ("geocoding-api.open-meteo.com", "/v1/search"): geocode_reply,
            ("api.open-meteo.com", "/v1/forecast"): forecast_reply,
            ("api.openweathermap.org", "/data/2.5/forecast"): cross_check_reply,
            ("api.openweathermap.org", "/data/2.5/weather"): lambda query: current,
        }

        def reply(request, **kwargs):
            url = urlsplit(request.full_url)
            if url.netloc in (failures or {}):
                raise failures[url.netloc]
            body = endpoints[(url.netloc, url.path)](parse_qs(url.query))
            return BytesIO(json.dumps(body).encode())

        with (
            patch("urllib.request.urlopen", side_effect=reply),
            patch("time.time", return_value=instant.timestamp()),
        ):
            try:
                status = w.main()
            except SystemExit as error:
                status = error.code
        return status, capsys.readouterr(), data, queries

    def _answer(
        self, monkeypatch, tmp_path, capsys, command, blocks,
        *, meteo=None, openweathermap=None, requests=None, failures=None,
    ):
        status, captured, data, queries = self._command(
            monkeypatch, tmp_path, capsys, command, meteo=meteo,
            openweathermap=openweathermap, requests=requests, failures=failures,
        )
        assert status == 0, captured.err
        assert queries
        for block in blocks:
            requested = {
                field for query in queries for value in query.get(block, [])
                for field in value.split(",")
            }
            assert data[block].keys() - {"time", "interval"} <= requested
        assert captured.err == ""
        out = captured.out.strip()
        assert "Kiritimati, Kiribati" in out
        assert out.endswith("Weather data by Open-Meteo.com")
        return out.lower(), data

    def _comparison_data(self):
        dates = [f"2026-12-{day:02d}" for day in range(6, 13)]
        meteo = {
            "hourly": {
                "time": [f"{day}T{hour:02d}:00" for day in dates for hour in range(24)],
                **{field: [value] * 168 for field, value in {
                    "temperature_2m": 22, "apparent_temperature": 24,
                    "precipitation_probability": 0, "wind_gusts_10m": 5,
                    "uv_index": 1, "weather_code": 0,
                }.items()},
            },
            "daily": {
                "time": dates,
                **{field: [value] * 7 for field, value in {
                    "temperature_2m_min": 20, "temperature_2m_max": 25,
                    "apparent_temperature_min": 22, "apparent_temperature_max": 27,
                    "precipitation_probability_max": 0, "precipitation_sum": 0,
                    "wind_gusts_10m_max": 5, "uv_index_max": 1, "weather_code": 0,
                }.items()},
            },
        }
        meteo["hourly"]["temperature_2m"] = ([20, 25] + [22] * 22) * 7
        local = datetime(2026, 12, 6, 14, tzinfo=timezone(timedelta(hours=14)))
        entries = [{
            "dt": int((local + timedelta(hours=3 * i)).timestamp()),
            "main": {"temp": [22, 22, 22, 22, 20, 25, 22, 22][i % 8], "feels_like": 24},
            "pop": 0, "wind": {"gust": 5},
            "weather": [{"id": 800, "description": "clear sky"}],
        } for i in range(40)]
        return meteo, {"city": {"timezone": 50400}, "list": entries}

    def _assert_disagreements(self, out, expected):
        notes = [line for line in out.splitlines()
                 if "open-meteo" in line and "openweathermap" in line]
        assert len(notes) == len(expected), out
        remaining = notes.copy()
        for period, hazard, meteo, owm in expected:
            matching = [line for line in remaining
                        if re.search(period, line) and re.search(hazard, line)]
            assert len(matching) == 1, out
            line = matching[0]
            remaining.remove(line)
            assert re.search(rf"open-meteo(?:\.com)?(?:(?!openweathermap).)*(?:{meteo})", line), line
            assert re.search(rf"openweathermap(?:(?!open-meteo).)*(?:{owm})", line), line
        credits = [line for line in out.splitlines()
                   if "openweathermap" in line and line not in notes]
        assert len(credits) == 1, out

    def _assert_daily(self, out, data, indexes):
        lines = [line for line in out.splitlines()
                 if re.search(r"\d{4}-\d{2}-\d{2}", line) and not re.search(r"\d{2}:\d{2}", line)]
        assert [re.search(r"\d{4}-\d{2}-\d{2}", line)[0] for line in lines] == [
            data["daily"]["time"][i] for i in indexes
        ]
        conditions = ["thunderstorm", "overcast", "clear sky", "fog", "moderate rain",
                      "slight snow", "partly cloudy"]
        fields = ["temperature_2m_min", "temperature_2m_max", "apparent_temperature_min",
                  "apparent_temperature_max", "precipitation_probability_max", "precipitation_sum",
                  "wind_gusts_10m_max", "uv_index_max"]
        for line, i in zip(lines, indexes, strict=True):
            body = line.split(data["daily"]["time"][i], 1)[1]
            assert [float(n) for n in re.findall(r"\d+(?:\.\d+)?", body)] == [
                data["daily"][field][i] for field in fields
            ]
            assert conditions[i] in body
            assert "feels" in body and "rain" in body and "gust" in body and "uv" in body
            assert "%" in body and "mm" in body and "m/s" in body

    @pytest.mark.parametrize("command, blocks, days", [
        ("now", ["current"], []), ("advice", ["current", "daily"], [0, 1]),
    ])
    def test_current_commands_answer_without_a_key(
        self, monkeypatch, tmp_path, capsys, command, blocks, days,
    ):
        """Current answers name the returned grid point and local observation time."""
        out, data = self._answer(monkeypatch, tmp_path, capsys, command, blocks)
        assert re.search(r"27\.3\s*°?c", out)
        assert re.search(r"feels[^\n]*30\.1\s*°?c", out)
        assert re.search(r"humidity[^\n]*\b74\s*%", out)
        assert re.search(r"wind[^\n]*\b5\.2\s*m/s", out)
        assert re.search(r"gust[^\n]*\b9\.4\s*m/s", out)
        assert "overcast" in out
        assert "1.875" in out and "-157.375" in out
        assert "11:00" in out and "local" in out
        self._assert_daily(out, data, days)

    @pytest.mark.parametrize("command, day, hours", [
        ("today", 0, range(11, 24)), ("tomorrow", 1, range(24)),
    ])
    def test_local_hours_and_whole_day(self, monkeypatch, tmp_path, capsys, command, day, hours):
        """Hourly views cover the requested local hours and retain independent daily totals."""
        out, data = self._answer(monkeypatch, tmp_path, capsys, command, ["hourly", "daily"])
        lines = [line for line in out.splitlines() if re.search(r"\d{2}:\d{2}", line)]
        assert [re.search(r"\d{2}:\d{2}", line)[0] for line in lines] == [
            f"{hour:02d}:00" for hour in hours
        ]
        fields = ["temperature_2m", "apparent_temperature", "precipitation_probability",
                  "wind_gusts_10m", "uv_index"]
        for line, hour in zip(lines, hours, strict=True):
            body = re.split(r"\d{2}:\d{2}", line, maxsplit=1)[1]
            i = day * 24 + hour
            assert [float(n) for n in re.findall(r"\d+(?:\.\d+)?", body)] == [
                data["hourly"][field][i] for field in fields
            ]
            assert ["clear sky", "slight rain"][hour % 2] in body
            assert "feels" in body and "gust" in body and "uv" in body
            assert "%" in body and "m/s" in body
        self._assert_daily(out, data, [day])

    def test_forecast_has_seven_whole_local_days(self, monkeypatch, tmp_path, capsys):
        """The week starts today locally and uses daily figures for all seven days."""
        out, data = self._answer(monkeypatch, tmp_path, capsys, "forecast", ["daily"])
        assert not re.search(r"\d{2}:\d{2}", out)
        self._assert_daily(out, data, range(7))

    @pytest.mark.parametrize(
        "command, day, hazard, safe, dangerous, slots, daily, yes, no",
        [
            ("today", 0, r"rain|snow|precipitation",
             {"precipitation_probability": 20}, {"precipitation_probability": [50, 50]},
             [{"pop": 0.2, "weather": [{"id": 500, "description": "light rain"}]},
              {"pop": 0.5, "weather": [{"id": 600, "description": "light snow"}]},
              {"pop": 0.8, "weather": [{"id": 501, "description": "moderate rain"}]}],
             {"precipitation_probability_max": 50}, r"50\s*%", r"20\s*%"),
            ("tomorrow", 1, "thunderstorm",
             {"weather_code": 3}, {"weather_code": [95, 99]},
             [{"weather": [{"id": 300, "description": "light drizzle"}]},
              {"weather": [{"id": 200, "description": "thunderstorm with light rain"}]},
              {"weather": [{"id": 232, "description": "thunderstorm with heavy drizzle"}]}],
             {"weather_code": 99}, "thunderstorm", r"overcast|drizzle|no thunderstorm"),
            ("today", 0, r"wind|gust",
             {"wind_gusts_10m": 16.9}, {"wind_gusts_10m": [17, 17]},
             [{"wind": {"gust": 16.9}}, {"wind": {"gust": 17}}, {"wind": {"gust": 20}}],
             {"wind_gusts_10m_max": 17}, r"\b17(?:\.0)?\s*m/s", r"16\.9\s*m/s"),
            ("tomorrow", 1, r"heat|feels",
             {"apparent_temperature": 39.9}, {"apparent_temperature": [40, 40]},
             [{"main": {"temp": 22, "feels_like": 39.9}},
              {"main": {"temp": 22, "feels_like": 40}},
              {"main": {"temp": 22, "feels_like": 42}}],
             {"apparent_temperature_max": 40}, r"\b40(?:\.0)?\s*°?c", r"39\.9\s*°?c"),
            ("tomorrow", 1, r"cold|ice|freez",
             {"temperature_2m": 0.1}, {"temperature_2m": [0, 0]},
             [{"main": {"temp": 0.1, "feels_like": 2}},
              {"main": {"temp": 0, "feels_like": 2}},
              {"main": {"temp": -1, "feels_like": 2}}],
             {"temperature_2m_min": 0}, r"(?<![\d.])0(?:\.0)?\s*°?c", r"0\.1\s*°?c"),
        ],
        ids=["rain-and-snow", "thunderstorm", "wind", "heat", "cold"],
    )
    def test_hourly_cross_check_reports_only_hazard_disagreements(
        self, monkeypatch, tmp_path, capsys, command, day, hazard,
        safe, dangerous, slots, daily, yes, no,
    ):
        """Either source can flag a hazard; each preceding three-hour period is compared once."""
        meteo, owm = self._comparison_data()
        for field, value in safe.items():
            meteo["hourly"][field][day * 24 + 11:(day + 1) * 24] = [value] * 13
        for field, values in dangerous.items():
            for hour, value in zip([12, 18], values, strict=True):
                start = day * 24 + hour
                meteo["hourly"][field][start:start + 2] = [value] * 2
        for field, value in daily.items():
            meteo["daily"][field][day] = value
        first = day * 8
        for index, values in zip(range(first, first + 4),
                                 [slots[0], slots[1], slots[2], slots[0]], strict=True):
            owm["list"][index].update(values)
        requests = []
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, command, ["hourly", "daily"],
            meteo=meteo, openweathermap=owm, requests=requests,
        )
        date = meteo["daily"]["time"][day]
        self._assert_disagreements(out, [
            (rf"{date}.*11:00.*14:00", hazard, yes, no),
            (rf"{date}.*14:00.*17:00", hazard, no, yes),
        ])
        assert requests

    @pytest.mark.parametrize("meteo_probability, owm_probability, periods", [
        (51, 49, []),
        (58, 28, [r"2026-12-06.*11:00.*14:00", r"2026-12-06 \(covered.*\),"]),
        (45, 10, []),
        (95, 60, []),
    ], ids=["51-49", "58-28", "45-10", "95-60"])
    def test_rain_disagreement_requires_threshold_crossing_and_thirty_point_gap(
        self, monkeypatch, tmp_path, capsys, meteo_probability, owm_probability, periods,
    ):
        """Hourly and day rain notes require opposite hazard flags and a gap of at least 30 points."""
        meteo, owm = self._comparison_data()
        meteo["hourly"]["precipitation_probability"][14] = meteo_probability
        owm["list"][0]["pop"] = owm_probability / 100
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, "today", ["hourly", "daily"],
            meteo=meteo, openweathermap=owm,
        )
        self._assert_disagreements(out, [
            (period, r"rain|snow|precipitation", rf"{meteo_probability}\s*%",
             rf"{owm_probability}\s*%") for period in periods
        ])

    @pytest.mark.parametrize(
        "key, threshold, field, value, slot, hazard, meteo_text, owm_text",
        [
            ("precipitation_probability", 70, "precipitation_probability", 60,
             {"pop": 0.9}, r"rain|snow|precipitation", r"60\s*%", r"90\s*%"),
            ("gust_ms", 20, "wind_gusts_10m", 19,
             {"wind": {"gust": 21}}, r"wind|gust", r"19\s*m/s", r"21\s*m/s"),
            ("heat_feels_like_c", 45, "apparent_temperature", 42,
             {"main": {"temp": 22, "feels_like": 46}}, r"heat|feels",
             r"42\s*°?c", r"46\s*°?c"),
            ("cold_c", 5, "temperature_2m", 4,
             {"main": {"temp": 6, "feels_like": 24}}, r"cold|ice|freez",
             r"\b4\s*°?c", r"\b6\s*°?c"),
        ],
        ids=["precipitation_probability", "gust_ms", "heat_feels_like_c", "cold_c"],
    )
    def test_cross_check_uses_configured_hazard_threshold(
        self, monkeypatch, tmp_path, capsys,
        key, threshold, field, value, slot, hazard, meteo_text, owm_text,
    ):
        """Configured thresholds govern hourly and day notes; precipitation is a percent."""
        skill_data = tmp_path / "skills-data" / "weather"
        skill_data.mkdir(parents=True)
        (skill_data / "config.json").write_text(json.dumps({key: threshold}))
        monkeypatch.setenv("SKILL_DATA", str(skill_data))
        meteo, owm = self._comparison_data()
        meteo["hourly"][field][14] = value
        owm["list"][0].update(slot)
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, "today", ["hourly", "daily"],
            meteo=meteo, openweathermap=owm,
        )
        day = re.escape("2026-12-06 (covered 2026-12-06 11:00 to 2026-12-06 23:00)")
        self._assert_disagreements(out, [
            (r"2026-12-06.*11:00.*14:00", hazard, meteo_text, owm_text),
            (rf"{day},", hazard, meteo_text, owm_text),
        ])

    def test_slot_cross_check_includes_end_hour_only_in_the_ending_slot(
        self, monkeypatch, tmp_path, capsys,
    ):
        """Rain, gusts and weather codes at a boundary belong only to the slot ending there."""
        meteo, owm = self._comparison_data()
        meteo["hourly"]["precipitation_probability"][24 + 11] = 50
        meteo["hourly"]["wind_gusts_10m"][24 + 14] = 17
        meteo["hourly"]["weather_code"][24 + 17] = 95
        meteo["daily"]["precipitation_probability_max"][1] = 50
        meteo["daily"]["wind_gusts_10m_max"][1] = 17
        meteo["daily"]["weather_code"][1] = 95
        requests = []
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, "tomorrow", ["hourly", "daily"],
            meteo=meteo, openweathermap=owm, requests=requests,
        )
        day = re.escape("2026-12-07 (covered 2026-12-06 23:00 to 2026-12-07 23:00)")
        self._assert_disagreements(out, [
            (r"2026-12-07.*08:00.*11:00", r"rain|snow|precipitation", r"50\s*%", r"\b0\s*%"),
            (r"2026-12-07.*11:00.*14:00", r"wind|gust", r"17\s*m/s", r"5\s*m/s"),
            (r"2026-12-07.*14:00.*17:00", "thunderstorm", "thunderstorm", "no thunderstorm"),
            (rf"{day},", r"rain|snow|precipitation", r"50\s*%", r"\b0\s*%"),
            (rf"{day},", r"wind|gust", r"17\s*m/s", r"5\s*m/s"),
            (rf"{day},", "thunderstorm", "thunderstorm", "no thunderstorm"),
        ])
        assert requests

    @pytest.mark.parametrize("command, day, inside, outside, covered", [
        ("today", 0, 14, 11, "2026-12-06 11:00 to 2026-12-06 23:00"),
        ("forecast", 5, 11, 12, "2026-12-10 23:00 to 2026-12-11 11:00"),
    ])
    def test_partial_day_cross_check_uses_only_hours_covered_by_slots(
        self, monkeypatch, tmp_path, capsys, command, day, inside, outside, covered,
    ):
        """A partial day's rain note follows covered hours, even when its daily maximum is fixed."""
        meteo, owm = self._comparison_data()
        meteo["daily"]["precipitation_probability_max"][day] = 50
        date = meteo["daily"]["time"][day]
        period = re.escape(f"{date} (covered {covered})")
        for hour, expected in [
            (inside, [(rf"{period},", r"rain|snow|precipitation", r"50\s*%", r"\b0\s*%")]),
            (outside, []),
        ]:
            meteo["hourly"]["precipitation_probability"][day * 24 + inside] = 0
            meteo["hourly"]["precipitation_probability"][day * 24 + hour] = 50
            requests = []
            out, _ = self._answer(
                monkeypatch, tmp_path, capsys, command, ["daily"],
                meteo=meteo, openweathermap=owm, requests=requests,
            )
            day_output = "\n".join(
                line for line in out.splitlines()
                if "(covered " in line or not re.search(r"\d{2}:\d{2}", line)
            )
            self._assert_disagreements(day_output, expected)
            assert requests

    def test_freezing_precipitation_is_a_hazard_above_zero(self, monkeypatch, tmp_path, capsys):
        """Freezing drizzle and rain disagree with clear conditions even above zero Celsius."""
        meteo, owm = self._comparison_data()
        for hour, code in [(0, 56), (3, 57), (6, 66), (9, 67), (15, 56)]:
            meteo["hourly"]["weather_code"][24 + hour] = code
        meteo["daily"]["weather_code"][1] = 56
        freezing = [{"id": 511, "description": "freezing rain"}]
        owm["list"][8]["weather"] = freezing
        owm["list"][9]["weather"] = freezing
        requests = []
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, "tomorrow", ["hourly", "daily"],
            meteo=meteo, openweathermap=owm, requests=requests,
        )
        self._assert_disagreements(out, [
            (r"(?:2026-12-06.*23:00.*2026-12-07|2026-12-07.*23:00).*02:00",
             r"cold|ice|freez", "freezing", r"clear|no|none"),
            (r"2026-12-07.*02:00.*05:00", r"cold|ice|freez", "freezing", r"clear|no|none"),
            (r"2026-12-07.*05:00.*08:00", r"cold|ice|freez", "freezing", r"clear|no|none"),
            (r"2026-12-07.*08:00.*11:00", r"cold|ice|freez", "freezing", r"clear|no|none"),
            (r"2026-12-07.*11:00.*14:00", r"cold|ice|freez", r"clear|no|none", "freezing"),
        ])
        assert requests

    def test_day_cross_check_uses_covered_hours_and_complete_day_extremes(
        self, monkeypatch, tmp_path, capsys,
    ):
        """Day notes use covered hours; only eight-slot days apply the 3C extremes rule."""
        meteo, owm = self._comparison_data()
        meteo.update({"utc_offset_seconds": 25200, "timezone": "Asia/Ho_Chi_Minh"})
        owm["city"]["timezone"] = 25200
        # UTC+7 selects the previous day's 23:00 through this day's 22:00.
        hourly = meteo["hourly"]
        hourly["temperature_2m"][24:48] = [22] * 23 + [35]
        hourly["temperature_2m"][23] = 19
        hourly["temperature_2m"][25] = 26
        hourly["wind_gusts_10m"][23] = 17
        hourly["precipitation_probability"][47] = 50
        daily = meteo["daily"]
        daily["temperature_2m_min"][:2] = [19, 22]
        daily["temperature_2m_max"][1] = 35
        daily["wind_gusts_10m_max"][0] = 17
        daily["precipitation_probability_max"][1] = 50
        for index, temp in [(0, 10), (1, 35), (6, 16), (7, 29),
                            (20, 17.1), (21, 27.9), (38, 10), (39, 35)]:
            owm["list"][index]["main"]["temp"] = temp
        requests = []
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, "forecast", ["hourly", "daily"],
            meteo=meteo, openweathermap=owm, requests=requests,
        )
        day = re.escape("2026-12-07 (covered 2026-12-06 22:00 to 2026-12-07 22:00)")
        next_day = re.escape("2026-12-08 (covered 2026-12-07 22:00 to 2026-12-08 22:00)")
        self._assert_disagreements(out, [
            (rf"{day},", r"wind|gust", r"17\s*m/s", r"5\s*m/s"),
            (rf"{day},", r"high|maximum", r"\b26\s*°?c", r"\b29\s*°?c"),
            (rf"{day},", r"low|minimum", r"\b19\s*°?c", r"\b16\s*°?c"),
            (rf"{next_day},", r"rain|snow|precipitation", r"50\s*%", r"\b0\s*%"),
            (rf"{next_day},", r"high|maximum", r"\b35\s*°?c", r"27\.9\s*°?c"),
        ])
        assert requests

    @pytest.mark.parametrize("command", ["forecast", "advice"])
    def test_cross_checked_agreement_adds_only_credit(self, monkeypatch, tmp_path, capsys, command):
        """Day summaries request hours for partial-day agreement and add only a source credit."""
        meteo, owm = self._comparison_data()
        meteo["daily"]["precipitation_probability_max"][0] = 50
        meteo["hourly"]["precipitation_probability"][14] = 50
        owm["list"][0]["pop"] = 0.8
        owm["list"][4]["main"]["temp"] = 17.1
        owm["list"][5]["main"]["temp"] = 27.9
        owm["list"][6]["wind"]["gust"] = 16.9
        owm["list"][7]["main"]["feels_like"] = 39.9
        requests = []
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, command, ["hourly", "daily"],
            meteo=meteo, openweathermap=owm, requests=requests,
        )
        self._assert_disagreements(out, [])
        assert requests
        assert not re.search(r"disagree|not cross[- ]checked", out)
        current_requests = []
        current, _ = self._answer(
            monkeypatch, tmp_path, capsys, "now", ["current"],
            openweathermap=owm, requests=current_requests,
        )
        assert current_requests == []
        assert "openweathermap" not in current

    @pytest.mark.parametrize("command", ["today", "tomorrow", "forecast", "advice"])
    def test_missing_key_names_the_missing_cross_check_once(
        self, monkeypatch, tmp_path, capsys, command,
    ):
        """An answer without a second source says so once, without a time of day."""
        out, _ = self._answer(monkeypatch, tmp_path, capsys, command, [])
        notices = [line for line in out.splitlines() if re.search(r"not cross[- ]checked", line)]
        assert len(notices) == 1, out
        assert not re.search(r"\d{1,2}:\d{2}|\b(?:am|pm)\b", notices[0])

    @pytest.mark.parametrize("command, slots, local_time, expected, absent", [
        ("now", 4, "11:00", [r"29\.6\s*°?c", r"feels[^\n]*34\.2\s*°?c", "scattered clouds"], r"\buv\b"),
        ("today", 4, "11:00", [r"2026-12-06[^\n]*11:00[^\n]*23:00", r"22\s*°?c"],
         r"\buv\b|whole[- ]day|whole day"),
        ("today", 5, "23:30", [
            r"2026-12-06 \(covered 2026-12-06 23:00 to 2026-12-07 02:00\)",
            r"2026-12-06 23:00 to 2026-12-07 02:00: 20 to 20c",
        ], r"\buv\b|whole[- ]day|whole day"),
        ("tomorrow", 12, "11:00", ["2026-12-07", r"20[^\n]*25\s*°?c"], r"\buv\b"),
        ("forecast", 40, "11:00", ["2026-12-06", "2026-12-11", r"20[^\n]*25\s*°?c"], r"\buv\b"),
        ("advice", 12, "11:00", ["2026-12-06", "2026-12-07", r"22\s*°?c"], r"\buv\b"),
    ], ids=["now", "today", "today-after-last-slot", "tomorrow", "forecast", "advice"])
    def test_open_meteo_down_answers_from_openweathermap(
        self, monkeypatch, tmp_path, capsys, command, slots, local_time, expected, absent,
    ):
        """Every command can use OpenWeatherMap alone, including today's slot ending tomorrow."""
        config = tmp_path / "config"
        config.mkdir()
        (config / "location.json").write_text(json.dumps({
            "current": {"city": "Kiritimati", "lat": 1.8721, "lng": -157.4278},
        }))
        _, owm = self._comparison_data()
        owm["list"] = owm["list"][:slots]
        current = {
            "dt": int(datetime(2026, 12, 5, 21, tzinfo=timezone.utc).timestamp()),
            "timezone": 50400, "coord": {"lat": 1.8721, "lon": -157.4278},
            "name": "Kiritimati", "main": {"temp": 29.6, "feels_like": 34.2, "humidity": 81},
            "weather": [{"id": 802, "description": "scattered clouds"}],
            "wind": {"speed": 3.7, "gust": 7.4},
        }
        status, captured, _, _ = self._command(
            monkeypatch, tmp_path, capsys, command, city=None, current=current,
            instant=datetime.fromisoformat(f"2026-12-06T{local_time}+14:00"),
            openweathermap=owm, failures={
                "api.open-meteo.com": HTTPError("", 503, "unavailable", None, None),
                "geocoding-api.open-meteo.com": HTTPError("", 503, "unavailable", None, None),
            },
        )

        assert status == 0, captured.err
        out = captured.out.lower()
        assert "kiritimati" in out
        for pattern in expected:
            assert re.search(pattern, out), out
        notices = [line for line in out.splitlines() if re.search(r"not cross[- ]checked", line)]
        assert len(notices) == 1, out
        assert "open-meteo" in notices[0] and "unavailable" in notices[0]
        assert re.search(r"(?:data by|provided by|source:)\s*openweathermap", out), out
        assert not re.search(r"(?:data by|provided by|source:)\s*open-meteo", out)
        assert not re.search(absent, out)

    def test_openweathermap_down_keeps_the_open_meteo_answer(self, monkeypatch, tmp_path, capsys):
        """A failed cross-check changes only the single availability notice."""
        baseline, _ = self._answer(monkeypatch, tmp_path, capsys, "forecast", [])
        out, _ = self._answer(
            monkeypatch, tmp_path, capsys, "forecast", [], openweathermap={},
            failures={"api.openweathermap.org": URLError("offline")},
        )
        notices = [line for line in out.splitlines() if re.search(r"not cross[- ]checked", line)]
        assert len(notices) == 1, out
        assert "openweathermap" in notices[0] and "unavailable" in notices[0]
        assert [line for line in out.splitlines() if line not in notices] == [
            line for line in baseline.splitlines() if not re.search(r"not cross[- ]checked", line)
        ]

    def test_malformed_openweathermap_is_not_blamed_on_open_meteo(
        self, monkeypatch, tmp_path, capsys,
    ):
        """An object missing forecast fields disables only the source that returned it."""
        status, captured, _, _ = self._command(
            monkeypatch, tmp_path, capsys, "forecast", openweathermap={},
        )
        assert "invalid response from Open-Meteo" not in captured.err
        assert status == 0, captured.err
        out = captured.out.lower()
        assert "2026-12-12" in out
        notices = [line for line in out.splitlines() if re.search(r"not cross[- ]checked", line)]
        assert len(notices) == 1, out
        assert "openweathermap" in notices[0] and "unavailable" in notices[0]
        assert out.strip().endswith("weather data by open-meteo.com")

    def test_unknown_place_reports_no_location_without_requesting_weather(
        self, monkeypatch, tmp_path, capsys,
    ):
        """A geocoder reply without results reports an unknown place and requests no weather."""
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("OPENWEATHERMAP_API_KEY", "test-key")
        monkeypatch.setattr(sys, "argv", ["weather.py", "forecast", "faffunknownplace"])
        w = _import_script("weather", "weather")
        with patch("urllib.request.urlopen", return_value=BytesIO(b'{"generationtime_ms": 0.12}')) as urlopen:
            status = w.main()

        captured = capsys.readouterr()
        assert status == 1
        assert captured.out == ""
        urlopen.assert_called_once()
        assert re.search(r"no location found.*faffunknownplace", captured.err.lower()), captured.err

    def test_missing_open_meteo_hourly_fields_falls_back_to_openweathermap(
        self, monkeypatch, tmp_path, capsys,
    ):
        """Missing cross-check hours make Open-Meteo unavailable even with usable daily data."""
        _, owm = self._comparison_data()
        status, captured, _, _ = self._command(
            monkeypatch, tmp_path, capsys, "forecast", meteo={"hourly": {}}, openweathermap=owm,
        )
        assert status == 0, captured.err
        out = captured.out.lower()
        notices = [line for line in out.splitlines() if re.search(r"not cross[- ]checked", line)]
        assert len(notices) == 1, out
        assert "open-meteo" in notices[0] and "unavailable" in notices[0]
        assert out.strip().endswith("weather data by openweathermap")

    @pytest.mark.parametrize("owm, failures, sources", [
        ({}, {
            "api.open-meteo.com": HTTPError("", 503, "unavailable", None, None),
            "api.openweathermap.org": HTTPError("", 503, "unavailable", None, None),
        }, ["Open-Meteo", "OpenWeatherMap"]),
        (None, {"api.open-meteo.com": URLError("offline")}, ["Open-Meteo"]),
        ({}, {
            "geocoding-api.open-meteo.com": URLError("offline"),
        }, ["Open-Meteo"]),
    ], ids=["both-down", "no-key", "geocoder-down"])
    def test_no_weather_answer_names_the_failed_sources(
        self, monkeypatch, tmp_path, capsys, owm, failures, sources,
    ):
        """No usable weather or unresolved coordinates produce only source-specific errors."""
        status, captured, _, _ = self._command(
            monkeypatch, tmp_path, capsys, "today",
            openweathermap=owm, failures=failures,
        )
        assert status == 1
        assert captured.out == ""
        for source in sources:
            assert source in captured.err, captured.err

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
        for phrase in (
            "every 0 weeks friday", "every 0 days",
            "every month on the 0th", "every month on the 32nd",
        ):
            assert r.cmd_add("invalid", phrase) == 1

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

    @pytest.mark.parametrize(("phrase", "now", "first_fire", "checks"), [
        pytest.param(
            "every weekday", "2026-08-05T14:00:00+01:00", "2026-08-06T09:00:00+01:00",
            [
                ("2026-08-06T09:00:00+01:00", "REMINDER: x\n", "2026-08-07T09:00:00+01:00"),
                ("2026-08-07T09:00:00+01:00", "REMINDER: x\n", "2026-08-10T09:00:00+01:00"),
                ("2026-08-10T09:00:00+01:00", "REMINDER: x\n", "2026-08-11T09:00:00+01:00"),
            ],
            id="weekday-skips-weekend",
        ),
        pytest.param(
            "every 2 weeks friday 10:15", "2026-03-20T11:00:00+00:00", "2026-03-27T10:15:00+00:00",
            [
                ("2026-03-27T10:15:00+00:00", "REMINDER: x\n", "2026-04-10T10:15:00+01:00"),
                ("2026-05-12T12:00:00+01:00", "REMINDER: x\n", "2026-05-22T10:15:00+01:00"),
            ],
            id="weeks-next-weekday-clock-change-late-check",
        ),
        pytest.param(
            "every 2 weeks friday from 2026-02-04", "2026-02-26T14:00:00+00:00", "2026-03-06T09:00:00+00:00",
            [("2026-03-06T09:00:00+00:00", "REMINDER: x\n", "2026-03-20T09:00:00+00:00")],
            id="weeks-past-anchor-starts-on-matching-weekday",
        ),
        pytest.param(
            "every 3 days 10:15", "2026-03-27T11:00:00+00:00", "2026-03-28T10:15:00+00:00",
            [
                ("2026-03-28T10:15:00+00:00", "REMINDER: x\n", "2026-03-31T10:15:00+01:00"),
                ("2026-04-09T12:00:00+01:00", "REMINDER: x\n", "2026-04-12T10:15:00+01:00"),
            ],
            id="days-next-clock-time-clock-change-late-check",
        ),
        pytest.param(
            "every 3 days from 2026-03-01", "2026-03-26T14:00:00+00:00", "2026-03-28T09:00:00+00:00",
            [("2026-03-28T09:00:00+00:00", "REMINDER: x\n", "2026-03-31T09:00:00+01:00")],
            id="days-past-anchor-default-time",
        ),
        pytest.param(
            "every month on the 31st", "2026-01-31T10:00:00+00:00", "2026-02-28T09:00:00+00:00",
            [
                ("2026-02-28T09:00:00+00:00", "REMINDER: x\n", "2026-03-31T09:00:00+01:00"),
                ("2026-03-31T09:00:00+01:00", "REMINDER: x\n", "2026-04-30T09:00:00+01:00"),
            ],
            id="monthly-clamps-and-restores-requested-day",
        ),
    ])
    def test_repeat_add_and_check(self, monkeypatch, tmp_path, capsys, phrase, now, first_fire, checks):
        """Repeats fire once when due and retain their local clock time and calendar cycle."""
        r = self._import(monkeypatch, tmp_path)
        monkeypatch.setenv("TZ", "Europe/London")
        with patch.object(r, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(now).astimezone(self._LONDON)
            monkeypatch.setattr(sys, "argv", ["remind.py", "add", "x", phrase])
            assert r.main() == 0
            assert [entry["fire_at"] for entry in r.load_reminders()["reminders"]] == [first_fire]
            capsys.readouterr()

            monkeypatch.setattr(sys, "argv", ["remind.py", "check"])
            for at, output, next_fire in checks:
                clock.now.return_value = datetime.fromisoformat(at).astimezone(self._LONDON)
                assert r.main() == 0
                assert capsys.readouterr().out == output
                assert [entry["fire_at"] for entry in r.load_reminders()["reminders"]] == [next_fire]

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
            assert not (tmp_path / "triggers").exists()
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

    @pytest.mark.parametrize("contents", [
        '{"reminders": [{"id": "rem_001", "text": "keep me",'
        ' "fire_at": "2020-01-01T09:00:00+00:00"},]}',
        '[{"id": "rem_001", "text": "keep me", "fire_at": "2020-01-01T09:00:00+00:00"}]',
        '{"reminders": [{"id": "rem_001", "text": "keep me",'
        ' "fire_at": "2020-01-01T09:00:00+00:00"}, "buy milk"]}',
    ], ids=["invalid-json", "bare-list", "non-object-entry"])
    def test_invalid_file_preserves_reminders(self, tmp_path, contents):
        """Check refuses malformed reminders without output or changes to the file."""
        reminders_path = tmp_path / "skills-data" / "reminders" / "reminders.json"
        reminders_path.parent.mkdir(parents=True)
        original = contents.encode("utf-8")
        reminders_path.write_bytes(original)

        result = _run("reminders", "remind.py", ["check"], {"WORKSPACE": str(tmp_path)})

        assert result.returncode == 1
        assert result.stdout == ""
        assert str(reminders_path) in result.stderr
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

    def test_email_alarm_properties_do_not_replace_event(self, monkeypatch, tmp_path):
        """Alarm properties stay separate and event parsing resumes after the alarm."""
        cal = self._import(monkeypatch, tmp_path)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
DTSTART:20260805T090000Z
DTEND:20260805T100000Z
SUMMARY:Dentist
BEGIN:VALARM
ACTION:EMAIL
TRIGGER:-PT15M
SUMMARY:Alarm notification
DESCRIPTION:This is an event reminder
ATTENDEE:mailto:owner@example.test
END:VALARM
LOCATION:Leeds
END:VEVENT
END:VCALENDAR
"""
        events = self._events_for_ics(cal, text, "2026-08-05")
        assert len(events) == 1
        event = events[0]
        assert (event["summary"], event["location"], event["description"]) == (
            "Dentist", "Leeds", "",
        )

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


class TestDreaming:
    TOPIC = "A doorway: the tide comes in through it"
    DREAM = "I walk through the doorway. A tree glows above the tide."
    DETAILS = {"mood": "serene", "intensity": 5, "image": "A tree glows.",
               "medium": "oil", "with_character": False, "shot": "wide"}
    MEDIUMS = {"oil": "Rich colour and crisp brushwork", "paper": "Layered paper collage"}
    BAD_DETAILS = [
        pytest.param("not JSON", id="not-json"),
        pytest.param("[]", id="not-object"),
        pytest.param(json.dumps({**DETAILS, "mood": "sleepy"}), id="unknown-mood"),
        pytest.param(json.dumps({**DETAILS, "intensity": 0}), id="intensity-low"),
        pytest.param(json.dumps({**DETAILS, "intensity": 8}), id="intensity-high"),
        pytest.param(json.dumps({**DETAILS, "image": ""}), id="missing-image"),
        pytest.param(json.dumps({**DETAILS, "medium": "unknown"}), id="unknown-medium"),
    ]

    @pytest.fixture
    def dream_env(self, tmp_path):
        workspace = tmp_path / "workspace"
        data = workspace / "skills-data" / "dreaming"
        data.mkdir(parents=True)
        (data / "dream-config.json").write_text(json.dumps({
            "quietStart": 0, "quietEnd": 24, "dreamChance": 1.0,
            "maxDreamsPerNight": 3, "dreamImages": False,
            "dreamImageThreshold": 5, "mediums": self.MEDIUMS,
        }))
        (data / "dream-topics.json").write_text(json.dumps({"topics": [self.TOPIC]}))
        for name in ("SOUL", "IDENTITY", "USER"):
            (workspace / f"{name}.md").write_text(f"Visible {name}.\n<!--\nCOMMENT {name}\n-->\n")
        replies = [{"content": self.DREAM}, {"content": json.dumps(self.DETAILS)}]
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers.get("Authorization"), body))
                reply = replies.pop(0).copy() if replies else {"content": ""}
                status = reply.pop("status", 200)
                payload = json.dumps({
                    "id": "chatcmpl-dream", "object": "chat.completion", "created": 0,
                    "model": body.get("model"), "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", **reply}}],
                }).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        state = tmp_path / "state"
        state.mkdir()
        (state / "config.json").write_text(json.dumps({"models": {"dream": {
            "model": "configured-dream-model", "api_key_env": "DREAM_TEST_KEY",
            "base_url": f"http://127.0.0.1:{server.server_port}/v1",
        }}}))
        generator = tmp_path / "fake image.py"
        selfie = workspace / "skills" / "selfie" / "scripts" / "selfie.py"
        selfie.parent.mkdir(parents=True)
        for script in (generator, selfie):
            script.write_text(
                "import json, os, sys\nfrom pathlib import Path\n"
                "root = Path(os.environ['WORKSPACE'])\n"
                "(root / 'image-args.json').write_text(json.dumps({\n"
                "    'script': Path(__file__).name, 'args': sys.argv[1:]}))\n"
                "if os.environ.get('FAIL_DREAM_IMAGE'):\n    raise SystemExit('image failed')\n"
                "output = Path(sys.argv[sys.argv.index('--output') + 1])\n"
                "output.write_bytes(b'fake png')\n"
                "if os.environ.get('PRINT_IMAGE_PATH'):\n"
                "    output = output.with_suffix('.webp')\n"
                "    output.write_bytes(b'corrected image')\n"
                "    print('MEDIA: ' + str(output))\n"
            )
        env = {"WORKSPACE": str(workspace), "SKILL_DATA": str(data),
               "TZ": "Pacific/Kiritimati", "MEDIA_PREFIX": "MEDIA-" + "b" * 32 + ":",
               "DREAM_TEST_KEY": "synthetic-dream-key",
               "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
               "IMAGE_GEN_CMD": shlex.join([sys.executable, str(generator)])}
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield env, replies, requests
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def _dream(self, env, **kwargs):
        return subprocess.run(
            [sys.executable, str(_CONTRIB_SKILLS / "dreaming" / "scripts" / "run.py")],
            cwd=env["WORKSPACE"], env=env, capture_output=True, text=True, timeout=30, **kwargs,
        )

    def _settings(self, env, **changes):
        path = Path(env["SKILL_DATA"]) / "dream-config.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))

    def _saved(self, env, count=1):
        today = datetime.now(ZoneInfo(env["TZ"])).date()
        path = Path(env["WORKSPACE"]) / "memory" / "dreams" / f"{today}.md"
        text = path.read_text()
        assert text.startswith(f"# Dreams, {today}\n")
        assert text.rstrip().endswith(self.DREAM)
        state = json.loads((Path(env["SKILL_DATA"]) / "dream-state.json").read_text())
        assert state == {"lastDreamDate": str(today), "dreamsTonight": count}
        return text

    @pytest.mark.parametrize("previous,count,stored_day,details", [
        ([], 0, None, json.dumps(DETAILS)),
        (["\n## Earlier dream\n**Intensity:** 3/7 | **Mood:** curious\n\nKeep me exactly.\n"],
         1, "today", json.dumps(DETAILS)),
        ([], 3, "yesterday", json.dumps(DETAILS)),
        ([], 0, None, f"```json\n{json.dumps(DETAILS)}\n```"),
        ([], 0, None, json.dumps({"mood": "serene", "intensity": 5})),
    ], ids=["new-file", "append", "reset-count", "fenced-details", "scores-only"])
    def test_normal_night(self, dream_env, previous, count, stored_day, details):
        env, replies, requests = dream_env
        replies[1] = {"content": details}
        today = datetime.now(ZoneInfo(env["TZ"])).date()
        path = Path(env["WORKSPACE"]) / "memory" / "dreams" / f"{today}.md"
        path.parent.mkdir(parents=True)
        original = f"# Dreams, {today}\n" + "".join(previous)
        for entry in previous:
            path.write_text(f"# Dreams, {today}\n" + entry)
        state_day = {None: None, "today": str(today), "yesterday": str(today - timedelta(days=1))}
        (Path(env["SKILL_DATA"]) / "dream-state.json").write_text(json.dumps({
            "lastDreamDate": state_day[stored_day], "dreamsTonight": count,
        }))
        before = datetime.now(ZoneInfo(env["TZ"])).strftime("%H:%M")
        result = self._dream(env)
        after = datetime.now(ZoneInfo(env["TZ"])).strftime("%H:%M")
        assert result.returncode == 0, result.stderr
        assert len(requests) == 2
        text = self._saved(env, {None: 1, "today": 2, "yesterday": 1}[stored_day])
        assert text.startswith(original)
        match = re.search(r"## (\d{2}:\d{2}): dream: " + re.escape(self.TOPIC)
                          + r"\n\*\*Intensity:\*\* 5/7 \| \*\*Mood:\*\* serene\n\n"
                          + re.escape(self.DREAM) + r"\n?$", text)
        assert match is not None
        assert match[1] in (before, after)
        for path, authorization, body in requests:
            assert path == "/v1/chat/completions"
            assert authorization == "Bearer synthetic-dream-key"
            assert body["model"] == "configured-dream-model"
        assert not (Path(env["WORKSPACE"]) / "image-args.json").exists()

    @pytest.mark.parametrize("optional,archive_text", [
        ({}, ["The archive has a stone wall."]),
        ({"WORLD": "Visible WORLD.", "CORE": "Visible CORE."}, []),
    ], ids=["archive-without-character-files", "character-files-without-archive"])
    def test_first_request_context(self, dream_env, optional, archive_text):
        env, _, requests = dream_env
        workspace = Path(env["WORKSPACE"])
        for name, text in optional.items():
            (workspace / f"{name}.md").write_text(text + "<!-- COMMENT optional -->")
        (workspace / "NOW.md").write_text("NOW MUST NOT APPEAR")
        (workspace / "MEMORY.md").write_text("Key orchard memory.<!-- COMMENT memory -->")
        yesterday = (datetime.now(ZoneInfo(env["TZ"])) - timedelta(days=1)).date()
        daily = workspace / "memory" / "daily"
        daily.mkdir(parents=True)
        log = "\n".join(f"Yesterday event {i}." for i in range(45))
        (daily / f"{yesterday}.md").write_text(log + "\n<!-- COMMENT daily -->")
        archive = workspace / "memory" / "projects" / "orchard.md"
        archive.parent.mkdir()
        for fragment in archive_text:
            archive.write_text(fragment + "<!-- COMMENT archive -->")
        dreams = workspace / "memory" / "dreams"
        dreams.mkdir()
        (dreams / "2000-01-01.md").write_text("DREAM MUST NOT BE A SEED")
        result = self._dream(env)
        assert result.returncode == 0, result.stderr
        assert len(requests) == 2
        text = "\n".join(message["content"] for message in requests[0][2]["messages"])
        for required in [self.TOPIC, "Visible SOUL.", "Visible IDENTITY.", "Visible USER.",
                         *optional.values(), log, "Key orchard memory.", *archive_text]:
            assert required in text
        for i in range(45):
            assert text.count(f"Yesterday event {i}.") == 1
        for forbidden in ("NOW MUST NOT APPEAR", "DREAM MUST NOT BE A SEED", "COMMENT", "<!--", "-->"):
            assert forbidden not in text

    def test_details_request_context(self, dream_env):
        env, _, requests = dream_env
        dreams = Path(env["WORKSPACE"]) / "memory" / "dreams"
        dreams.mkdir(parents=True)
        for day, mediums in [(1, ["one", "two"]), (2, ["three", "four"]), (3, ["five", "six"])]:
            text = "# Dreams\n"
            for medium in mediums:
                text += "\n## 01:00: dream: archive\n**Intensity:** 5/7 | **Mood:** serene"
                text += f" | **Medium:** history-{medium}\n\nOld dream.\n"
            text += "\n## 02:00: dream: unscored\n\n**Medium:** history-decoy\n"
            (dreams / f"2000-01-{day:02d}.md").write_text(text)
        result = self._dream(env)
        assert result.returncode == 0, result.stderr
        assert len(requests) == 2
        text = "\n".join(message["content"] for message in requests[1][2]["messages"])
        assert self.DREAM in text
        for name, description in self.MEDIUMS.items():
            assert name in text
            assert description in text
        assert re.findall(r"history-\w+", text) == [
            "history-six", "history-five", "history-four", "history-three", "history-two",
        ]

    @pytest.mark.parametrize("character,remove,suffix,script,options", [
        (True, [], ".png", "selfie.py", {"--prompt": "A tree glows.",
         "--style": MEDIUMS["oil"], "--mood": "serene", "--shot": "wide"}),
        (False, [], ".webp", "fake image.py", {"--prompt": f"A tree glows. {MEDIUMS['oil']}"}),
        (True, ["skills/selfie/scripts/selfie.py"], ".png", "fake image.py",
         {"--prompt": f"A tree glows. {MEDIUMS['oil']}"}),
    ], ids=["selfie", "generation-reported-path", "missing-selfie-fallback"])
    def test_image_due(self, dream_env, character, remove, suffix, script, options):
        env, replies, requests = dream_env
        self._settings(env, dreamImages=True)
        replies[1] = {"content": json.dumps({**self.DETAILS, "with_character": character})}
        workspace = Path(env["WORKSPACE"])
        today = datetime.now(ZoneInfo(env["TZ"])).date()
        (Path(env["SKILL_DATA"]) / "dream-state.json").write_text(json.dumps({
            "lastDreamDate": str(today), "dreamsTonight": 1,
        }))
        for name in remove:
            (workspace / name).unlink()
        env["PRINT_IMAGE_PATH"] = {".png": "", ".webp": "1"}[suffix]
        result = self._dream(env)
        assert result.returncode == 0, result.stderr
        assert len(requests) == 2
        output = workspace / "memory" / "dreams" / "images" / f"{today}-dream2.png"
        invocation = json.loads((workspace / "image-args.json").read_text())
        assert invocation["script"] == script
        args = invocation["args"]
        assert args.count("--no-now") == {"selfie.py": 1, "fake image.py": 0}[script]
        args = [arg for arg in args if arg != "--no-now"]
        expected = {**options, "--output": str(output)}
        assert len(args) == 2 * len(expected)
        assert dict(zip(args[::2], args[1::2])) == expected
        assert output.read_bytes() == b"fake png"
        reported = output.with_suffix(suffix)
        assert [line for line in result.stdout.splitlines() if line.startswith(env["MEDIA_PREFIX"])] == [
            f"{env['MEDIA_PREFIX']} {reported}",
        ]
        assert "**Intensity:** 5/7 | **Mood:** serene | **Medium:** oil\n" in self._saved(env, 2)

    @pytest.mark.parametrize("threshold,made_image", [(4, True), (6, False)], ids=["above", "below"])
    def test_image_threshold(self, dream_env, threshold, made_image):
        env, _, requests = dream_env
        self._settings(env, dreamImages=True, dreamImageThreshold=threshold)
        result = self._dream(env)
        assert result.returncode == 0, result.stderr
        assert len(requests) == 2
        assert (Path(env["WORKSPACE"]) / "image-args.json").exists() == made_image
        assert ("**Medium:** oil" in self._saved(env)) == made_image

    @pytest.mark.parametrize("first", [
        {"content": ""}, {"reasoning": "Thinking without a dream."}, {"status": 500},
    ], ids=["empty", "reasoning-only", "http-500"])
    def test_empty_dream_retried(self, dream_env, first):
        env, replies, requests = dream_env
        replies.insert(0, first)
        result = self._dream(env)
        assert len(requests) == 3, result.stderr
        assert result.returncode == 0, result.stderr
        assert "**Intensity:** 5/7 | **Mood:** serene" in self._saved(env)

    @pytest.mark.parametrize("first,reason", [
        ({"content": ""}, "empty reply"),
        ({"reasoning": "Thinking without a dream."}, "empty reply"),
        ({"status": 500}, "HTTP 500"),
    ], ids=["empty", "reasoning-only", "http-500"])
    def test_no_dream_after_retry(self, dream_env, first, reason):
        env, replies, requests = dream_env
        replies[:] = [first, first]
        result = self._dream(env)
        assert len(requests) == 2, result.stderr
        assert result.returncode == 1, result.stderr
        assert reason in result.stderr
        assert list((Path(env["WORKSPACE"]) / "memory").rglob("*.md")) == []
        assert not (Path(env["SKILL_DATA"]) / "dream-state.json").exists()

    @pytest.mark.parametrize("bad", BAD_DETAILS)
    def test_unusable_details_retried(self, dream_env, bad):
        env, replies, requests = dream_env
        self._settings(env, dreamImages=True)
        replies.insert(1, {"content": bad})
        result = self._dream(env)
        assert len(requests) == 3, result.stderr
        assert result.returncode == 0, result.stderr
        assert "**Intensity:** 5/7 | **Mood:** serene" in self._saved(env)
        assert (Path(env["WORKSPACE"]) / "image-args.json").exists()

    @pytest.mark.parametrize("bad", BAD_DETAILS)
    def test_unusable_details_keeps_unscored_dream(self, dream_env, bad):
        env, replies, requests = dream_env
        self._settings(env, dreamImages=True)
        replies[1:] = [{"content": bad}, {"content": bad}]
        result = self._dream(env)
        assert len(requests) == 3, result.stderr
        assert result.returncode == 1, result.stderr
        assert "**Intensity:**" not in self._saved(env)
        assert not (Path(env["WORKSPACE"]) / "image-args.json").exists()
        assert list((Path(env["WORKSPACE"]) / "memory" / "dreams" / "images").glob("*")) == []

    @pytest.mark.parametrize("remove,extra", [
        (["IMAGE_GEN_CMD"], {}), ([], {"FAIL_DREAM_IMAGE": "1"}),
    ], ids=["missing-command", "command-failed"])
    def test_image_failure_keeps_scored_dream(self, dream_env, remove, extra):
        env, _, requests = dream_env
        self._settings(env, dreamImages=True)
        for key in remove:
            del env[key]
        env.update(extra)
        result = self._dream(env)
        assert len(requests) == 2, result.stderr
        assert result.returncode == 1, result.stderr
        assert "**Intensity:** 5/7 | **Mood:** serene | **Medium:** oil\n" in self._saved(env)
        assert not any(line.startswith(env["MEDIA_PREFIX"]) for line in result.stdout.splitlines())

    @pytest.mark.parametrize("settings,count,reason", [
        ({"quietStart": 0, "quietEnd": 0}, 0, "Outside quiet hours"),
        ({}, 3, "Nightly limit reached"), ({"dreamChance": 0}, 0, "Dream chance failed"),
    ], ids=["outside-quiet-hours", "nightly-limit", "chance-failed"])
    def test_no_dream_tonight(self, dream_env, settings, count, reason):
        env, _, requests = dream_env
        self._settings(env, **settings)
        state = Path(env["SKILL_DATA"]) / "dream-state.json"
        original = json.dumps({"lastDreamDate": str(datetime.now(ZoneInfo(env["TZ"])).date()),
                               "dreamsTonight": count})
        state.write_text(original)
        result = self._dream(env)
        assert len(requests) == 0, result.stderr
        assert result.returncode == 0, result.stderr
        assert reason.lower() in result.stdout.lower()
        assert list((Path(env["WORKSPACE"]) / "memory").rglob("*.md")) == []
        assert state.read_text() == original

    def test_missing_dream_model(self, dream_env, tmp_path):
        env, _, requests = dream_env
        config = tmp_path / "state" / "config.json"
        models = json.loads(config.read_text())["models"]
        config.write_text(json.dumps({"models": {"main": models["dream"]}}))
        result = self._dream(env)
        assert len(requests) == 0, result.stderr
        assert result.returncode == 1, result.stderr
        assert "dream" in result.stderr.lower()
        assert "Traceback" not in result.stderr
        assert list((Path(env["WORKSPACE"]) / "memory").rglob("*.md")) == []
        assert not (Path(env["SKILL_DATA"]) / "dream-state.json").exists()

    def test_partial_write_preserves_existing_dreams(self, dream_env):
        env, replies, requests = dream_env
        today = datetime.now(ZoneInfo(env["TZ"])).date()
        path = Path(env["WORKSPACE"]) / "memory" / "dreams" / f"{today}.md"
        path.parent.mkdir(parents=True)
        original = f"# Dreams, {today}\n\n## 01:00: dream: Earlier\n\nKeep this dream intact.\n".encode()
        path.write_bytes(original)
        replies[0] = {"content": self.DREAM + " More dream." * 1024}

        def limit_file_size() -> None:
            limit = len(original) + 64
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

        result = self._dream(env, preexec_fn=limit_file_size)
        assert len(requests) == 1, result.stderr
        assert result.returncode != 0
        assert path.read_bytes() == original

    def test_missing_config_and_topics_copy_seeds(self, dream_env):
        env, _, _ = dream_env
        data = Path(env["SKILL_DATA"])
        names = ("dream-config.json", "dream-topics.json")
        for name in names:
            (data / name).unlink()
        result = self._dream(env)
        assert result.returncode == 0, result.stderr
        for name in names:
            seed = _CONTRIB_SKILLS / "dreaming" / "seed" / name
            assert json.loads((data / name).read_text()) == json.loads(seed.read_text())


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

    @pytest.mark.parametrize(("configs", "command", "part_6"), [
        (({"journalImages": True},), {"IMAGE_GEN_CMD": "image-generator"},
         "[To be written: images are on. Write one abstract image prompt "
         "and invoke the image action with it.]"),
        ((), {"IMAGE_GEN_CMD": "image-generator"},
         "Visual journal skipped: journalImages is off."),
        (({"journalImages": True},), {},
         "Visual journal skipped: IMAGE_GEN_CMD not set."),
        (({"journalImages": False},), {"IMAGE_GEN_CMD": "image-generator"},
         "Visual journal skipped: journalImages is off."),
    ])
    def test_scaffold_states_current_image_setting(self, tmp_path, configs, command, part_6):
        """Part 6 states the current image settings and the action they require."""
        data = tmp_path / "sd"
        data.mkdir()
        for config in configs:
            (data / "state-of-me-config.json").write_text(json.dumps(config))

        result = _run("weekly-state-of-me", "generate.py", [], {
            "WORKSPACE": str(tmp_path), "SKILL_DATA": str(data), "TZ": "UTC", **command,
        })

        assert result.returncode == 0, result.stderr
        content = Path(result.stdout.strip()).read_text()
        section = re.search(r"^## Part 6:[^\n]*\n(.*?)(?=^## |^---$)", content, re.M | re.S)
        assert section is not None
        assert section[1].strip() == part_6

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
         "[To be written]"),
    ])
    def test_scaffold_created_with_stats(self, tmp_path, issues, part_5):
        """Scaffolds cover the seven completed days and leave issues for the agent to write."""
        memory = tmp_path / "memory"
        (memory / "dreams").mkdir(parents=True)
        (memory / "daily").mkdir(parents=True)
        today = datetime.now(timezone.utc)
        dates = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(9)]
        for date in dates:
            (memory / "daily" / f"{date}.md").write_text("day log")
            (memory / "dreams" / f"{date}.md").write_text("dream")
        # Two dreams on the oldest day of the week, so its inclusion changes the count.
        (memory / "dreams" / f"{dates[7]}-second.md").write_text("another dream")
        if issues:
            (memory / "issues.md").write_text(issues)

        result = self._run_generate(tmp_path)
        assert result.returncode == 0, result.stderr
        content = (memory / "state-of-me" / f"state-of-me-{today:%Y-%m-%d}.md").read_text()
        assert {
            "counts": re.findall(
                r"^- (?:Days with conversations|Dreams generated): .+$", content, re.M,
            ),
            "daily_logs": re.findall(r"^- (\d{4}-\d{2}-\d{2}\.md)$", content, re.M),
            "part_5": content.split("## Part 5: Issues\n\n", 1)[1].split("\n\n## Part 6:", 1)[0],
        } == {
            "counts": ["- Days with conversations: 7/7", "- Dreams generated: 8"],
            "daily_logs": [f"{date}.md" for date in sorted(dates[1:8])],
            "part_5": part_5,
        }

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
        (["40", "mg", "kg"], "40 mg = 4e-05 kg\n"),
        (["-40", "c", "f"], "-40 c = -40.00 f\n"),
    ], ids=["thousands", "exactly-100", "between-1-and-100", "exactly-1", "below-1", "small-nonzero", "negative"])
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
    @pytest.mark.parametrize("args, invalid, kind", [
        (["100", "dong", "GBP"], "dong", "three-letter currency code"),
        (["rates", "USD", "GBP,dong"], "dong", "three-letter currency code"),
        (["100", "U1D", "GBP"], "U1D", "three-letter currency code"),
        (["rate", "USD", "GBP"], "rate", "number"),
    ])
    def test_codes_only_before_request(self, capsys, args, invalid, kind):
        """Invalid currency codes and amounts are refused before any request."""
        currency = _import_script("currency", "currency")
        with patch("urllib.request.urlopen") as urlopen:
            assert currency.main(args) == 1
        urlopen.assert_not_called()
        assert capsys.readouterr().out.strip() == (
            f"Error: {invalid!r} is not a {kind}"
        )

    @pytest.mark.parametrize("args, invalid", [
        (["100", "USD", "VND", "--date", "2026-02-30"], "2026-02-30"),
        (["rates", "USD", "--date", "yesterday"], "yesterday"),
    ])
    def test_invalid_date_before_request(self, capsys, args, invalid):
        """Dates must be real calendar dates in the promised CLI format."""
        currency = _import_script("currency", "currency")
        with patch("urllib.request.urlopen") as urlopen:
            assert currency.main(args) == 1
        urlopen.assert_not_called()
        assert capsys.readouterr().out.strip() == (
            f"Error: Invalid date: {invalid!r}; expected YYYY-MM-DD"
        )

    def test_conversion_normalises_codes_and_uses_record_date(self, capsys):
        """Lowercase codes select the same pair and output the returned date."""
        currency = _import_script("currency", "currency")
        body = [{"date": "2026-11-29", "base": "USD", "quote": "VND", "rate": 25857}]
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            assert currency.main(["100", "usd", "vnd", "--date", "2026-11-30"]) == 0
            lowercase_output = capsys.readouterr().out
            assert currency.main(["100", "USD", "VND", "--date", "2026-11-30"]) == 0
        assert urlopen.call_count == 2
        request_url = urlsplit(urlopen.call_args.args[0].full_url)
        assert (request_url.scheme, request_url.netloc, request_url.path) == (
            "https", "api.frankfurter.dev", "/v2/rates",
        )
        assert parse_qs(request_url.query) == {
            "base": ["USD"], "quotes": ["VND"], "date": ["2026-11-30"],
        }
        assert lowercase_output == capsys.readouterr().out
        assert lowercase_output.splitlines() == [
            "100.00 USD = 2,585,700 VND",
            "  Rate: 1 USD = 25,857 VND",
            "  Rate: 1 VND = 0.000038674 USD",
            "  Date: 2026-11-29",
        ]

    def test_api_error_message(self, capsys):
        """HTTP validation errors report the API's message rather than its reason."""
        currency = _import_script("currency", "currency")
        error = HTTPError(
            "https://api.frankfurter.dev/v2/rates", 422, "Unprocessable Content", {},
            BytesIO(b'{"status":422,"message":"invalid currency: XYZ"}'),
        )
        with patch("urllib.request.urlopen", side_effect=error) as urlopen:
            assert currency.main(["100", "USD", "XYZ"]) == 1
        urlopen.assert_called_once()
        assert capsys.readouterr().out.strip() == "Error: invalid currency: XYZ"

    @pytest.mark.parametrize("body", [
        [],
        [{"date": "2026-11-29", "base": "USD", "quote": "GBP", "rate": 0.76166}],
    ])
    def test_missing_conversion_rate(self, capsys, body):
        """A successful response without the requested quote means no dated rate."""
        currency = _import_script("currency", "currency")
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            assert currency.main(["100", "USD", "VND", "--date", "2026-11-29"]) == 1
        urlopen.assert_called_once()
        assert capsys.readouterr().out.strip() == "Error: No VND rate for 2026-11-29"

    def test_rates_dates_and_missing_quotes(self, capsys):
        """A dated rate list keeps each record's date and names unavailable quotes."""
        currency = _import_script("currency", "currency")
        body = [
            {"date": "2026-11-28", "base": "USD", "quote": "GBP", "rate": 0.76166},
            {"date": "2026-11-29", "base": "USD", "quote": "TWD", "rate": 32.973},
            {"date": "2026-11-29", "base": "USD", "quote": "VND", "rate": 25857},
        ]
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            assert currency.main(["rates", "usd", "gbp,twd,vnd,jpy", "--date", "2026-11-29"]) == 0
        urlopen.assert_called_once()
        assert parse_qs(urlsplit(urlopen.call_args.args[0].full_url).query) == {
            "base": ["USD"], "quotes": ["GBP,TWD,VND,JPY"], "date": ["2026-11-29"],
        }
        assert capsys.readouterr().out.splitlines() == [
            "Rates from USD:",
            "  GBP: 0.76166  (1 GBP = 1.3129 USD)  Date: 2026-11-28",
            "  TWD: 32.973  (1 TWD = 0.030328 USD)  Date: 2026-11-29",
            "  VND: 25,857  (1 VND = 0.000038674 USD)  Date: 2026-11-29",
            "No rate for 2026-11-29: JPY",
        ]

    @pytest.mark.parametrize("args, rate, expected", [
        (["1621", "USD", "GBP"], "0.76166", [
            "1,621.00 USD = 1,234.65 GBP",
            "  Rate: 1 USD = 0.76166 GBP",
            "  Rate: 1 GBP = 1.3129 USD",
        ]),
        (["5000000", "VND", "GBP"], "0.00003", [
            "5,000,000 VND = 150.00 GBP",
            "  Rate: 1 VND = 0.00003 GBP",
            "  Rate: 1 GBP = 33,333 VND",
        ]),
    ])
    def test_amounts_use_currency_minor_units(self, capsys, args, rate, expected):
        """Amounts keep currency minor units regardless of the amount's magnitude."""
        currency = _import_script("currency", "currency")
        body = (
            f'[{{"date":"2026-11-29","base":"{args[1]}",'
            f'"quote":"{args[2]}","rate":{rate}}}]'
        )
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = body.encode()
            assert currency.main(args) == 0
        urlopen.assert_called_once()
        assert capsys.readouterr().out.splitlines() == [*expected, "  Date: 2026-11-29"]

    @pytest.mark.parametrize("body, arrived", [
        ("<html>busy</html>", "<html>busy</html>"),
        ('[{"date":"29/11/2026","base":"USD","quote":"VND","rate":25857}]',
         '{"date": "29/11/2026", "base": "USD", "quote": "VND", "rate": 25857}'),
    ])
    def test_unexpected_reply_shows_what_arrived(self, capsys, body, arrived):
        """Unusable replies identify Frankfurter and show what arrived."""
        currency = _import_script("currency", "currency")
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = body.encode()
            assert currency.main(["100", "USD", "VND", "--date", "2026-11-29"]) == 1
        urlopen.assert_called_once()
        assert capsys.readouterr().out.strip() == f"Error: unexpected reply from Frankfurter: {arrived}"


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
    """Hourly hazards alert independently, once per onset, using local forecast times."""

    def _sensor(self, monkeypatch, tmp_path, *, api_key=False):
        _write_location(tmp_path, 21.028, 105.854)
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        skill_data = tmp_path / "skills-data" / "weather"
        skill_data.mkdir(parents=True)
        monkeypatch.setenv("SKILL_DATA", str(skill_data))
        monkeypatch.delenv("OPENWEATHERMAP_API_KEY", raising=False)
        if api_key:
            monkeypatch.setenv("OPENWEATHERMAP_API_KEY", "test-key")
        monkeypatch.setenv("TZ", "UTC")
        _import_script("weather", "weather")
        return _load_sensor("weather", "weather_sensor")

    def _forecast(self):
        return {
            "latitude": 21.028, "longitude": 105.854,
            "timezone": "Asia/Ho_Chi_Minh", "utc_offset_seconds": 25200,
            "current": {
                "time": "2026-12-06T15:30", "interval": 900,
                "temperature_2m": 23.4, "apparent_temperature": 28.1,
                "relative_humidity_2m": 72, "wind_speed_10m": 4.5,
                "wind_gusts_10m": 8, "weather_code": 3,
            },
            "hourly": {
                "time": [f"2026-12-06T{hour:02d}:00" for hour in range(14, 21)],
                **{field: [value] * 7 for field, value in {
                    "temperature_2m": 22, "apparent_temperature": 24,
                    "precipitation_probability": 0, "wind_gusts_10m": 5,
                    "weather_code": 0, "uv_index": 1,
                }.items()},
            },
        }

    def _openweathermap(self):
        local = datetime(2026, 12, 6, 12, tzinfo=timezone(timedelta(hours=7)))
        forecast = {
            "city": {"timezone": 25200},
            "list": [{
                "dt": int((local + timedelta(hours=3 * index)).timestamp()),
                "main": {"temp": 22, "feels_like": 24},
                "pop": 0, "wind": {"speed": 4, "gust": 5},
                "weather": [{"id": 800, "main": "Clear", "description": "clear sky"}],
            } for index in range(5)],
        }
        current = {
            "dt": int(local.replace(hour=15, minute=30).timestamp()),
            "timezone": 25200, "coord": {"lat": 21.028, "lon": 105.854},
            "name": "Hanoi", "main": {"temp": 29.6, "feels_like": 34.2, "humidity": 81},
            "weather": [{"id": 802, "main": "Clouds", "description": "scattered clouds"}],
            "wind": {"speed": 3.7, "gust": 7.4},
        }
        return forecast, current

    def _run(
        self, sensor, data, *, minute=35, error=None,
        openweathermap=None, current=None, owm_error=None,
    ):
        instant = datetime(2026, 12, 6, 8, minute, tzinfo=timezone.utc)
        requests = []

        def reply(request, **kwargs):
            url = urlsplit(request.full_url)
            endpoint = (url.netloc, url.path)
            requests.append(endpoint)
            query = parse_qs(url.query)
            if endpoint == ("api.open-meteo.com", "/v1/forecast"):
                assert query["latitude"] == ["21.028"]
                assert query["longitude"] == ["105.854"]
                assert query["timezone"] == ["auto"]
                assert query["wind_speed_unit"] == ["ms"]
                if error is not None:
                    raise error
                return BytesIO(json.dumps(data).encode())
            assert url.netloc == "api.openweathermap.org"
            assert url.path in ("/data/2.5/forecast", "/data/2.5/weather")
            for field, value in {
                "lat": ["21.028"], "lon": ["105.854"],
                "units": ["metric"], "appid": ["test-key"],
            }.items():
                assert query[field] == value
            if owm_error is not None:
                raise owm_error
            payload = {
                "/data/2.5/forecast": openweathermap, "/data/2.5/weather": current,
            }[url.path]
            assert payload is not None, f"Unexpected OpenWeatherMap request: {url.path}"
            return BytesIO(json.dumps(payload).encode())

        with (
            patch("urllib.request.urlopen", side_effect=reply),
            patch("time.time", return_value=instant.timestamp()),
            patch.object(sensor, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = instant
            try:
                status = sensor.main()
            except SystemExit as failure:
                status = failure.code
        return status, requests

    @pytest.mark.parametrize("threshold, probability, first_pop, peak_pop, notes", [
        (70, 70, 0.35, 0.4, ["40"]),
        (50, 51, 0.49, 0.49, []),
    ], ids=["material-disagreement", "51-49"])
    def test_cross_check_notes_only_disagreement_within_covered_lookahead(
        self, monkeypatch, tmp_path, threshold, probability, first_pop, peak_pop, notes,
    ):
        """Open-Meteo decides alerts; only material disagreement in the lookahead gets a note."""
        sensor = self._sensor(monkeypatch, tmp_path, api_key=True)
        (tmp_path / "skills-data" / "weather" / "config.json").write_text(json.dumps({
            "precipitation_probability": threshold, "gust_ms": 20,
        }))
        data = self._forecast()
        data["hourly"]["precipitation_probability"][2] = probability
        data["hourly"]["wind_gusts_10m"][4] = 20
        owm, current = self._openweathermap()
        for slot in owm["list"]:
            slot["dt"] += 3600
            slot["pop"] = 1
        # Slots ending at 16:00 and 19:00 cover hours in the 15:00 to 18:00 window.
        owm["list"][1]["pop"] = first_pop
        owm["list"][2].update({
            "pop": peak_pop, "wind": {"gust": 20}, "main": {"temp": 30, "feels_like": 45},
        })

        assert self._run(sensor, data, openweathermap=owm, current=current)[0] == 0
        texts = [json.loads(path.read_text())["text"].lower()
                 for path in (tmp_path / "triggers").glob("*.json")]
        assert len(texts) == 2, texts
        rain = [text for text in texts if re.search(r"rain|snow", text)]
        wind = [text for text in texts if re.search(r"wind|gust", text)]
        assert len(rain) == len(wind) == 1, texts
        assert not re.search(r"disagree|not cross[- ]checked|openweathermap.*\d", wind[0]), wind[0]
        assert re.search(rf"rain likely.*{probability}\s*%", rain[0]), rain[0]
        assert re.findall(r"openweathermap disagrees:\s*(\d+)\s*%", rain[0]) == notes, rain[0]

    @pytest.mark.parametrize("api_key, owm, error, reason", [
        (False, None, None, r"openweathermap_api_key.*not set"),
        (True, None, URLError("offline"), r"openweathermap.*unavailable"),
        (True, {"city": {"timezone": 25200}}, None, r"openweathermap.*unavailable"),
    ], ids=["no-key", "openweathermap-fails", "openweathermap-missing-forecast-fields"])
    def test_alert_names_why_it_was_not_cross_checked(
        self, monkeypatch, tmp_path, api_key, owm, error, reason,
    ):
        """Every unchecked alert names the absent key or unusable OpenWeatherMap source."""
        sensor = self._sensor(monkeypatch, tmp_path, api_key=api_key)
        data = self._forecast()
        data["hourly"]["precipitation_probability"][2] = 70
        _, current = self._openweathermap()

        assert self._run(
            sensor, data, openweathermap=owm, current=current, owm_error=error,
        )[0] == 0
        triggers = list((tmp_path / "triggers").glob("*.json"))
        assert len(triggers) == 1
        text = json.loads(triggers[0].read_text())["text"].lower()
        assert re.search(rf"not cross[- ]checked.*{reason}", text), text

    @pytest.mark.parametrize("override, error, field, values, slots, hazard, first, peak", [
        ({}, URLError("offline"), "precipitation_probability", [69, 70, 80],
         [{"pop": 0.69}, {"pop": 0.7}, {"pop": 0.8}],
         "rain|snow", r"70\s*%", r"80\s*%.*18:00.*21:00"),
        ({"current": {}}, None, "wind_gusts_10m", [19.9, 20, 22],
         [{"wind": {"gust": 19.9}}, {"wind": {"gust": 20}}, {"wind": {"gust": 22}}],
         "wind|gust", r"20(?:\.0)?\s*m/s", r"22(?:\.0)?\s*m/s.*18:00.*21:00"),
    ], ids=["rain-meteo-down", "wind-meteo-missing-current"])
    def test_openweathermap_fallback_names_slots_and_shares_onset_state(
        self, monkeypatch, tmp_path, override, error, field, values, slots, hazard, first, peak,
    ):
        """A fallback alert names its slots' local periods and rearms independently of source."""
        sensor = self._sensor(monkeypatch, tmp_path, api_key=True)
        (tmp_path / "skills-data" / "weather" / "config.json").write_text(json.dumps({
            "lookahead_hours": 4, "precipitation_probability": 70, "gust_ms": 20,
        }))
        data = self._forecast()
        data["hourly"][field][1:4] = values
        unavailable = {**data, **override}
        owm, current = self._openweathermap()
        for slot, changes in zip(owm["list"][1:4], slots, strict=True):
            slot.update(changes)
        reading_path = tmp_path / "readings" / "weather.jsonl"
        reading_path.parent.mkdir()
        earlier = {"at": "2026-12-06T08:30:00+00:00", "summary": "earlier", "data": {}}
        reading_path.write_text(json.dumps(earlier) + "\n")

        assert self._run(
            sensor, unavailable, error=error, openweathermap=owm, current=current,
        )[0] == 0
        readings = [json.loads(line) for line in reading_path.read_text().splitlines()]
        assert len(readings) == 2 and readings[0] == earlier
        reading = readings[1]
        assert "scattered clouds" in reading["summary"].lower()
        assert re.search(r"29\.6\s*°?c", reading["summary"].lower()), reading
        assert 29.6 in reading["data"].values(), reading
        triggers = list((tmp_path / "triggers").glob("*.json"))
        assert len(triggers) == 1
        text = json.loads(triggers[0].read_text())["text"].lower()
        assert re.search(hazard, text), text
        assert re.search(r"open-meteo.*unavailable", text), text
        assert re.search(rf"15:00.*18:00.*{first}", text), text
        assert re.search(rf"(?:peak|maximum|minimum|lowest).*{peak}", text), text
        state = tmp_path / "skills-data" / "weather" / "watch.json"
        active_hazards = json.loads(state.read_text())["hazards"]
        assert len(active_hazards) == 1
        triggers[0].unlink()

        assert self._run(sensor, data, minute=40, openweathermap=owm, current=current)[0] == 0
        assert list((tmp_path / "triggers").glob("*.json")) == []
        assert json.loads(state.read_text())["hazards"] == active_hazards
        assert self._run(
            sensor, unavailable, minute=42, error=error, openweathermap=owm, current=current,
        )[0] == 0
        assert list((tmp_path / "triggers").glob("*.json")) == []
        quiet_owm, _ = self._openweathermap()
        assert self._run(
            sensor, self._forecast(), minute=45, openweathermap=quiet_owm, current=current,
        )[0] == 0
        assert list((tmp_path / "triggers").glob("*.json")) == []
        assert self._run(
            sensor, unavailable, minute=50, error=error, openweathermap=owm, current=current,
        )[0] == 0
        rearmed = list((tmp_path / "triggers").glob("*.json"))
        assert len(rearmed) == 1
        assert re.search(hazard, json.loads(rearmed[0].read_text())["text"].lower())
        assert len(reading_path.read_text().splitlines()) == 6

    @pytest.mark.parametrize("field, values, codes, hazard, named, first, peak", [
        ("precipitation_probability", [49, 50, 60, 80], [0, 61, 61, 71],
         "rain", r"^(?!.*\bsnow\b).*\brain\b", r"50\s*%", r"(?:peak|maximum).*80\s*%.*18:00"),
        ("precipitation_probability", [49, 50, 60, 80], [0, 71, 71, 61],
         "snow", r"^(?!.*\brain\b).*\bsnow\b", r"50\s*%", r"(?:peak|maximum).*80\s*%.*18:00"),
        ("weather_code", [94, 95, 96, 99], [94, 95, 96, 99],
         "thunderstorm", "thunderstorm", "", ""),
        ("wind_gusts_10m", [16.9, 17, 19, 22], [0, 0, 0, 0],
         "wind", "wind", r"17(?:\.0)?\s*m/s", r"(?:peak|maximum).*22(?:\.0)?\s*m/s.*18:00"),
        ("apparent_temperature", [39.9, 40, 42, 44], [0, 0, 0, 0],
         "heat", "heat", r"40(?:\.0)?\s*°?c", r"(?:peak|maximum).*44(?:\.0)?\s*°?c.*18:00"),
        ("temperature_2m", [0.1, 0, -2, -4], [0, 0, 0, 0],
         r"cold|ice", r"cold|ice", r"(?<![\d.])0(?:\.0)?\s*°?c",
         r"(?:peak|minimum|lowest).*-4(?:\.0)?\s*°?c.*18:00"),
        ("temperature_2m", [3, 5, 4, 6], [0, 56, 57, 67],
         r"cold|ice|freez", r"cold|ice|freez", r"5(?:\.0)?\s*°?c",
         r"(?:peak|minimum|lowest).*4(?:\.0)?\s*°?c.*17:00"),
    ], ids=["rain", "snow-at-first-hour", "thunderstorm", "wind", "heat", "cold",
            "freezing-precipitation-above-zero"])
    def test_hazard_onset_names_first_hour_and_peak_and_rearms(
        self, monkeypatch, tmp_path, field, values, codes, hazard, named, first, peak,
    ):
        """Each hazard names its local onset and peak, stays quiet, then rearms after absence."""
        sensor = self._sensor(monkeypatch, tmp_path)
        data = self._forecast()
        data["hourly"][field][1:5] = values
        data["hourly"]["weather_code"][1:5] = codes

        status, _ = self._run(sensor, data)
        assert status == 0
        triggers = list((tmp_path / "triggers").glob("*.json"))
        assert len(triggers) == 1
        trigger = json.loads(triggers[0].read_text())
        assert trigger["source"] == "weather" and trigger["kind"] == "alert"
        text = trigger["text"].lower()
        assert re.search(named, text), text
        assert re.search(rf"16:00.*{first}.*{peak}", text), text
        reading_path = tmp_path / "readings" / "weather.jsonl"
        reading = json.loads(reading_path.read_text())
        assert set(reading) == {"at", "summary", "data"}
        assert datetime.fromisoformat(reading["at"]) == datetime(
            2026, 12, 6, 8, 35, tzinfo=timezone.utc,
        )
        assert reading["data"]
        assert "overcast" in reading["summary"].lower()
        assert re.search(r"23\.4\s*°?c", reading["summary"].lower())
        assert re.search(hazard, reading["summary"].lower())
        triggers[0].unlink()

        assert self._run(sensor, data, minute=40)[0] == 0
        assert list((tmp_path / "triggers").glob("*.json")) == []
        assert self._run(sensor, self._forecast(), minute=45)[0] == 0
        assert list((tmp_path / "triggers").glob("*.json")) == []
        assert self._run(sensor, data, minute=50)[0] == 0
        rearmed = list((tmp_path / "triggers").glob("*.json"))
        assert len(rearmed) == 1
        assert re.search(hazard, json.loads(rearmed[0].read_text())["text"].lower())
        assert len(reading_path.read_text().splitlines()) == 4

    def test_new_hazard_preserves_unread_alert(self, monkeypatch, tmp_path):
        """An active hazard cannot suppress another hazard or overwrite its unread trigger."""
        sensor = self._sensor(monkeypatch, tmp_path)
        data = self._forecast()
        data["hourly"]["precipitation_probability"][2] = 60
        tray = tmp_path / "triggers"

        assert self._run(sensor, data)[0] == 0
        first = {path.name: path.read_bytes() for path in tray.glob("*.json")}
        assert len(first) == 1

        data["hourly"]["wind_gusts_10m"][3] = 20
        assert self._run(sensor, data, minute=40)[0] == 0
        alerts = {path.name: path.read_bytes() for path in tray.glob("*.json")}
        assert len(alerts) == 2
        assert {name: alerts[name] for name in first} == first
        added = alerts.keys() - first.keys()
        wind = json.loads(alerts[added.pop()])
        assert re.search(r"wind|gust", wind["text"].lower())

    def test_lookahead_includes_current_hour_and_horizon_only(self, monkeypatch, tmp_path):
        """The default three-hour window includes its endpoints and excludes adjacent hours."""
        sensor = self._sensor(monkeypatch, tmp_path)
        data = self._forecast()
        data["hourly"]["apparent_temperature"][0] = 45
        data["hourly"]["precipitation_probability"][1] = 50
        data["hourly"]["wind_gusts_10m"][4] = 17
        data["hourly"]["weather_code"][5] = 99

        assert self._run(sensor, data)[0] == 0
        texts = [json.loads(path.read_text())["text"].lower()
                 for path in (tmp_path / "triggers").glob("*.json")]
        assert len(texts) == 2
        assert len([text for text in texts if "rain" in text and "15:00" in text]) == 1
        assert len([text for text in texts if re.search(r"wind|gust", text) and "18:00" in text]) == 1
        summary = json.loads((tmp_path / "readings" / "weather.jsonl").read_text())["summary"].lower()
        assert "heat" not in summary and "thunderstorm" not in summary

    def test_sensor_reads_configured_lookahead_and_threshold(self, monkeypatch, tmp_path):
        """One config extends the horizon, changes the rain threshold, and ignores old keys."""
        sensor = self._sensor(monkeypatch, tmp_path)
        config = tmp_path / "skills-data" / "weather" / "config.json"
        config.write_text(json.dumps({
            "lookahead_hours": 4, "precipitation_probability": 70,
            "rain_lookahead_hours": 0, "rain_probability": 0,
        }))
        data = self._forecast()
        data["hourly"]["precipitation_probability"][2] = 60
        assert self._run(sensor, data)[0] == 0
        assert list((tmp_path / "triggers").glob("*.json")) == []

        data["hourly"]["precipitation_probability"][5] = 70
        data["hourly"]["precipitation_probability"][6] = 90
        assert self._run(sensor, data, minute=40)[0] == 0
        triggers = list((tmp_path / "triggers").glob("*.json"))
        assert len(triggers) == 1
        text = json.loads(triggers[0].read_text())["text"].lower()
        assert "rain" in text and "19:00" in text
        assert re.search(r"70\s*%", text), text
        assert "16:00" not in text and "20:00" not in text and "90%" not in text

    @pytest.mark.parametrize("override, error, api_key, sources", [
        ({}, URLError("offline"), False, {"api.open-meteo.com"}),
        ({"hourly": {}}, None, False, {"api.open-meteo.com"}),
        ({}, URLError("offline"), True, {"api.open-meteo.com", "api.openweathermap.org"}),
    ], ids=["open-meteo-fails", "open-meteo-missing-hourly-fields", "both-down"])
    def test_no_answer_preserves_readings_state_and_triggers(
        self, monkeypatch, tmp_path, override, error, api_key, sources,
    ):
        """A failed or incomplete source cannot append readings, rearm hazards, or drop alerts."""
        sensor = self._sensor(monkeypatch, tmp_path, api_key=api_key)
        paths = {
            tmp_path / "readings" / "weather.jsonl": b'{"at":"2026-12-06T08:30:00+00:00","summary":"earlier","data":{}}\n',
            tmp_path / "skills-data" / "weather" / "watch.json": b'{"last_state":"wet"}\n',
            tmp_path / "triggers" / "weather-unread.json": b'{"source":"weather","kind":"alert","text":"unread"}\n',
        }
        for path, content in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        data = self._forecast()
        data.update(override)

        status, requests = self._run(sensor, data, error=error, owm_error=URLError("offline"))
        assert status != 0
        assert {path: path.read_bytes() for path in paths} == paths
        assert set((tmp_path / "triggers").glob("*.json")) == {tmp_path / "triggers" / "weather-unread.json"}
        assert {host for host, _ in requests} == sources

    def test_read_error_preserves_readings(self, monkeypatch, tmp_path, capsys):
        """Unreadable readings stop the sensor before it changes watch state or alerts."""
        sensor = self._sensor(monkeypatch, tmp_path)
        readings_path = tmp_path / "readings" / "weather.jsonl"
        readings_path.parent.mkdir(parents=True)
        original = (json.dumps({
            "at": "2026-12-06T08:30:00+00:00", "summary": "earlier weather reading",
        }) + "\n").encode("utf-8")
        readings_path.write_bytes(original)
        original_mode = readings_path.stat().st_mode
        readings_path.chmod(0o200)
        data = self._forecast()
        data["hourly"]["precipitation_probability"][2] = 70
        try:
            result, _ = self._run(sensor, data)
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
        assert list((tmp_path / "triggers").glob("*.json")) == []


class TestVocabPractice:
    _REVIEW = {"reps": 2, "interval": 6, "next_review": "2026-12-17"}

    @staticmethod
    def _write(path: Path, data: dict) -> None:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def _state(directory: Path) -> dict:
        return json.loads((directory / "state.json").read_text(encoding="utf-8"))

    @pytest.fixture
    def vocab(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(sys, "dont_write_bytecode", True)
        script = _import_script("vocab-practice", "pick_word")
        directory = tmp_path / "ja"
        directory.mkdir()
        self._write(directory / "words.json", {"words": [
            {"id": "kouen", "word": "公園", "meaning": "公园"},
            {"id": "honya", "word": "本屋", "meaning": "书店",
             "phonetic": "ほんや", "transliteration": "honya"},
        ]})
        monkeypatch.setenv("WORKSPACE", str(tmp_path))
        monkeypatch.setenv("SKILL_DATA", str(tmp_path))
        monkeypatch.setenv("TZ", "UTC")
        elapsed = 0

        def run(*args, day="2026-12-18", code=0, wait=10):
            nonlocal elapsed
            elapsed += wait
            with patch.object(sys, "argv", ["pick_word.py", "--language", "ja", *args]), \
                    patch.object(script, "datetime", wraps=datetime) as clock:
                clock.now.return_value = (datetime.fromisoformat(f"{day}T12:00:00+00:00")
                                          + timedelta(seconds=elapsed))
                status = script.main()
            output = capsys.readouterr()
            assert status == code, output.out + output.err
            return json.loads(output.out)

        return script, directory, run

    def test_real_reply_replaces_an_answer_sent_before_it(self, vocab):
        """A second answer to the last word leaves what that answer alone would have left."""
        _, directory, run = vocab
        run("ask")
        run("answer", "kouen", "right", "--text", "公园")
        expected = run("answer", "honya", "wrong", "--text", "不知道")
        state = self._state(directory)
        assert [(a["id"], a["verdict"]) for a in state["history"]] == [
            ("kouen", "right"), ("honya", "wrong")]
        assert state["open"]["id"] == "kouen"
        run("reset", "--confirm")
        run("ask")
        run("answer", "kouen", "right", "--text", "公园")
        run("answer", "honya", "right", "--text", "书店")
        assert run("answer", "honya", "wrong", "--text", "不知道") == expected
        replaced = self._state(directory)
        for saved in (state, replaced):
            del saved["open"]["opened"], saved["last_answer"]["question"]["opened"]
        assert replaced == state

    def test_word_asked_moments_ago_cannot_be_answered(self, vocab):
        """No reply can be to a word the user has not had time to read; the last word still can be."""
        _, directory, run = vocab
        run("ask")
        run("answer", "kouen", "wrong", "--text", "学校")
        saved = (directory / "state.json").read_bytes()
        assert set(run("answer", "honya", "right", "--text", "书店", code=1, wait=3)) == {"error"}
        assert (directory / "state.json").read_bytes() == saved
        assert run("answer", "kouen", "right", "--text", "公园", wait=1)["id"] == "honya"
        run("answer", "honya", "right", "--text", "书店")
        assert [(a["id"], a["verdict"]) for a in self._state(directory)["history"]] == [
            ("kouen", "right"), ("honya", "right")]

    def test_only_the_named_open_word_can_be_answered(self, vocab):
        _, directory, run = vocab
        run("ask")
        saved = (directory / "state.json").read_bytes()
        assert set(run("answer", "honya", "right", "--text", "书店", code=1)) == {"error"}
        assert (directory / "state.json").read_bytes() == saved
        run("answer", "kouen", "right", "--text", "公园")
        assert [a["id"] for a in self._state(directory)["history"]] == ["kouen"]

    @pytest.mark.parametrize("grade", ["right", "skip"])
    def test_answer_message_reveals_only_the_graded_meaning(self, vocab, grade):
        _, _, run = vocab
        run("ask")
        result = run("answer", "kouen", grade, "--text", "记不清")
        assert set(result) == {"kind", "id", "message"}
        assert (result["kind"], result["id"]) == ("new", "honya")
        assert all(text in result["message"] for text in ("公園", "公园", "本屋"))
        assert "书店" not in result["message"]

    @pytest.mark.parametrize("day,date,reviewed", [
        ("2026-12-18", "2026-12-19", 0), ("2026-12-19", "2026-12-25", 1),
    ])
    def test_repeat_crossing_midnight_uses_a_review_slot(self, vocab, day, date, reviewed):
        _, directory, run = vocab
        run("ask")
        run("answer", "kouen", "right", "--text", "公园")
        run("answer", "honya", "know", "--text", "书店")
        assert self._state(directory)["open"]["kind"] == "reask"
        run("answer", "kouen", "right", "--text", "公园", day=day)
        state = self._state(directory)
        assert state["words"]["kouen"]["next_review"] == date
        assert state["daily"]["reviewed"] == reviewed

    def test_queue_order_and_daily_limits(self, vocab):
        _, directory, run = vocab
        words = json.loads((directory / "words.json").read_text())["words"]
        self._write(directory / "words.json", {"words": [
            {"id": wid, "word": wid, "meaning": "复习词"}
            for wid in ("recent", "old", "overflow")
        ] + words})
        self._write(directory / "state.json", {"words": {
            "recent": self._REVIEW, "old": {**self._REVIEW, "next_review": "2026-12-16"},
            "overflow": {**self._REVIEW, "next_review": "2026-12-18"},
        }})
        run("settings", "--review-limit", "2", "--new-limit", "1")
        result = run("ask")
        for wid, kind, grade in [("old", "review", "close"), ("recent", "review", "right"),
                                 ("kouen", "new", "right"), ("old", "reask", "right"),
                                 ("kouen", "reask", "right")]:
            opened = result
            result = run("answer", wid, grade, "--text", "回答")
            assert (opened["id"], opened["kind"]) == (wid, kind)
        assert (result["kind"], result["id"]) == ("done", None)
        state = self._state(directory)
        assert state["daily"]["reviewed"] == 2
        assert state["daily"]["introduced"] == ["kouen"]
        assert state["words"]["overflow"]["next_review"] == "2026-12-18"
        assert "honya" not in state["words"]

    @pytest.mark.parametrize("grade,reps,interval,date", [
        ("right", 0, 0, "2026-12-19"), ("close", 0, 0, "2026-12-19"),
        ("right", 1, 1, "2026-12-24"), ("close", 1, 1, "2026-12-24"),
        ("right", 2, 6, "2027-01-02"), ("close", 2, 6, "2027-01-02"),
        ("wrong", 2, 6, "2026-12-19"),
    ])
    def test_grades_save_the_scheduled_date(self, vocab, grade, reps, interval, date):
        _, directory, run = vocab
        self._write(directory / "state.json", {"words": {
            "kouen": {**self._REVIEW, "reps": reps, "interval": interval},
        }})
        run("ask")
        run("answer", "kouen", grade, "--text", "回答")
        state = self._state(directory)
        assert state["history"][-1]["verdict"] == grade
        assert state["words"]["kouen"]["next_review"] == date

    @pytest.mark.parametrize("schedules,grade,new_limit", [
        ({}, "right", 1), ({"kouen": _REVIEW}, "close", 0), ({"kouen": _REVIEW}, "wrong", 0),
    ])
    def test_new_and_missed_words_repeat_only_once(self, vocab, schedules, grade, new_limit):
        _, directory, run = vocab
        self._write(directory / "state.json", {"words": schedules})
        run("settings", "--new-limit", str(new_limit))
        run("ask")
        run("answer", "kouen", grade, "--text", "回答")
        result = run("ask")
        assert (result["kind"], result["id"]) == ("reask", "kouen")
        run("answer", "kouen", "wrong", "--text", "回答")
        assert run("ask")["kind"] == "done"
        state = self._state(directory)
        assert [a["id"] for a in state["history"]] == ["kouen", "kouen"]
        assert state["daily"]["reasked"] == ["kouen"]

    @pytest.mark.parametrize("command,opened,grades,date", [
        (("undo",), "honya", ["right"], None),
        (("regrade", "wrong"), "kouen", ["right", "wrong"], "2026-12-19"),
    ])
    def test_repairs_touch_only_todays_last_answer(self, vocab, command, opened, grades, date):
        _, directory, run = vocab
        run("ask")
        run("answer", "kouen", "right", "--text", "公园")
        run("answer", "honya", "right", "--text", "书店")
        before = self._state(directory)
        saved = (directory / "state.json").read_bytes()
        assert set(run(*command, day="2026-12-19", code=1)) == {"error"}
        assert (directory / "state.json").read_bytes() == saved
        result = run(*command)
        state = self._state(directory)
        assert state["history"][0] == before["history"][0]
        assert state["words"]["kouen"] == before["words"]["kouen"]
        assert [a["verdict"] for a in state["history"]] == grades
        assert state["words"].get("honya", {}).get("next_review") == date
        assert state["open"]["id"] == result["id"] == opened
        assert {"kouen": "公園", "honya": "本屋"}[opened] in result["message"]

    def test_requested_count_ends_the_session(self, vocab):
        _, directory, run = vocab
        run("ask", "--count", "2")
        assert run("answer", "kouen", "right", "--text", "公园")["id"] == "honya"
        assert run("answer", "honya", "skip", "--text", "跳过")["kind"] == "done"
        assert self._state(directory)["open"] is None
        assert run("undo")["id"] == "honya"
        assert run("answer", "honya", "right", "--text", "书店")["kind"] == "done"
        assert run("regrade", "wrong")["kind"] == "done"
        assert run("ask")["id"] == "kouen"
        run("ask", "--count", "2")
        assert run("answer", "honya", "right", "--text", "书店")["id"] == "kouen"
        assert self._state(directory)["daily"]["remaining"] == 2

    @pytest.mark.parametrize("grade,skipped,status,next_id", [
        ("skip", {"kouen": "2026-12-18"}, None, "kouen"),
        ("know", {}, "known", None),
    ])
    def test_skip_defers_and_know_retires(self, vocab, grade, skipped, status, next_id):
        _, directory, run = vocab
        run("ask")
        run("answer", "kouen", grade, "--text", "回答")
        state = self._state(directory)
        assert state["skipped"] == skipped
        assert state["words"].get("kouen", {}).get("status") == status
        run("answer", "honya", "know", "--text", "书店")
        assert run("ask")["kind"] == "done"
        assert run("ask", day="2026-12-19")["id"] == next_id

    def test_japanese_answer_preserves_every_vietnamese_file(self, vocab):
        _, directory, run = vocab
        vi = directory.parent / "vi"
        vi.mkdir()
        self._write(vi / "words.json", {"words": [{"id": "sach", "word": "sách", "meaning": "书"}]})
        self._write(vi / "config.json", {"new_limit": 1})
        self._write(vi / "state.json", {"words": {}})
        before = {p.name: p.read_bytes() for p in vi.iterdir()}
        run("ask")
        run("answer", "kouen", "right", "--text", "公园")
        assert {p.name: p.read_bytes() for p in vi.iterdir()} == before

    def test_hint_caps_a_right_answer_at_close(self, vocab):
        _, directory, run = vocab
        self._write(directory / "state.json", {"words": {"kouen": {"status": "known"}}})
        run("settings", "--hide", "phonetic")
        run("ask")
        assert run("hint")["layer"] == "phonetic"
        run("answer", "honya", "right", "--text", "书店")
        state = self._state(directory)
        assert state["history"][-1]["verdict"] == "close"
        assert state["words"]["honya"]["next_review"] == "2026-12-19"

    def test_partial_save_preserves_state(self, vocab):
        script, directory, run = vocab
        run("ask")
        run("answer", "kouen", "right", "--text", "公园")
        saved = (directory / "state.json").read_bytes()

        def interrupted(data, stream, **kwargs):
            stream.write('{"words":')
            raise OSError("disk full")

        with patch.object(script.json, "dump", side_effect=interrupted) as writing:
            assert set(run("answer", "honya", "right", "--text", "书店", code=1)) == {"error"}
        assert writing.call_count == 1
        assert (directory / "state.json").read_bytes() == saved

    @pytest.mark.parametrize("commands,expected,reps", [
        (["ask"], ["question"], 2),
        (["ask", "answer 公園 right --text 公园"], ["next_review", "question"], 2),
        (["ask", "answer 公園 right --text 公园"], ["tomorrow", "question"], 0),
        (["ask", "answer 公園 close --text 回答"], ["later_today", "example", "note"], 2),
        (["ask", "answer 公園 wrong --text 回答"], ["later_today", "example", "note"], 2),
        (["ask", "answer 公園 skip --text 跳过"], ["skipped", "example", "note"], 2),
        (["ask", "answer 公園 know --text 掌握"], ["known", "question"], 2),
        (["ask", "answer 公園 right --text 公园", "undo"], ["undone", "question"], 2),
        (["ask", "answer 公園 right --text 公园", "regrade wrong"], ["later_today", "question"], 2),
        (["ask", "answer 公園 know --text 掌握", "answer 本屋 know --text 掌握"], ["known", "done"], 2),
        (["ask --count 1", "answer 公園 right --text 公园"], ["next_review", "stopped"], 2),
    ])
    def test_saved_phrases_supply_every_practice_message(self, vocab, commands, expected, reps):
        _, directory, run = vocab
        phrases = {
            "question": "是什么意思？", "next_review": "下次复习：{date}。",
            "tomorrow": "明天复习。", "later_today": "今天稍后再问。", "skipped": "明天再问。",
            "known": "已掌握，不再出现。", "undone": "已撤销。{word} 重新提问。",
            "done": "暂时没有要复习的了。", "stopped": "先到这里。", "example": "例句：", "note": "备注：", "date": "%-m月%-d日",
        }
        self._write(directory / "config.json", {"phrases": phrases})
        self._write(directory / "words.json", {"words": [
            {"id": "公園", "word": "公園", "meaning": "公园",
             "example": {"sentence": "公園に行く。", "meaning": "去公园。"}, "notes": "一个名词。"},
            {"id": "本屋", "word": "本屋", "meaning": "书店", "phonetic": "ほんや"},
        ]})
        self._write(directory / "state.json", {"words": {"公園": {
            "reps": reps, "interval": 2, "ease": 2.0, "next_review": "2026-12-17",
        }}})
        for command in commands:
            result = run(*shlex.split(command))
            assert set(result) == {"kind", "id", "message"}
            assert not re.search(r"[A-Za-z]", result["message"])
        for key in expected:
            phrase = re.escape(phrases[key]).replace(re.escape("{date}"), "12月22日")
            assert re.search(phrase.replace(re.escape("{word}"), "公園"), result["message"])
