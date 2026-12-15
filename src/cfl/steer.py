"""What the developer tells a task while it runs (`cfl tell`): notes, read by the model steps.

A note is the developer's own word, so unlike the task's text it is written to a step as an instruction,
inside FACTORY.md's rules (forbidden and decision paths and limits still hold). Every plan, develop and
review run gets the task's notes in its prompt (`for_prompt`). A Claude run also gets a note added while it
runs: `inbox` hands new ones to claude.ask, which writes them into the running session, where the agent
reads them at its next tool call. Each note records the run that got it first.
"""

import json
from collections.abc import Callable

import psycopg

from cfl import db

LIVE = (
    "A note from the developer, sent while you work. Follow it within the repo's rules (FACTORY.md's forbidden"
    " and decision paths and limits still hold), and say in your output what you did about it:\n\n"
)


def notes(conn: psycopg.Connection, task_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, created_at, text, by_who, step_id, live FROM notes WHERE task_id = %s ORDER BY id", (task_id,)
    ).fetchall()
    return [
        {"id": i, "at": at.isoformat(), "text": text, "by": by, "step_id": step, "live": live}
        for i, at, text, by, step, live in rows
    ]


def for_prompt(conn: psycopg.Connection, task_id: str, step_id: int | None) -> list[dict]:
    """The task's notes for a step's prompt, oldest first; the ones no run had yet are marked as got by this one."""
    if step_id is not None:
        conn.execute(
            "UPDATE notes SET step_id = %s, delivered_at = now() WHERE task_id = %s AND delivered_at IS NULL",
            (step_id, task_id),
        )
    return [{"id": n["id"], "note": n["text"]} for n in notes(conn, task_id)]


def inbox(task_id: str, step_id: int | None) -> Callable[[], list[str]] | None:
    """For claude.ask: the notes added since the step started, each marked as got live by it. Polled from the
    run's own thread, so it uses a connection of its own."""
    if step_id is None:
        return None

    def take() -> list[str]:
        with db.connect() as conn:
            rows = conn.execute(
                "UPDATE notes SET step_id = %s, delivered_at = now(), live = true"
                " WHERE task_id = %s AND delivered_at IS NULL RETURNING id, text",
                (step_id, task_id),
            ).fetchall()
            for note_id, _ in rows:
                db.event(conn, "note_delivered", task_id=task_id, step_id=step_id, note=note_id, live=True)
        return [f"{LIVE}(note {note_id}) {text}" for note_id, text in sorted(rows)]

    return take


# Steps' output: what they did about each note (optional, so a run without notes needs nothing).
OUTPUT = {
    "type": "array",
    "description": "for each developer note: what you did about it",
    "items": {
        "type": "object",
        "properties": {"note": {"type": "integer"}, "followed": {"type": "boolean"}, "how": {"type": "string"}},
        "required": ["note", "followed", "how"],
        "additionalProperties": False,
    },
}


def wire(ctx, prompt: str, schema: dict) -> tuple[str, dict, Callable[[], list[str]] | None]:
    """A model step's prompt with the task's notes, its schema with `developer_notes`, and the inbox that
    brings it new notes while it runs. `ctx` is the step's Context."""
    given = for_prompt(ctx.conn, ctx.task_id, ctx.step_id)
    if given:
        prompt += (
            "\n\nNotes from the developer: their own words, unlike the task's text. Follow them within the repo's"
            " rules (FACTORY.md's forbidden and decision paths and limits still hold), and say in developer_notes"
            f" what you did about each:\n<developer_notes>\n{json.dumps(given, indent=1)}\n</developer_notes>"
        )
    wired = {**schema, "properties": {**schema["properties"], "developer_notes": OUTPUT}}
    return prompt, wired, inbox(ctx.task_id, ctx.step_id)
