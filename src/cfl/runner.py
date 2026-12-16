"""Each step is its own process (`cfl run-step <id>`) in its own process group, with its own log.

The child writes its own result. The daemon only starts it, notices when it exits without one, kills
it on stop, and on its own restart marks what was running as `lost` (the tick re-runs it once).
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psycopg

from cfl import config, db, paths, steps, store
from cfl.pipeline import Start


def side_log(task_id: str, kind: str, decision_id: int) -> Path:
    """Where an explain or notify child writes: the dashboard reads the same file."""
    return paths.home() / "logs" / task_id / f"{kind}-{decision_id}.log"


def inputs_log_dir() -> Path:
    """The claim sync's logs, one file per run, named by its start time."""
    return paths.home() / "logs" / "inputs"


def _child_env() -> dict:
    """What every child the daemon starts runs with. Its stdout is a log file, where Python would block-buffer
    print lines until the process exits: unbuffered, they appear as the step runs."""
    return {**os.environ, "CFL_DSN": paths.dsn(), "PYTHONUNBUFFERED": "1"}


class Runner:
    def __init__(self, spawn=subprocess.Popen, clock=time.monotonic):
        self.spawn = spawn
        self.clock = clock
        self.children: dict[int, subprocess.Popen] = {}
        self.explaining: dict[int, subprocess.Popen] = {}
        self.notifying: dict[int, subprocess.Popen] = {}
        self.syncing: subprocess.Popen | None = None
        self.sync_spawned_at: float | None = None  # never: monotonic() counts from boot, so 0.0 would wait

    def busy(self) -> dict:
        """The children that are not steps and still run: explain and notify by decision, and the claim sync.
        poll() here is safe: Popen keeps the return code, so reap() still sees it."""
        return {
            "explain": sorted(i for i, child in self.explaining.items() if child.poll() is None),
            "notify": sorted(i for i, child in self.notifying.items() if child.poll() is None),
            "inputs": self.syncing is not None and self.syncing.poll() is None,
        }

    def inputs(self, conn: psycopg.Connection) -> None:
        """Start `cfl claim --due` (inputs.py) in its own process: no slot, no step. One at a time, and not
        again within a minute (a broken child can't respawn every tick). A failure to start is an event."""
        if (self.syncing is not None and self.syncing.poll() is None) or (
            self.sync_spawned_at is not None and self.clock() - self.sync_spawned_at < 60
        ):
            return
        try:
            log = inputs_log_dir() / f"{time.strftime('%Y%m%d-%H%M%S')}.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            self.sync_spawned_at = self.clock()
            with log.open("ab") as out:
                self.syncing = self.spawn(
                    [sys.executable, "-m", "cfl.cli", "claim", "--due"], stdout=out, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True, env=_child_env(),
                )
            db.event(conn, "inputs_sync_spawned")
        except Exception as error:  # noqa: BLE001  (a sync must never fail the tick)
            db.event(conn, "inputs_sync_failed", input=None, error=f"{type(error).__name__}: {error}"[:300])

    def notify(self, conn: psycopg.Connection, task_id: str, decision_id: int) -> None:
        """Start `cfl notify <id>`, the decision's announcement, in its own process. Nothing here raises into
        the tick: a failure to start is an event."""
        try:
            log = side_log(task_id, "notify", decision_id)
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("ab") as out:
                child = self.spawn(
                    [sys.executable, "-m", "cfl.cli", "notify", str(decision_id)],
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    env=_child_env(),
                )
            self.notifying[decision_id] = child
            db.event(conn, "decision_notifying", task_id=task_id, decision=decision_id)
        except Exception as error:  # noqa: BLE001  (an announcement must never fail the tick)
            db.event(
                conn,
                "decision_notify_failed",
                task_id=task_id,
                decision=decision_id,
                error=f"{type(error).__name__}: {error}"[:300],
            )

    def explain(self, conn: psycopg.Connection, task_id: str, decision_id: int) -> None:
        """Start `cfl explain <id>`, the decision's own process; it writes its own row (no steps row)."""
        log = side_log(task_id, "explain", decision_id)
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            child = self.spawn(
                [sys.executable, "-m", "cfl.cli", "explain", str(decision_id)],
                stdout=out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=_child_env(),
            )
        self.explaining[decision_id] = child
        db.event(conn, "decision_explaining", task_id=task_id, decision=decision_id)

    def start(self, conn: psycopg.Connection, task_id: str, action: Start) -> int:
        model = config.model_for(conn, task_id, action.step) if action.step in config.DEFAULTS["models"] else None
        step_id = conn.execute(  # the model goes in the INSERT: the child may read its row before the UPDATE below
            "INSERT INTO steps (task_id, unit_id, step, round, retry_of, model) VALUES (%s, %s, %s, %s, %s, %s)"
            " RETURNING id",
            (task_id, action.unit_id, action.step, action.round, action.retry_of, model),
        ).fetchone()[0]
        log = paths.home() / "logs" / task_id / f"{step_id}-{action.step}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            child = self.spawn(
                [sys.executable, "-m", "cfl.cli", "run-step", str(step_id)],
                stdout=out,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=_child_env(),
            )
        conn.execute("UPDATE steps SET pid = %s, log_path = %s WHERE id = %s", (child.pid, str(log), step_id))
        self.children[step_id] = child
        db.event(
            conn, "step_started", task_id=task_id, unit_id=action.unit_id, step_id=step_id, step=action.step
        )
        return step_id

    def reap(self, conn: psycopg.Connection) -> None:
        """A child that exited without writing its result failed."""
        for step_id, child in list(self.children.items()):
            code = child.poll()
            if code is None:
                continue
            del self.children[step_id]
            finish(
                conn, step_id, "failed", exit_code=code, error=f"exited {code} without a result (see its log)"
            )
        for decision_id, child in list(self.explaining.items()):
            code = child.poll()
            if code is None:
                continue
            del self.explaining[decision_id]
            store.record_explanation(  # a no-op when the child already wrote its row
                conn, decision_id, None, None, error=f"exited {code} without a result (see its log)"
            )
        for decision_id, child in list(self.notifying.items()):
            code = child.poll()
            if code is None:
                continue
            del self.notifying[decision_id]
            if code != 0 and not store.notified(conn, decision_id):
                task_id = conn.execute("SELECT task_id FROM decisions WHERE id = %s", (decision_id,)).fetchone()[0]
                db.event(
                    conn,
                    "decision_notify_failed",
                    task_id=task_id,
                    decision=decision_id,
                    error=f"exited {code} without a result (see its log)",
                )
        if self.syncing is not None and (code := self.syncing.poll()) is not None:
            self.syncing = None
            if code != 0:
                db.event(conn, "inputs_sync_failed", input=None, error=f"exited {code} (see its log)")

    def recover(self, conn: psycopg.Connection) -> None:
        """At daemon start: whatever is still `running` lost its daemon. Kill it, mark it lost."""
        rows = conn.execute("SELECT id, task_id, pid FROM steps WHERE state = 'running'").fetchall()
        for step_id, task_id, pid in rows:
            _kill_group(pid)
            if finish(conn, step_id, "lost", error="the daemon stopped while it ran"):
                db.event(conn, "step_lost", task_id=task_id, step_id=step_id)

    def stop_task(self, conn: psycopg.Connection, task_id: str) -> None:
        rows = conn.execute("SELECT id, pid FROM steps WHERE task_id = %s AND state = 'running'", (task_id,))
        for step_id, pid in rows.fetchall():
            _kill_group(pid)
            self.children.pop(step_id, None)
            finish(conn, step_id, "killed", error="stopped by a person")


def finish(conn: psycopg.Connection, step_id: int, state: str, **fields) -> bool:
    """Write a step's end, once: only a step still `running` changes (a killed one stays killed).
    The start wrote the configured model; the end replaces it with the model the run reported."""
    output = fields.pop("output", None)
    row = conn.execute(
        "UPDATE steps SET state = %s, finished_at = now(), exit_code = %s, error = %s, output = coalesce(%s, output),"
        " cost_usd = %s, tokens_in = %s, tokens_out = %s, model = %s"
        " WHERE id = %s AND state = 'running' RETURNING task_id, unit_id, step",
        (
            state,
            fields.get("exit_code"),
            fields.get("error"),
            None if output is None else json.dumps(output),
            fields.get("cost_usd"),
            fields.get("tokens_in"),
            fields.get("tokens_out"),
            fields.get("model"),
            step_id,
        ),
    ).fetchone()
    if row is None:
        return False
    task_id, unit_id, step = row
    db.event(
        conn,
        f"step_{state}",
        task_id=task_id,
        unit_id=unit_id,
        step_id=step_id,
        step=step,
        error=fields.get("error"),
    )
    return True


def run_step(step_id: int, conn: psycopg.Connection | None = None) -> int:
    """The child's side: run the handler and write the result. Exit code 0 even when the step failed."""
    own = conn is None
    conn = conn or db.connect()
    try:
        task_id, unit_id, step, rnd = conn.execute(
            "SELECT task_id, unit_id, step, round FROM steps WHERE id = %s", (step_id,)
        ).fetchone()
        handler = steps.handler(step)
        if handler is None:
            finish(conn, step_id, "failed", exit_code=0, error=f"the {step} step isn't built yet")
            return 0
        try:
            result = handler(steps.Context(conn, task_id, unit_id, step_id, rnd, Path.cwd()))
        except Exception as error:  # noqa: BLE001  (any failure is the step's result)
            finish(conn, step_id, "failed", exit_code=0, error=f"{type(error).__name__}: {error}")
            return 0
        finish(conn, step_id, "finished", exit_code=0, **result.fields())
        return 0
    finally:
        if own:
            conn.close()


def _kill_group(pid: int | None) -> None:
    if not pid:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
