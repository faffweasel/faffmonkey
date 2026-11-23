"""Operator setup verifies the embedding wire contract before saving anything."""

import io
import json
import os
import runpy
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.error
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faffmonkey.cli import setup_embeddings
from faffmonkey.cli.__main__ import build_parser, cmd_setup
from faffmonkey.config import ConfigError

SKILL = Path(__file__).resolve().parents[1] / "templates/workspace/skills/memory-search"


@pytest.fixture()
def state(tmp_path: Path) -> Path:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "config.json").write_text(json.dumps({
        "models": {"main": {"model": "conversation-model"}},
        "timezone": "Asia/Ho_Chi_Minh", "extra": {"keep": [1, False, None]},
    }))
    workspace = tmp_path / "workspace"
    shutil.copytree(SKILL, workspace / "skills/memory-search")
    (workspace / "MEMORY.md").write_text(
        "# First\nPrivate first note.\n# Second\nPrivate second note.\n# Third\nPrivate third note."
    )
    return state_dir


@pytest.fixture(autouse=True)
def scripts():
    """Execute the real skill entry point with only the process boundary faked."""
    def run(args, *, env, input=None, capture_output=False, **kwargs):
        offset = 2 if args[1] == "-u" else 1
        argv = args[offset:]
        stdout, stderr = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env, clear=True))
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(patch.object(
                sys, "path", [str(Path(argv[0]).resolve().parent), *sys.path],
            ))
            stack.enter_context(patch.object(sys, "stdin", io.StringIO(input or "")))
            if capture_output:
                stack.enter_context(redirect_stdout(stdout))
                stack.enter_context(redirect_stderr(stderr))
            code = 0
            try:
                runpy.run_path(argv[0], run_name="__main__")
            except SystemExit as exc:
                code = exc.code
        return subprocess.CompletedProcess(args, code, stdout.getvalue(), stderr.getvalue())

    with patch.object(setup_embeddings.subprocess, "run", side_effect=run) as runner:
        yield runner


@pytest.fixture()
def server():
    def answer(req, **kwargs):
        body = (
            {"models": [{"name": "nomic-embed-text:latest"}, {"name": "other:latest"}]}
            if req.get_method() == "GET"
            else {"embeddings": [[0.25, 0.75]], "data": [{"embedding": [0.25, 0.75]}]}
        )
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(body).encode()
        return response

    with patch("urllib.request.urlopen", side_effect=answer) as urlopen:
        yield urlopen


def test_cli_dispatches_embeddings(state, monkeypatch, server, scripts, capsys):
    """The setup component is reachable through argparse and its dispatcher."""
    monkeypatch.setattr("builtins.input", lambda prompt: "3")
    parser = build_parser()
    args = parser.parse_args(["setup", "embeddings", "--state-dir", str(state)])
    cmd_setup(args)
    with pytest.raises(SystemExit, match="0"):
        parser.parse_args(["setup", "--help"])
    output = capsys.readouterr().out
    assert "embeddings" in output
    assert "Embeddings off" in output
    scripts.assert_not_called()
    server.assert_not_called()


def test_local_model_tests_before_saving_and_fills_all_chunks(state, monkeypatch, server, capsys):
    """Local setup tests once before memory leaves, then fills beyond refresh budgets."""
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    config_path = state / "config.json"
    before = config_path.read_bytes()
    clock = [0.0]
    answer = server.side_effect
    posts = []

    def check_request(req, **kwargs):
        if req.get_method() == "POST":
            body = json.loads(req.data)
            posts.append(body)
            assert req.full_url == "http://host.docker.internal:11434/api/embed"
            assert body["model"] == "nomic-embed-text"
            if len(posts) == 1:
                assert body["input"] == "Embedding connection test."
                assert config_path.read_bytes() == before
                assert not (state / ".env").exists()
            else:
                assert "embedding" in json.loads(config_path.read_text())
            clock[0] += 40
        return answer(req, **kwargs)

    server.side_effect = check_request
    with patch.object(time, "monotonic", side_effect=lambda: clock[0]):
        setup_embeddings.run_setup_embeddings(state)

    config = json.loads(config_path.read_text())
    assert config["embedding"] == {
        "endpoint": "http://host.docker.internal:11434/api/embed",
        "model": "nomic-embed-text", "format": "ollama",
    }
    assert len(posts) == 4
    assert len({body["input"] for body in posts[1:]}) == 3
    with sqlite3.connect(state.parent / "workspace/skills-data/memory-search/index.sqlite") as conn:
        assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 3
    output = capsys.readouterr().out
    assert "nomic-embed-text:latest" in output
    assert "other:latest" in output
    assert "Embedded 1/3" in output
    assert "Embedded 3/3" in output
    assert not (state / ".env").exists()


@pytest.mark.parametrize("failure, message, calls", [
    ("test", "embedding server returned HTTP 503", 2),
    ("missing", "OLLAMA_HOST=172.18.0.1:11434 ollama pull nomic-embed-text", 1),
    ("unreachable", 'Ollama did not answer. See docs/configuration.md, "Local Ollama"', 1),
    ("empty", "OLLAMA_HOST=172.18.0.1:11434 ollama pull nomic-embed-text", 1),
])
def test_local_failure_writes_nothing(state, monkeypatch, server, capsys, failure, message, calls):
    """An unavailable server, missing model or failed probe preserves operator state."""
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    config_path = state / "config.json"
    before = config_path.read_bytes()
    answer = server.side_effect

    def fail(req, **kwargs):
        if failure == "unreachable":
            raise urllib.error.URLError("do not echo server text")
        if req.get_method() == "POST":
            raise urllib.error.HTTPError(req.full_url, 503, "do not echo server text", {}, None)
        if failure in ("missing", "empty"):
            response = MagicMock()
            models = [] if failure == "empty" else [{"name": "other:latest"}]
            response.__enter__.return_value.read.return_value = json.dumps({"models": models}).encode()
            return response
        return answer(req, **kwargs)

    server.side_effect = fail
    with patch.object(setup_embeddings.socket, "gethostbyname", return_value="172.18.0.1"):
        with pytest.raises(SystemExit, match="1"):
            setup_embeddings.run_setup_embeddings(state)
    assert config_path.read_bytes() == before
    assert not (state / ".env").exists()
    assert not (state.parent / "workspace/skills-data").exists()
    output = capsys.readouterr().out
    assert message in output
    assert "do not echo server text" not in output
    assert server.call_count == calls


def test_failed_key_probe_preserves_state(state, monkeypatch, server, capsys):
    """A key used by a failed probe is neither saved nor exposed in its diagnostic."""
    monkeypatch.setenv("EMBEDDING_API_KEY", "")
    answers = iter(["2", "https://embed.example/v1/embeddings", "chosen-model", "EMBEDDING_API_KEY"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(setup_embeddings.getpass, "getpass", lambda prompt: "new-test-key")
    env_path = state / ".env"
    env_path.write_text("EXISTING_API_KEY=keep-existing-value\n")
    config_before = (state / "config.json").read_bytes()
    calls = []

    def check_key(req, **kwargs):
        calls.append(req)
        assert req.get_header("Authorization") == "Bearer new-test-key"
        assert req.full_url == "https://embed.example/v1/embeddings"
        assert env_path.read_text() == "EXISTING_API_KEY=keep-existing-value\n"
        assert (state / "config.json").read_bytes() == config_before
        raise TimeoutError("new-test-key")

    server.side_effect = check_key
    with pytest.raises(SystemExit, match="1"):
        setup_embeddings.run_setup_embeddings(state)
    assert len(calls) == 1
    assert (state / "config.json").read_bytes() == config_before
    assert env_path.read_text() == "EXISTING_API_KEY=keep-existing-value\n"
    output = capsys.readouterr().out
    assert "embedding server timed out" in output
    assert "new-test-key" not in output
    assert not os.environ.get("EMBEDDING_API_KEY")


@pytest.mark.parametrize("endpoint", [
    "http://remote.example/embeddings", "http://192.168.1.1/embeddings",
    "https://user:password@remote.example/embeddings", "https:///embeddings",
])
def test_invalid_endpoint_is_refused_before_network_or_writes(state, monkeypatch, server, endpoint):
    """Unencrypted remote URLs and malformed or credential-bearing URLs are refused."""
    answers = iter(["2", endpoint])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    before = (state / "config.json").read_bytes()
    with pytest.raises(SystemExit, match="1"):
        setup_embeddings.run_setup_embeddings(state)
    assert (state / "config.json").read_bytes() == before
    server.assert_not_called()


@pytest.mark.parametrize(("contents", "process_value", "expected_key", "expected_contents", "hidden_calls"), [
    ("EXISTING_API_KEY=keep\n", "abc", "entered-key",
     "EXISTING_API_KEY=keep\nEMBEDDING_API_KEY=entered-key\n", 1),
    ("EXISTING_API_KEY=keep\nEMBEDDING_API_KEY=abc\n", "", "abc",
     "EXISTING_API_KEY=keep\nEMBEDDING_API_KEY=abc\n", 0),
    ('EXISTING_API_KEY=keep\nEMBEDDING_API_KEY=""\n', "abc", "entered-key",
     "EXISTING_API_KEY=keep\nEMBEDDING_API_KEY=entered-key\n", 1),
    ("EXISTING_API_KEY=keep\nEMBEDDING_API_KEY=abc\n", "stale-key", "abc",
     "EXISTING_API_KEY=keep\nEMBEDDING_API_KEY=abc\n", 0),
], ids=["process-only", "saved-only", "saved-empty", "saved-over-process"])
def test_wizard_uses_only_persisted_keys(
    state: Path, monkeypatch: pytest.MonkeyPatch, server: MagicMock,
    scripts: MagicMock, capsys, contents: str, process_value: str,
    expected_key: str, expected_contents: str, hidden_calls: int,
) -> None:
    """Only a non-empty saved key skips input and authenticates the test embedding."""
    env_path = state / ".env"
    env_path.write_text(contents)
    monkeypatch.setenv("EMBEDDING_API_KEY", process_value)
    config_path = state / "config.json"
    config_before = json.loads(config_path.read_text())
    answers = ["2", "https://embed.example/v1/embeddings", "chosen-model", "EMBEDDING_API_KEY"]
    answer = server.side_effect

    def check_key(req, **kwargs):
        assert req.get_header("Authorization") == f"Bearer {expected_key}"
        if json.loads(req.data)["input"] == "Embedding connection test.":
            assert env_path.read_text() == contents
        return answer(req, **kwargs)

    server.side_effect = check_key
    with patch("builtins.input", side_effect=answers), patch.object(
        setup_embeddings.getpass, "getpass", return_value="entered-key",
    ) as hidden:
        setup_embeddings.run_setup_embeddings(state)

    assert hidden.call_count == hidden_calls
    probe = scripts.call_args_list[0]
    assert probe.args[0][-1] == "--test-embedding"
    assert probe.kwargs["env"]["EMBEDDING_API_KEY"] == expected_key
    assert server.call_count == 4
    assert env_path.read_text() == expected_contents
    assert json.loads(config_path.read_text()) == config_before | {"embedding": {
        "endpoint": "https://embed.example/v1/embeddings", "model": "chosen-model",
        "format": "openai", "api_key_env": "EMBEDDING_API_KEY",
    }}
    output = capsys.readouterr().out
    assert expected_key not in output
    assert ("docker compose up -d" in output) == bool(hidden_calls)


def test_keyless_openai_server_needs_no_key(state: Path, server: MagicMock) -> None:
    """An embeddings endpoint without an API key variable needs no hidden input."""
    answers = ["2", "http://localhost:9999/embed", "chosen-model", ""]
    with patch("builtins.input", side_effect=answers), patch.object(
        setup_embeddings.getpass, "getpass",
    ) as hidden:
        setup_embeddings.run_setup_embeddings(state)
    hidden.assert_not_called()
    assert not (state / ".env").exists()
    config = json.loads((state / "config.json").read_text())
    assert "api_key_env" not in config["embedding"]
    assert server.call_count == 4
    assert all(call.args[0].get_header("Authorization") is None for call in server.call_args_list)


def test_existing_key_and_local_http_with_name_reprompt(state, monkeypatch, server, capsys):
    """Existing keys need no hidden input; invalid key names are retried without echoing them."""
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    (state / ".env").write_text("EMBEDDING_API_KEY=already-set-test-key\n")
    answers = iter(["2", "http://127.0.0.1:9999/embed", "m", "pasted-key-value", "EMBEDDING_API_KEY"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    with patch.object(setup_embeddings.getpass, "getpass") as hidden:
        setup_embeddings.run_setup_embeddings(state)
        hidden.assert_not_called()
    assert (state / ".env").read_text() == "EMBEDDING_API_KEY=already-set-test-key\n"
    assert "pasted-key-value" not in capsys.readouterr().out
    assert server.call_args.args[0].get_header("Authorization") == "Bearer already-set-test-key"


def test_off_removes_only_embedding(state, monkeypatch, server, scripts):
    """Disabling embeddings preserves all unrelated config, keys and index contents."""
    config_path = state / "config.json"
    expected = json.loads(config_path.read_text())
    config_path.write_text(json.dumps({**expected, "embedding": {"model": "old"}}))
    (state / ".env").write_text("EMBEDDING_API_KEY=leave-this-key\n")
    db_path = state.parent / "workspace/skills-data/memory-search/index.sqlite"
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE embeddings (embedding BLOB)")
        conn.execute("INSERT INTO embeddings VALUES (?)", (struct.pack("<2f", 0.25, 0.75),))
    index_before = db_path.read_bytes()
    monkeypatch.setattr("builtins.input", lambda prompt: "3")
    setup_embeddings.run_setup_embeddings(state)
    assert json.loads(config_path.read_text()) == expected
    assert (state / ".env").read_text() == "EMBEDDING_API_KEY=leave-this-key\n"
    assert db_path.read_bytes() == index_before
    server.assert_not_called()
    scripts.assert_not_called()


def test_missing_skill_skips_fill_after_testing_and_saving(state, monkeypatch, server, capsys):
    """Connection testing works without an installed skill; only the fill is skipped."""
    shutil.rmtree(state.parent / "workspace/skills/memory-search")
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    setup_embeddings.run_setup_embeddings(state)
    assert server.call_count == 2
    assert "embedding" in json.loads((state / "config.json").read_text())
    assert not (state.parent / "workspace/skills-data").exists()
    assert "not in the workspace; skipping" in capsys.readouterr().out


def test_fill_stops_on_first_failure_and_later_refresh_resumes(state, monkeypatch, server, capsys):
    """A fill outage leaves setup saved and completed vectors available to later refreshes."""
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    answer = server.side_effect
    posts = []

    def fail_third(req, **kwargs):
        if req.get_method() == "POST":
            posts.append(json.loads(req.data))
            if len(posts) == 3:
                raise urllib.error.URLError("outage detail")
        return answer(req, **kwargs)

    server.side_effect = fail_third
    with pytest.raises(SystemExit, match="1"):
        setup_embeddings.run_setup_embeddings(state)
    db_path = state.parent / "workspace/skills-data/memory-search/index.sqlite"
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 1
    output = capsys.readouterr().out
    assert "Embedded 1/3" in output
    assert "embedding server unreachable" in output
    assert "later refreshes fill the rest" in output
    assert len(posts) == 3
    server.side_effect = answer
    workspace = state.parent / "workspace"
    env = {**os.environ, "WORKSPACE": str(workspace), "SKILL_DATA": str(db_path.parent)}
    subprocess.run([sys.executable, str(SKILL / "scripts/index.py")], env=env)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 3


def test_setup_model_change_replaces_vectors(state, monkeypatch, server):
    """Changing the model through setup leaves vectors only from the new model."""
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    setup_embeddings.run_setup_embeddings(state)
    answers = iter(["1", "2"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    answer = server.side_effect
    models = []

    def new_vectors(req, **kwargs):
        response = answer(req, **kwargs)
        if req.get_method() == "POST":
            models.append(json.loads(req.data)["model"])
            response.__enter__.return_value.read.return_value = b'{"embeddings": [[0.75, 0.25]]}'
        return response

    server.side_effect = new_vectors
    setup_embeddings.run_setup_embeddings(state)
    assert models == ["other:latest"] * 4
    with sqlite3.connect(state.parent / "workspace/skills-data/memory-search/index.sqlite") as conn:
        assert conn.execute("SELECT model FROM embedding_model").fetchone()[0] == "other:latest"
        assert [struct.unpack("<2f", row[0]) for row in conn.execute("SELECT embedding FROM embeddings")] == [(0.75, 0.25)] * 3


@pytest.mark.parametrize("content", ["[]", "{not json"])
def test_broken_config_is_never_replaced(state, monkeypatch, server, content):
    """Setup refuses a broken config before prompting, contacting servers or writing keys."""
    (state / "config.json").write_text(content)
    with pytest.raises(ConfigError):
        setup_embeddings.run_setup_embeddings(state)
    assert (state / "config.json").read_text() == content
    server.assert_not_called()
