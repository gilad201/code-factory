"""Read and validate a repo's docs/code-factory/FACTORY.md (format: docs/factory-md.md), or the developer's
own override of it (~/.code-factory/overrides/<repo folder>/FACTORY.md: local mode only, see overrides.py)."""

import fnmatch
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from cfl import config, paths

RELATIVE = Path("docs/code-factory/FACTORY.md")
OVERRIDES = "overrides"
# While an override is on, the repo's own docs/code-factory/ is not what the factory follows, and a run
# must never write the override (or anything else there) into the repo.
OVERRIDE_FORBIDDEN = ("docs/code-factory/**",)
MODES = frozenset({"local", "cloud"})
TOP_KEYS = frozenset({
    "version",
    "modes",
    "base_branch",
    "requires",
    "setup",
    "checks",
    "test_one",
    "acceptance",
    "forbidden_paths",
    "decision_paths",
    "limits",
    "blocked_skills",
    "blocked_agents",
    "context_repos",
    "shared_paths",
    "untested_paths",
})
REQUIRED = ("version", "setup", "checks", "test_one", "acceptance", "forbidden_paths", "decision_paths")
CHECK_KEYS = frozenset({"test", "lint", "typecheck"})
LIMIT_KEYS = frozenset({"new_dependencies", "max_files", "max_changed_lines"})


class Invalid(ValueError):
    """The file breaks the spec; the message says where."""


@dataclass(frozen=True)
class FactoryMd:
    setup: list[str]
    checks: dict[str, str]
    test_one: str
    acceptance: str
    forbidden_paths: list[str]
    decision_paths: list[str]
    modes: frozenset[str] = frozenset({"local"})
    base_branch: str = "main"
    requires: list[str] = field(default_factory=list)
    limits: dict = field(default_factory=dict)
    blocked_skills: list[str] = field(default_factory=list)
    blocked_agents: list[str] = field(default_factory=list)
    context_repos: list[str] = field(default_factory=list)
    shared_paths: list[str] = field(default_factory=list)
    untested_paths: list[str] = field(default_factory=list)
    body: str = ""


def normalise(path: str) -> str:
    """A repo-relative path as git writes it: no surrounding space, no `./`, no leading `/`."""
    return path.strip().removeprefix("./").lstrip("/")


def matches(path: str, globs) -> bool:
    """Whether the path matches any glob; a `**/x` glob also matches at the top level (`x`)."""
    path = normalise(path)
    return any(
        fnmatch.fnmatch(path, g) or (g.startswith("**/") and fnmatch.fnmatch(path, g[3:])) for g in globs
    )


def override_settings() -> tuple[Path, dict[str, Path]]:
    """(the overrides root, each repo's own folder), from config.toml only: the file, not the runtime
    settings, and no conn, because every step reads FACTORY.md."""
    file = config.load_file()
    root = Path(file["overrides.dir"]).expanduser() if file.get("overrides.dir") else paths.home() / OVERRIDES
    prefix = "overrides.repos."
    repos = {k.removeprefix(prefix): Path(str(v)).expanduser() for k, v in file.items() if k.startswith(prefix)}
    return root, repos


def override_folder(name: str) -> Path:
    """Where a repo's override lives, on or off: its own folder when overrides.repos.<name> is set (and
    then <root>/<name> is never read for it), else <root>/<name>."""
    root, repos = override_settings()
    return repos.get(name, root / name)


def off_path(folder: Path) -> Path:
    """Where `cfl override off` moves a folder: beside it, with `.off` added."""
    return folder.with_name(folder.name + ".off")


def override_dir(repo: Path) -> Path | None:
    """The developer's own override folder for the repo, when it is on: the developer's FACTORY.md for
    a repo (with an optional CLAUDE.md beside it) that wins over the repo's own.
    - It is matched by the repo's folder name: a unit worktree, the plan's read/ folder and the checkout
      all carry it (workspace.py).
    - It is found under overrides.dir, or at overrides.repos.<name>.
    - Local mode only, and never copied into a worktree or committed.
    - `cfl override off <repo>` renames the folder to `<folder>.off` in place, which never matches.
    - While it is on, docs/code-factory/** is forbidden in the repo whatever it lists (OVERRIDE_FORBIDDEN)."""
    folder = override_folder(repo.name)
    return folder if (folder / "FACTORY.md").is_file() else None


def load(repo: Path) -> FactoryMd | None:
    """The developer's override FACTORY.md for the repo when there is one (with docs/code-factory/** added
    to its forbidden_paths, OVERRIDE_FORBIDDEN), else the repo's own as written, or None when it has none
    (plan only, never a PR)."""
    if (override := override_dir(repo)) is not None:
        return _from_override(override)
    path = repo / RELATIVE
    if not path.is_file():
        return None
    return parse(path.read_text())


def _from_override(folder: Path) -> FactoryMd:
    """The override's FACTORY.md, with OVERRIDE_FORBIDDEN after its own forbidden_paths unless listed."""
    spec = parse((folder / "FACTORY.md").read_text())
    extra = [g for g in OVERRIDE_FORBIDDEN if g not in spec.forbidden_paths]
    return replace(spec, forbidden_paths=[*spec.forbidden_paths, *extra])


def load_published(repo: Path, ref: str = "origin/main", fetch: bool = True) -> FactoryMd | None:
    """The FACTORY.md on the base branch, not in the developer's checkout (which may be on any branch,
    or behind): that is the one a worktree for the task is cut from. The developer's override wins."""
    if fetch:
        subprocess.run(
            ["git", "-C", str(repo), "fetch", "--quiet", "origin"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    if (override := override_dir(repo)) is not None:
        return _from_override(override)
    shown = subprocess.run(
        ["git", "-C", str(repo), "show", f"{ref}:{RELATIVE}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return parse(shown.stdout) if shown.returncode == 0 else None


def parse(text: str) -> FactoryMd:
    front, body = _split(text)
    data = yaml.safe_load(front)
    if not isinstance(data, dict):
        raise Invalid("the frontmatter is not a mapping")
    _keys("frontmatter", data, TOP_KEYS, REQUIRED)
    if data["version"] != 1:
        raise Invalid(f"version: expected 1, got {data['version']!r}")
    checks = data["checks"]
    if not isinstance(checks, dict):
        raise Invalid("checks: expected a mapping")
    _keys("checks", checks, CHECK_KEYS, ("test", "lint"))
    limits = data.get("limits") or {}
    _keys("limits", limits, LIMIT_KEYS, ())
    modes = frozenset(data.get("modes") or ["local"])
    if unknown := modes - MODES:
        raise Invalid(f"modes: unknown {sorted(unknown)}; expected local and/or cloud")
    if "{path}" not in data["test_one"]:
        raise Invalid("test_one: must contain {path}")
    return FactoryMd(
        setup=_strings("setup", data["setup"]),
        checks={k: str(v) for k, v in checks.items()},
        test_one=str(data["test_one"]),
        acceptance=str(data["acceptance"]).strip(),
        forbidden_paths=_strings("forbidden_paths", data["forbidden_paths"]),
        decision_paths=_strings("decision_paths", data["decision_paths"]),
        modes=modes,
        base_branch=str(data.get("base_branch") or "main"),
        requires=_strings("requires", data.get("requires") or []),
        limits=dict(limits),
        blocked_skills=_strings("blocked_skills", data.get("blocked_skills") or []),
        blocked_agents=_strings("blocked_agents", data.get("blocked_agents") or []),
        context_repos=_strings("context_repos", data.get("context_repos") or []),
        shared_paths=_strings("shared_paths", data.get("shared_paths") or []),
        untested_paths=_strings("untested_paths", data.get("untested_paths") or []),
        body=body.strip(),
    )


def _split(text: str) -> tuple[str, str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise Invalid("no YAML frontmatter: the file must start with ---")
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1 :])
    raise Invalid("the frontmatter has no closing ---")


def _keys(where: str, data: dict, allowed: frozenset[str], required) -> None:
    if not isinstance(data, dict):
        raise Invalid(f"{where}: expected a mapping")
    if unknown := set(data) - allowed:
        raise Invalid(f"{where}: unknown key(s) {sorted(unknown)} (a typo must not drop a rule)")
    if missing := [k for k in required if k not in data]:
        raise Invalid(f"{where}: missing {missing}")


def _strings(where: str, value) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Invalid(f"{where}: expected a list of strings")
    return list(value)
