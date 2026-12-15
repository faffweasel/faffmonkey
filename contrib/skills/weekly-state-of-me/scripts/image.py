"""Generate an optional visual journal image using the operator's command."""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

from generate import CONFIG_FILE, SKILL_DATA, WORKSPACE, _now, image_settings

SEED_FILE = Path(__file__).resolve().parent.parent / "seed" / CONFIG_FILE.name


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--prompt", required=True)
    args = parser.parse_args()

    try:
        SKILL_DATA.mkdir(parents=True, exist_ok=True)
        try:
            with CONFIG_FILE.open("x", encoding="utf-8") as stream:
                stream.write(SEED_FILE.read_text(encoding="utf-8"))
        except FileExistsError:
            pass
        journal_images, image_cmd = image_settings()
        if not journal_images:
            print(f"Visual journal skipped: journalImages is off in {CONFIG_FILE}")
            return 0

        if not image_cmd:
            print("Visual journal skipped: IMAGE_GEN_CMD not set")
            return 0

        today = _now().strftime("%Y-%m-%d")
        output = WORKSPACE / "memory" / "state-of-me" / "images" / f"{today}.png"
        output.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            shlex.split(image_cmd) + ["--prompt", args.prompt, "--output", str(output)],
            cwd=str(WORKSPACE), capture_output=True, text=True, timeout=180,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        print(f"Visual journal failed: {exc}", file=sys.stderr)
        return 1

    if result.returncode != 0:
        print(
            f"Visual journal failed: image command exited {result.returncode}",
            file=sys.stderr,
        )
        reason = result.stderr.strip() or result.stdout.strip()
        if reason:
            print(reason, file=sys.stderr)
        return 1

    media_prefix = os.environ.get("MEDIA_PREFIX", "MEDIA:")
    for line in reversed(result.stdout.splitlines()):
        stripped = line.strip()
        for prefix in (media_prefix, "MEDIA:"):
            if stripped.startswith(prefix):
                print(f"{media_prefix} {stripped[len(prefix):].strip()}")
                return 0
    print(f"{media_prefix} {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
