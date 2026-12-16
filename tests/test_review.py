"""review: one step for the factory's own change and for someone's PR; read-only; the harness sets the
verdict; a second round verifies the first's findings."""

import json

import pytest
from conftest import git, make_repo
from test_develop_checks import FACTORY, FIXED, SKILL, TEST, approved_plan, coder, planned_unit, unit_ctx

from cfl import develop, review, steps, store
from cfl.claude import Answer

pytestmark = pytest.mark.pg


def finding(severity, on_base=False, fid="f1"):
    return {
        "id": fid,
        "severity": severity,
        "file": "src/calc.py",
        "line": 2,
        "text": "x",
        "already_on_base": on_base,
    }


@pytest.mark.parametrize(
    ("findings", "verdict"),
    [
        ([], "approve"),
        ([finding("nit")], "approve"),
        ([finding("blocking", on_base=True)], "approve"),
        ([finding("should-fix")], "changes"),
        ([finding("nit"), finding("blocking", fid="f2")], "changes"),
    ],
)
def test_only_a_real_problem_this_change_brings_sends_it_back(findings, verdict):
    assert review.verdict(findings) == verdict


def reviewer(findings=(), previous_findings=()):
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        out = {
            "summary": "s",
            "does_what_was_asked": "yes",
            "previous_findings": list(previous_findings),
            "findings": list(findings),
            "risks": [],
            "before_merge": "nothing",
            "tests_run": [],
        }
        return Answer(out, "", "claude-opus-5-5", 0.6, 40000, 2000)

    return ask, seen


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    make_repo(
        tmp_path,
        "calc",
        {
            "docs/code-factory/FACTORY.md": FACTORY,
            "src/__init__.py": "",
            "src/calc.py": "def add(a, b):\n    return a - b\n",
            "tests/__init__.py": "",
            ".gitignore": "__pycache__/\n",
            ".mcp.json": "{}",
        },
    )
    return tmp_path


def review_step(conn, ctx, rnd, ask):
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'review', %s) RETURNING id",
        (ctx.task_id, ctx.unit_id, rnd),
    ).fetchone()[0]
    result = review.run(
        steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, rnd, None), ask=ask, log=lambda _: None
    )
    conn.execute(
        "UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(result.output), step_id)
    )
    return result


def test_the_factorys_change_is_reviewed_read_only_against_the_brief(conn, repo):
    ctx = unit_ctx(conn)
    develop.run(ctx, ask=coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})[0], log=lambda _: None)
    conn.execute("UPDATE steps SET state = 'finished' WHERE id = %s", (ctx.step_id,))
    ask, seen = reviewer([finding("should-fix")])
    result = review_step(conn, ctx, 1, ask)

    prompt, kw = seen[0]
    assert kw["model"] == "opus" and kw["permission_mode"] == "dontAsk"
    assert kw["keep_session"] and kw["session_id"], "kept, so attaching to a failed review resumes it"
    assert not any(t.startswith(("Edit", "Write")) for t in kw["allowed_tools"])
    assert "Bash(git diff *)" in kw["allowed_tools"]
    assert "the code factory's change" in prompt and '"brief"' in prompt and "git diff " in prompt
    assert "headless" in kw["append_system"] and "## Step 3 — Risk" in kw["append_system"]
    assert result.output["verdict"] == "changes"
    assert result.output["reviewed_sha"] == git(kw["cwd"], "rev-parse", "HEAD").strip()


def reviewed_with_operator_edits(conn, file):
    """A developed unit whose approved plan leaves the skill file to the operator; the reviewer finds
    a should-fix on `file`."""
    ctx = unit_ctx(conn)
    approved_plan(conn, ctx.task_id, planned_unit())
    develop.run(ctx, ask=coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})[0], log=lambda _: None)
    conn.execute("UPDATE steps SET state = 'finished' WHERE id = %s", (ctx.step_id,))
    found = {**finding("should-fix"), "file": file}
    ask, seen = reviewer([found])
    return ctx, found, review_step(conn, ctx, 1, ask), seen[0][0]


def test_a_finding_on_an_operator_edit_goes_to_the_operator_and_one_off_the_list_still_sends_it_back(conn, repo):
    ctx, found, result, prompt = reviewed_with_operator_edits(conn, SKILL["path"])
    assert result.output["verdict"] == "approve" and result.output["findings"] == []
    assert result.output["operator_edit_findings"] == [found]
    assert "operator_edits are edits to decision-path files" in prompt

    # a review written before this change still lists it: develop's next brief doesn't carry it back
    old = [found, {**finding("blocking", fid="f2"), "file": "src/db/x.py"}]
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, round, output) VALUES (%s, %s, 'review', 'finished', 1, %s)",
        (ctx.task_id, ctx.unit_id, json.dumps({"verdict": "changes", "findings": old})),
    )
    dev2 = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'develop', 2) RETURNING id",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()[0]
    brief = develop.brief(steps.Context(conn, ctx.task_id, ctx.unit_id, dev2, 2, None))
    assert [f["id"] for f in brief["review_findings"]] == ["f2"]

    _, _, other, _ = reviewed_with_operator_edits(conn, "src/db/x.py")
    assert other.output["verdict"] == "changes" and other.output["operator_edit_findings"] == []


def test_round_two_gets_the_first_review_the_diff_since_and_develops_reply(conn, repo):
    ctx = unit_ctx(conn)
    develop.run(ctx, ask=coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})[0], log=lambda _: None)
    conn.execute("UPDATE steps SET state = 'finished' WHERE id = %s", (ctx.step_id,))
    first = review_step(conn, ctx, 1, reviewer([finding("should-fix"), finding("nit", fid="n1")])[0])

    dev2 = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'develop', 2) RETURNING id",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()[0]
    ctx2 = steps.Context(conn, ctx.task_id, ctx.unit_id, dev2, 2, None)
    assert [f["id"] for f in develop.brief(ctx2)["review_findings"]] == ["f1"], (
        "nits never go back to develop"
    )
    out = develop.run(ctx2, ask=coder({"src/calc.py": FIXED + "\n# clearer\n"})[0], log=lambda _: None).output
    conn.execute("UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(out), dev2))

    ask, seen = reviewer(previous_findings=[{"id": "f1", "status": "fixed", "how_checked": "read it"}])
    second = review_step(conn, ctx, 2, ask)
    prompt = seen[0][0]
    assert "<previous_review>" in prompt and f"git diff {first.output['reviewed_sha']}.." in prompt
    assert "<author_reply>" in prompt and "add adds" in prompt
    assert second.output["verdict"] == "approve"


def test_someones_pr_is_reviewed_at_its_head_with_the_same_step(conn, repo):
    seed = repo / "seed/calc"
    git(seed, "checkout", "-q", "-b", "fix")
    (seed / "src/calc.py").write_text(FIXED)
    git(seed, "commit", "-qam", "fix add")
    git(seed, "push", "-q", "origin", "HEAD:refs/pull/7/head")
    pr_head = git(seed, "rev-parse", "HEAD").strip()

    task_id = store.add_task(
        conn,
        "review it",
        source="pr",
        source_ref="https://github.com/acme/calc/pull/7",
        kind="pr-review",
        repos=["acme/calc"],
        pipeline=["review", "post"],
    )
    unit = conn.execute(
        "INSERT INTO units (task_id, repo) VALUES (%s, 'acme/calc') RETURNING id", (task_id,)
    ).fetchone()[0]
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step) VALUES (%s, %s, 'review') RETURNING id", (task_id, unit)
    ).fetchone()[0]
    ask, seen = reviewer()
    result = review.run(steps.Context(conn, task_id, unit, step_id, 1, None), ask=ask, log=lambda _: None)

    prompt, kw = seen[0]
    assert "someone's pull request" in prompt
    assert result.output["reviewed_sha"] == pr_head
    assert not (kw["cwd"] / ".mcp.json").exists(), "the same take-outs as the factory's own worktrees"


def test_a_task_that_only_references_a_pr_reviews_its_own_change(conn, repo):
    seed = repo / "seed/calc"
    git(seed, "checkout", "-q", "-b", "fix")
    (seed / "src/calc.py").write_text(FIXED)
    git(seed, "commit", "-qam", "fix add")
    git(seed, "push", "-q", "origin", "HEAD:refs/pull/7/head")

    task_id = store.add_task(
        conn,
        "follow up",
        source="pr",
        source_ref="https://github.com/acme/calc/pull/7",
        kind="bug",
        repos=["acme/calc"],
    )
    unit = conn.execute(
        "INSERT INTO units (task_id, repo) VALUES (%s, 'acme/calc') RETURNING id", (task_id,)
    ).fetchone()[0]
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step) VALUES (%s, %s, 'review') RETURNING id", (task_id, unit)
    ).fetchone()[0]
    ask, seen = reviewer()
    with pytest.raises(RuntimeError, match="develop hasn't run"):
        review.run(steps.Context(conn, task_id, unit, step_id, 1, None), ask=ask, log=lambda _: None)
    assert seen == []


def test_a_pr_review_task_without_a_pr_url_fails_with_why_not_a_missing_worktree(conn):
    task_id = store.add_task(
        conn, "review the login flow", kind="pr-review", repos=["acme/calc"], pipeline=["review", "post"]
    )
    unit = conn.execute(
        "INSERT INTO units (task_id, repo) VALUES (%s, 'acme/calc') RETURNING id", (task_id,)
    ).fetchone()[0]
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step) VALUES (%s, %s, 'review') RETURNING id", (task_id, unit)
    ).fetchone()[0]
    ask, seen = reviewer()
    with pytest.raises(RuntimeError, match="needs a GitHub PR URL"):
        review.run(steps.Context(conn, task_id, unit, step_id, 1, None), ask=ask, log=lambda _: None)
    assert seen == []


def test_the_review_runs_the_shared_pr_review_skill_headless(tmp_path):
    from cfl import instructions

    text, sources = instructions.resolve("review", {"acme/calc": tmp_path})
    assert sources == ["code-factory:prompts/review.md", "code-factory:.claude/skills/pr-review/SKILL.md"]
    assert text.index("Skip Step 0") < text.index("## Step 1 — Load repo context")
    assert "Never merge" in text

