"""Embedding provider abstraction for memory-search skill.

Reads the embedding block from state/config.json outside the workspace.
Supports OpenAI-compatible and Ollama /api/embed formats. Failures raise
EmbeddingError with a reason safe to include in search and index output.
"""
from __future__ import annotations

import http.client
import json
import math
import os
import struct
import urllib.error
import urllib.request
from pathlib import Path

USER_AGENT = "Mozilla/5.0 (faffmonkey memory-search)"


class EmbeddingError(Exception):
    """An embedding failure whose message contains no provider-supplied text."""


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


def embed(text: str, embedding_config: dict, timeout: float = 30) -> list[float]:
    endpoint = embedding_config.get("endpoint")
    model = embedding_config.get("model")
    fmt = embedding_config.get("format")
    env_var = embedding_config.get("api_key_env", "")
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise EmbeddingError("embedding endpoint is missing")
    if not isinstance(model, str) or not model.strip():
        raise EmbeddingError("embedding model is missing")
    if fmt not in ("openai", "ollama"):
        raise EmbeddingError("embedding format must be openai or ollama")
    if not isinstance(env_var, str):
        raise EmbeddingError("API key variable name is invalid")

    api_key = ""
    if env_var:
        api_key = os.environ.get(env_var, "").strip()
        if not api_key:
            raise EmbeddingError("API key variable is empty")

    body = json.dumps({"input": text, "model": model}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        req = urllib.request.Request(endpoint, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise EmbeddingError(f"embedding server returned HTTP {exc.code}") from None
    except TimeoutError:
        raise EmbeddingError("embedding server timed out") from None
    except (urllib.error.URLError, OSError):
        raise EmbeddingError("embedding server unreachable") from None
    except ValueError:
        raise EmbeddingError("invalid embedding endpoint or JSON response") from None
    except http.client.HTTPException:
        raise EmbeddingError("embedding server sent an incomplete or invalid response") from None

    try:
        vec = data["data"][0]["embedding"] if fmt == "openai" else data["embeddings"][0]
        valid = isinstance(vec, list) and bool(vec) and all(
            type(value) in (int, float) and math.isfinite(value) for value in vec
        )
        if valid:
            vec_to_blob(vec)
    except (KeyError, IndexError, TypeError, OverflowError, struct.error):
        valid = False
    if not valid:
        raise EmbeddingError("embedding response has no valid vector")
    return vec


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
