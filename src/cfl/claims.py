"""Which files a task holds in a repo, and whether two tasks there would touch the same places. Pure: no
database, no git.

An approved plan claims the files its unit lists. A task may start a step in a repo when no other
running task there has claimed an overlapping file. A task with no claims (None: no plan, a chore)
stands for the whole repo. Shared docs most tasks edit (SHARED_DEFAULTS, and FACTORY.md's shared_paths)
are never claimed.
"""

import fnmatch
from collections.abc import Callable

from cfl import factory_md

SHARED_DEFAULTS = ("README.md", "docs/TODO.md")
WHOLE_REPO = "the whole repo"
SHOWN = 5  # files named per holder in a reason
GLOB = "*?["


def normalize(path: str, folder: str | None = None, exists: Callable[[str], bool] | None = None) -> str:
    """The repo-relative path. The plan's cwd holds the repos side by side, so a model may write
    `<folder>/<path>`: that prefix goes unless the repo really has such a folder (`exists`)."""
    path = path.strip().removeprefix("./").lstrip("/")
    if folder and path.startswith(f"{folder}/") and not (exists and exists(path)):
        return path.removeprefix(f"{folder}/")
    return path


def for_units(
    units: list[dict],
    shared_by_repo: dict[str, list[str]],
    exists: Callable[[str, str], bool] | None = None,
) -> dict[str, list[str]]:
    """repo -> the sorted files the plan's unit for it claims, without shared docs.
    `exists(repo, path)` tells whether a path is real in the repo's tree (None: can't look)."""
    out: dict[str, list[str]] = {}
    for unit in units:
        repo = unit["repo"]
        folder = repo.split("/", 1)[1]
        shared = [*SHARED_DEFAULTS, *shared_by_repo.get(repo, [])]
        found = {
            normalize(f["path"], folder, (lambda p, r=repo: exists(r, p)) if exists else None)
            for f in unit["files"]
        }
        out[repo] = sorted(p for p in found if p and not factory_md.matches(p, shared))
    return out


def overlap(mine: list[str] | None, theirs: list[str] | None) -> list[str]:
    """The paths of `mine` that touch `theirs`: equal, one inside the other as a folder, or a glob
    matching the other. No claims (None) on either side is the whole repo."""
    if mine is None or theirs is None:
        return [WHOLE_REPO]
    return sorted({a for a in mine if any(_touches(a, b) for b in theirs)})


def blockers(
    task_id: str, mine: list[str] | None, holders: dict[str, list[str] | None]
) -> list[tuple[str, list[str]]]:
    """(task, overlapping paths) for each other task holding a claim that overlaps `mine`."""
    return [
        (other, found)
        for other, theirs in holders.items()
        if other != task_id and (found := overlap(mine, theirs))
    ]


def reason(repo: str, blocked: list[tuple[str, list[str]]]) -> str:
    held = ", ".join(f"{task} (holds {_files(found)})" for task, found in blocked)
    return f"waits in {repo} for {held}"


def _files(found: list[str]) -> str:
    more = f", +{len(found) - SHOWN} more" if len(found) > SHOWN else ""
    return ", ".join(found[:SHOWN]) + more


def _touches(a: str, b: str) -> bool:
    return (
        a == b
        or _inside(a, b)
        or _inside(b, a)
        or (_is_glob(a) and fnmatch.fnmatch(b, a))
        or (_is_glob(b) and fnmatch.fnmatch(a, b))
    )


def _inside(path: str, folder: str) -> bool:
    return path.startswith(folder.rstrip("/") + "/")


def _is_glob(path: str) -> bool:
    return any(c in path for c in GLOB)
