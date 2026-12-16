"""The Claude sessions the factory keeps, so `cfl attach` can take one over: plan's, develop's, explore's,
review's and your agent steps'.

A kept run gets its session id before it starts (`claude --session-id`), written to its step row then. So a
run that fails (a refused answer, the budget, the timeout, a failure the step itself raises after the model
answered) still has its session, and attaching to the failed task resumes it. Another backend keeps none.

They go once the task is over (`forget`): closed or stopped, or done with no PR still open (`cfl redo` can
open a done task while its PR is). Only the steps' own sessions: one the developer made in `cfl attach` is
theirs.
"""

import json
import os
import shutil
import uuid
from pathlib import Path

import psycopg

from cfl import agents, db
from cfl.step_types import Context


def keep(ctx: Context, cwd: Path, model: str) -> dict:
    """agents.ask's arguments that keep the run's session; with Claude, its id is on the step row from now on."""
    if agents.backend_of(model) != "claude":
        return {"keep_session": True}  # agents.ask drops it: nothing to resume
    session = {"id": str(uuid.uuid4()), "cwd": str(cwd)}
    ctx.conn.execute(
        "UPDATE steps SET output = coalesce(output, '{}'::jsonb) || %s::jsonb WHERE id = %s",
        (json.dumps({"session": session}), ctx.step_id),
    )
    return {"keep_session": True, "session_id": session["id"]}


def of(answer, cwd: Path) -> dict | None:
    """The session to record in a finished step's output."""
    return {"id": answer.session_id, "cwd": str(cwd)} if answer.session_id else None


def root() -> Path:
    """Where Claude Code keeps sessions: a folder per working directory, a <session id>.jsonl in each."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def forget(conn: psycopg.Connection, task_id: str) -> int:
    """Delete the sessions the task's steps kept; how many files went."""
    ids = [
        i
        for (i,) in conn.execute(
            "SELECT DISTINCT output->'session'->>'id' FROM steps WHERE task_id = %s AND output ? 'session'", (task_id,)
        ).fetchall()
        if i
    ]
    gone = 0
    for session_id in ids:
        for path in root().glob(f"*/{session_id}*"):  # its .jsonl, and its subagents' folder when it has one
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
                gone += 1
    if ids:
        db.event(conn, "sessions_removed", task_id=task_id, sessions=len(ids), files=gone)
    return gone


def forget_if_over(conn: psycopg.Connection, task_id: str) -> None:
    """forget, when the task is done and none of its PRs is still open."""
    over = conn.execute(
        "SELECT 1 FROM tasks t WHERE t.id = %s AND t.state = 'done'"
        " AND NOT EXISTS (SELECT 1 FROM units u WHERE u.task_id = t.id AND u.state = 'pr')",
        (task_id,),
    ).fetchone()
    if over:
        forget(conn, task_id)
