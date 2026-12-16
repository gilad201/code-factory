"""pr: the branch is pushed, a draft PR opened with a body built from the task's own record (no
second review), reused when it exists, and linked to the PR it depends on."""

import json
import subprocess
from pathlib import Path

import pytest
from conftest import git
from test_develop_checks import (  # noqa: F401  (repo is a fixture)
    FIXED,
    TEST,
    approved_plan,
    coder,
    override_on,
    planned_unit,
    repo,
    unit_ctx,
)

from cfl import claude, develop, paths, pr, steps
from cfl.claude import Answer

pytestmark = pytest.mark.pg


def titled(text):
    def ask(prompt, **kw):
        return Answer({"line": text}, "", "claude-haiku-5-5", 0.0003, 900, 20)

    return ask


def test_a_title_that_cant_be_written_falls_back_to_the_task_cut_at_a_word(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    conn.execute("UPDATE tasks SET title = %s WHERE id = %s", ("word " * 30, ctx.task_id))

    def broken(prompt, **kw):
        raise claude.ClaudeFailed("no")

    title = pr.title_for(ctx, ask=broken)
    assert title.startswith("fix: word word") and len(title) <= 72 and title.endswith("word")


class FakeGh:
    def __init__(self, existing=None, bodies=None):
        self.calls = []
        self.existing = existing
        self.bodies = bodies or {}

    def __call__(self, args, cwd):
        self.calls.append(args)
        if args[:2] == ["pr", "view"] and "--json" in args and "url,state" in args:
            if self.existing:
                return subprocess.CompletedProcess(
                    args, 0, json.dumps({"url": self.existing, "state": "OPEN"}), ""
                )
            return subprocess.CompletedProcess(args, 1, "", "no pull requests found")
        if args[:2] == ["pr", "create"]:
            return subprocess.CompletedProcess(args, 0, "https://github.com/acme/calc/pull/12\n", "")
        if args[:2] == ["pr", "view"]:
            return subprocess.CompletedProcess(args, 0, self.bodies.get(args[2], ""), "")
        return subprocess.CompletedProcess(args, 0, "", "")


def through_review(conn):
    ctx = unit_ctx(conn)
    develop.run(ctx, ask=coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})[0], log=lambda _: None)
    conn.execute("UPDATE steps SET state = 'finished' WHERE id = %s", (ctx.step_id,))
    review = {
        "verdict": "approve",
        "findings": [
            {"id": "n1", "severity": "nit", "file": "a", "line": 1, "text": "t", "already_on_base": False}
        ],
        "previous_findings": [],
        "risks": [
            {"what_breaks": "sums", "severity": "should-fix", "tested_by": "x", "needs_a_person": "no"}
        ],
        "before_merge": "nothing",
    }
    checks = {"results": [{"check": "test", "ok": True}], "decision_paths_touched": []}
    for step, out in (("review", review), ("checks", checks)):
        conn.execute(
            "INSERT INTO steps (task_id, unit_id, step, state, output, cost_usd, finished_at) VALUES (%s, %s, %s, 'finished', %s, 0.5, now())",
            (ctx.task_id, ctx.unit_id, step, json.dumps(out)),
        )
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step) VALUES (%s, %s, 'pr') RETURNING id",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()[0]
    return steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, 1, None)


def test_the_branch_is_pushed_and_a_draft_opened_with_the_short_review(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    fake = FakeGh()
    result = pr.run(ctx, gh=fake, ask=titled("make add add, not subtract"))

    branch = f"factory/{ctx.task_id}"
    assert git(repo / "origins/acme/calc.git", "rev-parse", branch).strip(), "pushed to origin"
    create = next(c for c in fake.calls if c[:2] == ["pr", "create"])
    assert "--draft" in create and create[create.index("--head") + 1] == branch
    assert create[create.index("--title") + 1] == "fix: make add add, not subtract"
    body = create[create.index("--body") + 1]
    assert "### Review (code-factory, round 1): approve" in body and "1 nit(s), not blocking" in body
    assert "risk (should-fix): sums" in body and "✅ test" in body and "| **total** |" in body
    assert result.output["url"] == "https://github.com/acme/calc/pull/12"
    assert conn.execute("SELECT pr_url, state FROM units WHERE id = %s", (ctx.unit_id,)).fetchone() == (
        result.output["url"],
        "pr",
    )
    assert not any(c[:2] in (["pr", "ready"], ["pr", "merge"]) for c in fake.calls)


def test_the_body_lists_the_operator_edits_to_make_before_merge(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    skill = {"path": ".claude/skills/x/SKILL.md", "change": "say so"}
    approved_plan(conn, ctx.task_id, {**planned_unit(), "operator_edits": [skill]})
    body = pr.body_for(ctx, "acme/calc", [])
    assert "### For the operator, before merge" in body
    assert "- `.claude/skills/x/SKILL.md`: say so" in body
    assert "- review on" not in body

    conn.execute(
        "UPDATE steps SET output = output || %s::jsonb WHERE task_id = %s AND step = 'review'",
        (
            json.dumps({"operator_edit_findings": [{"file": skill["path"], "line": 3, "text": "too vague"}]}),
            ctx.task_id,
        ),
    )
    assert f"- review on `{skill['path']}:3`: too vague" in pr.body_for(ctx, "acme/calc", [])


def test_a_pr_opened_under_a_local_override_says_which_factory_md_it_used(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    worktree = Path(conn.execute("SELECT worktree FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()[0])
    assert pr.OVERRIDE_LINE not in pr.body_for(ctx, "acme/calc", [], repo_dir=worktree)

    folder = paths.home() / "overrides" / worktree.name
    folder.mkdir(parents=True)
    (folder / "FACTORY.md").write_text((worktree / "docs/code-factory/FACTORY.md").read_text())
    fake = FakeGh()
    pr.run(ctx, gh=fake, ask=titled("x"))
    create = next(c for c in fake.calls if c[:2] == ["pr", "create"])
    body = create[create.index("--body") + 1]
    lines = [line for line in body.splitlines() if line.startswith(pr.OVERRIDE_LINE)]
    assert len(lines) == 1 and "cfl override status calc" in lines[0]
    assert str(paths.home()) not in body and str(folder) not in body


def test_an_open_pr_for_the_branch_is_reused_not_duplicated(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    fake = FakeGh(existing="https://github.com/acme/calc/pull/9")
    assert pr.run(ctx, gh=fake, ask=titled("x")).output["url"] == "https://github.com/acme/calc/pull/9"
    assert not any(c[:2] == ["pr", "create"] for c in fake.calls)


def test_a_dependent_unit_links_its_dependency_and_the_dependency_links_back(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    dep_url = "https://github.com/acme/api/pull/3"
    conn.execute(
        "INSERT INTO units (task_id, repo, pr_url, state) VALUES (%s, 'acme/api', %s, 'pr')",
        (ctx.task_id, dep_url),
    )
    conn.execute("UPDATE units SET depends_on = '{acme/api}' WHERE id = %s", (ctx.unit_id,))
    fake = FakeGh(bodies={dep_url: f"api change\n\n{pr.LINKS}\n"})
    pr.run(ctx, gh=fake, ask=titled("x"))
    body = next(c for c in fake.calls if c[:2] == ["pr", "create"])
    assert f"**Depends on:** {dep_url}" in body[body.index("--body") + 1]
    edit = next(c for c in fake.calls if c[:2] == ["pr", "edit"])
    assert (
        edit[2] == dep_url
        and "**Used by:** https://github.com/acme/calc/pull/12" in edit[edit.index("--body") + 1]
    )


def main_moves(root, files):
    """Someone else lands a commit on origin/main, from the seed clone."""
    seed = root / "seed/calc"
    for rel, text in files.items():
        (seed / rel).write_text(text)
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "main moves")
    git(seed, "push", "-q", "origin", "main")


def merging(worktree):
    return (
        subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def conflicted(conn, repo, also=None):  # noqa: F811
    """A unit through checks whose pr step found src/calc.py changed on both sides (`also`: more files
    that main changes in the same commit)."""
    ctx = through_review(conn)
    main_moves(repo, {"src/calc.py": "def add(a, b):\n    return b - a\n", **(also or {})})
    fake = FakeGh()
    result = pr.run(ctx, gh=fake, ask=titled("x"))
    conn.execute(
        "UPDATE steps SET state = 'finished', output = %s WHERE id = %s",
        (json.dumps(result.output), ctx.step_id),
    )
    return ctx, result, fake


def test_a_base_that_moved_is_merged_before_the_push(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    main_moves(repo, {"other.txt": "someone else's file\n"})
    fake = FakeGh()
    result = pr.run(ctx, gh=fake, ask=titled("x"))
    git(repo / "origins/acme/calc.git", "merge-base", "--is-ancestor", "main", f"factory/{ctx.task_id}")
    assert len(result.output["merged_base"]) == 40 and "conflict" not in result.output
    assert result.output["base"] == "main"
    assert result.output["base_sha"] == git(repo / "origins/acme/calc.git", "rev-parse", "main").strip()
    assert any(c[:2] == ["pr", "create"] for c in fake.calls)


def test_a_branch_someone_else_pushed_to_is_refused_not_overwritten(conn, repo):  # noqa: F811
    ctx = through_review(conn)
    branch = f"factory/{ctx.task_id}"
    seed = repo / "seed/calc"
    git(seed, "checkout", "-q", "-b", branch)
    (seed / "theirs.txt").write_text("a colleague's work\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "their commit")
    git(seed, "push", "-q", "origin", branch)
    theirs = git(seed, "rev-parse", "HEAD").strip()
    fake = FakeGh()
    with pytest.raises(RuntimeError, match="git push"):
        pr.run(ctx, gh=fake, ask=titled("x"))
    assert git(repo / "origins/acme/calc.git", "rev-parse", branch).strip() == theirs, "their commit is still the tip"
    assert fake.calls == [], "no PR for a branch that wasn't pushed"


def test_a_conflict_with_the_base_opens_no_pr_and_names_the_files(conn, repo):  # noqa: F811
    ctx, result, fake = conflicted(conn, repo)
    assert result.output["conflict"] is True and result.output["files"] == ["src/calc.py"]
    assert result.output["base"] == "main" and result.output["branch"] == f"factory/{ctx.task_id}"
    assert fake.calls == [], "no gh call"
    worktree, url = conn.execute("SELECT worktree, pr_url FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()
    assert url is None and not merging(worktree)
    pushed = subprocess.run(
        ["git", "-C", str(repo / "origins/acme/calc.git"), "rev-parse", "--verify", "-q", f"factory/{ctx.task_id}"],
        capture_output=True,
        check=False,
    )
    assert pushed.returncode != 0, "nothing was pushed"
    kinds = conn.execute("SELECT kind FROM events WHERE task_id = %s", (ctx.task_id,)).fetchall()
    assert ("merge_conflict",) in kinds


def second_round(conn, ctx):
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'develop', 2) RETURNING id",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()[0]
    return steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, 2, None)


def test_a_conflict_the_recheck_found_is_in_the_next_develop_rounds_brief(conn, repo):  # noqa: F811
    ctx, _, _ = conflicted(conn, repo)
    conn.execute("UPDATE steps SET output = output - 'conflict' WHERE task_id = %s AND step = 'pr'", (ctx.task_id,))
    assert "merge_conflict" not in develop.brief(second_round(conn, ctx))
    out = {"conflict": True, "base": "main", "files": ["src/calc.py"], "passed": False}
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'recheck', 'finished', %s)",
        (ctx.task_id, ctx.unit_id, json.dumps(out)),
    )
    assert develop.brief(second_round(conn, ctx))["merge_conflict"] == {"base": "main", "files": ["src/calc.py"]}
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'pr', 'finished', '{}')",
        (ctx.task_id, ctx.unit_id),
    )
    assert "merge_conflict" not in develop.brief(second_round(conn, ctx)), "a pr run after it merged the base"


def test_develop_resolves_the_conflict_and_the_harness_commits_the_merge(conn, repo):  # noqa: F811
    ctx, _, _ = conflicted(conn, repo)
    resolved = "def add(a, b):\n    return a + b\n"
    ask, seen = coder({"src/calc.py": resolved})
    result = develop.run(second_round(conn, ctx), ask=ask, log=lambda _: None)
    worktree = seen[0][1]["cwd"]
    assert "mid-merge of origin/main" in seen[0][0] and '"merge_conflict"' in seen[0][0]
    assert result.output["changed"] and len(result.output["commit"]) == 40
    assert len(git(worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()) == 3, "a merge commit"
    git(worktree, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    assert (worktree / "src/calc.py").read_text() == resolved and git(worktree, "status", "--porcelain") == ""


LEARNED = "docs/code-factory/calc.me.md"


def test_with_an_override_on_a_docs_file_the_base_brings_in_survives_the_merge_commit(conn, repo):  # noqa: F811
    ctx, _, _ = conflicted(conn, repo, also={LEARNED: "what a learn PR landed\n"})
    override_on()
    ask, seen = coder({"src/calc.py": "def add(a, b):\n    return a + b\n"})
    result = develop.run(second_round(conn, ctx), ask=ask, log=lambda _: None)
    worktree = seen[0][1]["cwd"]
    assert result.output["changed"] and len(git(worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()) == 3
    assert (worktree / LEARNED).read_text() == "what a learn PR landed\n"
    git(worktree, "diff", "--quiet", "origin/main", "--", LEARNED)
    assert git(worktree, "status", "--porcelain") == ""


def test_with_an_override_on_develop_editing_a_docs_file_from_the_base_is_restored_and_fails(conn, repo):  # noqa: F811
    ctx, _, _ = conflicted(conn, repo, also={LEARNED: "what a learn PR landed\n"})
    override_on()
    ask, seen = coder({"src/calc.py": "def add(a, b):\n    return a + b\n", LEARNED: "develop's own take\n"})
    with pytest.raises(RuntimeError, match="docs/code-factory"):
        develop.run(second_round(conn, ctx), ask=ask, log=lambda _: None)
    worktree = seen[0][1]["cwd"]
    assert not (worktree / LEARNED).exists(), "put back as at HEAD, where the file isn't"
    assert git(worktree, "log", "--format=%H", "origin/main..HEAD", "--merges") == "", "no merge commit"


def test_develop_that_leaves_conflict_markers_fails_and_aborts_the_merge(conn, repo):  # noqa: F811
    ctx, _, _ = conflicted(conn, repo)
    ask, seen = coder({})
    with pytest.raises(RuntimeError, match="conflict markers"):
        develop.run(second_round(conn, ctx), ask=ask, log=lambda _: None)
    assert not merging(seen[0][1]["cwd"])


def test_a_repo_outside_repos_allow_gets_no_pr(conn, repo):  # noqa: F811
    from cfl import ops

    ctx = through_review(conn)
    ops.set_config(conn, "repos.allow", ["acme/actions"])
    fake = FakeGh()
    with pytest.raises(RuntimeError, match=r"isn't in repos\.allow"):
        pr.run(ctx, gh=fake, ask=titled("x"))
    assert fake.calls == []
