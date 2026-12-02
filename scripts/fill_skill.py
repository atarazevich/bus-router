#!/usr/bin/env python3
"""Print a template with each {ROUTER_...} filled from its setting (env, else app/private.json).

    python3 scripts/fill_skill.py [file]    (default: skills/router/SKILL.md; e.g. prompts/voice-claude.md)

Upload this output to voice Claude, never the file itself: python3 scripts/fill_skill.py > ~/Downloads/SKILL.md
A missing setting stops it with one line naming it.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.config import setting  # noqa: E402  (stdlib only)

SKILL = ROOT / "skills" / "router" / "SKILL.md"
DEFAULTS = {"ROUTER_OWNER": "the owner"}  # as the channel and the backend read it


def fill(text: str) -> str:
    return re.sub(r"\{(ROUTER_[A-Z_]+)\}", lambda m: setting(m.group(1), DEFAULTS.get(m.group(1))), text)


if __name__ == "__main__":
    try:
        print(fill((Path(sys.argv[1]) if len(sys.argv) > 1 else SKILL).read_text()), end="")
    except (OSError, RuntimeError) as e:
        sys.exit(f"fill_skill: {e}")
