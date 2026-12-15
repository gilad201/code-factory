"""ready: mark the draft PR ready for a person to review and merge. Never merges, reviews, edits or pushes."""

import json
import subprocess

import pytest
from test_develop_checks import approved_plan, planned_unit

from cfl import config, pipeline, ready, steps, store

pytestmark = pytest.mark.pg

URL = "https://github.com/acme/calc/pull/12"


def view(draft=True, state="OPEN"):
    return {"isDraft": draft, "state": state, "headRefOid": "abc123"}


class FakeGh:
    """gh: one scripted `pr view` response, and `pr ready`. Anything else is a test failure."""

    def __init__(self, seen, ready_code=0):
        self.seen = seen
        self.ready_code = ready_code
        self.calls = []

    def __call__(self, args, cwd):
        self.calls.append(args)
        if args[:2] == ["pr", "view"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(self.seen), "")
        if args[:2] == ["pr", "ready"]:
            return subprocess.CompletedProcess(args, self.ready_code, "", "not allowed" if self.ready_code else "")
        raise AssertionError(f"unexpected gh call: {args}")

    def ran(self, *prefix):
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


@pytest.fixture
def ctx(conn, tmp_path):
    conn.execute("INSERT INTO tasks (id, title, source) VALUES ('t-1', 'x', 'text')")
    unit_id = conn.execute(
        "INSERT INTO units (task_id, repo, pr_url, worktree) VALUES ('t-1', 'acme/calc', %s, %s) RETURNING id",
        (URL, str(tmp_path)),
    ).fetchone()[0]
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step) VALUES ('t-1', %s, 'ready') RETURNING id", (unit_id,)
    ).fetchone()[0]
    return steps.Context(conn, "t-1", unit_id, step_id, 1, tmp_path)


def run(ctx, gh):
    return ready.run(ctx, gh=gh, log=lambda _: None)


def ask_review(conn, ctx, out):
    conn.execute("UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(out), ctx.step_id))
    store.ask(conn, "t-1", "pr_human_review", ctx.step_id, ctx.unit_id)
    return conn.execute("SELECT question FROM decisions WHERE kind = 'pr_human_review'").fetchone()[0]


def test_ready_is_a_built_step():
    assert "ready" in steps.HANDLERS


def test_a_draft_is_marked_ready_and_a_person_is_asked_to_review_and_merge_it(conn, ctx):
    gh = FakeGh(view())
    result = run(ctx, gh)

    assert ["pr", "ready", URL] in gh.calls
    out = result.output
    assert out["skipped"] is False and out["marked_ready"] is True and out["pr_url"] == URL
    assert out["head_sha"] == "abc123"
    assert result.model is None and result.cost_usd is None, "no model, no cost"
    assert pipeline.needs_person(out)
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'pr_ready'").fetchone() == (1,)
    for forbidden in (("pr", "merge"), ("pr", "review"), ("pr", "edit")):
        assert gh.ran(*forbidden) == [], forbidden

    question = ask_review(conn, ctx, out)
    assert URL in question and "merge it on GitHub" in question and "The factory never merges." in question


def test_operator_edits_keep_the_pr_a_draft_and_the_decision_lists_them(conn, ctx):
    skill = {"path": ".claude/skills/x/SKILL.md", "change": "say so"}
    approved_plan(conn, "t-1", {**planned_unit(), "operator_edits": [skill]})
    gh = FakeGh(view())
    out = run(ctx, gh).output

    assert gh.ran("pr", "ready") == []
    assert out["marked_ready"] is False and out["operator_edits"] == [skill] and out["pr_url"] == URL
    assert pipeline.needs_person(out)
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'pr_ready'").fetchone() == (0,)

    question = ask_review(conn, ctx, out)
    assert ".claude/skills/x/SKILL.md" in question and "mark it ready" in question and "say so" in question


def test_operator_edits_are_asked_about_even_when_the_ready_step_is_off(conn, ctx):
    config.set_runtime(conn, "pr.ready_after_review", False)
    skill = {"path": ".claude/skills/x/SKILL.md", "change": "say so"}
    approved_plan(conn, "t-1", {**planned_unit(), "operator_edits": [skill]})
    out = run(ctx, FakeGh(view())).output
    assert out["skipped"] is True and out["operator_edits"] == [skill] and pipeline.needs_person(out)


def test_ready_after_review_off_leaves_the_draft_and_asks_no_one(conn, ctx):
    config.set_runtime(conn, "pr.ready_after_review", False)
    gh = FakeGh(view())
    out = run(ctx, gh).output
    assert gh.calls == []
    assert out["skipped"] is True and out["marked_ready"] is False
    assert "pr.ready_after_review is off" in out["note"]
    assert not pipeline.needs_person(out)


def test_an_already_ready_pr_is_not_marked_again_and_a_closed_one_fails(conn, ctx):
    gh = FakeGh(view(draft=False))
    assert run(ctx, gh).output["marked_ready"] is True
    assert gh.ran("pr", "ready") == []
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'pr_ready'").fetchone() == (0,)

    with pytest.raises(RuntimeError, match="is closed"):
        run(ctx, FakeGh(view(state="CLOSED")))
    with pytest.raises(RuntimeError, match="gh pr ready: not allowed"):
        run(ctx, FakeGh(view(), ready_code=1))


def test_a_merged_pr_is_skipped(ctx):
    gh = FakeGh(view(draft=False, state="MERGED"))
    out = run(ctx, gh).output
    assert out["skipped"] is True and "already merged" in out["note"]
    assert gh.ran("pr", "ready") == []
    assert not pipeline.needs_person(out)


def test_a_unit_without_a_pr_url_fails(conn, ctx):
    conn.execute("UPDATE units SET pr_url = NULL WHERE id = %s", (ctx.unit_id,))
    with pytest.raises(RuntimeError, match="no PR URL"):
        run(ctx, FakeGh(view()))


def test_a_skipped_review_keeps_the_pr_a_draft_for_a_person(conn, ctx):
    conn.execute("UPDATE tasks SET skip = '{review}' WHERE id = 't-1'")
    gh = FakeGh(view())
    out = run(ctx, gh).output
    assert gh.ran("pr", "ready") == [] and out["marked_ready"] is False and out["skipped_steps"] == ["review"]
    assert pipeline.needs_person(out), "the person is asked, with the PR still a draft"
