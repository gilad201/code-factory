"""The sessions the factory keeps (sessions.py): the id is on the step row before the run, a failed run keeps
it, another backend keeps none; and once the task is over, the steps' own sessions are deleted."""

import json
from pathlib import Path

import pytest

from cfl import ops, runner, sessions, steps, store

pytestmark = pytest.mark.pg


def a_step(conn, task_id, step="review"):
    return conn.execute(
        "INSERT INTO steps (task_id, step, state) VALUES (%s, %s, 'running') RETURNING id", (task_id, step)
    ).fetchone()[0]


def test_a_claude_runs_session_is_on_its_row_before_it_runs_and_a_failed_run_keeps_it(conn, tmp_path):
    task_id = store.add_task(conn, "x")
    step_id = a_step(conn, task_id)
    ctx = steps.Context(conn, task_id, None, step_id, 1, tmp_path)
    kept = sessions.keep(ctx, tmp_path, "opus")
    assert kept["keep_session"] and kept["session_id"]
    row = conn.execute("SELECT output FROM steps WHERE id = %s", (step_id,)).fetchone()[0]
    assert row == {"session": {"id": kept["session_id"], "cwd": str(tmp_path)}}
    runner.finish(conn, step_id, "failed", exit_code=0, error="ClaudeFailed: over the budget")
    after = conn.execute("SELECT state, output FROM steps WHERE id = %s", (step_id,)).fetchone()
    assert after == ("failed", row), "the failure keeps the session to attach to"
    assert sessions.keep(steps.Context(conn, task_id, None, a_step(conn, task_id), 1, tmp_path), tmp_path, "codex:gpt-6-luna") == {
        "keep_session": True
    }, "Codex keeps none"


def session_file(session_id: str, folder: str = "-work-x") -> Path:
    path = sessions.root() / folder / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    return path


def with_sessions(conn, task_id, *ids):
    for i in ids:
        conn.execute(
            "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'develop', 'finished', %s)",
            (task_id, json.dumps({"session": {"id": i, "cwd": "/work/x"}})),
        )
    return [session_file(i) for i in ids]


def test_a_closed_or_stopped_task_forgets_its_steps_sessions_and_not_yours(conn):
    task_id = store.add_task(conn, "x")
    files = with_sessions(conn, task_id, "s-plan", "s-dev")
    subagents = sessions.root() / "-work-x" / "s-dev"
    subagents.mkdir()
    yours = session_file("s-yours")  # made in cfl attach: not on a step row
    store.set_state(conn, task_id, "failed", "boom")
    ops.close(conn, task_id, "fixed by hand")
    assert not any(f.exists() for f in files) and not subagents.exists() and yours.exists()
    event = conn.execute("SELECT data FROM events WHERE task_id = %s AND kind = 'sessions_removed'", (task_id,))
    assert event.fetchone()[0] == {"sessions": 2, "files": 2}
    other = store.add_task(conn, "y")
    (kept,) = with_sessions(conn, other, "s-other")
    ops.stop(conn, other)
    assert not kept.exists()


def test_a_done_task_forgets_them_once_no_pr_is_open(conn):
    task_id = store.add_task(conn, "x")
    (kept,) = with_sessions(conn, task_id, "s-dev")
    unit = conn.execute(
        "INSERT INTO units (task_id, repo, state, pr_url) VALUES (%s, 'acme/calc', 'pr', 'https://github.com/acme/calc/pull/1')"
        " RETURNING id",
        (task_id,),
    ).fetchone()[0]
    store.set_state(conn, task_id, "done", None)
    sessions.forget_if_over(conn, task_id)
    assert kept.exists(), "cfl redo can still open it while its PR is open"
    store.record_merge(conn, unit, None, None)
    sessions.forget_if_over(conn, task_id)
    assert not kept.exists()
