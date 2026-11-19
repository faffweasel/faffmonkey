"""Configure and fill memory-search's optional embeddings from the container."""

import getpass
import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from faffmonkey.cli.init import _find_project_root
from faffmonkey.cli.setup_provider import (
    _append_env_var,
    _list_ollama_models,
    _read_api_key_env_name,
    _read_input,
    _sanitise_display,
    _validate_env_value,
)
from faffmonkey.config import (
    read_compose_env,
    read_json_object,
    validate_base_url,
    write_json_object,
)

OLLAMA_ROOT = "http://host.docker.internal:11434"


def run_setup_embeddings(state_dir: Path) -> None:
    config_path = state_dir / "config.json"
    config = read_json_object(config_path, "embeddings setup")
    current = config.get("embedding", {})
    if not isinstance(current, dict):
        current = {}

    print("Embeddings Setup")
    print("  1) Local Ollama")
    print("  2) Another OpenAI-compatible embeddings server")
    print("  3) Off")
    choice = _read_input("Choice", "1")
    if choice == "3":
        config.pop("embedding", None)
        write_json_object(config_path, config)
        print("Embeddings off. Removed the embedding block; other config is unchanged.")
        return
    if choice not in ("1", "2"):
        print("Invalid choice. Nothing written.")
        raise SystemExit(1)

    api_key_env = ""
    api_key = ""
    key_needs_persist = False
    if choice == "1":
        try:
            models = _list_ollama_models(OLLAMA_ROOT)
        except (AttributeError, TypeError):
            models = None
        if models is None:
            print('Ollama did not answer. See docs/configuration.md, "Local Ollama". Nothing written.')
            raise SystemExit(1)
        models = [name for name in models if isinstance(name, str)]
        print("Installed models:")
        for i, name in enumerate(models, 1):
            print(f"  {i}) {_sanitise_display(name)}")
        default = "nomic-embed-text"
        if current.get("format") == "ollama":
            default = current.get("model") or default
        model = _read_input("Model number or name", default)
        if model.isdigit() and 1 <= int(model) <= len(models):
            model = models[int(model) - 1]
        if model not in models and f"{model}:latest" not in models:
            try:
                bridge = socket.gethostbyname("host.docker.internal")
            except OSError:
                bridge = "172.17.0.1"
            print("Model is not installed. Run on the host:")
            print(f"  OLLAMA_HOST={bridge}:11434 ollama pull {shlex.quote(model)}")
            print('Use your Docker bridge address if different; see docs/configuration.md, "Local Ollama".')
            print("Nothing written. Run setup again after pulling the model.")
            raise SystemExit(1)
        embedding = {"endpoint": f"{OLLAMA_ROOT}/api/embed", "model": model, "format": "ollama"}
    else:
        endpoint = _read_input("Full embeddings URL", current.get("endpoint", ""))
        try:
            url_error = validate_base_url(endpoint)
            parsed = urlsplit(endpoint)
            if not parsed.hostname or parsed.port == 0:
                url_error = "a host and valid port are required"
        except ValueError:
            url_error = "invalid URL or port"
        if url_error:
            print(f"Invalid embeddings URL: {url_error}. Nothing written.")
            raise SystemExit(1)
        model = _read_input("Model", current.get("model", ""))
        if not model:
            print("Model is required. Nothing written.")
            raise SystemExit(1)
        api_key_env = _read_api_key_env_name(current.get("api_key_env", ""), read_input=_read_input)
        if api_key_env:
            api_key = read_compose_env(state_dir / ".env", api_key_env)
            if not api_key:
                try:
                    api_key = getpass.getpass(f"API key ({api_key_env}): ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nNothing written.")
                    raise SystemExit(1)
                if not api_key:
                    print("API key is required. Nothing written.")
                    raise SystemExit(1)
                api_key = _validate_env_value(api_key_env, api_key)
                key_needs_persist = True
        embedding = {"endpoint": endpoint, "model": model, "format": "openai"}
        if api_key_env:
            embedding["api_key_env"] = api_key_env

    script = _find_project_root() / "templates/workspace/skills/memory-search/scripts/index.py"
    env = dict(os.environ)
    if api_key_env:
        env[api_key_env] = api_key
    print("Testing one embedding before saving settings...", flush=True)
    try:
        test = subprocess.run(
            [sys.executable, str(script), "--test-embedding"],
            input=json.dumps(embedding), text=True, capture_output=True, env=env, timeout=40,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Embedding test failed: {type(exc).__name__}. Nothing written.")
        raise SystemExit(1)
    if test.returncode:
        print(f"Embedding test failed: {test.stderr.strip()}. Nothing written.")
        raise SystemExit(1)

    config = read_json_object(config_path, "embeddings setup")
    if key_needs_persist:
        _append_env_var(state_dir / ".env", api_key_env, api_key)
        os.environ[api_key_env] = api_key
        print("Key saved to state/.env. The running agent sees it only after: docker compose up -d")
    config["embedding"] = embedding
    write_json_object(config_path, config)
    print("Embeddings configured.", flush=True)

    workspace = state_dir.parent / "workspace"
    if not (workspace / "skills/memory-search/scripts/index.py").is_file():
        print("The memory-search skill is not in the workspace; skipping the index fill.")
        return
    env["WORKSPACE"] = str(workspace.resolve())
    env["SKILL_DATA"] = str((workspace / "skills-data/memory-search").resolve())
    print("Updating the memory index and filling all missing vectors...", flush=True)
    try:
        fill = subprocess.run([sys.executable, "-u", str(script), "--embed-all"], env=env, cwd=workspace)
    except (OSError, KeyboardInterrupt) as exc:
        print(f"Index fill stopped: {type(exc).__name__}. Settings are saved; later refreshes fill the rest.")
        raise SystemExit(1)
    if fill.returncode:
        print("Index fill stopped. Settings are saved; later refreshes fill the rest.")
        raise SystemExit(1)
