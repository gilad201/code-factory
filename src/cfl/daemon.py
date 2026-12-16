"""The tick: every 10 s, ask next_step for each active task and do what it says, within the slots
and the file claims.

A step starts when concurrency.total and concurrency.per_repo have a slot, and no other running task in
its repo has claimed an overlapping file (claims.py: the approved plan's files; no plan means the whole
repo; a pr-review neither holds nor waits). A task that waits is `ready`, with the reason it waits.

The daemon also serves the dashboard on 127.0.0.1:7600 (dashboard.py) and pushes changes to its open pages (the state's NOTIFY and
each tick, over /events): its main page, the board, shows the factory (safe
to restart, the tick, the claims), what needs the developer and each open task at its step; /history lists what ended and
/claims lists the claims. It is read-only except answering a
decision; retrying, pausing, resuming, stopping or steering a task (redo a step, ask it a question, add a
step); running a claim now; and asking for a tick now
(which wakes this loop; one tick runs at a time); starts `cfl explain` and, when notify.enabled, `cfl notify` for each new decision; and syncs each task's Linear issue beside the
pipeline (sync_linear).
It also starts `cfl claim --due` (inputs.py) when a registered claim's timer is due or a run was requested
(`cfl claim --now`, the dashboard's Run now, the MCP's run_claim).
Every minute it records merges and closes from GitHub (sync_merges): a unit whose PR merged or was closed is
over, and a failed task whose PRs all merged is closed. Every minute it also reads each repo's base tip and starts
the rechecks that are due (sync_rechecks): an open PR whose checks passed is checked again with the base that moved.
Each loop it writes what it runs besides steps to ~/.code-factory/daemon.busy.json, for `cfl restart` and
`cfl status` (restart.py).
"""

import json
import signal
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from cfl import claims, config, dashboard, db, ops, pr, restart, sessions, store, workspace
from cfl.pipeline import Decide, Fail, Finish, Start, Wait, linear_sync, next_step, recheck
from cfl.runner import Runner

TICK_SECONDS = 10
MERGE_SECONDS = 60  # how often open PRs are checked on GitHub
RECHECK_SECONDS = 60  # how often each repo's base tip is read, to recheck open PRs when it moved
LOCK = 7_600_001  # pg advisory lock: one daemon per state


def tick(conn: psycopg.Connection, runner: Runner) -> None:
    runner.reap(conn)
    if config.get("paused", conn):
        return
    total_slots = int(config.get("concurrency.total", conn))
    repo_slots = int(config.get("concurrency.per_repo", conn))
    total, per_repo = store.running_counts(conn)
    holders = store.running_claims(conn)

    for task_id in store.active_task_ids(conn):
        snap = store.snapshot(conn, task_id)
        started, held_reason = False, None
        for action in next_step(snap):
            match action:
                case Start():
                    repo = store.unit_repo(conn, action.unit_id)
                    if total >= total_slots:
                        held_reason = f"waits for a free slot (concurrency.total = {total_slots})"
                        continue
                    if repo and per_repo.get(repo, 0) >= repo_slots:
                        held_reason = f"waits for a free slot in {repo} (concurrency.per_repo = {repo_slots})"
                        continue
                    claiming = bool(repo) and not store.is_pr_review(conn, task_id)
                    mine = store.claims(conn, task_id, repo) if claiming else None
                    if claiming and (blocked := claims.blockers(task_id, mine, holders.get(repo, {}))):
                        held_reason = claims.reason(repo, blocked)
                        continue
                    runner.start(conn, task_id, action)
                    started = True
                    total += 1
                    if repo:
                        per_repo[repo] = per_repo.get(repo, 0) + 1
                    if claiming:
                        holders.setdefault(repo, {})[task_id] = mine
                    store.set_state(conn, task_id, "running")
                case Decide():
                    if (decision_id := store.ask(conn, task_id, action.kind, action.step_id, action.unit_id)) is not None:
                        runner.explain(conn, task_id, decision_id)
                        if config.get("notify.enabled", conn):
                            runner.notify(conn, task_id, decision_id)
                    store.set_state(conn, task_id, "waiting", f"decision: {action.kind}")
                case Wait() if action.reason == "a decision is open":
                    store.set_state(conn, task_id, "waiting", action.reason)
                case Wait():
                    store.set_state(conn, task_id, "running")
                case Finish():
                    store.set_state(conn, task_id, "done")
                    sessions.forget_if_over(conn, task_id)
                case Fail():
                    store.set_state(conn, task_id, "failed", action.reason)
        if held_reason and not started and not any(r.state == "running" for r in snap.runs):
            store.hold(conn, task_id, held_reason)


def sync_linear(conn: psycopg.Connection, runner: Runner) -> None:
    """Each task's Linear issue, beside the pipeline (pipeline.linear_sync); takes no slot."""
    if config.get("paused", conn) or not config.get("linear.sync", conn):
        return
    for task_id in store.linear_task_ids(conn):
        if (action := linear_sync(store.snapshot(conn, task_id))) is not None:
            runner.start(conn, task_id, action)


def sync_inputs(conn: psycopg.Connection, runner: Runner) -> None:
    """Start `cfl claim --due` (inputs.py) when a registered claim's timer is due; takes no slot, starts no step."""
    if not config.get("paused", conn) and store.due_input_claims(conn):
        runner.inputs(conn)


def sync_rechecks(conn: psycopg.Connection, runner: Runner, tip=workspace.remote_sha) -> None:
    """Start the rechecks that are due (pipeline.recheck): each open PR whose checks passed, when its base
    branch's tip on origin is not one a recheck or the pr step already saw. Takes a slot, no file claims,
    and doesn't touch the task's state. `tip(repo, base)` is origin's sha of the base, None when unreadable."""
    if config.get("paused", conn) or not config.get("pr.recheck", conn):
        return
    total_slots = int(config.get("concurrency.total", conn))
    repo_slots = int(config.get("concurrency.per_repo", conn))
    total, per_repo = store.running_counts(conn)
    tips: dict[tuple[str, str], str | None] = {}
    for unit_id, task_id, repo, base in store.recheck_units(conn):
        if (repo, base) not in tips:
            tips[repo, base] = tip(repo, base)
            if tips[repo, base] is None:
                db.event(conn, "recheck_tip_failed", repo=repo, base=base)
        if (sha := tips[repo, base]) is None:
            continue
        if (action := recheck(store.snapshot(conn, task_id), unit_id, sha)) is None:
            continue
        if total >= total_slots or per_repo.get(repo, 0) >= repo_slots:
            continue
        runner.start(conn, task_id, action)
        total += 1
        per_repo[repo] = per_repo.get(repo, 0) + 1


def sync_merges(conn: psycopg.Connection, gh: pr.Gh = pr.gh) -> None:
    """Record the PRs GitHub merged (units.state: pr -> merged) and those it closed without merging (pr -> closed);
    neither is checked again. Close a failed task whose PRs all merged, with the PR urls as the reason.
    Only reads `gh pr view`; takes no slot and starts no step."""
    for unit_id, task_id, url in store.open_prs(conn):
        try:
            seen = gh(["pr", "view", url, "--json", "state,mergedAt,mergeCommit,closedAt"], Path.home())
            if seen.returncode != 0:
                raise subprocess.SubprocessError(seen.stderr.strip() or f"gh exited {seen.returncode}")
            seen = json.loads(seen.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            # gh is offline or logged out: one event for the pass, not one per unit
            db.event(conn, "merge_check_failed", task_id=task_id, unit_id=unit_id, url=url, error=str(error)[:300])
            return
        if seen.get("state") == "MERGED":
            store.record_merge(conn, unit_id, seen.get("mergedAt"), (seen.get("mergeCommit") or {}).get("oid"))
            sessions.forget_if_over(conn, task_id)
        elif seen.get("state") == "CLOSED":
            store.record_close(conn, unit_id, seen.get("closedAt"))
            sessions.forget_if_over(conn, task_id)
    for task_id, urls in store.failed_and_merged(conn):
        try:
            ops.close(conn, task_id, "merged: " + ", ".join(urls), who=ops.GITHUB_USER)
        except ops.Refused:
            continue  # a step is still running: the next pass tries again


def serve(dsn: str | None = None) -> int:
    stopping = False
    clock = dashboard.TickClock(TICK_SECONDS)

    def stop(*_):
        nonlocal stopping
        stopping = True
        clock.request()  # wake the loop at once

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with db.connect(dsn) as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,)).fetchone()[0]:
            print("cfl daemon: another daemon is running on this state")
            return 1
        runner = Runner()
        runner.recover(conn)
        server = None
        try:
            server = dashboard.start(dsn, clock=clock)
            db.event(conn, "dashboard_started", url=f"http://127.0.0.1:{server.server_address[1]}")
        except OSError as error:  # the port is taken: the daemon works without its dashboard
            db.event(conn, "dashboard_failed", error=str(error))
        db.event(conn, "daemon_started")
        last_merge_check: float | None = None
        last_recheck: float | None = None
        while not stopping:
            started, error = datetime.now(UTC), None
            try:
                # before the tick, so it sees merged units at once; it starts no step and spends nothing, so
                # it runs when `paused` is set too
                if last_merge_check is None or time.monotonic() - last_merge_check >= MERGE_SECONDS:
                    sync_merges(conn)
                    last_merge_check = time.monotonic()
                tick(conn, runner)
                if last_recheck is None or time.monotonic() - last_recheck >= RECHECK_SECONDS:
                    sync_rechecks(conn, runner)
                    last_recheck = time.monotonic()
                sync_linear(conn, runner)
                sync_inputs(conn, runner)
            except psycopg.Error as failure:
                error = str(failure)
                db.event(conn, "tick_failed", error=error)
            restart.write_report(runner.busy(), started)  # paused or not: the tick reaps either way
            clock.ticked(started, (datetime.now(UTC) - started).total_seconds(), error)
            if server is not None:
                server.feed.changed("tick")
            clock.wait()
        if server is not None:
            server.shutdown()
            server.server_close()
        restart.report_path().unlink(missing_ok=True)
        db.event(conn, "daemon_stopped")
    return 0
