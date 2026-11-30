"""post: one COMMENT review on someone's PR from the review step's output; inline on diff lines, the rest
in the summary; never approve or request changes, never twice, never a model."""

import json
import subprocess
from pathlib import Path

import pytest
from conftest import git
from test_develop_checks import FIXED, repo  # noqa: F401  (the repo fixture)

from cfl import post, steps, store, workspace

URL = "https://github.com/acme/calc/pull/7#pullrequestreview-1"

DIFF = """\
diff --git a/a.py b/a.py
index 1..2 100644
--- a/a.py
+++ b/a.py
@@ -1,3 +1,4 @@
 one
-two
+TWO
+two and a half
 three
@@ -10,2 +11,2 @@ def f():
 ten
-eleven
+ELEVEN
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-x
-y
diff --git a/b.py b/b.py
--- a/b.py
+++ b/b.py
@@ -3 +3,0 @@
-three
@@ -5 +4 @@
-five
+four
"""


def finding(fid, severity, line, on_base=False):
    return {
        "id": fid,
        "severity": severity,
        "file": "src/calc.py",
        "line": line,
        "text": f"text of {fid}",
        "already_on_base": on_base,
    }


def test_only_right_side_hunk_lines_are_anchorable():
    anchors = post.anchorable(DIFF)
    assert anchors["a.py"] == {1, 2, 3, 4, 11, 12}
    assert anchors["b.py"] == {4}
    assert "gone.py" not in anchors and "/dev/null" not in anchors

    on_diff = {**finding("f1", "nit", 2), "file": "a.py"}
    on_base = {**finding("f2", "nit", 2, on_base=True), "file": "a.py"}
    off_diff = {**finding("f3", "nit", 6), "file": "a.py"}
    elsewhere = {**finding("f4", "nit", 1), "file": "zzz.py"}
    inline, rest = post.split([on_diff, on_base, off_diff, elsewhere], anchors)
    assert inline == [on_diff]
    assert rest == [on_base, off_diff, elsewhere]


def test_anchors_survive_a_gitconfig_without_diff_prefixes(tmp_path):
    """anchorable reads `+++ b/<path>`; someone's diff.noprefix must not send every comment to the summary."""
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "diff.noprefix", "true")
    (tmp_path / "a.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "1")
    base = git(tmp_path, "rev-parse", "HEAD").strip()
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "2")
    head = git(tmp_path, "rev-parse", "HEAD").strip()
    diff, error = post._diff(tmp_path, {"base": base, "reviewed_sha": head})
    assert error is None and post.anchorable(diff) == {"a.py": {1, 2}}


def test_the_summary_leads_with_previous_findings_and_ends_with_the_marker():
    output = {
        "summary": "A summary.",
        "does_what_was_asked": "yes",
        "previous_findings": [{"id": "f1", "status": "fixed", "how_checked": "read it"}],
        "risks": [
            {"what_breaks": "x", "severity": "should-fix", "tested_by": "nothing", "needs_a_person": "ask"}
        ],
        "before_merge": "nothing",
        "reviewed_sha": "abcdef1234567",
    }
    body = post.summary_body(output, [finding("f9", "nit", 40, on_base=True)], "t-1", "dev")
    assert body.index("### Previous findings") < body.index("A summary.")
    assert "- f1: fixed (read it)" in body
    assert "- **should-fix**: x. Tested by: nothing. Needs a person: ask" in body
    assert "**Before merge:** nothing" in body
    assert "- **nit** `src/calc.py:40`: text of f9 (already on the base)" in body
    assert "reviewed at `abcdef1`" in body and "(@dev)" in body
    assert body.splitlines()[-1] == post.MARKER.format(task_id="t-1")

    quiet = post.summary_body({**output, "previous_findings": [], "risks": []}, [], "t-1", "dev")
    assert "### Previous findings" not in quiet and "### Risks" not in quiet
    assert "### Comments not on a diff line" not in quiet


def test_post_is_a_built_step():
    assert "post" in steps.HANDLERS


class FakeGh:
    def __init__(self, existing=(), rejects=0, fail_on=None):
        self.calls = []
        self.posted = []
        self.existing = list(existing)
        self.rejects = rejects
        self.fail_on = fail_on

    def __call__(self, args, cwd):
        self.calls.append(args)
        if args[:2] == ["api", "user"]:
            return subprocess.CompletedProcess(args, 0, "dev\n", "")
        if args[0] == "api" and args[1].endswith("/reviews") and "POST" not in args:
            return subprocess.CompletedProcess(args, 0, "\n".join(map(json.dumps, self.existing)), "")
        if args[0] == "api" and "POST" in args:
            self.posted.append(json.loads(Path(args[args.index("--input") + 1]).read_text()))
            if self.rejects:
                self.rejects -= 1
                return subprocess.CompletedProcess(args, 1, "", "gh: Validation Failed (HTTP 422)")
            return subprocess.CompletedProcess(args, 0, json.dumps({"html_url": URL, "id": 1}), "")
        raise AssertionError(f"unexpected gh call {args}")


def a_posting(conn, repo, answer=None):  # noqa: F811
    seed = repo / "seed/calc"
    git(seed, "checkout", "-q", "-b", "fix")
    (seed / "src/calc.py").write_text(FIXED)
    git(seed, "commit", "-qam", "fix add")
    git(seed, "push", "-q", "origin", "HEAD:refs/pull/7/head")
    head = git(seed, "rev-parse", "HEAD").strip()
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
    _, base = workspace.prepare_pr(task_id, "acme/calc", 7, log=lambda _: None)
    output = {
        "summary": "Fixes add.",
        "does_what_was_asked": "yes",
        "previous_findings": [],
        "findings": [
            finding("on-diff", "should-fix", 2),
            finding("off-diff", "nit", 40),
            finding("old", "blocking", 1, on_base=True),
        ],
        "risks": [],
        "before_merge": "nothing",
        "tests_run": [],
        "verdict": "changes",
        "reviewed_sha": head,
        "base": base,
    }
    review_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'review', 'finished', %s)"
        " RETURNING id",
        (task_id, unit, json.dumps(output)),
    ).fetchone()[0]
    if answer is not None:
        conn.execute(
            "INSERT INTO decisions (task_id, step_id, kind, question, answer, answered_by, answered_at)"
            " VALUES (%s, %s, 'post_review', 'q', %s, 'dev', now())",
            (task_id, review_id, answer),
        )
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state) VALUES (%s, NULL, 'post', 'running') RETURNING id",
        (task_id,),
    ).fetchone()[0]
    return steps.Context(conn, task_id, None, step_id, 1, None), head


@pytest.mark.pg
def test_a_pr_review_posts_one_comment_review_with_inline_comments_on_diff_lines(conn, repo):  # noqa: F811
    ctx, head = a_posting(conn, repo, answer="post")
    gh = FakeGh()
    result = post.run(ctx, gh=gh)

    assert len(gh.posted) == 1
    payload = gh.posted[0]
    assert payload["event"] == "COMMENT" and payload["commit_id"] == head
    [comment] = payload["comments"]
    assert comment["path"] == "src/calc.py" and comment["line"] == 2 and comment["side"] == "RIGHT"
    assert comment["body"].startswith("**should-fix**")
    assert "### Comments not on a diff line" in payload["body"]
    assert "`src/calc.py:40`" in payload["body"] and "`src/calc.py:1`" in payload["body"]
    assert "text of on-diff" not in payload["body"]
    assert post.MARKER.format(task_id=ctx.task_id) in payload["body"]
    assert result.output["url"] == URL and result.output["login"] == "dev"
    assert result.output["inline"] == 1 and result.output["in_summary"] == 2
    assert not any(call[:2] in (["pr", "review"], ["pr", "merge"], ["pr", "ready"]) for call in gh.calls)
    assert {p["event"] for p in gh.posted} == {"COMMENT"}
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'review_posted'").fetchone()[0] == 1


@pytest.mark.pg
def test_a_rejected_anchor_moves_the_comments_into_the_summary_and_posts_once(conn, repo):  # noqa: F811
    ctx, _ = a_posting(conn, repo)
    gh = FakeGh(rejects=1)
    result = post.run(ctx, gh=gh)

    assert len(gh.posted) == 2
    second = gh.posted[1]
    assert "comments" not in second and second["event"] == "COMMENT"
    assert "`src/calc.py:2`" in second["body"] and "text of on-diff" in second["body"]
    assert result.output["retried_without_inline"] is True

    ctx2, _ = a_posting_again(conn, repo)
    twice = FakeGh(rejects=2)
    with pytest.raises(RuntimeError, match="gh api reviews"):
        post.run(ctx2, gh=twice)
    assert len(twice.posted) == 2


def a_posting_again(conn, repo):  # noqa: F811
    """A second task on the same PR: the fixture's branch and ref already exist."""
    seed = repo / "seed/calc"
    head = git(seed, "rev-parse", "HEAD").strip()
    task_id = store.add_task(
        conn,
        "review it again",
        source="pr",
        source_ref="https://github.com/acme/calc/pull/7",
        kind="pr-review",
        repos=["acme/calc"],
        pipeline=["review", "post"],
    )
    _, base = workspace.prepare_pr(task_id, "acme/calc", 7, log=lambda _: None)
    output = {
        "summary": "s",
        "does_what_was_asked": "yes",
        "previous_findings": [],
        "findings": [finding("on-diff", "should-fix", 2)],
        "risks": [],
        "before_merge": "nothing",
        "tests_run": [],
        "verdict": "changes",
        "reviewed_sha": head,
        "base": base,
    }
    conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'review', 'finished', %s)",
        (task_id, json.dumps(output)),
    )
    step_id = conn.execute(
        "INSERT INTO steps (task_id, step, state) VALUES (%s, 'post', 'running') RETURNING id", (task_id,)
    ).fetchone()[0]
    return steps.Context(conn, task_id, None, step_id, 1, None), head


@pytest.mark.pg
def test_a_review_already_posted_for_the_task_is_not_posted_again(conn, repo):  # noqa: F811
    ctx, _ = a_posting(conn, repo)
    marker = post.MARKER.format(task_id=ctx.task_id)
    mine = {
        "login": "dev",
        "url": "https://github.com/x/y/pull/7#pullrequestreview-9",
        "body": f"hi\n{marker}",
    }

    gh = FakeGh(existing=[mine])
    result = post.run(ctx, gh=gh)
    assert gh.posted == []
    assert result.output["url"] == mine["url"] and result.output["already_posted"] is True

    for not_mine in ({**mine, "login": "someone"}, {**mine, "body": "no marker here"}):
        gh = FakeGh(existing=[not_mine])
        assert post.run(ctx, gh=gh).output["already_posted"] is False
        assert len(gh.posted) == 1


@pytest.mark.pg
@pytest.mark.parametrize("answer", ["Drop", "DROP", "drop.", " drop! "])
def test_a_drop_in_any_case_posts_nothing(conn, repo, answer):  # noqa: F811
    ctx, _ = a_posting(conn, repo, answer=answer)
    gh = FakeGh()
    result = post.run(ctx, gh=gh)

    assert gh.posted == [] and gh.calls == []
    assert result.output["posted"] is False and result.output["dropped"] is True
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'review_posted'").fetchone()[0] == 0


@pytest.mark.pg
@pytest.mark.parametrize("answer", ["Post", "POST.", " post "])
def test_a_post_in_any_case_posts_the_review_as_is(conn, repo, answer):  # noqa: F811
    ctx, _ = a_posting(conn, repo, answer=answer)
    gh = FakeGh()
    result = post.run(ctx, gh=gh)

    [payload] = gh.posted
    assert len(payload["comments"]) == 1 and "Post" not in payload["body"].splitlines()[0]
    assert result.output["edited"] is False


@pytest.mark.pg
def test_an_edited_answer_is_posted_as_the_body_without_inline_comments(conn, repo):  # noqa: F811
    text = "Looks right, but add a test for subtraction."
    ctx, _ = a_posting(conn, repo, answer=f"edit: {text}")
    gh = FakeGh()
    result = post.run(ctx, gh=gh)

    [payload] = gh.posted
    assert payload["body"].startswith(text)
    assert payload["body"].splitlines()[-1] == post.MARKER.format(task_id=ctx.task_id)
    assert "comments" not in payload and payload["event"] == "COMMENT"
    assert result.output["edited"] is True
    assert result.output["in_summary"] == 0, "the body is the person's text, not the findings"


@pytest.mark.pg
def test_a_rejected_edited_or_summary_only_post_retries_once_without_commit_id(conn, repo):  # noqa: F811
    """A head force-pushed while the task waited at the gate makes GitHub reject commit_id (422):
    the retry runs whether or not there were inline comments."""
    text = "Looks right, but add a test for subtraction."
    ctx, _ = a_posting(conn, repo, answer=f"edit: {text}")
    gh = FakeGh(rejects=1)
    result = post.run(ctx, gh=gh)

    first, second = gh.posted
    assert "commit_id" in first and "commit_id" not in second and "comments" not in second
    assert second["body"].startswith(text) and second["event"] == "COMMENT"
    assert result.output["retried_without_inline"] is True


@pytest.mark.pg
@pytest.mark.parametrize("answer", ["yes", "ok", "post it", "`post`"])
def test_an_answer_that_is_not_post_drop_or_an_edit_is_never_posted_as_the_review(conn, repo, answer):  # noqa: F811
    ctx, _ = a_posting(conn, repo, answer=answer)
    gh = FakeGh()
    with pytest.raises(RuntimeError, match="nothing posted"):
        post.run(ctx, gh=gh)
    assert gh.posted == []


@pytest.mark.pg
def test_the_operator_cant_record_an_ambiguous_post_review_answer(conn, repo):  # noqa: F811
    from cfl import ops

    ctx, _ = a_posting(conn, repo)
    review_id = conn.execute(
        "SELECT id FROM steps WHERE task_id = %s AND step = 'review'", (ctx.task_id,)
    ).fetchone()[0]
    store.ask(conn, ctx.task_id, "post_review", review_id, None)
    decision_id = conn.execute("SELECT id FROM decisions WHERE task_id = %s", (ctx.task_id,)).fetchone()[0]
    with pytest.raises(ops.Refused, match="'edit: '"):
        ops.answer(conn, decision_id, "yes")
    assert ops.answer(conn, decision_id, "Post.")["recorded"]
    assert conn.execute("SELECT answer FROM decisions WHERE id = %s", (decision_id,)).fetchone() == ("post",)


def test_a_quoted_non_ascii_path_still_gets_anchors():
    diff = '--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n@@ -1 +1,2 @@\n x = 1\n+y = 2\n'
    assert post.anchorable(diff) == {"café.py": {1, 2}}


def test_a_missing_worktree_is_reported_not_silent(tmp_path):
    assert post._diff(tmp_path / "gone", {"base": "a", "reviewed_sha": "b"}) == (
        "",
        "the PR's worktree is gone",
    )


@pytest.mark.pg
def test_a_stacked_pr_diffs_against_its_own_base_branch(conn, repo):  # noqa: F811
    seed = repo / "seed/calc"
    git(seed, "checkout", "-q", "-b", "stack")
    (seed / "src/extra.py").write_text("z = 1\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "the PR below")
    git(seed, "push", "-q", "origin", "stack")
    stack_tip = git(seed, "rev-parse", "HEAD").strip()
    (seed / "src/calc.py").write_text(FIXED)
    git(seed, "commit", "-qam", "the stacked PR")
    git(seed, "push", "-q", "origin", "HEAD:refs/pull/8/head")
    _, base = workspace.prepare_pr("t-stack", "acme/calc", 8, log=lambda _: None, base_ref="stack")
    assert base == stack_tip, "the PR's base branch, not FACTORY.md's main"
    _, main_base = workspace.prepare_pr("t-stack2", "acme/calc", 8, log=lambda _: None)
    assert main_base != stack_tip
