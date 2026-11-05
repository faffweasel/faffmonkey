"""Embedding provider abstraction for memory-search skill.

Reads the embedding block from state/config.json outside the workspace.
Supports OpenAI-compatible and Ollama /api/embed formats. Returns None
if embeddings are unconfigured or unavailable (FTS5-only mode).
"""
from __future__ import annotations

import json
import os
import struct
import urllib.error
import urllib.request
from pathlib import Path

USER_AGENT = "Mozilla/5.0 (faffmonkey memory-search)"


def load_config(workspace: Path) -> dict | None:
    config_path = workspace.parent / "state" / "config.json"
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError):
        return None
    if not isinstance(cfg, dict):
        return None
    embedding = cfg.get("embedding")
    return embedding if isinstance(embedding, dict) else None


def _embed_openai_compat(text: str, endpoint: str, api_key: str, model: str) -> list[float] | None:
    body = json.dumps({"input": text, "model": model}).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(endpoint, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        return data["data"][0]["embedding"]
    except (urllib.error.URLError, KeyError, IndexError, json.JSONDecodeError, OSError):
        return None


def _embed_ollama(text: str, endpoint: str, api_key: str, model: str) -> list[float] | None:
    body = json.dumps({"input": text, "model": model}).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(endpoint, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        return data["embeddings"][0]
    except (urllib.error.URLError, KeyError, IndexError, json.JSONDecodeError, OSError):
        return None


def embed(text: str, embedding_config: dict) -> list[float] | None:
    endpoint = embedding_config.get("endpoint")
    model = embedding_config.get("model")
    fmt = embedding_config.get("format")
    env_var = embedding_config.get("api_key_env", "")
    if not isinstance(endpoint, str) or not endpoint.strip():
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    if fmt not in ("openai", "ollama") or not isinstance(env_var, str):
        return None

    api_key = ""
    if env_var:
        api_key = os.environ.get(env_var, "").strip()
        if not api_key:
            return None
    if fmt == "openai":
        return _embed_openai_compat(text, endpoint, api_key, model)
    return _embed_ollama(text, endpoint, api_key, model)


def vec_to_blob(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def blob_to_vec(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(x * x for x in b) ** 0.5
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)
