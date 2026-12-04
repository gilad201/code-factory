"""`cfl try`: see the factory work in about ten minutes, on a repo of your own that nothing else depends on.

It makes a small private repo, <you>/splitbill-try, from the copy bundled here (try_repo/: a Python CLI
with a real rounding bug), clones it into ~/.code-factory/try/, onboards it as [projects.try], starts the
factory and hands it the bug. The draft PR it opens is in your repo, so you can merge it, or not.

It asks before making the repo (`--yes` doesn't). No means nothing is made or written at all; with no
terminal to ask in and no `--yes`, it refuses rather than make a repo nobody agreed to.

Run again, it reuses the repo and the project, and adds the bug only when the project has no task yet.
"""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from cfl import config, db, onboard, paths, store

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


Confirm = Callable[[str], bool] | None  # asks yes/no; None: there is no one to ask


def ask_yes_no(question: str) -> bool:
    return input(f"{question} [Y/n] ").strip().lower() in ("", "y", "yes")


def make_repo(owner: str, out=print, run=subprocess.run, confirm: Confirm = None) -> Path:
    """The checkout of <owner>/splitbill-try: the one already here, a clone of the one on GitHub, else a new
    private repo made from the bundled copy, once the person says yes."""
    checkout = root() / REPO
    full = f"{owner}/{REPO}"
    if (checkout / ".git").is_dir():
        out(f"  {full}: using {onboard.home_short(checkout)}")
        return checkout
    exists = run(["gh", "repo", "view", full, "--json", "name"], capture_output=True, text=True, check=False)
    if exists.returncode != 0:
        if confirm is None:
            raise Refused(f"cfl try makes a private repo {full} on your GitHub, and there's no terminal to ask in:"
                          " run `cfl try --yes` to go ahead")
        if not confirm(f"cfl try will make a private repo {full} on your GitHub (delete it any time). Go on?"):
            raise Refused("nothing was made or changed. To try the factory on a repo of your own instead:"
                          " `cfl onboard`, then `cfl up`")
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


def run(start: Callable[[], int], out=print, sh=subprocess.run, confirm: Confirm = None) -> int:
    """Make the repo, onboard it, start the factory (`start`, i.e. cfl up) and hand it the first task."""
    out("cfl try: a small repo of your own, onboarded, with a real bug handed to the factory\n")
    owner = login(sh)
    make_repo(owner, out, sh, confirm)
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
    dashboard = f"http://{paths.DASHBOARD_HOST}:{paths.dashboard_port()}"
    if had:
        out(f"\nThe try project already has a task ({task_id}); nothing new was added.")
    else:
        out(f"\nHanded the factory a bug: {task_id}\n  {TASK}")
    out(
        f"\nWatch it: {dashboard}/task/{task_id}  (or `cfl status`)\n"
        "  classify picks the repo, develop writes the fix and a test, review reads it, checks run the\n"
        "  tests, and pr opens a draft PR in your repo. It stops for you when it wants a decision: answer\n"
        "  on the dashboard, or ask your Claude (the use-code-factory skill).\n"
        "\nMore to try:\n"
        + "".join(f'  cfl add --project {PROJECT} "{text}"\n' for text in NEXT)
        + f"\nDone with it? Delete {owner}/{REPO} on GitHub, {onboard.home_short(root())}/, and the\n"
        f"[projects.{PROJECT}] table in {onboard.home_short(config.file_path())}."
    )
    return 0
