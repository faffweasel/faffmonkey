"""Generate consistent character images via IMAGE_EDIT_CMD.

Uses a reference image and a natural-language edit prompt built from mood,
shot, setting, and clothing, with current state from NOW.md unless disabled.
Prints the run's attachment prefix and output path on success.

Usage:
    selfie.py --prompt "at a night market, neon lights" --shot full-body
    selfie.py --prompt "reading on the sofa" --mood tired --shot close-up
    selfie.py --prompt "in a forest clearing" --shot wide --no-now --output memory/dreams/images/dream1.png
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

WORKSPACE = Path(os.environ.get("WORKSPACE", ".")).resolve()
SKILL_DATA = WORKSPACE / "skills-data" / "selfie"

IMAGE_EDIT_CMD = os.environ.get("IMAGE_EDIT_CMD", "").strip()

CONFIG_FILE = SKILL_DATA / "selfie-config.json"
DEFAULT_OUT_DIR = WORKSPACE / "shared" / "selfies"

SEED_FILE = Path(__file__).resolve().parent.parent / "seed" / "selfie-config.json"

SHOT_HINTS = {
    "close-up": "close-up, head and shoulders",
    "full-body": "full-body shot, whole figure in frame",
    "wide": "wide shot, figure small within the surroundings",
}


@dataclass
class CurrentState:
    clothing: str = ""
    mood: str = ""


def load_now() -> CurrentState:
    state = CurrentState()
    try:
        lines = (WORKSPACE / "NOW.md").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return state
    for line in lines:
        label, separator, value = line.partition(":")
        match = re.fullmatch(r"(Wearing|Mood)(?: \([^()]*\))?", label)
        if not separator or match is None:
            continue
        value = re.sub(r"\s*\(since\b[^()]*\)\s*$", "", value).strip()
        if match[1] == "Wearing":
            state.clothing = value
        else:
            state.mood = value
    return state


def load_seed() -> dict:
    """The shipped defaults are a file in seed/, so what the operator can read
    and edit is what the first run copies into skills-data."""
    return json.loads(SEED_FILE.read_text(encoding="utf-8"))


def _resolve_path_vars(value: str) -> str:
    return value.replace("${WORKSPACE}", str(WORKSPACE)).replace(
        "${SKILL_DATA}", str(SKILL_DATA),
    )


def load_config() -> dict:
    if not CONFIG_FILE.is_file():
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(
            json.dumps(load_seed(), indent=2) + "\n", encoding="utf-8",
        )
        print(f"copied seed/selfie-config.json to {CONFIG_FILE}", file=sys.stderr)
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return load_seed()
    refs = data.get("referenceImages", {})
    for key in refs:
        refs[key] = _resolve_path_vars(refs[key])
    return data


def sanitize_prompt(prompt: str) -> str:
    """Remove viewer-presence phrases that would put a second person in frame."""
    viewer_patterns = [
        r"you'?re?\s+watching[^.]*[.,]?\s*",
        r"you\s+watch(?:ing)?[^.]*[.,]?\s*",
        r"you\s+seeing[^.]*[.,]?\s*",
        r"you\s+look(?:ing)?[^.]*[.,]?\s*",
        r"you\s+on\s+the[^.]*[.,]?\s*",
        r"you\s+standing[^.]*[.,]?\s*",
        r"someone\s+watching[^.]*[.,]?\s*",
        r"watched\s+by[^.]*[.,]?\s*",
    ]
    result = prompt
    for pattern in viewer_patterns:
        result = re.sub(pattern, "", result, flags=re.IGNORECASE)
    return result.strip()


def extract_clothing_from_prompt(prompt: str) -> str | None:
    patterns = [
        r"wearing\s+([^,.]+)",
        r"in\s+(?:a|the)\s+([^,.]+(?:dress|shirt|jacket|sweater|top|jeans|pants|shorts|skirt|outfit)[^,.]*)",
        r"\b([^,.]*(?:dungarees|overalls|kimono|yukata|hoodie|cardigan|blazer)[^,.]*)",
    ]
    for pattern in patterns:
        match = re.search(pattern, prompt.lower())
        if match:
            return match.group(1).strip()
    return None


def build_prompt(
    config: dict,
    user_prompt: str,
    shot: str,
    expression: str,
    setting: str | None,
    clothing_override: str | None,
    style_override: str | None,
    current_clothing: str = "",
) -> str:
    appearance = config.get("appearance", {})

    face_anchor = appearance.get(
        "faceAnchor",
        load_seed()["appearance"]["faceAnchor"],
    )

    body_anchor = appearance.get("bodyAnchor", "")
    clothing = (clothing_override or "").strip() or extract_clothing_from_prompt(user_prompt) \
        or current_clothing or appearance.get("defaultClothing", "")

    clean_prompt = sanitize_prompt(user_prompt).rstrip(" .")
    settings = config.get("settings", {})
    if setting and setting in settings:
        clean_prompt = f"{clean_prompt}, {settings[setting]}"
    scene = f"{clean_prompt}, {expression}" if expression else clean_prompt

    parts = [face_anchor]
    if body_anchor:
        parts.append(body_anchor)
    if clothing:
        parts.append(clothing)
    parts.extend([scene, SHOT_HINTS[shot], "Only one person"])

    photo_style = style_override or config.get("photoStyle", "")
    if photo_style:
        parts.append(photo_style)

    return ". ".join(parts)


def resolve_reference_image(config: dict, shot: str) -> str | None:
    refs = config.get("referenceImages", {})
    if shot == "close-up":
        primary, fallback = refs.get("portrait", ""), refs.get("body", "")
    else:
        primary, fallback = refs.get("body", ""), refs.get("portrait", "")

    for candidate in [primary, fallback]:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[-\s]+", "-", text)
    return text[:50]


def generate_selfie(
    user_prompt: str,
    shot: str,
    mood: str | None,
    setting: str | None,
    clothing: str | None,
    style: str | None,
    output: str | None,
    no_now: bool = False,
) -> str | None:
    if not IMAGE_EDIT_CMD:
        print("error: IMAGE_EDIT_CMD not configured (see HUMAN.md)", file=sys.stderr)
        return None

    if output:
        out_path = Path(output)
        if not out_path.is_absolute():
            out_path = WORKSPACE / out_path
    else:
        tz = os.environ.get("TZ", "UTC")
        try:
            date_str = datetime.now(ZoneInfo(tz)).strftime("%Y-%m-%d-%H%M%S")
        except (KeyError, ValueError):
            date_str = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        mood_slug = slugify(mood or "")
        mood_part = f"{mood_slug}-" if mood_slug else ""
        out_path = DEFAULT_OUT_DIR / f"{date_str}-{mood_part}{slugify(user_prompt)}.png"
        stem = out_path.stem
        counter = 2
        while out_path.exists():
            out_path = DEFAULT_OUT_DIR / f"{stem}-{counter}.png"
            counter += 1
    try:
        out_path = out_path.resolve()
    except (OSError, ValueError) as e:
        print(f"error: cannot resolve output path: {e}", file=sys.stderr)
        return None
    if not out_path.is_relative_to(WORKSPACE):
        print("error: output path must be inside WORKSPACE", file=sys.stderr)
        return None

    config = load_config()
    ref_image = resolve_reference_image(config, shot)
    if not ref_image:
        print("error: no reference image found", file=sys.stderr)
        print("configure referenceImages in selfie-config.json", file=sys.stderr)
        return None

    current_state = CurrentState() if no_now else load_now()
    selected_mood = (mood or "").strip() or current_state.mood
    expression = (
        f"{selected_mood} expression" if selected_mood
        else config.get("appearance", {}).get("defaultExpression", "")
    )
    edit_prompt = build_prompt(
        config, user_prompt, shot, expression, setting, clothing, style,
        current_clothing=current_state.clothing,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = shlex.split(IMAGE_EDIT_CMD) + [
        "--input", ref_image,
        "--prompt", edit_prompt,
        "--output", str(out_path),
    ]

    print(f"generating selfie ({shot}, {expression or 'no expression'})", file=sys.stderr)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=180, cwd=str(WORKSPACE),
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"error: IMAGE_EDIT_CMD failed: {e}", file=sys.stderr)
        return None

    if result.returncode != 0:
        print(f"error: IMAGE_EDIT_CMD failed:\n{result.stderr}", file=sys.stderr)
        return None

    # The edit command may correct the extension; trust its MEDIA line if present
    media_prefix = os.environ.get("MEDIA_PREFIX", "MEDIA:")
    actual_path = str(out_path)
    for line in result.stdout.splitlines():
        stripped = line.strip()
        for prefix in (media_prefix, "MEDIA:"):
            if stripped.startswith(prefix):
                actual_path = stripped[len(prefix):].strip()
                break

    print(f"{media_prefix} {actual_path}")
    return actual_path


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Generate character selfie via reference image editing",
    )
    ap.add_argument("--prompt", required=True, help="Scene description")
    ap.add_argument("--shot", choices=list(SHOT_HINTS), default="close-up", help="Framing (default: close-up)")
    ap.add_argument("--mood", help="Expression in any words (default: NOW.md Mood, then appearance.defaultExpression)")
    ap.add_argument("--setting", help="Named setting from selfie-config.json")
    ap.add_argument("--clothing", help="Override clothing description")
    ap.add_argument("--style", help="Override photo style")
    ap.add_argument("--no-now", action="store_true", help="Ignore NOW.md clothing and mood")
    ap.add_argument("--output", "-o", help="Output path (default: shared/selfies/)")
    args = ap.parse_args()

    result = generate_selfie(
        user_prompt=args.prompt,
        shot=args.shot,
        mood=args.mood,
        setting=args.setting,
        clothing=args.clothing,
        style=args.style,
        output=args.output,
        no_now=args.no_now,
    )
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(main())
