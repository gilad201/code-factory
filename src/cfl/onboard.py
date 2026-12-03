"""onboard: tell the factory which project it works on and which repos it may touch.

`cfl onboard` writes the [project] and [repos] sections of ~/.code-factory/config.toml (leaving every other
line of the file as it was):

- `repos.root`: the folder that holds the project's checkouts, side by side;
- `repos.allow`: the repos (owner/name, from each checkout's `origin`) the factory may plan in, develop in
  and open PRs in. Every other checkout under the root is invisible to it;
- `project.name` / `project.about`: one line on what the project is, for classify's routing;
- `project.guide`: the project-level CLAUDE.md, when it isn't `<root>/CLAUDE.md` (a root shared with
  other projects keeps it inside one of the repos).

Then, for each allowed repo, it reports whether `docs/code-factory/FACTORY.md` exists and is valid. A repo
without one is plan-only until it has one: `--scaffold` writes a starting FACTORY.md with the commands it
can detect (pnpm, npm, uv, go, cargo), and the `onboard-repo` skill (.claude/skills/onboard-repo) has
Claude finish it by reading the repo. A scaffolded file is never committed here: you review and commit it.
"""

import re
import sys
from collections.abc import Callable
from pathlib import Path

from cfl import config, factory_md, paths, projects

MANAGED = ("project", "repos")  # the config.toml tables onboard owns
TODO = 'exit 1  # TODO: fill in'


class Refused(RuntimeError):
    """Onboarding can't go on; the message says why."""


# Detection and the FACTORY.md scaffold ---------------------------------------------------------------


def detect(repo_dir: Path) -> dict[str, str]:
    """The setup, test, lint and one-test commands this repo's files point to; TODO where nothing does."""
    has = lambda name: (repo_dir / name).exists()
    if has("pnpm-lock.yaml"):
        return {
            "stack": "pnpm",
            "setup": "pnpm install --frozen-lockfile",
            "test": "pnpm test",
            "lint": "pnpm lint",
            "test_one": "pnpm test -- {path}",
        }
    if has("package-lock.json") or has("package.json"):
        return {
            "stack": "npm",
            "setup": "npm ci" if has("package-lock.json") else "npm install",
            "test": "npm test",
            "lint": "npm run lint",
            "test_one": "npm test -- {path}",
        }
    if has("uv.lock") or has("pyproject.toml"):
        return {
            "stack": "python (uv)",
            "setup": "uv sync",
            "test": "uv run pytest -q",
            "lint": "uv run ruff check {changed:*.py}",
            "test_one": "uv run pytest -q {path}",
        }
    if has("go.mod"):
        return {
            "stack": "go",
            "setup": "go mod download",
            "test": "go test ./...",
            "lint": "go vet ./...",
            "test_one": "go test ./$(dirname {path})",
        }
    if has("Cargo.toml"):
        return {
            "stack": "rust",
            "setup": "cargo fetch",
            "test": "cargo test",
            "lint": "cargo clippy -- -D warnings",
            "test_one": "cargo test --test $(basename {path} .rs)",
        }
    return {"stack": "unknown", "setup": TODO, "test": TODO, "lint": TODO, "test_one": f"{TODO} {{path}}"}


def scaffold(repo_dir: Path, base_branch: str = "main") -> str:
    """A starting FACTORY.md: valid as written (so the factory can run), with every guess marked to check."""
    found = detect(repo_dir)
    q = lambda text: '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"""---
version: 1
modes: [local]
base_branch: {base_branch}

# Written by `cfl onboard --scaffold` from what the repo looks like ({found["stack"]}). Check every
# command by running it in a fresh clone, then let the `onboard-repo` skill fill in the rest.
setup:
  - {q(found["setup"])}

checks:
  test: {q(found["test"])}
  lint: {q(found["lint"])}
test_one: {q(found["test_one"])}

acceptance: >-
  A change adds or changes a test that fails on the base commit and passes after it.

forbidden_paths:            # never edited by the factory
  - .github/**
  - "**/*.lock"
  - "**/pnpm-lock.yaml"
  - "**/package-lock.json"

decision_paths: []          # a change here always goes to a person first (migrations, auth, pricing...)

limits:
  new_dependencies: false
  max_files: 20
  max_changed_lines: 600
---

# Working in this repo

TODO: what an agent can't learn from CLAUDE.md — where the risky parts are, what a good change looks
like here, and what reviewers here reject. Link CLAUDE.md instead of repeating it.
"""


# The settings ----------------------------------------------------------------------------------------


def toml_str(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def settings_block(name: str, about: str, root: str, allow: list[str], guide: str = "", project: str | None = None) -> str:
    repos = ", ".join(toml_str(r) for r in allow)
    if project is not None:  # one [projects.<id>] table holds it all (projects.py)
        return (
            f"[projects.{project}]\n"
            f"name = {toml_str(name)}\n"
            f"about = {toml_str(about)}\n"
            + (f"guide = {toml_str(guide)}\n" if guide else "")
            + f"root = {toml_str(root)}\n"
            f"allow = [{repos}]\n"
        )
    return (
        "[project]\n"
        f"name = {toml_str(name)}\n"
        f"about = {toml_str(about)}\n"
        + (f"guide = {toml_str(guide)}\n" if guide else "")
        + 
        "\n"
        "[repos]\n"
        f"root = {toml_str(root)}\n"
        f"allow = [{repos}]\n"
    )


def merge_settings(existing: str, block: str, managed=MANAGED) -> str:
    """The file with its `managed` tables ([project] and [repos], or one [projects.<id>]) replaced by
    `block`, appended at the end; every other line kept as it was."""
    kept, skipping = [], False
    for line in existing.splitlines():
        header = re.match(r"\s*\[([^\[\]]+)\]\s*(#.*)?$", line)
        if header:
            skipping = header.group(1).strip() in managed
        if not skipping:
            kept.append(line)
    text = "\n".join(kept).rstrip()
    return f"{text}\n\n{block}" if text else block


def home_short(path) -> str:
    return str(path).replace(str(Path.home()), "~", 1) if path else ""


def write_settings(
    name: str, about: str, root: Path, allow: list[str], guide: str = "", path: Path | None = None,
    project: str | None = None,
) -> Path:
    path = path or config.file_path()
    block = settings_block(name, about, home_short(root), allow, home_short(guide), project)
    managed = (f"projects.{project}",) if project is not None else MANAGED
    text = merge_settings(path.read_text() if path.is_file() else "", block, managed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    config.load_file(path)  # what was written must load: a broken file is an error now, not on the next tick
    return path


# The command -----------------------------------------------------------------------------------------


def factory_md_state(repo_dir: Path) -> str:
    """What the factory will follow: the FACTORY.md on origin/main as of the last fetch (a task's worktree is
    cut from a fresh fetch of it), and whether the checkout has one that isn't there yet."""
    try:
        published = factory_md.load_published(repo_dir, fetch=False)  # as of the last fetch: no network here
    except factory_md.Invalid as error:
        return f"FACTORY.md on origin/main is invalid: {error}"
    if published is not None:
        return "FACTORY.md ok (origin/main)"
    if (repo_dir / factory_md.RELATIVE).is_file():
        return "FACTORY.md in your checkout but not on origin/main yet: plan only until it is merged"
    return "no FACTORY.md: plan only, never a PR"


def choose(
    found: dict[str, Path],
    wanted: list[str] | None,
    ask: Callable[[str], str] | None,
    current: list[str] | None = None,
) -> list[str]:
    """The repos to allow: the ones named (owner/name, name or path), else the person's pick, else the
    current repos.allow (those still checked out), else every checkout."""
    kept = sorted(r for r in current or [] if r in found)
    if wanted:
        chosen = []
        for text in wanted:
            repo = paths.resolve_repo(text, found)
            if repo is None:
                raise Refused(f"{text!r} isn't a checkout under the root; found: {', '.join(found) or 'none'}")
            chosen.append(repo)
        return sorted(set(chosen))
    if ask is None:
        return kept or sorted(found)
    names = sorted(found)
    for i, repo in enumerate(names, 1):
        mark = "*" if repo in kept else " "
        print(f" {mark}{i:>2}. {repo}  ({found[repo]})")
    default = "the * ones" if kept else "all"
    picked = ask(f"Which repos may the factory work on? Numbers, comma-separated, or 'all' [{default}]: ").strip()
    if picked.lower() == "all" or (not picked and not kept):
        return names
    if not picked:
        return kept
    try:
        return sorted({names[int(part) - 1] for part in picked.replace(" ", "").split(",") if part})
    except (ValueError, IndexError):
        raise Refused(f"expected numbers from 1 to {len(names)}, or 'all'; got {picked!r}") from None


def run(
    root: str | None,
    name: str | None,
    about: str | None,
    repos: list[str] | None,
    scaffold_missing: bool,
    dry_run: bool,
    ask: Callable[[str], str] | None = None,
    out=print,
    guide: str | None = None,
    project: str | None = None,
) -> int:
    """Interactive when `ask` is given (a terminal); otherwise every value comes from the flags or defaults.
    With `project`, it writes that [projects.<id>] table (projects.py) and leaves every other one as it is."""
    if project is not None and not config.PROJECT_ID.fullmatch(project):
        raise Refused(f"--project {project!r}: a project id is a short lowercase word (a-z, 0-9, _ and -)")
    if project is not None:
        file = config.load_file()
        mine = {f: file.get(f"projects.{project}.{f}") for f in ("name", "about", "guide", "root", "allow")}
        current = {"project.name": mine["name"], "project.about": mine["about"], "project.guide": mine["guide"],
                   "repos.root": mine["root"], "repos.allow": mine["allow"] or []}
    else:
        current = {key: config.get(key) for key in ("project.name", "project.about", "project.guide", "repos.root", "repos.allow")}

    def value(given, key, prompt):
        if given is not None:
            return given
        if ask is None:
            return str(current[key] or "")
        typed = ask(f"{prompt} [{current[key] or ''}]: ").strip()
        return typed or str(current[key] or "")

    root_path = Path(value(root, "repos.root", "Folder that holds the project's checkouts")).expanduser().resolve()
    if not root_path.is_dir():
        raise Refused(f"{root_path} isn't a folder")
    found = paths.all_checkouts(root_path)
    if not found:
        raise Refused(f"no git checkouts directly under {root_path}: clone the project's repos there first")
    out(f"Checkouts under {root_path}:")
    allow = choose(found, repos, ask, list(current["repos.allow"] or []))
    name = value(name, "project.name", "Project name")
    about = value(about, "project.about", "One line on what the project is")
    guide = guide if guide is not None else str(current["project.guide"] or "")
    if guide and not Path(guide).expanduser().is_file():
        raise Refused(f"--guide {guide}: no such file")

    out("")
    for repo in allow:
        repo_dir = found[repo]
        state = factory_md_state(repo_dir)
        if scaffold_missing and state.startswith("no FACTORY.md"):
            target = repo_dir / factory_md.RELATIVE
            if dry_run:
                state = f"would write {factory_md.RELATIVE} ({detect(repo_dir)['stack']})"
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(scaffold(repo_dir))
                state = f"wrote {factory_md.RELATIVE} ({detect(repo_dir)['stack']}): review it, then commit it"
        out(f"  {repo}: {state}")

    block = settings_block(name, about, home_short(root_path), allow, home_short(guide), project)
    if dry_run:
        out(f"\ndry run: would write to {config.file_path()}:\n\n{block}")
        return 0
    path = write_settings(name, about, root_path, allow, guide, project=project)
    if project is not None:
        try:
            if problems := projects.validate():
                out(f"\nwarning: {'; '.join(problems)}")
        except config.Invalid as error:
            out(f"\nwarning: {error}")
    out(f"\nwrote [{f'projects.{project}' if project else 'project] and [repos'}] to {path}")
    out("next: `cfl doctor --repo <checkout>` for each repo, and the onboard-repo skill for any FACTORY.md marked TODO")
    return 0


def interactive_ask() -> Callable[[str], str] | None:
    return input if sys.stdin.isatty() else None
