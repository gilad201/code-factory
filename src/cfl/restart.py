"""`cfl restart`: pause the factory, wait until nothing runs, `cfl down`, `cfl up`, unpause.

It waits because `cfl down` in the middle of a step kills the daemon, and the next start marks every running
step lost and runs it again (runner.recover): the work is thrown away and paid for twice.

A running step is a row in the state, so the restart reads it there. An explain, a notify and a claim sync
(`cfl claim --due`) are children that exist only in the daemon's memory (runner.py), so the daemon reports
them in a file, `daemon.busy.json` in the cfl home, each loop. The report names the daemon's pid, and a report
only counts when its tick began after the pause: that tick saw `paused` and started nothing new.

Any exit before the restart (Ctrl-C, SIGTERM, timeout, an error) puts paused back as it was and says so.
"""

import json
import os
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from cfl import config, db, ops, paths, store

REPORT = "daemon.busy.json"
FRESH_WAIT_S = 30  # 3 ticks: how long to wait for a daemon that reports before assuming it never will
POLL_S = 2.0
_NOT_INSTALLED = object()  # signal.signal returns None for a handler not set from Python, so None can't mean this


class _Terminated(BaseException):
    """SIGTERM while `cfl restart` waits; unwinds like Ctrl-C so paused is put back. It is a BaseException so
    that an `except Exception` in called code cannot swallow it."""


def _on_sigterm(signum, frame):
    raise _Terminated


def report_path() -> Path:
    return paths.home() / REPORT


def write_report(busy: dict, tick_started: datetime) -> None:
    """The daemon's side: what runs besides steps. Never raises: the daemon loop must not fail on it."""
    path = report_path()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"daemon_pid": os.getpid(), "tick_started": tick_started.isoformat(), **busy}))
        os.replace(tmp, path)
    except OSError:
        pass


def read_report(daemon_pid: int | None, since: datetime | None = None) -> dict | None:
    """The daemon's report, when it is that daemon's and (given `since`) from a tick that began after `since`."""
    if daemon_pid is None:
        return None
    try:
        report = json.loads(report_path().read_text())
        if report["daemon_pid"] != daemon_pid:
            return None
        if since is not None and datetime.fromisoformat(report["tick_started"]) <= since:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return report


def blockers(conn: psycopg.Connection, report: dict | None) -> list[str]:
    """One line per thing that is running: the steps from the state, the rest from the daemon's report."""
    items = [
        f"{row['task_id']} {'linear sync' if row['step'] == 'linear' else row['step']}"
        f" (step {row['id']}, running {row['seconds'] // 60}m)"
        for row in store.running_steps(conn)
    ]
    if report is not None:
        items += [f"explain for decision {i}" for i in report["explain"]]
        items += [f"notify for decision {i}" for i in report["notify"]]
        if report["inputs"]:
            items.append("claim sync (cfl claim --due)")
    return items


def status_line(conn: psycopg.Connection, daemon_pid: int | None) -> str:
    """The last line of `cfl status`."""
    if daemon_pid is None:
        return "safe to restart: yes (the daemon isn't running)"
    report = read_report(daemon_pid)
    if items := blockers(conn, report):
        line = "safe to restart: no, running: " + "; ".join(items) + " (cfl restart waits for them)"
    else:
        line = "safe to restart: yes (nothing running)"
    if report is None:
        line += " (steps only: the daemon started before cfl restart and doesn't report explain, notify or claim sync)"
    return line


def _restore(conn: psycopg.Connection, before: dict) -> None:
    """`paused` back to what it was: the runtime value, or none."""
    if before["from"] == "runtime":
        ops.set_config(conn, "paused", before["value"])
    else:
        ops.set_config(conn, "paused", unset=True)


def _put_back(conn: psycopg.Connection, before: dict, already: bool) -> str:
    """Put `paused` back to what it was, once on a fresh connection if that fails; the words that say so."""
    if already:
        return "the factory stays paused, as it was"
    try:
        try:
            _restore(conn, before)
        except psycopg.Error:
            with db.connect() as fresh:
                _restore(fresh, before)
    except psycopg.Error as error:
        print(
            f"cfl: couldn't put paused back ({error}); unset it once the state is up (MCP set_config paused unset=true)",
            file=sys.stderr,
        )
        return "the factory is still paused"
    return "paused is back to what it was: the factory is unpaused"


def run(
    timeout_s: float,
    *,
    daemon_pid: Callable[[], int | None],
    down: Callable[[], int],
    up: Callable[[], int],
    sleep=time.sleep,
    clock=time.monotonic,
    poll_s: float = POLL_S,
) -> int:
    try:
        conn = db.connect()
    except psycopg.OperationalError:
        print("cfl: the state isn't running: cfl up", file=sys.stderr)
        return 1
    previous = _NOT_INSTALLED
    try:
        before = config.effective(conn)["paused"]
        already = bool(before["value"])
        try:
            previous = signal.signal(signal.SIGTERM, _on_sigterm)
        except ValueError:  # not the main thread: no handler, Ctrl-C and errors still put paused back
            previous = _NOT_INSTALLED
        try:
            if already:
                print("cfl: the factory is already paused; it stays paused")
                paused_at = None
            else:
                ops.set_config(conn, "paused", True)
                paused_at = datetime.now(UTC)
                print("cfl: paused the factory: nothing new starts")

            if (pid := daemon_pid()) is None:
                print("cfl: the daemon isn't running: nothing to wait for")
            else:
                deadline = clock() + timeout_s
                fresh_until = clock() + FRESH_WAIT_S
                last, warned = None, False
                while True:
                    report = read_report(pid, since=paused_at)
                    if report is None and clock() < fresh_until:
                        items = ["the daemon's next tick (it reports what it runs)"]
                    else:
                        if report is None and not warned:
                            print(
                                "cfl: the daemon doesn't report explain, notify or claim-sync children "
                                "(it started before cfl restart): waiting on steps only"
                            )
                            warned = True
                        items = blockers(conn, report)
                    if not items:
                        break
                    if items != last:
                        print("cfl: waiting for: " + "; ".join(items))
                        last = items
                    if clock() >= deadline:
                        words = _put_back(conn, before, already)
                        print(
                            f"cfl: timed out after {timeout_s / 60:g} min; still running: {'; '.join(items)}; "
                            f"nothing was restarted (a longer --timeout waits more); {words}",
                            file=sys.stderr,
                        )
                        return 1
                    sleep(poll_s)
        except KeyboardInterrupt:
            words = _put_back(conn, before, already)
            print("cfl: interrupted; nothing was restarted; " + words)
            return 130
        except _Terminated:
            words = _put_back(conn, before, already)
            print("cfl: stopped (SIGTERM); nothing was restarted; " + words)
            return 143
        except Exception as error:
            words = _put_back(conn, before, already)
            print(
                f"cfl: restart failed while waiting ({error!r}); nothing was restarted; {words}",
                file=sys.stderr,
            )
            raise
    finally:
        if previous is not _NOT_INSTALLED:
            signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)
        conn.close()  # down() stops Postgres

    print("cfl: nothing running: restarting")
    d = down()
    u = up()  # always: the developer is not left without a daemon
    if u != 0:
        print(
            "cfl: cfl up failed; the factory is still paused. "
            "Once it is up, unset paused (MCP set_config paused unset=true)",
            file=sys.stderr,
        )
    elif not already:
        with db.connect() as conn:
            _restore(conn, before)
        print("cfl: restarted; the factory is unpaused")
    return d or u
