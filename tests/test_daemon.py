"""The tick against a real state: steps start within the slots, gates wait for a person, lost steps
re-run once, and a step really runs as its own process."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime

import pytest

from cfl import config, daemon, explain, inputs, notify, ops, paths, restart, runner, steps, store
from cfl.pipeline import Start
from cfl.runner import Runner

pytestmark = pytest.mark.pg


class Inline:
    """A spawn that runs the step at once, in this process, on the test's connection."""

    def __init__(self, conn):
        self.conn = conn
        self.pid = 0

    def __call__(self, argv, **_):
        if argv[-2] == "explain":
            explain.run(int(argv[-1]), self.conn)
        elif argv[-2] == "notify":
            notify.run(int(argv[-1]), self.conn)
        else:
            runner.run_step(int(argv[-1]), self.conn)
        return self

    def poll(self):
        return 0


@pytest.fixture
def handlers(monkeypatch):
    table = {}
    monkeypatch.setattr(steps, "HANDLERS", table)
    return table


def ticks(conn, run, n=10):
    for _ in range(n):
        daemon.tick(conn, run)


def state(conn, task_id):
    return conn.execute("SELECT state, reason FROM tasks WHERE id = %s", (task_id,)).fetchone()


def unit_for(repo):
    def classify(ctx):
        ctx.conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, %s)", (ctx.task_id, repo))
        return steps.Result({"kind": "chore"}, model="haiku", cost_usd=0.001)

    return classify


def test_a_step_that_is_not_built_fails_the_task_with_why(conn, handlers):
    task_id = store.add_task(conn, "x")
    ticks(conn, Runner(Inline(conn)), 3)
    assert state(conn, task_id) == ("failed", "classify failed: the classify step isn't built yet")


def test_classify_is_built():
    assert "classify" in steps.HANDLERS


def test_a_task_runs_through_its_steps_to_done(conn, handlers):
    handlers["classify"] = unit_for("acme/actions")
    handlers["develop"] = lambda ctx: steps.Result({"diff": "+1"})
    handlers["review"] = lambda ctx: steps.Result({"verdict": "approve"})
    task_id = store.add_task(conn, "x", pipeline=["develop", "review"])
    ticks(conn, Runner(Inline(conn)))
    assert state(conn, task_id) == ("done", None)
    rows = conn.execute("SELECT step, state FROM steps WHERE task_id = %s ORDER BY id", (task_id,)).fetchall()
    assert rows == [("classify", "finished"), ("develop", "finished"), ("review", "finished")]
    assert conn.execute("SELECT cost_usd::float FROM steps WHERE step = 'classify'").fetchone() == (0.001,)


def test_a_gate_waits_for_the_answer_then_goes_on(conn, handlers):
    handlers["classify"] = lambda ctx: steps.Result()
    handlers["plan"] = lambda ctx: steps.Result({"plan": "do it"})
    task_id = store.add_task(conn, "x", pipeline=["plan"])
    run = Runner(Inline(conn))
    ticks(conn, run, 4)
    assert state(conn, task_id) == ("waiting", "decision: plan_approval")
    assert conn.execute("SELECT count(*) FROM decisions").fetchone() == (1,), "asked once, not every tick"
    conn.execute("UPDATE decisions SET answer = 'approve', answered_at = now()")
    ticks(conn, run, 2)
    assert state(conn, task_id) == ("done", None)


class Never(Inline):
    """A spawn whose step never ends: it holds its slot (and its claims) until the test finishes it."""

    def __call__(self, argv, **_):
        return self

    def poll(self):
        return None


def test_a_started_model_step_carries_its_configured_model_until_it_ends_with_the_one_it_used(conn, handlers):
    task_id = store.add_task(conn, "x", models=json.dumps({"develop": "opus"}))
    seen = []

    def develop(ctx):
        seen.append(ctx.conn.execute("SELECT model FROM steps WHERE id = %s", (ctx.step_id,)).fetchone()[0])
        return steps.Result({"diff": "+1"}, model="claude-opus-5-5", cost_usd=0.1)

    handlers["develop"] = develop
    step_id = Runner(Inline(conn)).start(conn, task_id, Start("develop"))
    assert seen == ["opus"], "the task's own model wins over models.develop"
    assert conn.execute("SELECT model FROM steps WHERE id = %s", (step_id,)).fetchone() == ("claude-opus-5-5",)

    model = "SELECT model FROM steps WHERE id = %s"
    checks = Runner(Never(conn)).start(conn, task_id, Start("checks"))
    assert conn.execute(model, (checks,)).fetchone() == (None,), "a step with no model has none"
    review = Runner(Never(conn)).start(conn, task_id, Start("review"))
    assert conn.execute(model, (review,)).fetchone() == (config.get("models.review", conn),)
    runner.finish(conn, review, "failed", error="x")
    assert conn.execute(model, (review,)).fetchone() == (None,), "a run that reported no model ends with none"


def planned(conn, repo, files, kind="feature"):
    """A task whose plan is approved and claims `files` in `repo`: its develop is the next step."""
    task_id = store.add_task(conn, "x", kind=kind, repos=[repo], pipeline=["plan", "develop"])
    conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, %s)", (task_id, repo))
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'finished')", (task_id,))
    plan = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', %s) RETURNING id",
        (task_id, json.dumps({"claims": {repo: files}})),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO decisions (task_id, step_id, kind, question, answer, answered_at)"
        " VALUES (%s, %s, 'plan_approval', 'ok?', 'approve', now())",
        (task_id, plan),
    )
    return task_id


def running_develops(conn):
    return [r[0] for r in conn.execute("SELECT task_id FROM steps WHERE step = 'develop' AND state = 'running'")]


def test_tasks_whose_plans_claim_different_files_run_in_one_repo_at_once(conn, handlers):
    first = planned(conn, "acme/x", ["a.py"])
    second = planned(conn, "acme/x", ["b.py", "README.md"])
    ticks(conn, Runner(Never(conn)), 2)
    assert sorted(running_develops(conn)) == sorted([first, second])


def test_an_overlapping_claim_waits_and_says_which_task_holds_which_file(conn, handlers):
    first = planned(conn, "acme/x", ["a.py", "c.py"])
    second = planned(conn, "acme/x", ["b.py", "a.py"])
    run = Runner(Never(conn))
    ticks(conn, run, 2)
    assert running_develops(conn) == [first]
    held, reason = state(conn, second)
    assert held == "ready" and first in reason and "a.py" in reason and "b.py" not in reason
    events = conn.execute("SELECT count(*) FROM events WHERE task_id = %s AND kind = 'task_state'", (second,))
    assert events.fetchone() == (1,), "an unchanged hold writes no event each tick"
    conn.execute("UPDATE steps SET state = 'finished' WHERE task_id = %s AND step = 'develop'", (first,))
    ticks(conn, run, 2)
    assert running_develops(conn) == [second] and state(conn, second) == ("running", None)


def test_per_repo_still_caps_tasks_that_do_not_overlap(conn, handlers):
    conn.execute("INSERT INTO config (key, value) VALUES ('concurrency.per_repo', '1')")
    first = planned(conn, "acme/x", ["a.py"])
    second = planned(conn, "acme/x", ["b.py"])
    ticks(conn, Runner(Never(conn)), 2)
    assert running_develops(conn) == [first]
    assert state(conn, second) == ("ready", "waits for a free slot in acme/x (concurrency.per_repo = 1)")


def test_a_pr_review_neither_waits_for_nor_blocks_claims(conn, handlers):
    repo = "acme/x"
    reviewing = store.add_task(conn, "r", kind="pr-review", repos=[repo], pipeline=["review", "post"])
    unit = conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, %s) RETURNING id", (reviewing, repo))
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state) VALUES (%s, %s, 'review', 'running')",
        (reviewing, unit.fetchone()[0]),
    )
    chore = store.add_task(conn, "c", kind="chore", repos=[repo], pipeline=["develop"])
    conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, %s)", (chore, repo))
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'finished')", (chore,))
    ticks(conn, Runner(Never(conn)), 2)
    assert running_develops(conn) == [chore], "a chore (no plan, the whole repo) starts beside the review"
    assert state(conn, reviewing) == ("running", None)


def test_a_decision_is_asked_at_once_and_explained_by_its_own_process(conn, pg_dsn, tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    monkeypatch.setenv("CFL_HOME", str(tmp_path))
    task_id = store.add_task(conn, "x", pipeline=["plan"])
    for step in ("classify", "plan"):
        conn.execute(
            "INSERT INTO steps (task_id, step, state, output) VALUES (%s, %s, 'finished', '{\"markdown\": \"x\"}')",
            (task_id, step),
        )
    run = Runner()
    daemon.tick(conn, run)
    assert state(conn, task_id) == ("waiting", "decision: plan_approval")
    decision_id, explanation = conn.execute("SELECT id, explanation FROM decisions").fetchone()
    assert explanation is None, "the tick doesn't wait for the explanation"
    (child,) = run.explaining.values()
    assert child.args[-2:] == ["explain", str(decision_id)]
    (announcer,) = run.notifying.values()
    assert announcer.args[-2:] == ["notify", str(decision_id)]
    assert child.wait(timeout=30) == 0
    assert announcer.wait(timeout=30) == 0

    run.reap(conn)
    assert run.notifying == {}
    assert conn.execute("SELECT explained_at IS NOT NULL, explanation FROM decisions").fetchone() == (True, None), (
        "the stub failed"
    )
    (failed,) = conn.execute("SELECT data FROM events WHERE kind = 'decision_explain_failed'").fetchone()
    assert failed["error"].startswith("ClaudeFailed"), "written by the child, not by reap"
    (unsent,) = conn.execute("SELECT data FROM events WHERE kind = 'decision_notify_failed'").fetchone()
    assert unsent["via"] == "desktop" and unsent["decision"] == decision_id, "the sealed osascript stub"
    assert state(conn, task_id) == ("waiting", "decision: plan_approval")
    assert ops.answer(conn, decision_id, "approve")["recorded"]


class Recording(Inline):
    """A spawn that starts nothing and records every argv; its children have already exited."""

    def __init__(self, conn):
        super().__init__(conn)
        self.argvs = []

    def __call__(self, argv, **_):
        self.argvs.append(argv)
        return self

    def children_for(self, command):
        return [a for a in self.argvs if a[-2] == command]


def waiting_at_plan_approval(conn):
    task_id = store.add_task(conn, "x", pipeline=["plan"])
    for step in ("classify", "plan"):
        conn.execute(
            "INSERT INTO steps (task_id, step, state, output) VALUES (%s, %s, 'finished', '{\"markdown\": \"x\"}')",
            (task_id, step),
        )
    return task_id


def decision_of(conn, task_id):
    return conn.execute("SELECT id FROM decisions WHERE task_id = %s", (task_id,)).fetchone()[0]


class Kept(Recording):
    """Recording, and each call's kwargs too."""

    def __init__(self, conn):
        super().__init__(conn)
        self.kws = []

    def __call__(self, argv, **kw):
        self.kws.append(kw)
        return super().__call__(argv, **kw)


def test_the_daemons_children_write_their_logs_unbuffered(conn, handlers):
    spawn = Kept(conn)
    run = Runner(spawn)
    waiting_at_plan_approval(conn)  # explain and notify
    classified(conn)  # a step
    daemon.tick(conn, run)
    run.inputs(conn)  # the claim sync
    started = {a[-2] for a in spawn.argvs} | {a[-1] for a in spawn.argvs}
    assert {"explain", "notify", "--due"} <= started and any(a[-2] == "run-step" for a in spawn.argvs)
    assert len(spawn.kws) == 4
    for kw in spawn.kws:
        assert kw["env"]["PYTHONUNBUFFERED"] == "1" and kw["env"]["CFL_DSN"]


def test_a_new_decision_is_announced_once_when_notify_is_enabled(conn, handlers):
    spawn = Recording(conn)
    run = Runner(spawn)
    first = waiting_at_plan_approval(conn)
    ticks(conn, run)
    (argv,) = spawn.children_for("notify")
    assert argv[-1] == str(decision_of(conn, first))
    assert len(spawn.children_for("explain")) == 1

    ops.set_config(conn, "notify.enabled", False)
    second = waiting_at_plan_approval(conn)
    ticks(conn, run)
    assert len(spawn.children_for("notify")) == 1, "off: the second decision starts none"
    assert [a[-1] for a in spawn.children_for("explain")] == [
        str(decision_of(conn, first)),
        str(decision_of(conn, second)),
    ]


def test_the_runner_reports_its_explain_notify_and_claim_sync_children_for_cfl_restart(conn):
    paths.home().mkdir(parents=True, exist_ok=True)  # where the report goes (cfl up makes it)
    run = Runner(Never(conn))
    assert run.busy() == {"explain": [], "notify": [], "inputs": False}
    task_id = waiting_at_plan_approval(conn)
    daemon.tick(conn, run)
    decision = decision_of(conn, task_id)
    assert run.busy() == {"explain": [decision], "notify": [decision], "inputs": False}
    restart.write_report(run.busy(), datetime.now(UTC))
    assert restart.read_report(os.getpid())["notify"] == [decision]


def test_a_notify_that_cannot_start_does_not_fail_the_tick(conn, handlers):
    inline = Inline(conn)

    def spawn(argv, **kw):
        if argv[-2] == "notify":
            raise OSError("no such executable")
        return inline(argv, **kw)

    task_id = waiting_at_plan_approval(conn)
    run = Runner(spawn)
    daemon.tick(conn, run)
    assert state(conn, task_id) == ("waiting", "decision: plan_approval")
    decision_id = decision_of(conn, task_id)
    assert conn.execute("SELECT explained_at IS NOT NULL FROM decisions").fetchone() == (True,), "explain ran"
    (failed,) = conn.execute("SELECT data FROM events WHERE kind = 'decision_notify_failed'").fetchone()
    assert failed["decision"] == decision_id and failed["error"].startswith("OSError")
    assert run.notifying == {}


def test_slots_hold_a_second_step_in_the_same_repo(conn, handlers):
    handlers["classify"] = unit_for("acme/actions")
    first, second = (
        store.add_task(conn, "a", pipeline=["develop"]),
        store.add_task(conn, "b", pipeline=["develop"]),
    )
    for task_id in (first, second):
        step = conn.execute(
            "INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'running') RETURNING id",
            (task_id,),
        ).fetchone()[0]
        runner.run_step(step, conn)
    ticks(conn, Runner(Never(conn)), 2)
    running = conn.execute(
        "SELECT task_id FROM steps WHERE step = 'develop' AND state = 'running'"
    ).fetchall()
    assert running == [(first,)], "a task with no plan waits for the repo"


def test_a_step_lost_to_a_daemon_restart_reruns_once(conn, handlers):
    handlers["classify"] = lambda ctx: steps.Result()
    task_id = store.add_task(conn, "x")
    conn.execute(
        "INSERT INTO steps (task_id, step, state, pid) VALUES (%s, 'classify', 'running', NULL)", (task_id,)
    )
    run = Runner(Inline(conn))
    run.recover(conn)
    ticks(conn, run, 2)
    rows = conn.execute("SELECT state, retry_of IS NOT NULL FROM steps ORDER BY id").fetchall()
    assert rows == [("lost", False), ("finished", True)]
    assert state(conn, task_id) == ("done", None)


def test_a_failed_task_retried_after_failed_checks_gets_one_more_develop_round_and_finishes(conn, handlers):
    handlers["classify"] = unit_for("acme/actions")
    handlers["develop"] = lambda ctx: steps.Result({"changed": True})
    handlers["review"] = lambda ctx: steps.Result({"verdict": "approve"})
    limit = "400 lines changed outside tests; the limit is 300"
    handlers["checks"] = lambda ctx: steps.Result({"passed": False, "failures": [limit]})
    task_id = store.add_task(conn, "x", pipeline=["develop", "review", "checks"])
    run = Runner(Inline(conn))
    ticks(conn, run, 20)
    assert state(conn, task_id) == ("failed", f"checks failed after 2 rounds: {limit}")

    handlers["checks"] = lambda ctx: steps.Result({"passed": True})
    ops.retry(conn, task_id)
    ticks(conn, run, 20)
    assert state(conn, task_id) == ("done", None)
    count = "SELECT count(*) FROM steps WHERE task_id = %s AND step = %s AND state = %s"
    assert conn.execute(count, (task_id, "develop", "finished")).fetchone() == (3,), "one more round to fix it"
    assert conn.execute(count, (task_id, "review", "finished")).fetchone() == (3,), "and its review"
    assert conn.execute(count, (task_id, "checks", "finished")).fetchone() == (3,), "two failed, one passed"
    retried = conn.execute("SELECT data FROM events WHERE task_id = %s AND kind = 'task_retried'", (task_id,))
    assert [r[0]["by"] for r in retried] == ["cli-user"]


def test_paused_starts_nothing(conn, handlers):
    conn.execute("INSERT INTO config (key, value) VALUES ('paused', 'true')")
    store.add_task(conn, "x")
    ticks(conn, Runner(Inline(conn)), 2)
    assert conn.execute("SELECT count(*) FROM steps").fetchone() == (0,)


def classified(conn):
    """A task past classify whose next step has no handler, and never will."""
    task_id = store.add_task(conn, "x", pipeline=["test-only-unbuilt"])
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'finished')", (task_id,))
    return task_id


def test_a_step_really_runs_as_its_own_process_and_writes_its_result(conn, pg_dsn, tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    monkeypatch.setenv("CFL_HOME", str(tmp_path))
    task_id = classified(conn)
    run = Runner()
    daemon.tick(conn, run)
    (child,) = run.children.values()
    assert child.wait(timeout=30) == 0
    run.reap(conn)
    row = conn.execute(
        "SELECT state, error, log_path FROM steps WHERE task_id = %s AND step = 'test-only-unbuilt'",
        (task_id,),
    ).fetchone()
    assert row[:2] == ("failed", "the test-only-unbuilt step isn't built yet"), (
        "written by the child, not reaped"
    )
    assert row[2].startswith(str(tmp_path))


class Claiming:
    """A spawn for `cfl claim --due`: it records each argv and returns a child with the given exit code, or
    one that never exits (None)."""

    def __init__(self, code=None):
        self.argvs = []
        self.code = code

    def __call__(self, argv, **_):
        self.argvs.append(argv)
        return self

    def poll(self):
        return self.code


def test_the_claim_sync_starts_only_when_a_claim_is_due(conn, monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "dana")
    spawn = Claiming()
    run = Runner(spawn)
    daemon.sync_inputs(conn, run)
    assert spawn.argvs == [], "no claims: every input is off"

    inputs.set_claim(conn, "linear", "")
    daemon.sync_inputs(conn, run)
    (argv,) = spawn.argvs
    assert argv[-3:] == ["cfl.cli", "claim", "--due"]
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'inputs_sync_spawned'").fetchone() == (1,)
    daemon.sync_inputs(conn, run)
    assert len(spawn.argvs) == 1, "the child is still running"

    paused = Claiming()
    ops.set_config(conn, "paused", True)
    daemon.sync_inputs(conn, Runner(paused))
    assert paused.argvs == []


def test_a_requested_claim_starts_the_sync_before_its_timer(conn, monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "dana")
    inputs.set_claim(conn, "linear", "")
    conn.execute(
        "INSERT INTO events (kind, at, data) VALUES ('inputs_sync_started', now() - interval '1 minute', %s)",
        ('{"key": "linear"}',),
    )
    waiting = Claiming()
    daemon.sync_inputs(conn, Runner(waiting))
    assert waiting.argvs == [], "5 minutes to go on a 15 minute timer"

    ops.run_claim_now(conn, "linear")
    asked = Claiming()
    daemon.sync_inputs(conn, Runner(asked))
    (argv,) = asked.argvs
    assert argv[-3:] == ["cfl.cli", "claim", "--due"]

    paused = Claiming()
    ops.set_config(conn, "paused", True)
    daemon.sync_inputs(conn, Runner(paused))
    assert paused.argvs == [], "the request waits for resume"


def test_a_claim_sync_child_that_fails_is_an_event_and_is_not_respawned_at_once(conn, monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "dana")
    inputs.set_claim(conn, "linear", "")
    spawn = Claiming(code=3)
    run = Runner(spawn)
    daemon.sync_inputs(conn, run)
    run.reap(conn)
    assert run.syncing is None
    (failed,) = conn.execute("SELECT data FROM events WHERE kind = 'inputs_sync_failed'").fetchone()
    assert failed["input"] is None and failed["error"] == "exited 3 (see its log)"
    daemon.sync_inputs(conn, run)
    assert len(spawn.argvs) == 1, "a broken child can't respawn every tick"


def test_a_claim_sync_that_cannot_start_does_not_fail_the_tick(conn, monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "dana")
    inputs.set_claim(conn, "linear", "")

    def spawn(argv, **_):
        raise OSError("no such executable")

    daemon.sync_inputs(conn, Runner(spawn))
    (failed,) = conn.execute("SELECT data FROM events WHERE kind = 'inputs_sync_failed'").fetchone()
    assert failed["error"].startswith("OSError")


PR_URL = "https://github.com/acme/x/pull/7"


class FakeGh:
    """gh: a scripted `pr view` JSON (or exit code) per URL; records every call."""

    def __init__(self, views):
        self.views = views
        self.calls = []

    def __call__(self, args, cwd):
        self.calls.append(args)
        view = self.views[args[2]]
        if isinstance(view, int):
            return subprocess.CompletedProcess(args, view, "", "gh: not logged in")
        return subprocess.CompletedProcess(args, 0, json.dumps(view), "")


MERGED = {"state": "MERGED", "mergedAt": "2026-11-29T10:00:00Z", "mergeCommit": {"oid": "abc123"}}


CLOSED = {"state": "CLOSED", "mergedAt": None, "mergeCommit": None, "closedAt": "2026-11-29T11:00:00Z"}


def with_pr(conn, pipeline, url=PR_URL, unit_state="pr", repo="acme/x"):
    """A task whose classify and develop finished, with a unit that has a PR."""
    task_id = store.add_task(conn, "x", kind="chore", repos=[repo], pipeline=pipeline)
    unit = conn.execute(
        "INSERT INTO units (task_id, repo, state, pr_url) VALUES (%s, %s, %s, %s) RETURNING id",
        (task_id, repo, unit_state, url),
    ).fetchone()[0]
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'finished')", (task_id,))
    develop = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state) VALUES (%s, %s, 'develop', 'finished') RETURNING id",
        (task_id, unit),
    ).fetchone()[0]
    return task_id, unit, develop


def test_a_merged_pr_is_recorded_and_the_waiting_task_finishes(conn, handlers):
    handlers["learn"] = lambda ctx: steps.Result({})
    task_id, unit, develop = with_pr(conn, ["develop", "learn"])
    conn.execute(
        "INSERT INTO decisions (task_id, unit_id, step_id, kind, question) VALUES (%s, %s, %s, 'question', 'which?')",
        (task_id, unit, develop),
    )
    run = Runner(Inline(conn))
    ticks(conn, run, 2)
    assert state(conn, task_id) == ("waiting", "a decision is open")

    fake = FakeGh({PR_URL: MERGED})
    daemon.sync_merges(conn, gh=fake)
    ticks(conn, run, 4)

    assert conn.execute("SELECT state FROM units WHERE id = %s", (unit,)).fetchone() == ("merged",)
    (merged,) = conn.execute("SELECT data FROM events WHERE kind = 'pr_merged'").fetchone()
    assert merged["url"] == PR_URL and merged["merge_commit"] == "abc123" and merged["merged_at"] == MERGED["mergedAt"]
    assert state(conn, task_id) == ("done", None)
    assert ops.decisions(conn)["decisions"] == []
    assert ops.status(conn)["open_decisions"] == 0

    daemon.sync_merges(conn, gh=fake)
    assert len(fake.calls) == 1, "a merged unit is not asked about again"


def test_a_pr_closed_without_merging_is_recorded_shown_closed_and_not_checked_again(conn, handlers):
    handlers["learn"] = lambda ctx: steps.Result({})
    task_id, unit, develop = with_pr(conn, ["develop", "learn"])
    conn.execute(
        "INSERT INTO decisions (task_id, unit_id, step_id, kind, question) VALUES (%s, %s, %s, 'question', 'which?')",
        (task_id, unit, develop),
    )
    run = Runner(Inline(conn))
    ticks(conn, run, 2)
    assert state(conn, task_id) == ("waiting", "a decision is open")

    fake = FakeGh({PR_URL: CLOSED})
    daemon.sync_merges(conn, gh=fake)
    ticks(conn, run, 4)

    assert conn.execute("SELECT state FROM units WHERE id = %s", (unit,)).fetchone() == ("closed",)
    (closed,) = conn.execute("SELECT data FROM events WHERE kind = 'pr_closed'").fetchall()
    assert closed[0]["url"] == PR_URL and closed[0]["closed_at"] == CLOSED["closedAt"]
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'pr_merged'").fetchone() == (0,)
    assert ops.decisions(conn)["decisions"] == []
    assert ops.status(conn)["open_decisions"] == 0
    assert state(conn, task_id) == ("done", None)
    (row,) = [p for p in ops.prs(conn)["prs"] if p["task_id"] == task_id]
    assert row["status"] == "closed" and row["needs_you"] is False

    daemon.sync_merges(conn, gh=fake)
    assert len(fake.calls) == 1, "a closed unit is not asked about again"


def test_a_failed_task_whose_prs_merged_is_closed_with_the_pr_as_reason(conn):
    task_id, _, _ = with_pr(conn, ["develop", "ready"])
    store.set_state(conn, task_id, "failed", "ready failed: boom")
    other, _, _ = with_pr(conn, ["develop", "ready"], url="https://github.com/acme/y/pull/9", repo="acme/y")
    conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, 'acme/z')", (other,))
    store.set_state(conn, other, "failed", "ready failed: boom")

    daemon.sync_merges(conn, gh=FakeGh({PR_URL: MERGED, "https://github.com/acme/y/pull/9": MERGED}))

    assert state(conn, task_id) == ("closed", f"merged: {PR_URL}")
    (closed,) = conn.execute("SELECT data FROM events WHERE task_id = %s AND kind = 'task_closed'", (task_id,)).fetchone()
    assert closed["by"] == "github" and closed["failed_because"] == "ready failed: boom"
    assert state(conn, other) == ("failed", "ready failed: boom"), "its second unit has no PR"


def test_an_open_pr_or_a_gh_failure_changes_nothing(conn):
    _, unit, _ = with_pr(conn, ["develop", "ready"])
    daemon.sync_merges(conn, gh=FakeGh({PR_URL: {"state": "OPEN", "mergedAt": None, "mergeCommit": None}}))
    assert conn.execute("SELECT state FROM units WHERE id = %s", (unit,)).fetchone() == ("pr",)
    assert conn.execute("SELECT count(*) FROM events WHERE kind IN ('pr_merged', 'pr_closed', 'merge_check_failed')").fetchone() == (0,)

    second = "https://github.com/acme/y/pull/9"
    with_pr(conn, ["develop", "ready"], url=second, repo="acme/y")
    daemon.sync_merges(conn, gh=FakeGh({PR_URL: 1, second: 1}))
    (failed,) = conn.execute("SELECT data FROM events WHERE kind = 'merge_check_failed'").fetchall()
    assert failed[0]["url"] == PR_URL and "not logged in" in failed[0]["error"], "the pass stopped at the first"
    assert conn.execute("SELECT count(*) FROM units WHERE state = 'merged'").fetchone() == (0,)


def checked_pr(conn, state="done", url=PR_URL, repo="acme/x", base_sha="a"):
    """A task whose PR is open and whose checks passed against `base_sha`."""
    task_id, unit, _ = with_pr(conn, ["develop", "checks", "pr"], url=url, repo=repo)
    store.set_state(conn, task_id, state)
    for step, output in (
        ("checks", {"passed": True}),
        ("pr", {"url": url, "base": "main", "base_sha": base_sha, "merged_base": None}),
    ):
        conn.execute(
            "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, %s, 'finished', %s)",
            (task_id, unit, step, json.dumps(output)),
        )
    return task_id, unit


def rechecks(conn, unit):
    return conn.execute("SELECT count(*) FROM steps WHERE unit_id = %s AND step = 'recheck'", (unit,)).fetchone()[0]


def test_open_prs_are_rechecked_when_main_moves_and_only_then(conn, handlers):
    main = {"sha": "a"}  # origin/main's tip: the recheck records the one it merged
    handlers["recheck"] = lambda ctx: steps.Result({"base_sha": main["sha"], "passed": True})
    asked = []

    def tip(repo, base):
        asked.append((repo, base))
        return main["sha"]

    _, unit = checked_pr(conn)
    other_task, other_unit = checked_pr(conn, state="waiting", url="https://github.com/acme/x/pull/8")
    run = Runner(Inline(conn))
    both = lambda: (rechecks(conn, unit), rechecks(conn, other_unit))

    daemon.sync_rechecks(conn, run, tip=tip)
    assert both() == (0, 0), "main has not moved"

    main["sha"] = "b"
    asked.clear()
    daemon.sync_rechecks(conn, run, tip=tip)
    assert both() == (1, 1)
    assert asked == [("acme/x", "main")], "the tip is read once per repo and base in a pass"
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (other_task,)).fetchone() == ("waiting",)

    daemon.sync_rechecks(conn, run, tip=tip)
    assert both() == (1, 1), "a recheck of that base is settled"

    main["sha"] = "c"
    ops.set_config(conn, "paused", True)
    daemon.sync_rechecks(conn, run, tip=tip)
    ops.set_config(conn, "paused", False)
    ops.set_config(conn, "pr.recheck", False)
    daemon.sync_rechecks(conn, run, tip=tip)
    ops.set_config(conn, "pr.recheck", True)
    busy = store.add_task(conn, "busy")  # another task, running a step: it holds the only slot
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'running')", (busy,))
    ops.set_config(conn, "concurrency.total", 1)
    daemon.sync_rechecks(conn, run, tip=tip)
    assert both() == (1, 1), "paused, off or no slot"

    conn.execute("UPDATE steps SET state = 'finished' WHERE task_id = %s", (busy,))
    daemon.sync_rechecks(conn, run, tip=tip)
    assert both() == (2, 1), "one slot: the second unit waits"
    ops.set_config(conn, "concurrency.total", 3)
    daemon.sync_rechecks(conn, run, tip=tip)
    assert both() == (2, 2), "the next pass takes it"


def test_a_repo_whose_tip_cant_be_read_is_skipped_with_one_event(conn, handlers):
    handlers["recheck"] = lambda ctx: steps.Result({"base_sha": "b", "passed": True})
    _, unit = checked_pr(conn)
    checked_pr(conn, url="https://github.com/acme/x/pull/8")
    daemon.sync_rechecks(conn, Runner(Inline(conn)), tip=lambda repo, base: None)
    assert rechecks(conn, unit) == 0
    (event,) = conn.execute("SELECT data FROM events WHERE kind = 'recheck_tip_failed'").fetchall()
    assert event[0]["repo"] == "acme/x" and event[0]["base"] == "main"


def test_a_recheck_takes_a_slot_but_no_file_claim_and_leaves_the_task_state(conn, handlers):
    handlers["recheck"] = lambda ctx: steps.Result({"base_sha": "b", "passed": True})
    task_id, unit = checked_pr(conn, state="failed")
    run = Runner(Inline(conn))
    daemon.sync_rechecks(conn, run, tip=lambda repo, base: "b")
    assert rechecks(conn, unit) == 1 and state(conn, task_id)[0] == "failed"

    _, neighbour, _ = with_pr(conn, ["develop"], url="https://github.com/acme/x/pull/9")
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state)"
        " SELECT task_id, id, 'develop', 'running' FROM units WHERE id = %s",
        (neighbour,),
    )
    ops.set_config(conn, "concurrency.per_repo", 1)
    daemon.sync_rechecks(conn, run, tip=lambda repo, base: "d")
    assert rechecks(conn, unit) == 1, "a step of another task holds the repo's only slot"


def test_a_child_that_dies_without_a_result_is_failed_by_reap(conn, tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_HOME", str(tmp_path))
    task_id = classified(conn)

    def crash(argv, **kw):
        return subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], **kw)

    run = Runner(crash)
    daemon.tick(conn, run)
    next(iter(run.children.values())).wait(timeout=30)
    run.reap(conn)
    row = conn.execute(
        "SELECT state, exit_code FROM steps WHERE task_id = %s AND step = 'test-only-unbuilt'", (task_id,)
    )
    assert row.fetchone() == ("failed", 3)


def test_the_first_claim_sync_starts_on_a_machine_booted_less_than_a_minute_ago(conn):
    """monotonic() counts from boot: a fresh CI runner or a just-booted laptop is under 60s."""
    spawn = Claiming()
    run = Runner(spawn, clock=lambda: 5.0)
    run.inputs(conn)
    assert len(spawn.argvs) == 1
