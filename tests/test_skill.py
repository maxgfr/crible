"""The agent skill (skills/crible-cli/SKILL.md): short, and true to the CLI."""

from __future__ import annotations

import re
from pathlib import Path

from crible.cli import app

SKILL = (Path(__file__).parents[1] / "skills" / "crible-cli" / "SKILL.md").read_text(encoding="utf-8")


def test_skill_stays_short():
    """An agent reads the whole file before its first screen: options belong
    in --help and formulas in docs/INDICATORS.md."""
    assert len(SKILL.encode("utf-8")) <= 9216
    description = re.search(r"^description: (.*)$", SKILL, re.MULTILINE)
    assert description and len(description.group(1)) <= 500


def test_skill_names_real_commands():
    known = {c.name or c.callback.__name__ for c in app.registered_commands}
    named = set(re.findall(r"\bcrible (?:--data-dir \S+ )?([a-z][a-z-]+)", "\n".join(_code(SKILL))))
    assert named, "no command found: the pattern no longer reads the skill"
    assert named <= known


def _code(text: str) -> list[str]:
    """The fenced blocks and the inline code of a Markdown text."""
    blocks = re.findall(r"^```bash\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
    rest = re.sub(r"^```bash\n.*?^```", "", text, flags=re.MULTILINE | re.DOTALL)
    return blocks + re.findall(r"`([^`\n]+)`", rest)
