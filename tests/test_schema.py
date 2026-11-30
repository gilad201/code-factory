"""The state schema, against a real Postgres (cfl up, or CFL_TEST_DSN). Skipped when there is none."""

import psycopg
import pytest

from cfl import db, store

pytestmark = pytest.mark.pg


def test_the_schema_applies_twice(conn):
    db.apply_schema(conn)
    db.apply_schema(conn)


def test_events_are_append_only(conn):
    db.apply_schema(conn)
    event_id = db.event(conn, "task_added", task_id="t-1", title="x")
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        conn.execute("UPDATE events SET kind = 'y' WHERE id = %s", (event_id,))
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        conn.execute("DELETE FROM events WHERE id = %s", (event_id,))


def test_an_answer_needs_its_time_and_a_kind_must_be_known(conn):
    db.apply_schema(conn)
    conn.execute("INSERT INTO tasks (id, title, source) VALUES ('t-1', 'x', 'text')")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO decisions (task_id, kind, question, answer) VALUES ('t-1', 'question', 'q', 'a')"
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO decisions (task_id, kind, question) VALUES ('t-1', 'guess', 'q')")
    conn.execute("INSERT INTO decisions (task_id, kind, question) VALUES ('t-1', 'claude_edits', 'q')")


def test_the_schema_applies_twice_and_keeps_every_kind(conn):
    db.apply_schema(conn)
    conn.execute("INSERT INTO tasks (id, title, source) VALUES ('t-1', 'x', 'text')")
    for kind in ("plan_approval", "question", "review_dispute", "pr_human_review", "post_review"):
        conn.execute("INSERT INTO decisions (task_id, kind, question) VALUES ('t-1', %s, 'q')", (kind,))
    conn.execute("INSERT INTO decisions (task_id, kind, question) VALUES ('t-1', 'claude_edits', 'q')")
    conn.execute("INSERT INTO decisions (task_id, kind, question) VALUES ('t-1', 'take_issue', 'q')")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO decisions (task_id, kind, question) VALUES ('t-1', 'guess', 'q')")


def test_a_state_from_before_closed_takes_a_closed_task_after_the_schema_applies(conn):
    db.apply_schema(conn)
    old = "'new','ready','running','waiting','paused','done','failed','stopped'"
    conn.execute("ALTER TABLE tasks DROP CONSTRAINT tasks_state_check")
    conn.execute(f"ALTER TABLE tasks ADD CONSTRAINT tasks_state_check CHECK (state IN ({old}))")
    conn.execute("INSERT INTO tasks (id, title, source, state) VALUES ('t-1', 'x', 'text', 'failed')")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE tasks SET state = 'closed' WHERE id = 't-1'")
    db.apply_schema(conn)
    db.apply_schema(conn)
    conn.execute("UPDATE tasks SET state = 'closed' WHERE id = 't-1'")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE tasks SET state = 'nope' WHERE id = 't-1'")


def test_a_state_from_before_closed_units_takes_a_closed_unit_after_the_schema_applies(conn):
    db.apply_schema(conn)
    old = "'pending','running','waiting','pr','merged','failed','stopped'"
    conn.execute("ALTER TABLE units DROP CONSTRAINT units_state_check")
    conn.execute(f"ALTER TABLE units ADD CONSTRAINT units_state_check CHECK (state IN ({old}))")
    conn.execute("INSERT INTO tasks (id, title, source) VALUES ('t-1', 'x', 'text')")
    conn.execute("INSERT INTO units (task_id, repo, state) VALUES ('t-1', 'acme/x', 'pr')")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE units SET state = 'closed'")
    db.apply_schema(conn)
    db.apply_schema(conn)
    conn.execute("UPDATE units SET state = 'closed'")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE units SET state = 'nope'")


def test_a_write_notifies_cfl_changed_and_a_no_op_update_does_not(conn, pg_dsn):
    listener, schema = db.listen(pg_dsn)
    with listener:

        def mine():
            payloads = [note.payload for note in listener.notifies(timeout=0.5)]
            return [p for p in payloads if p.startswith(schema + ".")]

        task = store.add_task(conn, "x")
        assert f"{schema}.tasks" in mine()
        store.set_state(conn, task, "new")  # already new: the UPDATE matches no row
        assert mine() == []
        store.set_state(conn, task, "ready")
        assert {f"{schema}.tasks", f"{schema}.events"} <= set(mine())
        conn.execute("INSERT INTO steps (task_id, step) VALUES (%s, 'plan')", (task,))
        assert f"{schema}.steps" in mine()


def test_an_event_can_carry_any_data_key_even_kind(conn):
    db.apply_schema(conn)
    event_id = db.event(conn, "pipeline_set", kind="bug")
    assert conn.execute("SELECT kind, data FROM events WHERE id = %s", (event_id,)).fetchone() == (
        "pipeline_set",
        {"kind": "bug"},
    )
