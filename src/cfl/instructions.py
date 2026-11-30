"""A step's instructions (develop.md, "Step instructions: four levels"), first found wins.

Levels 3 and 4 so far: the repo's `docs/code-factory/<step>.md`, then code-factory's own
`prompts/<step>.md`. Levels 1 and 2 (a prompt in the task, a repo file the task points to) come with
the task block. A step that spans repos (plan) gets the generic instructions plus each repo's own,
labelled, since each repo's file is about that repo.

After the instructions, for every repo: its shared guide when its root CLAUDE.md is a developer's own,
and every developer's learned file, `docs/code-factory/<name>.<developer>.md` (written by `cfl learn`),
so each developer's knowledge reaches the plan, develop and review runs.

A developer's local override (factory_md.override_dir: their own FACTORY.md and optional CLAUDE.md for a repo,
never in a worktree) is handed to the run the same way: its CLAUDE.md in place of the shared guide, and its
FACTORY.md as a labelled section.
"""

from pathlib import Path

from cfl import factory_md

GENERIC = Path(__file__).parent / "prompts"
SKILL = Path(".claude/skills/pr-review/SKILL.md")


class SkillMissing(RuntimeError):
    """The shared pr-review skill can't be found."""


def pr_review_skill() -> str:
    """The pr-review skill, one source for a person and the factory: from the code-factory checkout cfl
    runs from (installed editable: `uv tool install --editable .`)."""
    beside = Path(__file__).resolve().parents[2] / SKILL
    if beside.is_file():
        return beside.read_text()
    raise SkillMissing(f"no {SKILL} beside cfl: install cfl editable from a code-factory checkout")


EXTRA = {"review": pr_review_skill}


GUIDE = Path("docs/code-factory/CLAUDE.md")


def resolve(step: str, repo_dirs: dict[str, Path]) -> tuple[str, list[str]]:
    """The instructions text and where each part came from, then each repo's guide when its root
    CLAUDE.md isn't in git (see repo_guides), then every developer's learned file of each repo, with
    or without a root CLAUDE.md: Claude Code loads that one, never these."""
    text, sources = _instructions(step, repo_dirs)
    for repo, path in sorted(repo_dirs.items()):
        if (guide := _guide(repo, path)) is not None:
            guide_text, header, source = guide
            text += f"\n\n{header}\n\n{guide_text}"
            sources.append(source)
    for repo, path in sorted(repo_dirs.items()):
        if (override := factory_md.override_dir(path)) is not None:
            text += (
                f"\n\n## {repo}'s docs/code-factory/FACTORY.md (a local override, {override}/FACTORY.md: it wins over"
                f" the repo's own; it is not in the worktree, never add it)\n\n{(override / 'FACTORY.md').read_text()}"
            )
            sources.append(f"local:{override}/FACTORY.md")
    for repo, path in sorted(repo_dirs.items()):
        name = repo.split("/", 1)[1]
        for file, learned_text in learned(repo, path):
            developer = file.removeprefix(f"{name}.").removesuffix(".md")
            where = GUIDE.parent / file
            text += f"\n\n## What {developer} learned in {repo} ({where})\n\n{learned_text}"
            sources.append(f"{repo}:{where}")
    return text, sources


def learned(repo: str, repo_dir: Path) -> list[tuple[str, str]]:
    """(file name, text) of each developer's learned file, `docs/code-factory/<name>.<developer>.md`,
    sorted. The index `<name>.md` and the step files don't match."""
    name = repo.split("/", 1)[1]
    return [(p.name, p.read_text()) for p in sorted((repo_dir / GUIDE.parent).glob(f"{name}.*.md"))]


def repo_guide(repo_dir: Path) -> str | None:
    """A repo's guide when Claude won't load one by itself: the root CLAUDE.md wins (Claude Code loads
    it); a repo that keeps the root one personal (gitignored, so not in a worktree of main) keeps the
    shared guide at docs/code-factory/CLAUDE.md, and the factory hands that to the run instead. The
    developer's override CLAUDE.md, when there is one, stands in for the shared guide."""
    guide = _guide(repo_dir.name, repo_dir)
    return guide[0] if guide else None


def _guide(repo: str, repo_dir: Path) -> tuple[str, str, str] | None:
    """(text, header, source) of the guide to hand the run, or None (see repo_guide)."""
    if (repo_dir / "CLAUDE.md").is_file():
        return None
    if (override := factory_md.override_dir(repo_dir)) is not None and (override / "CLAUDE.md").is_file():
        header = f"## {repo}'s CLAUDE.md (a local override, {override}/CLAUDE.md: not in the worktree, never add it)"
        return (override / "CLAUDE.md").read_text(), header, f"local:{override}/CLAUDE.md"
    shared = repo_dir / GUIDE
    if not shared.is_file():
        return None
    header = f"## {repo}'s CLAUDE.md (from {GUIDE}: its root CLAUDE.md is each developer's own)"
    return shared.read_text(), header, f"{repo}:{GUIDE}"


def _instructions(step: str, repo_dirs: dict[str, Path]) -> tuple[str, list[str]]:
    own = {repo: path / "docs/code-factory" / f"{step}.md" for repo, path in repo_dirs.items()}
    own = {repo: path for repo, path in own.items() if path.is_file()}
    if len(repo_dirs) == 1 and own:
        ((repo, path),) = own.items()
        return path.read_text(), [f"{repo}:docs/code-factory/{step}.md"]
    text = (GENERIC / f"{step}.md").read_text()
    sources = [f"code-factory:prompts/{step}.md"]
    if step in EXTRA:
        text += EXTRA[step]()
        sources.append(f"code-factory:{SKILL}")
    for repo, path in sorted(own.items()):
        text += f"\n\n## Instructions from {repo} for its unit\n\n{path.read_text()}"
        sources.append(f"{repo}:docs/code-factory/{step}.md")
    return text, sources
