"""explore: an optional read-only run before plan. Its session is kept, a checkpoint always follows it, plan
builds on what it found, and `cfl ask` asks a task's saved session (or the code) a question."""

import json

import pytest
import test_plan
from test_plan import model_plans, run_plan, unit

from cfl import attach, explore, ops, steps, store
from cfl.claude import Answer
from cfl.pipeline import Decide, Decision, Run, Snapshot, Start, Task, next_step

repos = test_plan.repos  # the plan tests' repos fixture: plan runs here too

FOUND = {
    "summary": "the split rounds each share down",
    "where": ["src/split.py: split_bill"],
    "findings": [{"finding": "no test covers 3 people", "where": "tests/test_split.py"}],
    "options": [
        {"option": "give the leftover cents to the first", "tradeoffs": "simple", "recommended": True},
        {"option": "round half even", "tradeoffs": "still loses a cent", "recommended": False},
    ],
    "questions": [{"question": "who gets the extra cent?", "suggested_answer": "the first person"}],
}


def test_explore_is_always_followed_by_a_checkpoint_then_plan():
    run = Run(2, "explore", "finished", None, 1)
    task = Task("t-1", "running", ("explore", "plan", "develop"))
    runs = (Run(1, "classify", "finished", None, 1), run)
    assert next_step(Snapshot(task, (), runs, ())) == [Decide("checkpoint", run.id)]
    go_on = Decision(3, "checkpoint", run.id, answer="continue")
    assert next_step(Snapshot(task, (), runs, (go_on,))) == [Start("plan")]


@pytest.mark.pg
def test_explore_reads_read_only_keeps_its_session_and_plan_builds_on_it(conn, repos):
    task_id = store.add_task(conn, "fix the split", kind="bug", repos=["acme/api"], pipeline=["explore", "plan"])
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return Answer(dict(FOUND), "", "claude-opus-5-5", 0.4, 1000, 100, session_id="s-explore")

    step = conn.execute("INSERT INTO steps (task_id, step) VALUES (%s, 'explore') RETURNING id", (task_id,)).fetchone()[0]
    result = explore.run(steps.Context(conn, task_id, None, step, 1, None), ask=ask, log=lambda _: None)
    prompt, kw = seen[0]
    assert kw["tools"] == ("Read", "Grep", "Glob") and kw["permission_mode"] == "plan" and kw["keep_session"]
    assert "You explore a code change" in kw["append_system"] and '"title": "fix the split"' in prompt
    assert result.output["session"] == {"id": "s-explore", "cwd": str(kw["cwd"])}
    assert "- give the leftover cents to the first (recommended): simple" in result.output["markdown"]
    conn.execute(
        "UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(result.output), step)
    )
    decision = store.ask(conn, task_id, "checkpoint", step, None)
    question = conn.execute("SELECT question FROM decisions WHERE id = %s", (decision,)).fetchone()[0]
    assert "cfl attach fix-split explore" in question

    plans, planned = model_plans(unit("acme/api"))
    run_plan(conn, task_id, plans)
    assert "<explore>" in planned[0][0] and "who gets the extra cent?" in planned[0][0]
    assert "s-explore" not in planned[0][0], "plan gets the findings, not explore's bookkeeping"


@pytest.mark.pg
def test_cfl_add_explore_puts_it_first_and_add_step_and_redo_know_it(conn):
    task_id = ops.add_tasks(conn, [{"text": "fix the split", "kind": "bug", "explore": True}])["added"][0]["id"]
    pipeline = conn.execute("SELECT pipeline FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    assert pipeline[0] == "explore"
    other = store.add_task(conn, "x", kind="bug", pipeline=["plan", "develop"])
    assert ops.add_step(conn, other, "explore")["pipeline"] == ["explore", "plan", "develop"]
    for step in ("explore", "plan", "develop"):
        conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, %s, 'finished')", (other, step))
    ops.redo(conn, other, "explore")
    marks = conn.execute("SELECT redo FROM tasks WHERE id = %s", (other,)).fetchone()[0]
    assert [s for s, _ in marks] == ["explore", "plan", "develop"], "new findings: a new plan, then a develop round"


@pytest.mark.pg
def test_ask_asks_the_latest_saved_session_as_a_copy_or_reads_the_code_without_one(conn, tmp_path):
    folder = tmp_path / "read"
    folder.mkdir()
    task_id = store.add_task(conn, "fix the split", repos=["acme/api"], pipeline=["explore", "plan"])
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return Answer(None, " The first person. \n", "claude-opus-5-5", 0.05, 10, 10)

    session = {"id": "s-explore", "cwd": str(folder)}
    conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'explore', 'finished', %s)",
        (task_id, json.dumps({"summary": "x", "session": session})),
    )
    reply = attach.ask_task(conn, task_id, "who gets the extra cent?", ask=ask)
    assert reply == {"task_id": task_id, "session": "explore", "answer": "The first person.", "cost_usd": 0.05}
    prompt, kw = seen[0]
    assert kw["resume"] == "s-explore" and kw["cwd"] == folder and kw["permission_mode"] == "dontAsk"
    assert "Edit" not in kw["tools"] and "Bash(git status *)" in kw["allowed_tools"]
    assert "look at it again" in prompt, "the session may predate what the factory committed since"
    assert "who gets the extra cent?" in prompt and not kw.get("keep_session"), "a copy that isn't kept"
    task = ops.task(conn, task_id)
    assert task["cost_usd"] == pytest.approx(0.05) == task["asked_cost_usd"], "what asking cost is the task's"
    assert ops.costs(conn, "today", task_id)["total"]["cost_usd"] == pytest.approx(0.05)
    with pytest.raises(ops.Refused, match="no saved develop session"):
        attach.ask_task(conn, task_id, "why?", step="develop", ask=ask)
