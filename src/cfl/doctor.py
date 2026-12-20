"""`cfl doctor`: what this machine (and, with --repo, a repo) needs before the factory can work."""

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cfl import config, db, factory_md, overrides, paths

MIN_FREE_GB = 5


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True


Runner = Callable[[str], subprocess.CompletedProcess]


def shell(command: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=60, check=False
    )


def install(mac: str, linux: str) -> str:
    """The install hint for this machine: Homebrew on macOS, apt elsewhere."""
    return mac if sys.platform == "darwin" else linux


def machine(
    run: Runner = shell, home: Path | None = None, repos: dict[str, Path] | None = None
) -> list[Check]:
    checks = [
        *_postgres(run),
        _command(run, "claude", "claude --version", "install Claude Code (https://claude.com/claude-code) and log in"),
        _command(
            run, "gh auth", "gh auth status", "install the GitHub CLI (https://cli.github.com), then run: gh auth login"
        ),
        _command(run, "git", "git --version", install("xcode-select --install", "apt install git")),
        _command(
            run,
            "git-lfs",
            "git lfs version",
            "only for repos that use Git LFS: "
            + install("brew install git-lfs", "apt install git-lfs")
            + " && git lfs install",
            required=False,
        ),
        _command(
            run,
            "mise",
            "mise --version",
            "only for repos that pin a toolchain in mise.toml: "
            + install("brew install mise", "see https://mise.jdx.dev/getting-started.html"),
            required=False,
        ),
        *_backends(run),
        _disk(home or paths.home()),
        _overrides(),
        _skills(),
        *_projects(),
        *_pipelines(),
    ]
    return checks


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _projects() -> list[Check]:
    """Each project and its repos, when there is more than one; a repo in two projects, or a missing root, fails."""
    from cfl import projects

    try:
        every = projects.all_projects()
        problems = projects.validate()
    except config.Invalid as error:
        return [Check("projects", False, str(error))]
    if problems:
        return [Check("projects", False, "; ".join(problems))]
    if len(every) < 2:
        return []
    shown = "; ".join(f"{p.id} ({plural(len(p.known_repos()), 'repo')}, {p.root})" for p in every.values())
    return [Check("projects", True, shown)]


def _pipelines() -> list[Check]:
    """Your pipelines.yaml, when there is one: an invalid file fails, since every task it names would."""
    from cfl import pipelines

    if not pipelines.path().is_file():
        return []
    try:
        mine = pipelines.load()
    except pipelines.Invalid as error:
        return [Check("pipelines", False, str(error))]
    changed = sorted(k for k, v in mine.by_kind.items() if v != pipelines.DEFAULT_PIPELINES[k])
    return [Check("pipelines", True, f"{pipelines.path()}: kinds {', '.join(changed) or 'none changed'}; your steps {', '.join(sorted(mine.steps)) or 'none'}")]


def _postgres(run: Runner) -> list[Check]:
    """Where the state runs (pg.choose), and what that needs: Docker only for the docker provider."""
    from cfl import pg

    try:
        choice = pg.choose()
    except config.Invalid as error:
        return [Check("postgres", False, f"config.toml: {error}")]
    if choice.provider == "docker":
        return [
            Check("postgres", True, f"docker ({choice.why})"),
            _command(
                run,
                "docker",
                "docker info --format '{{.ServerVersion}}'",
                install("start Docker Desktop", "install Docker and start it")
                + f", or {pg.install_hint()} and cfl runs its own Postgres",
            ),
        ]
    if choice.provider == "local":
        if choice.bin_dir is None:
            return [Check("postgres", False, f"local, but no binaries: {pg.install_hint()}, or set CFL_PG_BIN")]
        return [Check("postgres", True, f"local, {choice.bin_dir} ({choice.why})")]
    return [Check("postgres", True, f"external ({choice.why})")]


INSTALL = {"codex": "install the Codex CLI and log in (codex login)"}


def _backends(run: Runner) -> list[Check]:
    """The CLI of every backend other than Claude that a models.* setting in config.toml names."""
    from cfl import agents

    try:
        file = config.load_file()
    except config.Invalid:
        return []  # _overrides reports a broken config.toml
    named = [str(v) for k, v in file.items() if k.startswith("models.")]
    try:
        from cfl import pipelines

        named += [s.model for s in pipelines.load().steps.values() if s.model]  # your agent steps' models
    except pipelines.Invalid:
        pass  # _pipelines reports it
    used = sorted({agents.backend_of(m) for m in named} - {"claude"})
    return [
        _command(run, backend, f"{os.environ.get(*agents.BINARIES[backend])} --version", INSTALL.get(backend, f"install {backend}"))
        for backend in used
    ]


def state(dsn: str | None = None) -> Check:
    try:
        with db.connect(dsn) as conn:
            conn.execute("SELECT 1 FROM tasks LIMIT 1")
    except Exception as error:  # noqa: BLE001  (any failure is the answer)
        return Check("state", False, f"{type(error).__name__}: {error}".splitlines()[0] + " (run: cfl up)")
    return Check("state", True, paths.dsn() if dsn is None else dsn)


def repo(path: Path, run: Callable[[str, Path], subprocess.CompletedProcess] = shell) -> list[Check]:
    override = factory_md.override_dir(path)
    try:
        spec = factory_md.load(path)
    except factory_md.Invalid as error:
        where = f"local override {override}/FACTORY.md: " if override else ""
        return [Check("FACTORY.md", False, f"{where}{error}")]
    behind = ""
    if spec is None:
        try:
            spec = factory_md.load_published(path, fetch=False)  # what a task's worktree is cut from
        except factory_md.Invalid as error:
            return [Check("FACTORY.md", False, f"on origin/main: {error}")]
        if spec is None:
            return [Check("FACTORY.md", False, f"none at {factory_md.RELATIVE}: plan only", False)]
        behind = " (on origin/main; not in your checkout yet: git pull)"
    from_override = f" (from the local override {override}/FACTORY.md)" if override else behind
    checks = [Check("FACTORY.md", True, f"modes {sorted(spec.modes)}{from_override}")]
    if "local" not in spec.modes:
        checks.append(Check("mode", False, "modes doesn't list local: no PRs from this machine"))
    for command in spec.requires:
        result = run(command, path)
        detail = (result.stderr or result.stdout).strip().splitlines()[-1:] if result.returncode else ["ok"]
        checks.append(
            Check(
                f"requires: {command}",
                result.returncode == 0,
                detail[0] if detail else f"exit {result.returncode}",
            )
        )
    return checks


def _command(run: Runner, name: str, command: str, fix: str, required: bool = True) -> Check:
    try:
        result = run(command)
    except (OSError, subprocess.TimeoutExpired) as error:
        return Check(name, False, f"{error}; {fix}", required)
    if result.returncode != 0:
        return Check(name, False, fix, required)
    first = (result.stdout or result.stderr).strip().splitlines()
    return Check(name, True, first[0][:80] if first else "ok", required)


def _skills() -> Check:
    """The Claude skills shipped with cfl: linked into your Claude's skills folder, or not (a warning)."""
    from cfl import skills

    states = {name: skills.state(name) for name in skills.NAMES}
    if all(s in ("linked", "other") for s in states.values()):
        return Check("skills", True, ", ".join(f"{n} ({'yours' if s == 'other' else 'linked'})" for n, s in states.items()))
    wanting = ", ".join(n for n, s in states.items() if s in ("missing", "broken"))
    return Check("skills", False, f"not linked: {wanting}; run: cfl skills", required=False)


def _overrides() -> Check:
    """The developer's own FACTORY.md overrides, with their resolved paths (from config.toml, not an argument).
    A warning, not a failure, when one that is on is invalid: every task in that repo would fail."""
    try:
        root, rows = overrides.status()
    except config.Invalid as error:
        return Check("overrides", False, f"config.toml: {error}", required=False)

    def shown(row: dict) -> str:
        invalid = f", invalid: {row['error']}" if row["error"] else ""
        return f"{row['name']} ({row['path']}{invalid})"

    parts = [f"dir {root}"]
    if not rows:
        parts.append("none")
    for label, on in (("on", True), ("off", False)):
        if found := [shown(row) for row in rows if row["on"] is on]:
            parts.append(f"{label}: {', '.join(found)}")
    ok = not any(row["on"] and row["error"] for row in rows)
    return Check("overrides", ok, "; ".join(parts), required=False)


def _disk(home: Path) -> Check:
    where = home if home.exists() else Path.home()
    free_gb = shutil.disk_usage(where).free / 1e9
    return Check("disk", free_gb >= MIN_FREE_GB, f"{free_gb:.0f} GB free (worktrees need {MIN_FREE_GB}+)")
