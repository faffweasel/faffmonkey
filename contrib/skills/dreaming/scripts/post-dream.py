"""Post-dream processing. Deterministic; no LLM calls.

The agent scores its own dream in the cron session and passes the scores here.
Writes the intensity/mood header into the dream file, forwards high-intensity
summaries to preconscious (if installed), and makes an image only when the
agent supplies an image prompt and a configured medium.

Usage:
    post-dream.py --dream-file memory/dreams/YYYY-MM-DD.md --dream-index 1
                  --intensity 6 --mood reflective --summary "..."
                  --image-prompt "..." --medium oil --with-character --shot wide
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

WORKSPACE = Path(os.environ.get("WORKSPACE", ".")).resolve()
SKILL_DATA = Path(os.environ.get("SKILL_DATA", WORKSPACE / "skills-data" / "dreaming"))
CONFIG_FILE = SKILL_DATA / "dream-config.json"
STATE_FILE = SKILL_DATA / "dream-state.json"

MOODS = ("sad", "happy", "angry", "reflective", "playful", "anxious", "serene", "curious")


def load_config() -> dict:
    if CONFIG_FILE.is_file():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            print(f"warning: could not read config: {e}", file=sys.stderr)
    return {}


def insert_header(dream_file: Path, intensity: int, mood: str, medium: str | None = None) -> bool:
    header_line = f"**Intensity:** {intensity}/7 | **Mood:** {mood}"
    if medium is not None:
        header_line += f" | **Medium:** {medium}"
    text = dream_file.read_text(encoding="utf-8")
    lines = text.split("\n")
    idx = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("## ")), None)
    if idx is None:
        return False
    if idx + 1 < len(lines) and lines[idx + 1].startswith("**Intensity:**"):
        return False
    lines.insert(idx + 1, header_line)
    tmp = dream_file.with_suffix(".md.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, dream_file)
    return True


def count_dream() -> None:
    tz = os.environ.get("TZ", "UTC")
    try:
        now = datetime.now(ZoneInfo(tz))
    except (KeyError, ValueError):
        now = datetime.now()
    current_date = now.strftime("%Y-%m-%d")
    state = {}
    if STATE_FILE.is_file():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    count = state.get("dreamsTonight", 0) if state.get("lastDreamDate") == current_date else 0
    state["lastDreamDate"] = current_date
    state["dreamsTonight"] = count + 1
    SKILL_DATA.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def add_to_preconscious(summary: str, intensity: int) -> None:
    add_script = WORKSPACE / "skills" / "preconscious" / "scripts" / "add.py"
    if not add_script.is_file():
        print("preconscious not installed, skipping", file=sys.stderr)
        return
    importance = min(5, max(3, intensity - 2))
    try:
        result = subprocess.run(
            ["python3", str(add_script), f"Dream: {summary}", "5", str(importance)],
            capture_output=True, text=True, timeout=30, cwd=str(WORKSPACE),
            env={**os.environ, "SKILL_DATA": str(WORKSPACE / "skills-data" / "preconscious")},
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"preconscious add failed: {e}", file=sys.stderr)
        return
    if result.returncode == 0:
        print(f"added to preconscious (C=5, I={importance})")
    else:
        print(f"preconscious add failed: {result.stderr}", file=sys.stderr)


def _run_image_cmd(cmd: list[str], out_path: Path, timeout: int = 180) -> None:
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, cwd=str(WORKSPACE),
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"dream image failed: {e}", file=sys.stderr)
        return
    if result.returncode != 0:
        print(f"dream image failed: {result.stderr}", file=sys.stderr)
        return

    media_prefix = os.environ.get("MEDIA_PREFIX", "MEDIA:")
    for line in reversed(result.stdout.splitlines()):
        stripped = line.strip()
        for prefix in (media_prefix, "MEDIA:"):
            if stripped.startswith(prefix):
                print(f"{media_prefix} {stripped[len(prefix):].strip()}")
                return
    print(f"{media_prefix} {out_path}")


def generate_image(
    config: dict, *, image_prompt: str, medium: str | None,
    with_character: bool, mood: str, shot: str, index: int, intensity: int,
    dream_file: Path,
) -> bool:
    """Return whether an image command was attempted, regardless of its success."""
    if not image_prompt.strip():
        return False
    mediums = config.get("mediums", {})
    if medium not in mediums:
        print(
            f"missing or unknown medium {medium!r}; valid mediums: "
            f"{', '.join(mediums) or '(none configured)'}",
            file=sys.stderr,
        )
        return False
    description = mediums[medium]
    if not config.get("dreamImages"):
        return False
    threshold = int(config.get("dreamImageThreshold", 4))
    if intensity < threshold:
        print(
            f"intensity {intensity} below image threshold {threshold}, skipping",
            file=sys.stderr,
        )
        return False

    # Derive output date from the dream filename so the image matches the
    # dream file even when the cron runs after midnight UTC.
    date_str = Path(dream_file).stem
    if len(date_str) > 10 and date_str[10] == "-":
        date_str = date_str[:10]

    out_dir = WORKSPACE / "memory" / "dreams" / "images"
    out_path = out_dir / f"{date_str}-dream{index}.png"

    selfie_script = WORKSPACE / "skills" / "selfie" / "scripts" / "selfie.py"
    timeout = 180
    if with_character and selfie_script.is_file():
        cmd = [
            "python3", str(selfie_script),
            "--prompt", image_prompt,
            "--style", description,
            "--mood", mood,
            "--shot", shot,
            "--output", str(out_path),
            "--no-now",
        ]
        # Selfie's own edit subprocess is allowed 180s; give the wrapper
        # headroom so the outer kill cannot fire first.
        timeout = 240
    else:
        if with_character:
            print(
                "selfie skill not installed; falling back to generation "
                "without a reference image",
                file=sys.stderr,
            )
        image_cmd = os.environ.get("IMAGE_GEN_CMD", "").strip()
        if not image_cmd:
            print("IMAGE_GEN_CMD not set, skipping dream image", file=sys.stderr)
            return False
        prompt = f"{image_prompt.strip().rstrip('.')}. {description}"
        cmd = shlex.split(image_cmd) + ["--prompt", prompt, "--output", str(out_path)]
    out_dir.mkdir(parents=True, exist_ok=True)
    _run_image_cmd(cmd, out_path, timeout=timeout)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="Post-dream processing")
    ap.add_argument("--dream-file", required=True)
    ap.add_argument("--dream-index", type=int, required=True)
    ap.add_argument("--intensity", type=int, required=True, help="1-7")
    ap.add_argument("--mood", required=True, choices=MOODS)
    ap.add_argument("--summary", default="", help="One or two sentences on what the dream was about")
    ap.add_argument("--image-prompt", default="", help="Prose describing the dream's strongest image")
    ap.add_argument("--medium", help="A name from the configured mediums")
    ap.add_argument("--with-character", action="store_true", help="Include the character via selfie")
    ap.add_argument("--shot", choices=("close-up", "full-body", "wide"), default="full-body")
    args = ap.parse_args()

    dream_file = Path(args.dream_file)
    if not dream_file.is_absolute():
        dream_file = WORKSPACE / dream_file
    try:
        dream_file = dream_file.resolve(strict=True)
    except (OSError, RuntimeError) as e:
        print(f"invalid dream file: {e}", file=sys.stderr)
        return 1
    dreams_dir = WORKSPACE / "memory" / "dreams"
    if not dream_file.is_relative_to(dreams_dir) or not dream_file.is_file():
        print("dream file must be a file inside memory/dreams/", file=sys.stderr)
        return 1

    intensity = max(1, min(7, args.intensity))
    config = load_config()

    image_attempted = generate_image(
        config, image_prompt=args.image_prompt, medium=args.medium,
        with_character=args.with_character, mood=args.mood, shot=args.shot,
        index=args.dream_index, intensity=intensity, dream_file=dream_file,
    )
    if insert_header(dream_file, intensity, args.mood, args.medium if image_attempted else None):
        count_dream()
    print(f"dream {args.dream_index}: intensity={intensity}/7, mood={args.mood}")

    if intensity >= 5 and args.summary:
        add_to_preconscious(args.summary, intensity)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
