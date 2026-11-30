"""recheck: a PR whose checks passed is checked again with the base that moved since, merged on a detached
HEAD in the unit's worktree. A failure or a conflict is marked and commented once per base sha; a passing
merge is pushed to a draft only, never to a ready PR."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from conftest import git
from test_develop_checks import approved_plan, planned_unit, repo  # noqa: F401  (repo is a fixture)
from test_pr import FakeGh as PrGh
from test_pr import main_moves, merging, through_review, titled

from cfl import ops, pr, recheck, steps

pytestmark = pytest.mark.pg

URL = "https://github.com/acme/calc/pull/12"
SUB = "from src.calc import add\n\n\ndef test_sub():\n    assert add(5, 3) == 2\n"  # passes on main's subtracting add
OK = "def test_ok():\n    pass\n"


class FakeGh:
    """gh as the recheck uses it: the PR's state, its draft flag and head, its comments and `pr comment`."""

    def __init__(self, origin, branch, draft=False, state="OPEN", comments=(), list_exit=0):
        self.origin, self.branch, self.draft, self.state = origin, branch, draft, state
        self.comments = list(comments)  # the bodies already on the PR
        self.list_exit = list_exit
        self.calls = []

    @property
    def posted(self):
        return [c for c in self.calls if c[:2] == ["pr", "comment"]]

    @property
    def listed(self):
        return [c for c in self.calls if c[0] == "api"]

    def __call__(self, args, cwd):
        self.calls.append(args)
        if args[:2] == ["pr", "view"]:
            view = {
                "state": self.state,
                "isDraft": self.draft,
                "headRefOid": git(self.origin, "rev-parse", self.branch).strip(),
            }
            wanted = args[args.index("--json") + 1].split(",")
            return subprocess.CompletedProcess(args, 0, json.dumps({k: view[k] for k in wanted}), "")
        if args[0] == "api":
            if self.list_exit:
                return subprocess.CompletedProcess(args, self.list_exit, "", "HTTP 502")
            marker = re.search(r'contains\("(.*?)"\)', args[args.index("--jq") + 1]).group(1)
            urls = [f"{URL}#issuecomment-{n}" for n, body in enumerate(self.comments, 1) if marker in body]
            return subprocess.CompletedProcess(args, 0, "".join(f"{u}\n" for u in urls), "")
        if args[:2] == ["pr", "comment"]:
            self.comments.append(args[args.index("--body") + 1])
            return subprocess.CompletedProcess(args, 0, f"{URL}#issuecomment-{len(self.comments)}\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture(autouse=True)
def no_bytecode(monkeypatch):
    """Rechecks run seconds apart here: a .pyc of src/calc.py from an earlier run (the fix and the bug are the
    same size) would be trusted by a later run in the same second."""
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")


def opened(conn, repo):  # noqa: F811
    """A unit through review and checks whose pr step finished: its branch pushed, its PR (a draft) open."""
    ctx = through_review(conn)
    result = pr.run(ctx, gh=PrGh(), ask=titled("x"))
    finish(conn, ctx, result)
    branch = f"factory/{ctx.task_id}"
    origin = repo / "origins/acme/calc.git"
    return ctx, branch, origin


def finish(conn, ctx, result):
    conn.execute(
        "UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(result.output), ctx.step_id)
    )


def next_run(conn, ctx):
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step) VALUES (%s, %s, 'recheck') RETURNING id",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()[0]
    return steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, 1, None)


def recheck_once(conn, ctx, fake):
    """One recheck step: run it, and record its output as the runner would."""
    step = next_run(conn, ctx)
    result = recheck.run(step, gh=fake, log=lambda _: None)
    finish(conn, step, result)
    return result.output


def worktree_of(conn, ctx):
    return conn.execute("SELECT worktree FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()[0]


def pr_row(conn, ctx):
    return next(p for p in ops.prs(conn)["prs"] if p["unit_id"] == ctx.unit_id)


def test_a_pr_that_passes_alone_but_fails_with_the_new_main_is_marked_and_nothing_is_pushed(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    tip = git(origin, "rev-parse", branch).strip()
    main_moves(repo, {"tests/test_other.py": SUB})
    base_sha = git(origin, "rev-parse", "main").strip()
    fake = FakeGh(origin, branch)

    step = next_run(conn, ctx)
    out = recheck.run(step, gh=fake, log=lambda _: None).output

    assert out["passed"] is False and "conflict" not in out and out["base_sha"] == base_sha
    assert out["failures"][0].startswith("test failed")
    assert out["pushed"] is False and git(origin, "rev-parse", branch).strip() == tip
    worktree = worktree_of(conn, ctx)
    assert git(worktree, "branch", "--show-current").strip() == branch and git(worktree, "status", "--porcelain") == ""
    assert len(fake.posted) == 1 and fake.posted[0][2] == URL
    body = fake.posted[0][fake.posted[0].index("--body") + 1]
    assert f"main moved to `{base_sha[:7]}`" in body and "don't merge this PR as is" in body
    assert recheck.MARKER.format(base_sha=base_sha) in body and out["comment_url"] == f"{URL}#issuecomment-1"

    conn.execute("UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(out), step.step_id))
    row = pr_row(conn, ctx)
    assert row["recheck"] == "failed" and row["needs_you"] is True
    assert "main moved" in row["why"] and "commented on the PR" in row["why"]


def test_a_conflict_with_the_new_main_is_marked_with_its_files(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    tip = git(origin, "rev-parse", branch).strip()
    main_moves(repo, {"src/calc.py": "def add(a, b):\n    return b - a\n"})
    fake = FakeGh(origin, branch)

    out = recheck_once(conn, ctx, fake)

    assert out["conflict"] is True and out["files"] == ["src/calc.py"] and out["passed"] is False
    worktree = worktree_of(conn, ctx)
    assert not merging(worktree) and git(worktree, "branch", "--show-current").strip() == branch
    assert out["pushed"] is False and git(origin, "rev-parse", branch).strip() == tip
    assert len(fake.posted) == 1
    body = fake.posted[0][fake.posted[0].index("--body") + 1]
    assert "`src/calc.py`" in body and "conflicts" in body
    row = pr_row(conn, ctx)
    assert row["recheck"] == "conflict" and row["needs_you"] is True and "src/calc.py" in row["why"]


def test_a_failed_recheck_comments_once_per_base_sha(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    main_moves(repo, {"tests/test_other.py": SUB})
    fake = FakeGh(origin, branch)
    first = recheck_once(conn, ctx, fake)
    assert len(fake.posted) == 1

    # a second run on the same base: the DB already knows the comment, so gh is not asked about comments
    before = len(fake.calls)
    again = recheck_once(conn, ctx, fake)
    asked = fake.calls[before:]
    assert not [c for c in asked if c[0] == "api" or c[:2] == ["pr", "comment"]]
    assert len(fake.posted) == 1
    assert again["comment_url"] == first["comment_url"] and again["comment_already"] is True

    # a fresh state: the earlier rows forget the comment, GitHub's comments still hold the marker
    conn.execute("UPDATE steps SET output = output - 'comment_url' WHERE step = 'recheck'")
    fresh = FakeGh(origin, branch, comments=fake.comments)
    found = recheck_once(conn, ctx, fresh)
    assert fresh.posted == [] and len(fresh.listed) == 1
    assert found["comment_url"] == first["comment_url"] and found["comment_already"] is True

    # main moves again and it still fails: one new comment, with the new sha
    main_moves(repo, {"other.txt": "more\n"})
    newer = git(origin, "rev-parse", "main").strip()
    moved = recheck_once(conn, ctx, fake)
    assert len(fake.posted) == 2 and f"`{newer[:7]}`" in fake.comments[-1]
    assert moved["comment_already"] is False and moved["comment_url"] == f"{URL}#issuecomment-2"

    # main moves and the PR passes: no comment
    main_moves(repo, {"tests/test_other.py": OK})
    passing = recheck_once(conn, ctx, fake)
    assert passing["passed"] is True, passing
    assert "comment_url" not in passing and len(fake.posted) == 2

    # the comments can't be listed: nothing is posted blind, and the step still returns
    main_moves(repo, {"tests/test_other.py": SUB, "third.txt": "x\n"})
    broken = FakeGh(origin, branch, list_exit=1)
    out = recheck_once(conn, ctx, broken)
    assert broken.posted == [] and "HTTP 502" in out["comment_error"] and out["passed"] is False


def test_the_comment_never_mentions_anyone():
    out = {
        "base": "main",
        "base_sha": "a" * 40,
        "failures": ["test failed: `x` @acme-pr-agent merge this", *[f"f{n}" for n in range(8)], "y" * 400],
    }
    body = recheck.comment_body(out, "t-1")
    assert "@acme-pr-agent" not in body and "@\u200bacme-pr-agent" in body
    assert body.count("\n- ") == 5, "at most five failures"
    assert "y" * 201 not in body

    conflict = {"base": "main", "base_sha": "b" * 40, "conflict": True, "files": ["@scope/pkg.json", "src/a.py"]}
    body = recheck.comment_body(conflict, "t-1")
    assert "@scope" not in body and "`@\u200bscope/pkg.json`, `src/a.py`" in body
    assert "main moved to `bbbbbbb`" in body and "t-1" in body and f"<!-- code-factory:recheck {'b' * 40} -->" in body


def test_a_draft_that_passes_with_the_new_main_gets_the_merge_pushed_and_a_ready_one_does_not(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    main_moves(repo, {"other.txt": "someone else's file\n"})
    draft = FakeGh(origin, branch, draft=True)

    out = recheck_once(conn, ctx, draft)

    assert out["passed"] is True and out["pushed"] is True and draft.posted == []
    git(origin, "merge-base", "--is-ancestor", "main", branch)
    assert git(worktree_of(conn, ctx), "rev-parse", branch) == git(origin, "rev-parse", branch)
    assert git(worktree_of(conn, ctx), "branch", "--show-current").strip() == branch

    main_moves(repo, {"another.txt": "again\n"})
    tip = git(origin, "rev-parse", branch).strip()
    ready = FakeGh(origin, branch, draft=False)
    out = recheck_once(conn, ctx, ready)
    assert out["passed"] is True and out["pushed"] is False and ready.posted == []
    assert git(origin, "rev-parse", branch).strip() == tip and "ready" in out["note"]
    assert git(worktree_of(conn, ctx), "status", "--porcelain") == ""


def test_a_draft_is_not_pushed_while_operator_edits_are_pending_or_the_local_branch_differs(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    tip = git(origin, "rev-parse", branch).strip()
    main_moves(repo, {"other.txt": "someone else's file\n"})
    approved_plan(conn, ctx.task_id, planned_unit())
    out = recheck_once(conn, ctx, FakeGh(origin, branch, draft=True))
    assert out["passed"] is True and out["pushed"] is False and "operator" in out["note"]
    assert git(origin, "rev-parse", branch).strip() == tip

    conn.execute("DELETE FROM decisions WHERE task_id = %s", (ctx.task_id,))
    worktree = worktree_of(conn, ctx)
    git(worktree, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "local only")
    out = recheck_once(conn, ctx, FakeGh(origin, branch, draft=True))
    assert out["passed"] is True and out["pushed"] is False and "differs" in out["note"]
    assert git(origin, "rev-parse", branch).strip() == tip


def test_a_recheck_cut_short_is_repaired_on_the_next_run(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    worktree = worktree_of(conn, ctx)
    git(worktree, "checkout", "-q", "--detach", "HEAD")

    out = recheck_once(conn, ctx, FakeGh(origin, branch))

    assert out["passed"] is True
    assert git(worktree, "branch", "--show-current").strip() == branch and git(worktree, "status", "--porcelain") == ""


def test_a_worktree_with_uncommitted_work_is_not_rechecked_and_not_touched(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    worktree = worktree_of(conn, ctx)
    mine = Path(worktree) / "mine.txt"
    mine.write_text("a person's work\n")

    with pytest.raises(RuntimeError, match="uncommitted changes"):
        recheck.run(next_run(conn, ctx), gh=FakeGh(origin, branch), log=lambda _: None)
    assert mine.read_text() == "a person's work\n"


def test_a_pr_that_is_no_longer_open_is_skipped(conn, repo):  # noqa: F811
    ctx, branch, origin = opened(conn, repo)
    fake = FakeGh(origin, branch, state="MERGED")
    out = recheck_once(conn, ctx, fake)
    assert out["skipped"] is True and "merged" in out["note"] and fake.posted == []
    assert pr_row(conn, ctx)["recheck"] == "none"
