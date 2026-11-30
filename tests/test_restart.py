"""`cfl restart`: pause, wait for what runs, down, up, unpause (restart.py), against a real state."""

import os
import signal
from datetime import UTC, datetime, timedelta

import pytest

from cfl import config, ops, paths, restart, store

pytestmark = pytest.mark.pg

IDLE = {"explain": [], "notify": [], "inputs": False}


@pytest.fixture
def state(conn, pg_dsn, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)  # restart.run opens its own connection
    paths.home().mkdir(parents=True, exist_ok=True)  # where the daemon's report goes (cfl up makes it)
    return conn


def running_step(conn, step="develop"):
    task_id = store.add_task(conn, "x")
    step_id = conn.execute(
        "INSERT INTO steps (task_id, step, state) VALUES (%s, %s, 'running') RETURNING id", (task_id, step)
    ).fetchone()[0]
    return task_id, step_id


def finish_step(conn, step_id):
    conn.execute("UPDATE steps SET state = 'finished', finished_at = now() WHERE id = %s", (step_id,))


class Scene:
    """A fake clock, a fake sleep that plays the daemon (and the step finishing) from a script, and down and up
    recorders that check the factory is paused when they run."""

    def __init__(self, conn, script=()):
        self.conn = conn
        self.script = list(script)  # one callable per sleep; later sleeps do nothing
        self.now = 0.0
        self.calls = []
        self.sleeps = 0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.sleeps < len(self.script):
            self.script[self.sleeps]()
        self.sleeps += 1

    def recorder(self, name):
        def call():
            assert config.get("paused", self.conn) is True, f"{name} ran while the factory wasn't paused"
            self.calls.append(name)
            return 0

        return call

    def run(self, timeout_s=600.0):
        return restart.run(
            timeout_s,
            daemon_pid=os.getpid,
            down=self.recorder("down"),
            up=self.recorder("up"),
            sleep=self.sleep,
            clock=self.clock,
        )


def report(busy=IDLE):
    return lambda: restart.write_report(busy, datetime.now(UTC))


def paused(conn):
    return config.effective(conn)["paused"]


def test_restart_pauses_waits_for_a_running_step_then_restarts_and_unpauses(state, capsys):
    task_id, step_id = running_step(state)
    scene = Scene(state, [report(), lambda: finish_step(state, step_id)])
    assert scene.run() == 0
    out = capsys.readouterr().out
    assert "waiting for" in out and task_id in out and "develop" in out
    assert scene.calls == ["down", "up"]
    assert paused(state) == {"value": False, "from": "default"}


def test_restart_prints_the_explain_notify_and_claim_sync_children_it_waits_for(state, capsys):
    busy = {"explain": [5], "notify": [6], "inputs": True}
    scene = Scene(state, [report(busy), report(IDLE)])
    assert scene.run() == 0
    out = capsys.readouterr().out
    assert "explain for decision 5" in out and "notify for decision 6" in out and "claim sync" in out
    assert scene.sleeps == 2 and scene.calls == ["down", "up"], "down and up ran after the report emptied"


def test_restart_ignores_a_daemon_report_from_before_the_pause(state, capsys):
    restart.write_report(IDLE, datetime.now(UTC) - timedelta(minutes=1))
    scene = Scene(state)

    def newer():
        report()()
        scene.calls.append("report")

    scene.script = [newer]
    assert scene.run() == 0
    assert scene.calls == ["report", "down", "up"], "down waited for a report written after the pause"
    assert "the daemon's next tick" in capsys.readouterr().out


def test_restart_times_out_without_restarting_and_unpauses(state, capsys):
    task_id, _ = running_step(state)
    scene = Scene(state, [report()] * 10)
    assert scene.run(timeout_s=5) == 1
    assert scene.calls == []
    err = capsys.readouterr().err
    assert "timed out" in err and task_id in err and "develop" in err
    assert "unpaused" in err
    assert paused(state) == {"value": False, "from": "default"}


def raises(error):
    def fire():
        raise error

    return fire


def test_restart_interrupted_by_ctrl_c_while_waiting_unpauses_and_says_so(state, capsys):
    running_step(state)
    scene = Scene(state, [report(), raises(KeyboardInterrupt)])
    assert scene.run() == 130
    out = capsys.readouterr().out
    assert scene.calls == []
    assert "interrupted" in out and "nothing was restarted" in out and "unpaused" in out
    assert paused(state) == {"value": False, "from": "default"}


def test_restart_interrupted_when_already_paused_leaves_it_paused_and_says_so(state, capsys):
    ops.set_config(state, "paused", True)
    running_step(state)
    scene = Scene(state, [report(), raises(KeyboardInterrupt)])
    assert scene.run() == 130
    assert scene.calls == []
    assert "stays paused" in capsys.readouterr().out.splitlines()[-1], "the interrupt line says so"
    assert paused(state) == {"value": True, "from": "runtime"}


def test_restart_stopped_by_sigterm_while_waiting_restarts_nothing_and_unpauses(state, capsys):
    class Killed(BaseException):
        pass

    def guard(signum, frame):
        raise Killed

    running_step(state)
    scene = Scene(state, [report(), lambda: os.kill(os.getpid(), signal.SIGTERM)])
    original = signal.signal(signal.SIGTERM, guard)  # what keeps pytest alive if restart installs nothing
    try:
        assert scene.run() == 143
        assert signal.getsignal(signal.SIGTERM) is guard, "restart put the previous handler back"
    finally:
        signal.signal(signal.SIGTERM, original)
    out = capsys.readouterr().out
    assert scene.calls == []
    assert "nothing was restarted" in out and "unpaused" in out
    assert paused(state) == {"value": False, "from": "default"}


def test_restart_that_fails_while_waiting_unpauses_and_says_so(state, capsys):
    running_step(state)
    scene = Scene(state, [report(), raises(RuntimeError("boom"))])
    with pytest.raises(RuntimeError):
        scene.run()
    err = capsys.readouterr().err
    assert scene.calls == []
    assert "boom" in err and "nothing was restarted" in err and "unpaused" in err
    assert paused(state) == {"value": False, "from": "default"}


def test_restart_leaves_a_factory_that_was_already_paused_paused(state, capsys):
    ops.set_config(state, "paused", True)
    scene = Scene(state, [report()])
    assert scene.run() == 0
    assert scene.calls == ["down", "up"]
    assert "already paused" in capsys.readouterr().out
    assert paused(state) == {"value": True, "from": "runtime"}


def test_a_report_from_another_daemon_pid_is_ignored(state):
    running_step(state, "linear")
    restart.write_report({"explain": [1], "notify": [], "inputs": True}, datetime.now(UTC))
    assert restart.read_report(os.getpid() + 1) is None
    assert restart.read_report(None) is None
    assert restart.read_report(os.getpid())["explain"] == [1]
    (only,) = restart.blockers(state, None)
    assert "linear sync" in only
