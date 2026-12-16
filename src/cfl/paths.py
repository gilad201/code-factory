"""Where cfl keeps things on this machine."""

import functools
import os
import re
import subprocess
from pathlib import Path

PACKAGE = Path(__file__).parent
COMPOSE = PACKAGE / "compose.yaml"
SCHEMA = PACKAGE / "schema.sql"
IDIOMORPH = PACKAGE / "static" / "idiomorph.min.js"
DASHBOARD_CSS = PACKAGE / "static" / "dashboard.css"  # the dashboard's styles: docs/design/style-guide.md


def home() -> Path:
    return Path(os.environ.get("CFL_HOME") or Path.home() / ".code-factory")


def dsn() -> str:
    if explicit := os.environ.get("CFL_DSN"):
        return explicit
    port = os.environ.get("CFL_PG_PORT", "7601")
    return f"postgresql://cfl:cfl@127.0.0.1:{port}/cfl"


DASHBOARD_HOST = "127.0.0.1"


def dashboard_port() -> int:
    return int(os.environ.get("CFL_DASHBOARD_PORT", "7600"))


def repos_root() -> Path:
    """The folder that holds the project's checkouts (`repos.root`, set by `cfl onboard`)."""
    if explicit := os.environ.get("CFL_REPOS_ROOT"):
        return Path(explicit).expanduser()
    from cfl import config

    return Path(str(config.get("repos.root"))).expanduser()


def project_guide(repo: str | None = None) -> Path:
    """The project-level guide of the repo's project (projects.py), else of the [project] table: its `guide`
    when set (e.g. a file inside one of the repos), else `<root>/CLAUDE.md`. Classify reads it as routing
    notes; every run gets it as the parent CLAUDE.md."""
    from cfl import config, projects

    if repo is not None and (project := projects.of_repo(repo)) is not None:
        return project.guide
    if explicit := str(config.get("project.guide") or ""):
        return Path(explicit).expanduser()
    return repos_root() / "CLAUDE.md"


REMOTE = re.compile(r"([^/:\s]+)/([^/:\s]+?)(?:\.git)?/?$")  # the URL's last two segments: owner/name


def owner_name(checkout: Path) -> str:
    """owner/name of a checkout: the last two segments of its `origin` URL as configured (GitHub, any git
    host, or a local path); `local/<folder>` when it has no origin."""
    config_file = checkout / ".git" / "config"
    stamp = config_file.stat().st_mtime_ns if config_file.is_file() else 0
    return _owner_name(str(checkout), stamp)


@functools.lru_cache(maxsize=256)
def _owner_name(checkout: str, _stamp: int) -> str:
    done = subprocess.run(
        ["git", "-C", checkout, "config", "--get", "remote.origin.url"], capture_output=True, text=True, check=False
    )
    if done.returncode == 0 and (match := REMOTE.search(done.stdout.strip())):
        return f"{match.group(1)}/{match.group(2)}"
    return f"local/{Path(checkout).name}"


def all_checkouts(root: Path | None = None) -> dict[str, Path]:
    """owner/name -> checkout, for every git checkout directly under the root (not worktrees), onboarded or not."""
    root = root or repos_root()
    if not root.is_dir():
        return {}
    return {owner_name(p): p for p in sorted(root.iterdir()) if (p / ".git").is_dir()}


def known_repos(root: Path | None = None) -> dict[str, Path]:
    """owner/name -> checkout for the repos the factory works on, across every project (projects.py): the
    checkouts under each project's root in its allow list (every one when the list is empty). With `root`,
    only the checkouts under that folder, filtered by `repos.allow`."""
    from cfl import config, projects

    if root is None:
        return projects.known_repos()
    found = all_checkouts(root)
    allow = set(config.get("repos.allow") or [])
    return {repo: path for repo, path in found.items() if not allow or repo in allow}


def resolve_repo(text: str, known: dict[str, Path] | None = None) -> str | None:
    """owner/name from `owner/name`, a bare repo name, or a checkout's path; None when it isn't known."""
    known = known if known is not None else known_repos()
    if text in known:
        return text
    by_name = [repo for repo in known if repo.split("/", 1)[1] == text]
    if len(by_name) == 1:
        return by_name[0]
    path = Path(text).expanduser()
    if path.is_dir():
        for repo, checkout in known.items():
            if checkout.resolve() == path.resolve():
                return repo
    return None
