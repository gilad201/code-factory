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

import json
import re
import string
import sys
from collections.abc import Callable
from pathlib import Path

from cfl import config, factory_md, paths, projects

MANAGED = ("project", "repos")  # the config.toml tables onboard owns


class Refused(RuntimeError):
    """Onboarding can't go on; the message says why."""


# Detection and the FACTORY.md scaffold ---------------------------------------------------------------


TEMPLATE = Path(__file__).parent / "factory_md_template.md"
NOT_FOUND = 'echo "no {name} command found: set checks.{name} in FACTORY.md"'
NOT_FOUND_ONE = 'echo "no test command found for {path}: set test_one in FACTORY.md"'


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _package_scripts(repo_dir: Path) -> dict:
    try:
        scripts = json.loads(_read(repo_dir / "package.json") or "{}").get("scripts") or {}
    except (ValueError, AttributeError):
        return {}
    return scripts if isinstance(scripts, dict) else {}


def _make_targets(repo_dir: Path) -> set[str]:
    return set(re.findall(r"^([A-Za-z][\w-]*):", _read(repo_dir / "Makefile"), re.MULTILINE))


def detect(repo_dir: Path) -> dict:
    """The setup, check and one-test commands the repo's files show, each only on evidence that it exists:
    {"stack", "setup": [...], "checks": {"test", "lint"[, "typecheck"]}, "test_one", "missing": [...]}.
    A check with no evidence only says so (and passes); with no test command the repo is untested_paths."""
    has = lambda name: (repo_dir / name).exists()
    setup: list[str] = []
    checks: dict[str, str | None] = {"test": None, "lint": None}
    test_one = None
    if has("package.json"):
        manager = ("pnpm" if has("pnpm-lock.yaml") else "yarn" if has("yarn.lock")
                   else "bun" if has("bun.lockb") or has("bun.lock") else "npm")
        stack = manager
        setup = [{"pnpm": "pnpm install --frozen-lockfile", "yarn": "yarn install --frozen-lockfile",
                  "bun": "bun install --frozen-lockfile",
                  "npm": "npm ci" if has("package-lock.json") else "npm install"}[manager]]
        run = {"npm": "npm run", "pnpm": "pnpm", "yarn": "yarn", "bun": "bun run"}[manager]
        scripts = _package_scripts(repo_dir)
        if "test" in scripts and "no test specified" not in str(scripts["test"]):
            checks["test"], test_one = f"{run} test", f"{run} test -- {{path}}"
        if "lint" in scripts:
            checks["lint"] = f"{run} lint"
        for name in ("typecheck", "type-check", "tsc"):
            if name in scripts:
                checks["typecheck"] = f"{run} {name}"
                break
    elif has("uv.lock") or has("pyproject.toml") or has("requirements.txt"):
        project = _read(repo_dir / "pyproject.toml") + _read(repo_dir / "requirements.txt") + _read(repo_dir / "requirements-dev.txt")
        if has("uv.lock") or has("pyproject.toml"):
            stack, setup, run = "python (uv)", ["uv sync"], "uv run"
        else:
            stack, setup, run = "python (pip)", ["uv venv -q", "uv pip install -q -r requirements.txt"], "uv run --no-project"
        if "pytest" in project or has("tests") or has("test"):
            checks["test"], test_one = f"{run} pytest -q", f"{run} pytest -q {{path}}"
        if "ruff" in project:
            checks["lint"] = f"{run} ruff check {{changed:*.py}}"
        if "mypy" in project:
            checks["typecheck"] = f"{run} mypy ."
    elif has("go.mod"):
        stack, setup = "go", ["go mod download"]
        checks = {"test": "go test ./...", "lint": "go vet ./..."}
        test_one = "go test ./$(dirname {path})"
    elif has("Cargo.toml"):
        stack, setup = "rust", ["cargo fetch"]
        checks = {"test": "cargo test", "lint": "cargo clippy -- -D warnings"}
        test_one = "cargo test --test $(basename {path} .rs)"
    elif has("Gemfile"):
        gems = _read(repo_dir / "Gemfile")
        stack, setup = "ruby", ["bundle install"]
        if has("spec"):
            checks["test"], test_one = "bundle exec rspec", "bundle exec rspec {path}"
        elif has("test") and "rake" in gems:
            checks["test"], test_one = "bundle exec rake test", "bundle exec ruby -Itest {path}"
        if "rubocop" in gems:
            checks["lint"] = "bundle exec rubocop"
    else:
        stack = "unknown"
    if has("Makefile"):  # a Makefile's own targets win where nothing else was found
        targets = _make_targets(repo_dir)
        stack = stack if stack != "unknown" else "make"
        if checks.get("test") is None and "test" in targets:
            checks["test"] = "make test"
        if checks.get("lint") is None and "lint" in targets:
            checks["lint"] = "make lint"
    missing = [name for name, command in checks.items() if command is None]
    return {
        "stack": stack,
        "setup": setup,
        "checks": {name: command or NOT_FOUND.format(name=name) for name, command in checks.items()},
        "test_one": test_one or NOT_FOUND_ONE,
        "missing": missing,
    }


def scaffold(repo_dir: Path, base_branch: str = "main") -> str:
    """A FACTORY.md from code-factory's template (factory_md_template.md): its safe defaults and working
    rules, with the commands detect() found. Valid and usable as written; the repo makes it its own."""
    found = detect(repo_dir)
    q = lambda text: '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    setup = "\n".join(f"  - {q(command)}" for command in found["setup"]) or "  # nothing found to install"
    checks = "\n".join(
        f"  {name}: {q(command)}" + ("   # not found in the repo: set it" if name in found["missing"] else "")
        for name, command in found["checks"].items()
    )
    untested = ""
    if "test" in found["missing"]:
        untested = ('untested_paths:             # no test command found: a person checks each change in the running app\n'
                    '  - "**"                   # (remove this once checks.test and test_one are set)\n')
    text = string.Template(TEMPLATE.read_text()).safe_substitute(
        stack=found["stack"], base_branch=base_branch, setup=setup, checks=checks,
        test_one=q(found["test_one"]), untested=untested,
    )
    if not found["setup"]:
        text = text.replace("setup:                      # run once", "setup: []                   # run once", 1)
    return text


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
    out("next: `cfl doctor --repo <checkout>` for each repo, and the onboard-repo skill (cfl skills) to make a scaffolded FACTORY.md the repo's own")
    return 0


def interactive_ask() -> Callable[[str], str] | None:
    return input if sys.stdin.isatty() else None
