"""The Claude Code skills that ship with cfl (src/cfl/skills/<name>/SKILL.md), in the package so an install
from PyPI has them too:

- pr-review: the review the factory runs headless (instructions.pr_review_skill), for a person too;
- use-code-factory: your Claude operates the factory through its MCP;
- onboard-repo: your Claude writes or finishes a repo's docs/code-factory/FACTORY.md.

`cfl skills` links each into your Claude's skills folder (~/.claude/skills, or CLAUDE_CONFIG_DIR's), so
an upgrade of cfl updates them. A skill of that name that is already there and isn't this link is left
as it is. In the code-factory repo, .claude/skills/<name> links here, so there is one copy.
"""

import json
import os
from pathlib import Path

SHIPPED = Path(__file__).parent / "skills"
NAMES = ("use-code-factory", "pr-review", "onboard-repo")


def source(name: str) -> Path:
    return SHIPPED / name


def folder() -> Path:
    """Your Claude's skills folder."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "skills"


def mcp_connected() -> bool:
    """Whether your Claude has the cfl MCP at user scope (claude mcp add --scope user cfl -- cfl mcp)."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    config = Path(base) / ".claude.json" if base else Path.home() / ".claude.json"
    try:
        return "cfl" in json.loads(config.read_text()).get("mcpServers", {})
    except (OSError, ValueError, AttributeError):
        return False


def state(name: str) -> str:
    """linked (to this cfl's copy), missing, broken (a link to nowhere), or other (yours, left alone)."""
    place = folder() / name
    if place.is_symlink():
        if not place.exists():
            return "broken"
        return "linked" if place.resolve() == source(name).resolve() else "other"
    return "other" if place.exists() else "missing"


def install(out=print) -> int:
    """Link each skill that is missing, or whose link is broken; say what each one is. How many it linked."""
    folder().mkdir(parents=True, exist_ok=True)
    made = 0
    for name in NAMES:
        place, now = folder() / name, state(name)
        if now in ("missing", "broken"):
            if now == "broken":
                place.unlink()
            place.symlink_to(source(name), target_is_directory=True)
            made += 1
            out(f"  {name}: linked {place} -> {source(name)}")
        elif now == "linked":
            out(f"  {name}: already linked")
        else:
            out(f"  {name}: {place} is yours, left as it is (remove it and run cfl skills again to use cfl's)")
    return made
