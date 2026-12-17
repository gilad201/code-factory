"""The projects this factory works on: each a folder of checkouts, the repos in it the factory may touch, and a
line on what it is. Every repo belongs to one project, and a task to the project of its repos.

    # one project: as `cfl onboard` has always written it
    [project]
    name = "Acme"
    about = "billing API and its web app"
    [repos]
    root = "~/code/acme"
    allow = ["acme/api", "acme/web"]

    # more: a table each (`cfl onboard --project <id>`)
    [projects.demo]
    name = "factory-demo"
    about = "a small Python CLI to try the factory on"
    root = "~/code/demo"
    allow = ["me/factory-demo"]
    guide = ""                     # optional, as project.guide: default <root>/CLAUDE.md

The [project]/[repos] pair is one project (its id is the name made lowercase, else "default"). It is there
whenever the file has either table, or has no [projects] tables at all, so a file written before projects
existed means exactly what it did. A repo in two projects is an error (validate): a task couldn't tell
whose guide and description to use.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

from cfl import config, paths


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    about: str
    root: Path
    allow: tuple[str, ...]
    guide_setting: str = ""
    settings: dict = field(default_factory=dict)  # its own models.*, effort.*, gates.*, limits.* (config.for_task)

    @property
    def guide(self) -> Path:
        """The project-level guide: its `guide` when set, else <root>/CLAUDE.md."""
        return Path(self.guide_setting).expanduser() if self.guide_setting else self.root / "CLAUDE.md"

    def known_repos(self) -> dict[str, Path]:
        """owner/name -> checkout: the checkouts under the root that are in `allow` (every one when it's empty)."""
        found = paths.all_checkouts(self.root)
        return {repo: path for repo, path in found.items() if not self.allow or repo in self.allow}

    def describe(self) -> str:
        return " — ".join(p for p in (self.name, self.about) if p) or "(not described)"


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")[:31]
    return slug if slug and slug[0].isalpha() else "default"


def all_projects(file: dict | None = None) -> dict[str, Project]:
    """Every project, by id: the [projects.<id>] tables, and the [project]/[repos] pair when it applies."""
    file = config.load_file() if file is None else file
    tables = file.get("projects") or []
    out: dict[str, Project] = {}
    legacy_keys = any(k.startswith(("project.", "repos.")) for k in file)
    if not tables or legacy_keys:
        root = paths.repos_root()  # CFL_REPOS_ROOT, else repos.root
        name = str(config.get("project.name", file=file) or "")
        out[_slug(name)] = Project(
            _slug(name), name, str(config.get("project.about", file=file) or ""), root,
            tuple(config.get("repos.allow", file=file) or ()), str(config.get("project.guide", file=file) or ""),
        )
    for project_id in tables:
        if project_id in out:
            raise config.Invalid(f"projects.{project_id}: the [project] table's id is {project_id!r} too; rename one")
        prefix = f"projects.{project_id}."
        out[project_id] = Project(
            project_id,
            str(file.get(prefix + "name") or project_id),
            str(file.get(prefix + "about") or ""),
            Path(str(file.get(prefix + "root") or "")).expanduser(),
            tuple(file.get(prefix + "allow") or ()),
            str(file.get(prefix + "guide") or ""),
            {k.removeprefix(prefix): v for k, v in file.items() if k.startswith(prefix) and k.removeprefix(prefix).split(".", 1)[0] in config.PROJECT_SETTINGS},
        )
    return out


def known_repos(project_id: str | None = None) -> dict[str, Path]:
    """owner/name -> checkout across every project, or one project's."""
    projects = all_projects()
    if project_id is not None:
        return get(project_id, projects).known_repos()
    merged: dict[str, Path] = {}
    for project in projects.values():
        merged |= project.known_repos()
    return merged


def get(project_id: str, projects: dict[str, Project] | None = None) -> Project:
    projects = all_projects() if projects is None else projects
    if project_id not in projects:
        raise config.Invalid(f"no project {project_id!r}; projects: {', '.join(projects)}")
    return projects[project_id]


def of_repo(repo: str, projects: dict[str, Project] | None = None) -> Project | None:
    """The project a repo is allowed in, or None. By its allow list first, so a repo not checked out yet
    still has a project; then by the checkouts of projects that allow every repo under their root."""
    projects = all_projects() if projects is None else projects
    for project in projects.values():
        if repo in project.allow:
            return project
    for project in projects.values():
        if not project.allow and repo in project.known_repos():
            return project
    return None


def of_task(conn, task_id: str) -> Project | None:
    """The task's project: the one it was given, else its first repo's, else the only one there is."""
    row = conn.execute("SELECT project, repos FROM tasks WHERE id = %s", (task_id,)).fetchone()
    projects = all_projects()
    if row and row[0] and row[0] in projects:
        return projects[row[0]]
    if row and row[1] and (project := of_repo(row[1][0], projects)):
        return project
    return next(iter(projects.values())) if len(projects) == 1 else None


def validate() -> list[str]:
    """What is wrong across the projects (cfl doctor): a repo in two, or a root that isn't a folder."""
    problems, seen = [], {}
    for project in all_projects().values():
        if not project.root.is_dir():
            problems.append(f"{project.id}: root {project.root} isn't a folder (cfl onboard sets it)")
            continue
        for repo in project.known_repos():
            if repo in seen:
                problems.append(f"{repo} is in both {seen[repo]} and {project.id}")
            seen[repo] = project.id
    return problems


def _runtime_allow(conn) -> list[str] | None:
    """repos.allow when the MCP (or a test) set it at runtime: it wins over the file, as every setting does."""
    if conn is None:
        return None
    row = conn.execute("SELECT value FROM config WHERE key = 'repos.allow'").fetchone()
    return list(row[0]) if row is not None else None


def allows(repo: str, conn=None) -> bool:
    """Whether the factory may open PRs in the repo: it belongs to a project (one project with an empty allow
    list takes every checkout, as before projects)."""
    if (allow := _runtime_allow(conn)) is not None:
        return not allow or repo in allow
    projects = all_projects()
    if len(projects) == 1 and not next(iter(projects.values())).allow:
        return True
    return of_repo(repo, projects) is not None


def watched(conn=None) -> list[str]:
    """The repos an input watches: each project's allow list, or its checkouts when the list is empty."""
    if allow := _runtime_allow(conn):
        return allow
    return sorted({repo for p in all_projects().values() for repo in (p.allow or p.known_repos())})
