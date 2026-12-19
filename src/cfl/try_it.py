"""`cfl try`: see the factory work in about ten minutes. It asks how:

1. On a demo repo of your own: it makes a small private repo, <you>/splitbill-try, from the copy bundled
   here (try_repo/: a Python CLI with a real rounding bug), clones it into ~/.code-factory/try/, onboards it
   as [projects.try], starts the factory and hands it the bug. Run again, it reuses the repo and the
   project, and adds the bug only when the project has no task yet.
2. On a repo of yours, with a task you describe: a checkout's path, or owner/name (cloned into
   ~/.code-factory/try/ when it isn't here). A repo outside your projects gets a [projects.<name>] table.
   A repo with no FACTORY.md gets a starting one guessed from its files, written to your overrides folder
   (~/.code-factory/overrides/<name>/), never into the repo, so the factory can open a PR there.
3. Nothing: nothing is made or written.

`cfl try --remove` takes the demo back out: the clone, its tasks' worktrees and [projects.try], once the
project has no open task. It never deletes the GitHub repo: it prints the command for that.

Choosing 1 or 2 is the consent to what it makes. `--yes` is 1 without asking, `--repo R --task TEXT` is 2
without asking, and with no terminal to ask in and neither, it refuses.
"""

import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import psycopg

from cfl import config, db, factory_md, onboard, paths, projects, store, workspace

PROJECT = "try"
REPO = "splitbill-try"
TEMPLATE = Path(__file__).parent / "try_repo"
TASK = (
    "fix: splitbill's shares don't add up to the total when it doesn't divide evenly "
    "(100.00 between 3 people loses a cent)"
)
NEXT = (
    "add a --json flag to the splitbill CLI that prints the shares as a JSON list of amounts",
    "add a --names option to the splitbill CLI that labels each share with a name",
)


class Refused(RuntimeError):
    """`cfl try` can't go on; the message says what to do."""


def root() -> Path:
    return paths.home() / PROJECT


def _sh(run, *argv: str, cwd: Path | None = None) -> str:
    done = run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise Refused(f"`{' '.join(argv)}` failed: {(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def login(run=subprocess.run) -> str:
    done = run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True, check=False)
    if done.returncode != 0 or not done.stdout.strip():
        raise Refused("GitHub CLI isn't signed in: run `gh auth login`, then `cfl try` again")
    return done.stdout.strip()


def copy_template(dest: Path) -> None:
    shutil.copytree(TEMPLATE, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv"))
    (dest / "gitignore").rename(dest / ".gitignore")  # shipped without the dot, so packaging keeps it


Ask = Callable[[str], str] | None  # reads a typed answer; None: there is no one to ask


def make_repo(owner: str, out=print, run=subprocess.run) -> Path:
    """The checkout of <owner>/splitbill-try: the one already here, a clone of the one on GitHub, else a new
    private repo made from the bundled copy."""
    checkout = root() / REPO
    full = f"{owner}/{REPO}"
    if (checkout / ".git").is_dir():
        out(f"  {full}: using {onboard.home_short(checkout)}")
        return checkout
    exists = run(["gh", "repo", "view", full, "--json", "name"], capture_output=True, text=True, check=False)
    root().mkdir(parents=True, exist_ok=True)
    if exists.returncode == 0:
        _sh(run, "gh", "repo", "clone", full, str(checkout))
        out(f"  {full}: cloned your existing repo into {onboard.home_short(checkout)}")
        return checkout
    copy_template(checkout)
    _sh(run, "git", "init", "-q", "-b", "main", cwd=checkout)
    _sh(run, "git", "add", ".", cwd=checkout)
    _sh(run, "git", "commit", "-qm", "splitbill: a small repo to try code-factory on", cwd=checkout)
    _sh(
        run, "gh", "repo", "create", full, "--private", "--source", str(checkout), "--push",
        "--description", "Split a bill between friends: made by `cfl try` to try code-factory on",
    )
    out(f"  {full}: made a private repo on GitHub and cloned it into {onboard.home_short(checkout)}")
    return checkout


def demo(owner: str, start: Callable[[], int], out=print, sh=subprocess.run) -> int:
    """Option 1: make the demo repo, onboard it, start the factory (`start`, i.e. cfl up) and hand it the bug."""
    make_repo(owner, out, sh)
    lines: list[str] = []
    onboard.run(
        str(root()), "splitbill (cfl try)", "a tiny Python CLI that splits a bill, made to try the factory on",
        [f"{owner}/{REPO}"], False, False, out=lines.append, project=PROJECT,
    )
    out(f"  onboarded as [projects.{PROJECT}] in {onboard.home_short(config.file_path())}\n")
    if start() != 0:
        return 1
    with db.connect() as conn:
        had = conn.execute("SELECT id FROM tasks WHERE project = %s ORDER BY created_at LIMIT 1", (PROJECT,)).fetchone()
        task_id = had[0] if had else store.add_task(conn, TASK, project=PROJECT)
    if had:
        out(f"\nThe try project already has a task ({task_id}); nothing new was added.")
    else:
        out(f"\nHanded the factory a bug: {task_id}\n  {TASK}")
    out(
        watch(task_id)
        + "\nMore to try:\n"
        + "".join(f'  cfl add --project {PROJECT} "{text}"\n' for text in NEXT)
        + f"\nDone with it? `cfl try --remove` takes it back out (then `gh repo delete {owner}/{REPO}`)."
    )
    return 0


# --remove ----------------------------------------------------------------------------------------------

OPEN = ("new", "ready", "running", "waiting", "paused")


def remove(out=print, sh=subprocess.run, ask: Ask = None) -> int:
    """`cfl try --remove`: the clone, the try tasks' worktrees and [projects.try], once no try task is open.
    The tasks stay in the history. The GitHub repo is the person's to delete: it prints the command."""
    try:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, coalesce(name, id), state FROM tasks WHERE project = %s ORDER BY created_at", (PROJECT,)
            ).fetchall()
    except psycopg.OperationalError as error:
        raise Refused("the state isn't running, so it can't check the try project has no open task: `cfl up` first") from error
    still = [f"{name} ({task_id}, {state})" for task_id, name, state in rows if state in OPEN]
    if still:
        raise Refused(
            f"the {PROJECT} project has open tasks: {'; '.join(still)}. Stop or finish them first"
            " (`cfl stop ID`, or answer what they wait for), then `cfl try --remove` again"
        )
    config_file = config.file_path()
    text = config_file.read_text() if config_file.is_file() else ""
    in_config = any(re.match(rf"\s*\[projects\.{PROJECT}\]\s*(#.*)?$", line) for line in text.splitlines())
    folders = [f for f in (root(), *(workspace.task_dir(task_id) for task_id, _, _ in rows)) if f.is_dir()]
    if not in_config and not folders:
        out(f"Nothing to remove: no [projects.{PROJECT}] in {onboard.home_short(config_file)} and no {onboard.home_short(root())}/.")
        return 0
    out("This removes:")
    for folder in folders:
        out(f"  {onboard.home_short(folder)}/")
    if in_config:
        out(f"  the [projects.{PROJECT}] table in {onboard.home_short(config_file)}")
    out(f"The {len(rows)} try task(s) stay in the history.")
    if ask is not None and ask("Remove them? [y/N] ").strip().lower() not in ("y", "yes"):
        out("Nothing was removed.")
        return 0
    for folder in folders:
        shutil.rmtree(folder)
    if in_config:
        kept = onboard.merge_settings(text, "", managed=(f"projects.{PROJECT}",)).rstrip()
        config_file.write_text(kept + "\n" if kept else "")
        config.load_file(config_file)
    try:
        owner = login(sh)
    except Refused:
        owner = "<you>"
    out(f"Removed. The repo on GitHub is still there; to delete it: gh repo delete {owner}/{REPO}")
    return 0


def watch(task_id: str) -> str:
    return (
        f"\nWatch it: http://{paths.DASHBOARD_HOST}:{paths.dashboard_port()}/task/{task_id}"
        f"  (or `cfl status {task_id}`)\n"
        "  classify picks the repo and the kind, develop writes the change and its tests, review reads it,\n"
        "  checks run the tests, and pr opens a draft PR. It stops for you when it wants a decision (a\n"
        "  feature's plan, first): answer on the dashboard, or ask your Claude (`cfl skills` gives it the use-code-factory skill).\n"
    )


# Option 2: a repo of yours, with your own task ------------------------------------------------------------

OWNER_NAME = re.compile(r"[\w.-]+/[\w.-]+")


def find_repo(text: str, out=print, sh=subprocess.run) -> tuple[str, Path]:
    """(owner/name, checkout) from a checkout's path, or from owner/name: a checkout your projects know,
    else one already under ~/.code-factory/try/, else a fresh clone there."""
    path = Path(text).expanduser()
    if path.is_dir():
        if not (path / ".git").is_dir():
            raise Refused(f"{text} isn't a git checkout (a worktree won't do: give the main checkout)")
        checkout = path.resolve()
        repo = paths.owner_name(checkout)
        if repo.startswith("local/"):
            raise Refused(f"{text} has no `origin` remote: the factory opens its PR on GitHub, so it needs one")
        return repo, checkout
    if not OWNER_NAME.fullmatch(text):
        raise Refused(f"{text!r}: give a checkout's path, or owner/name")
    if (known := projects.known_repos().get(text)) is not None:
        return text, known
    checkout = root() / text.split("/")[1]
    if (checkout / ".git").is_dir() and paths.owner_name(checkout) == text:
        return text, checkout
    if checkout.exists():
        raise Refused(f"{onboard.home_short(checkout)} exists and isn't a checkout of {text}: move it, or give a path")
    root().mkdir(parents=True, exist_ok=True)
    _sh(sh, "gh", "repo", "clone", text, str(checkout))
    out(f"  {text}: cloned into {onboard.home_short(checkout)}")
    return text, checkout


def base_branch(checkout: Path, sh=subprocess.run) -> str:
    done = sh(["git", "-C", str(checkout), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
              capture_output=True, text=True, check=False)
    return done.stdout.strip().removeprefix("origin/") if done.returncode == 0 and done.stdout.strip() else "main"


def project_plan(repo: str, checkout: Path) -> tuple[str, bool]:
    """(the project id for the repo, whether a [projects.<id>] table must be written for it)."""
    every = projects.all_projects()
    if (project := projects.of_repo(repo, every)) is not None:
        return project.id, False
    slug = re.sub(r"[^a-z0-9_-]+", "-", repo.split("/")[1].lower()).strip("-")[:28] or "repo"
    slug = slug if slug[0].isalpha() else f"r-{slug}"
    project_id, n = slug, 2
    while project_id in every:
        project_id, n = f"{slug}-{n}", n + 1
    return project_id, True


def factory_md_plan(checkout: Path, sh=subprocess.run) -> tuple[str, str | None]:
    """(what the factory will follow, the starting FACTORY.md to write to the overrides folder or None)."""
    if (override := factory_md.override_dir(checkout)) is not None:
        return f"your override ({onboard.home_short(override / 'FACTORY.md')})", None
    base = base_branch(checkout, sh)
    try:
        if factory_md.load_published(checkout, ref=f"origin/{base}") is not None:
            return f"the repo's own (origin/{base})", None
    except factory_md.Invalid as error:
        raise Refused(f"the repo's FACTORY.md on origin/{base} is invalid: {error}") from None
    folder = factory_md.override_folder(checkout.name)
    found = onboard.detect(checkout)
    what = (f"code-factory's template, with commands from its files ({found['stack']}), written to"
            f" {onboard.home_short(folder / 'FACTORY.md')}")
    if "test" in found["missing"]:
        what += "\n              no test command found: the PR will ask you to check the change by hand"
    elif found["missing"]:
        what += f"\n              not found, so skipped: {', '.join(found['missing'])}"
    return what, onboard.scaffold(checkout, base)


def own(repo_text: str, task: str, owner: str, start: Callable[[], int], out=print, sh=subprocess.run,
        ask: Ask = None) -> int:
    """Option 2: the task on a repo of yours. With `ask`, it shows what it will do and asks first."""
    task = task.strip()
    if not task:
        raise Refused("the task is empty: say what the factory should do")
    repo, checkout = find_repo(repo_text, out, sh)
    project_id, new_project = project_plan(repo, checkout)
    md_what, md_text = factory_md_plan(checkout, sh)
    out(f"\n  repo:       {repo} ({onboard.home_short(checkout)})")
    out(f"  project:    {project_id}" + (f" (new: [projects.{project_id}] in {onboard.home_short(config.file_path())})" if new_project else ""))
    out(f"  FACTORY.md: {md_what}")
    out(f"  task:       {task}")
    if ask is not None and ask("\nSubmit it? [Y/n] ").strip().lower() not in ("", "y", "yes"):
        out("Nothing was submitted, and nothing was written.")
        return 0
    if new_project:
        onboard.write_settings(repo.split("/")[1], f"added by cfl try ({owner})", checkout.parent, [repo], project=project_id)
    if md_text is not None:
        folder = factory_md.override_folder(checkout.name)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "FACTORY.md").write_text(md_text)
    if start() != 0:
        return 1
    with db.connect() as conn:
        task_id = store.add_task(conn, task, project=project_id)
    out(f"\nHanded the factory your task: {task_id}" + watch(task_id))
    if md_text is not None:
        out(f"The guessed FACTORY.md is yours to fix: {onboard.home_short(factory_md.override_folder(checkout.name) / 'FACTORY.md')}\n"
            f"  (`cfl override off {checkout.name}` stops using it; the onboard-repo skill writes a real one for the repo)")
    return 0


# The menu ----------------------------------------------------------------------------------------------


def run(start: Callable[[], int], out=print, sh=subprocess.run, ask: Ask = None, yes: bool = False,
        repo: str | None = None, task: str | None = None) -> int:
    """`cfl try`: the flags' choice, else the menu (with `ask`), else a refusal: nothing is made unasked."""
    owner = login(sh)
    if repo or task:
        if ask is None and not (repo and task):
            raise Refused("--repo and --task go together")
        repo = repo or ask("Which repo? A checkout's path, or owner/name: ")
        task = task or ask("What should the factory do? A bug to fix or a feature to add: ")
        return own(repo, task, owner, start, out, sh, ask=None)
    if yes:
        return demo(owner, start, out, sh)
    if ask is None:
        raise Refused("no terminal to ask in: `cfl try --yes` for the demo repo, or"
                      " `cfl try --repo R --task TEXT` for a repo of yours")
    have = "your" if (root() / REPO / ".git").is_dir() else "a new private"
    out("How do you want to try the factory?\n"
        f"  1. On a demo repo: {have} {owner}/{REPO} on GitHub, with a real bug to fix\n"
        "  2. On a repo of yours: you say what to do (a bug to fix or a feature to add)\n"
        "  3. Nothing for now")
    choice = ask("Choose [1]: ").strip() or "1"
    if choice == "1":
        return demo(owner, start, out, sh)
    if choice == "2":
        repo = ask("Which repo? A checkout's path, or owner/name: ").strip()
        task = ask("What should the factory do? A bug to fix or a feature to add:\n> ")
        return own(repo, task, owner, start, out, sh, ask=ask)
    if choice == "3":
        out("Nothing was made or changed. `cfl try` again whenever you like.")
        return 0
    raise Refused(f"expected 1, 2 or 3; got {choice!r}")
