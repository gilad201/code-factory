"""Print a version's CHANGELOG.md section as GitHub release notes: python3 .github/release_notes.py 0.2.1

The section's lines are unwrapped (the changelog wraps at 110 columns, a release page shouldn't), and its compare
link closes it. Exits 1 when the changelog has no section for that version, so a release can't go out without one.
"""

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"


def notes(text: str, version: str) -> str | None:
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(f"## [{version}]")), None)
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("## [") or re.match(r"^\[[^\]]+\]: https?://", line):
            break
        if line.startswith("  ") and body and body[-1].strip():
            body[-1] += " " + line.strip()  # a wrapped list item's next line
        elif line.strip() and body and body[-1].strip() and not line.startswith(("-", "#")) and not body[-1].startswith("#"):
            body[-1] += " " + line.strip()  # a wrapped paragraph's next line
        else:
            body.append(line.rstrip())
    out = "\n".join(body).strip()
    link = re.search(rf"^\[{re.escape(version)}\]: (\S+)$", text, re.MULTILINE)
    if link:
        out += f"\n\n**Full changelog:** {link.group(1)}"
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: release_notes.py VERSION", file=sys.stderr)
        return 2
    found = notes(CHANGELOG.read_text(), argv[1].removeprefix("v"))
    if not found:
        print(f"CHANGELOG.md has no section for {argv[1]}", file=sys.stderr)
        return 1
    print(found)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
