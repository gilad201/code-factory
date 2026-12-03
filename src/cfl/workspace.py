"""A unit's workspace: a git worktree of the repo at origin/<base>, laid out like the laptop.

    ~/.code-factory/work/<task>/CLAUDE.md      the project guide (paths.project_guide), loads as the parent
    ~/.code-factory/work/<task>/<repo>/        the unit's worktree, branch factory/<task>: the cwd
    ~/.code-factory/work/<task>/<sibling>/     context_repos, detached at origin/<base>, moved to its current
                                               commit on every prepare(), read-only by intent; one that is also
                                               a unit repo of the task becomes that unit's worktree on
                                               factory/<task> when its unit is prepared

Taken out of each worktree, because under `claude -p` nobody is there to approve them (develop.md,
"Taken out"): .mcp.json, hooks / env / apiKeyHelper in .claude/settings*.json, hooks in skill and
agent frontmatter, and FACTORY.md's blocked_skills and blocked_agents. Every file touched is marked skip-worktree, so
none of it can reach the diff the factory commits.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from cfl import factory_md, paths, redact

SETTINGS = (".claude/settings.json", ".claude/settings.local.json")
STRIPPED_SETTINGS = ("hooks", "env", "apiKeyHelper")
FRONTMATTER_HOOKS = re.compile(r"\A(---\n(?:(?!^---$).)*?)^hooks:.*?(?=^\S|^---$)", re.DOTALL | re.MULTILINE)


class _NoSpec:
    base_branch = "main"


_NO_SPEC = _NoSpec()


class WorkspaceFailed(RuntimeError):
    """The workspace couldn't be made; the message says why."""


@dataclass(frozen=True)
class Workspace:
    root: Path
    repo_dir: Path
    branch: str
    spec: factory_md.FactoryMd
    removed: tuple[str, ...]


def task_dir(task_id: str) -> Path:
    return paths.home() / "work" / task_id


def prepare(task_id: str, repo: str, log=print) -> Workspace:
    """The unit's worktree, ready to work in. Idempotent: an existing worktree on a branch is reused, setup
    not re-run; a detached context repo in its place is turned into it. A missing worktree whose branch
    still exists (here, else on origin) is rebuilt on that branch, never reset to base."""
    checkout = _checkout(repo, log)
    name = repo.split("/", 1)[1]
    root = task_dir(task_id)
    dest = root / name
    branch = f"factory/{task_id}"
    convert = _detached(dest)  # a context repo another unit's _sibling() put here
    fresh = convert or not dest.exists()
    if fresh:
        root.mkdir(parents=True, exist_ok=True)
        fetch(checkout)
        spec = _published_local(checkout, repo)
        base = f"origin/{spec.base_branch}"
        kept = _branch_start(checkout, branch)
        if kept:
            log(f"{name}: rebuilding the unit's worktree from {kept}")
        if convert:
            _onto_branch(dest, branch, base, log, kept)
        else:
            _git(checkout, "worktree", "prune")  # a worktree folder deleted without `git worktree remove`
            if kept == branch:
                add = ["worktree", "add", "--quiet", str(dest), branch]  # no -B: the branch is not moved
            else:
                add = ["worktree", "add", "--quiet", "-B", branch, str(dest), kept or base]
            try:
                _git(checkout, *add)
            except WorkspaceFailed:
                if not _detached(dest):  # lost a race to a sibling unit's _sibling(): convert it instead
                    raise
                _onto_branch(dest, branch, base, log, kept)
    spec = factory_md.load(dest)
    _requires(dest, spec)
    removed = tuple(_take_out(dest, spec.blocked_skills, spec.blocked_agents))
    _org_claude_md(root, repo)
    for sibling in spec.context_repos:
        _sibling(root, sibling, log)
    if fresh:
        _setup(dest, spec, log)
    return Workspace(root, dest, branch, spec, removed)


def prepare_docs(key: str, repo: str, branch: str, log=print) -> tuple[Path, factory_md.FactoryMd]:
    """A worktree of the repo at origin/<base> on `branch`, to write docs/code-factory/ in: `cfl learn`'s docs
    PR. No requires, no setup and no take-outs: no model runs in it. Idempotent: an existing one is reused.
    `key` is the task's id, or a name of its own for a run from the CLI (remove(key) cleans it up)."""
    checkout = _checkout(repo, log)
    fetch(checkout)
    spec = _published_local(checkout, repo)
    dest = task_dir(key) / "learn" / repo.split("/", 1)[1]
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        _git(checkout, "worktree", "add", "--quiet", "-B", branch, str(dest), f"origin/{spec.base_branch}")
    return dest, spec


def prepare_readonly(
    task_id: str, repos: list[str], log=print
) -> tuple[Path, dict[str, dict[str, str]]]:
    """The plan's view: every repo it may touch, side by side under one folder with the org CLAUDE.md
    above them, the same take-outs, no setup, no branch. A repo without FACTORY.md is here too: it can
    be planned, never changed. Every call fetches each repo and moves it to origin/<FACTORY.md base_branch>
    (origin's default branch when there is no FACTORY.md). Returns (the folder, which is the run's cwd;
    each repo's ref and commit as read)."""
    root = task_dir(task_id) / "read"
    root.mkdir(parents=True, exist_ok=True)
    _org_claude_md(root, repos[0] if repos else None)
    read_at: dict[str, dict[str, str]] = {}
    for repo in repos:
        dest = root / repo.split("/", 1)[1]
        checkout = _checkout(repo, log)
        fetch(checkout)
        ref = _base_ref(checkout)
        if dest.exists():
            _move(dest, ref)
        else:
            _git(checkout, "worktree", "add", "--quiet", "--detach", str(dest), ref)
        try:
            spec = factory_md.load(dest)
        except factory_md.Invalid:
            spec = None
        _take_out(dest, spec.blocked_skills if spec else [], spec.blocked_agents if spec else [])
        read_at[repo] = {"ref": ref, "commit": _git(dest, "rev-parse", "HEAD").strip()}
    return root, read_at


def prepare_pr(
    task_id: str, repo: str, number: int, log=print, base_ref: str | None = None
) -> tuple[Path, str]:
    """Someone's PR, to review: a detached worktree at the PR's head, the same take-outs, the org
    CLAUDE.md above it, setup best-effort (so its tests can run). Returns (dir, merge base): with the PR's
    own base branch (`base_ref`, its baseRefName) when given, so a stacked PR diffs against what GitHub shows."""
    checkout = _checkout(repo, log)
    root = task_dir(task_id)
    dest = root / repo.split("/", 1)[1]
    root.mkdir(parents=True, exist_ok=True)
    fetch(checkout, f"+refs/pull/{number}/head:refs/remotes/origin/pr/{number}")
    head = f"origin/pr/{number}"
    if dest.exists():
        _git(dest, "checkout", "--quiet", "--detach", head)
    else:
        _git(checkout, "worktree", "add", "--quiet", "--detach", str(dest), head)
        try:
            spec = factory_md.load(dest)
        except factory_md.Invalid:
            spec = None
        _take_out(dest, spec.blocked_skills if spec else [], spec.blocked_agents if spec else [])
        if spec:
            try:
                _setup(dest, spec, log)
            except WorkspaceFailed as error:
                log(f"setup failed, reviewing without running tests: {error}")
    _org_claude_md(root, repo)
    base_branch = base_ref or (factory_md.load_published(checkout, fetch=False) or _NO_SPEC).base_branch
    if base_ref:
        fetch(checkout, f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}")
    return dest, _git(dest, "merge-base", f"origin/{base_branch}", "HEAD").strip()


def for_unit(conn, unit_id: int, log=print) -> Workspace:
    """prepare() for a unit row, recording where its worktree and branch are."""
    task_id, repo = conn.execute("SELECT task_id, repo FROM units WHERE id = %s", (unit_id,)).fetchone()
    ws = prepare(task_id, repo, log)
    conn.execute(
        "UPDATE units SET worktree = %s, branch = %s WHERE id = %s", (str(ws.repo_dir), ws.branch, unit_id)
    )
    return ws


def remove(task_id: str) -> None:
    """Take the task's worktrees out of their repos and delete its directory. Branches stay."""
    root = task_dir(task_id)
    if not root.exists():
        return
    nested = [
        child
        for name in ("read", "tools", "learn")
        if (root / name).is_dir()
        for child in (root / name).iterdir()
    ]
    for child in [*root.iterdir(), *nested]:
        if (child / ".git").is_file():
            subprocess.run(
                ["git", "-C", str(child), "worktree", "remove", "--force", str(child)],
                capture_output=True,
                check=False,
            )
    shutil.rmtree(root, ignore_errors=True)


def uses_mise(repo_dir: Path) -> bool:
    """Whether mise has a config inside the repo. mise is asked rather than a file list checked: it reads
    mise.toml, .mise.toml, mise.local.toml, .config/mise.toml, mise/config.toml, .tool-versions and
    more. The repo's own directory is trusted first (mise refuses untrusted configs; trusting
    the directory covers its nested ones, never its parents); a config above the repo (the developer's
    global one) doesn't count. No mise, or an error, means plain sh."""
    root = repo_dir.resolve()
    try:
        subprocess.run(["mise", "trust", "--quiet", str(root)], capture_output=True, check=False)
        done = subprocess.run(
            ["mise", "config", "ls", "--json", "-C", str(root)], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        return False
    if done.returncode != 0:
        return False
    try:
        configs = json.loads(done.stdout or "[]")
    except json.JSONDecodeError:
        return False
    return any(Path(c.get("path", "")).resolve().is_relative_to(root) for c in configs)


def run_in(
    repo_dir: Path, command: str, timeout: int = 1800, env: dict | None = None, log=None
) -> subprocess.CompletedProcess:
    """A FACTORY.md command, from the repo root, with the repo's toolchain when it pins one (mise). With a
    `log`, each output line (stderr merged into stdout) goes there, redacted, as it comes; the result still
    holds all of it."""
    argv = ["sh", "-c", command]
    if uses_mise(repo_dir):
        argv = ["mise", "exec", "--", *argv]
    if log is not None:
        return _stream(argv, repo_dir, timeout, env, log)
    return subprocess.run(
        argv,
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=clean_env(env),
    )


def _stream(argv: list[str], repo_dir: Path, timeout: int, env: dict | None, log) -> subprocess.CompletedProcess:
    child = subprocess.Popen(
        argv,
        cwd=repo_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        env=clean_env(env),
    )
    lines: list[str] = []
    stopped = threading.Event()

    def read() -> None:
        for line in child.stdout:
            if stopped.is_set():
                return
            lines.append(line)
            log(redact.redact(line.rstrip("\n"))[:500])

    # The pipe stays open as long as anything the command started holds it, so the end of the output is
    # not the end of the wait: the reader is a thread, and the deadline is joined against it.
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        reader.join(timeout)
        try:
            if not reader.is_alive():
                child.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        timed_out = reader.is_alive() or child.poll() is None
    finally:
        stopped.set()
        if child.poll() is None:
            child.kill()
        child.wait()
    output = "".join(lines)
    if timed_out:
        raise subprocess.TimeoutExpired(argv, timeout, output=output)
    return subprocess.CompletedProcess(argv, child.returncode, output, "")


def _published_local(checkout: Path, repo: str) -> factory_md.FactoryMd:
    """The FACTORY.md on the base branch, which must list the local mode: nothing is written in a repo without it."""
    spec = factory_md.load_published(checkout, fetch=False)
    if spec is None:
        raise WorkspaceFailed(
            f"{repo} has no docs/code-factory/FACTORY.md on main: plan only"
        )
    if "local" not in spec.modes:
        raise WorkspaceFailed(f"{repo}'s FACTORY.md doesn't list the local mode")
    return spec


def _checkout(repo: str, log) -> Path:
    known = paths.known_repos()
    if repo in known:
        return known[repo]
    dest = paths.repos_root() / repo.split("/", 1)[1]
    log(f"cloning {repo} into {dest} (not checked out here yet)")
    done = subprocess.run(
        ["gh", "repo", "clone", repo, str(dest)], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise WorkspaceFailed(f"couldn't clone {repo}: {done.stderr.strip()[:300]}")
    return dest


def _base_ref(checkout: Path) -> str:
    """origin/<base> for a repo: FACTORY.md's base_branch when it has a valid one, else origin's default."""
    default = "origin/HEAD" if _has_ref(checkout, "origin/HEAD") else "origin/main"
    try:
        spec = factory_md.load_published(checkout, ref=default, fetch=False)
    except factory_md.Invalid:
        spec = None
    if spec and _has_ref(checkout, f"origin/{spec.base_branch}"):
        return f"origin/{spec.base_branch}"
    return default


def _move(dest: Path, ref: str) -> None:
    """Move an existing detached worktree to `ref`, dropping the earlier take-outs: the skip-worktree
    bits are cleared first, or git leaves those files with their old content."""
    listed = _git(dest, "ls-files", "-v", "-z").split("\0")
    skipped = [entry[2:] for entry in listed if entry.startswith("S ")]
    if skipped:
        _git(dest, "update-index", "--no-skip-worktree", *skipped)
    _git(dest, "checkout", "--quiet", "--force", "--detach", ref)


def _sibling(root: Path, repo: str, log) -> None:
    """A context repo's folder, at the current origin/<base>. Best-effort: a failure is logged, never raised."""
    dest = root / repo.split("/", 1)[1]
    try:
        checkout = _checkout(repo, log)
        fetch(checkout)
        ref = _base_ref(checkout)
        if not dest.exists():
            _git(checkout, "worktree", "add", "--quiet", "--detach", str(dest), ref)
        elif _on_branch(dest):
            log(f"context repo {repo} is a unit's worktree here; left as is")
        elif _own_work(dest, ref):
            log(f"context repo {repo} has changes or commits of its own here; not moved")
        else:
            _move(dest, ref)
    except WorkspaceFailed as error:
        log(f"context repo {repo} not updated: {error}")


def _take_out(repo_dir: Path, blocked_skills: list[str], blocked_agents: list[str] = ()) -> list[str]:
    touched: list[str] = []
    mcp = repo_dir / ".mcp.json"
    if mcp.exists():
        mcp.unlink()
        touched.append(".mcp.json")
    for rel in SETTINGS:
        path = repo_dir / rel
        if not path.is_file():
            continue
        data = json.loads(path.read_text() or "{}")
        if any(k in data for k in STRIPPED_SETTINGS):
            path.write_text(
                json.dumps({k: v for k, v in data.items() if k not in STRIPPED_SETTINGS}, indent=2) + "\n"
            )
            touched.append(rel)
    for skill in blocked_skills:
        folder = repo_dir / ".claude/skills" / skill
        if folder.is_dir():
            touched += [str(p.relative_to(repo_dir)) for p in folder.rglob("*") if p.is_file()]
            shutil.rmtree(folder)
    for agent in blocked_agents:
        path = repo_dir / ".claude/agents" / f"{agent}.md"
        if path.is_file():
            path.unlink()
            touched.append(str(path.relative_to(repo_dir)))
    for pattern in (".claude/skills/*/SKILL.md", ".claude/agents/*.md"):
        for path in repo_dir.glob(pattern):
            text = path.read_text()
            stripped = FRONTMATTER_HOOKS.sub(r"\1", text)
            if stripped != text:
                path.write_text(stripped)
                touched.append(str(path.relative_to(repo_dir)))
    tracked = [p for p in touched if _tracked(repo_dir, p)]
    if tracked:
        _git(repo_dir, "update-index", "--skip-worktree", *tracked)
    return touched


def _org_claude_md(root: Path, repo: str | None = None) -> None:
    org = paths.project_guide(repo)
    if org.is_file():
        shutil.copyfile(org, root / "CLAUDE.md")


def _requires(repo_dir: Path, spec: factory_md.FactoryMd) -> None:
    """FACTORY.md's machine checks, before anything runs: a missing tool fails in a second, not after
    a model run whose tests then fail for a reason no code change can fix."""
    for command in spec.requires:
        if run_in(repo_dir, command, timeout=120).returncode != 0:
            raise WorkspaceFailed(
                f"this machine fails FACTORY.md requires `{command}` (cfl doctor --repo shows it)"
            )


def clean_env(extra: dict | None = None) -> dict:
    """The environment for a repo's commands: cfl's own Python env never leaks into them."""
    env = {k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}}
    return {**env, **(extra or {})}


def _setup(repo_dir: Path, spec: factory_md.FactoryMd, log) -> None:
    for command in spec.setup:
        log(f"setup: {command}")
        done = run_in(repo_dir, command, log=log)
        if done.returncode != 0:
            tail = (done.stderr or done.stdout).strip().splitlines()[-5:]
            raise WorkspaceFailed(f"setup `{command}` exited {done.returncode}: " + " | ".join(tail))


def _tracked(repo_dir: Path, rel: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo_dir), "ls-files", "--error-unmatch", rel], capture_output=True, check=False
        ).returncode
        == 0
    )


LOCKED = re.compile(r"cannot lock ref|Unable to create .*\.lock|is at \w+ but expected")


def fetch(checkout: Path, *refspecs: str, attempts: int = 4, sleep=time.sleep) -> None:
    """`git fetch origin`, retried when another task is fetching the same checkout at the same moment:
    git's ref locks make the second fetch fail, and a moment later it succeeds."""
    for attempt in range(attempts):
        try:
            _git(checkout, "fetch", "--quiet", "origin", *refspecs)
            return
        except WorkspaceFailed as error:
            if attempt == attempts - 1 or not LOCKED.search(str(error)):
                raise
            sleep(1 + 2 * attempt)


def _has_ref(repo: Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _detached(repo_dir: Path) -> bool:
    """A detached worktree, like the ones _sibling() and prepare_readonly() make."""
    return repo_dir.exists() and _git(repo_dir, "branch", "--show-current").strip() == ""


def _own_work(dest: Path, base: str) -> bool:
    """Whether a detached checkout holds work a context repo never has: uncommitted or untracked files, or
    commits that `base` doesn't contain. Such a folder is never reset or moved."""
    ahead = subprocess.run(
        ["git", "-C", str(dest), "merge-base", "--is-ancestor", "HEAD", base], capture_output=True, check=False
    ).returncode
    return ahead != 0 or bool(_git(dest, "status", "--porcelain").strip())


def _branch_start(checkout: Path, branch: str) -> str | None:
    """Where a unit's existing branch can be rebuilt from: the local branch, else origin's, else None.
    No fetch here: callers fetch first."""
    if _has_ref(checkout, f"refs/heads/{branch}"):
        return branch
    if _has_ref(checkout, f"refs/remotes/origin/{branch}"):
        return f"origin/{branch}"
    return None


def _on_origin(checkout: Path, branch: str) -> bool | None:
    """Whether origin has `branch`: a read of origin's refs (ls-remote), no fetch, so nothing local changes.
    None when origin can't be asked (unreachable, auth, timeout)."""
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        return None
    if done.returncode == 0:
        return True
    if done.returncode == 2:  # --exit-code: no matching ref
        return False
    return None


def remote_sha(repo: str, branch: str) -> str | None:
    """The sha of origin's `branch` in the repo's checkout: a read of origin's refs (ls-remote), no fetch, so
    nothing local changes. None when the repo isn't checked out here, origin can't be asked or has no such branch."""
    checkout = paths.known_repos().get(repo)
    if checkout is None:
        return None
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return done.stdout.split()[0]


def missing_branch(repo: str, branch: str, worktree: str, ask_origin: bool = True) -> str | None:
    """Why a unit whose worktree folder is gone can't be rebuilt, or None when it can. Read-only, no fetch:
    local refs first, then origin's heads via ls-remote unless ask_origin is False (the caller just fetched).
    Origin that can't be asked doesn't refuse."""
    checkout = paths.known_repos().get(repo)
    if checkout is None:
        return f"{repo}'s worktree {worktree} is gone and {repo} isn't checked out under {paths.repos_root()}: nothing to rebuild it from"
    if _branch_start(checkout, branch) is not None:
        return None
    if ask_origin and _on_origin(checkout, branch) is not False:
        return None  # unit_dir's fetch rebuilds it, or the step fails saying why
    return (
        f"{repo}'s worktree {worktree} is gone and its branch {branch} exists neither in {checkout} nor on "
        "origin: nothing to rebuild it from; close the task, or add it again"
    )


def unit_dir(conn, unit_id: int, log=print) -> Path:
    """The unit's worktree folder, for every step after develop. A folder that is gone (its task's worktrees
    were removed) is rebuilt from the unit's branch; with no branch anywhere the step fails saying why."""
    task_id, repo, worktree, branch = conn.execute(
        "SELECT task_id, repo, worktree, branch FROM units WHERE id = %s", (unit_id,)
    ).fetchone()
    if not worktree:
        raise RuntimeError("the unit has no worktree: develop hasn't run")
    if Path(worktree).exists():
        return Path(worktree)
    branch = branch or f"factory/{task_id}"
    if repo in paths.known_repos():
        fetch(_checkout(repo, log))  # a branch that is only on origin counts
    if reason := missing_branch(repo, branch, worktree, ask_origin=False):  # just fetched
        raise WorkspaceFailed(reason)
    log(f"{repo}: worktree {worktree} is gone; rebuilding it from {branch}")
    return for_unit(conn, unit_id, log).repo_dir


def _onto_branch(dest: Path, branch: str, base: str, log, kept: str | None = None) -> None:
    """Turn a detached context repo into the unit's worktree on `branch`: at `kept` (the unit's existing
    branch, local or origin's) when it has one, else at `base`. Only a folder that still looks like a
    context repo is converted: clean, and at `base` or behind it. Anything else (uncommitted or untracked
    work, commits of its own) is somebody's work, so the workspace fails rather than resetting it."""
    if _own_work(dest, base):
        raise WorkspaceFailed(
            f"{dest} is a detached checkout with changes or commits of its own, not a context repo: "
            f"won't turn it into the worktree on {branch}; move or remove it and run again"
        )
    log(f"{dest.name}: context repo here, turning it into the unit's worktree on {branch} at {kept or base}")
    if kept == branch:
        _git(dest, "worktree", "prune")  # the branch's old folder, if deleted without `git worktree remove`
        _git(dest, "checkout", "--quiet", branch)
    else:
        _git(dest, "checkout", "--quiet", "-B", branch, kept or base)


def _on_branch(repo: Path) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "symbolic-ref", "-q", "HEAD"], capture_output=True, check=False
        ).returncode
        == 0
    )


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if done.returncode != 0:
        raise WorkspaceFailed(f"git {' '.join(args[:2])} in {repo.name}: {done.stderr.strip()[:300]}")
    return done.stdout
