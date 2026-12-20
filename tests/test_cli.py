"""`cfl status` and its --state filter, and the task commands (retry, pause, resume, stop), against a real state."""

import argparse
import json
import os
from datetime import UTC, datetime

import pytest

from cfl import cli, ops, paths, restart, store


@pytest.fixture
def state(conn, pg_dsn, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)  # db.connect() in cli.status reaches the test schema
    return conn


def seed(conn):
    ids = {}
    for name in ("new", "running", "paused", "failed", "done"):
        ids[name] = store.add_task(conn, f"a {name} task")
        if name != "new":
            store.set_state(conn, ids[name], name, "boom" if name == "failed" else None)
    return ids


def shown(capsys, *argv):
    assert cli.main(["status", *argv]) == 0
    return capsys.readouterr().out


@pytest.mark.pg
def test_status_with_a_state_lists_only_tasks_in_that_state(state, capsys):
    ids = seed(state)
    out = shown(capsys, "--state", "failed")
    assert ids["failed"] in out
    assert not any(ids[name] in out for name in ("new", "running", "paused", "done"))


@pytest.mark.pg
@pytest.mark.parametrize("argv", [["-s", "running,failed"], ["--state", "running", "--state", "failed"]])
def test_status_takes_several_states_comma_separated_or_repeated(state, capsys, argv):
    ids = seed(state)
    out = shown(capsys, *argv)
    assert ids["running"] in out and ids["failed"] in out
    assert not any(ids[name] in out for name in ("new", "paused", "done"))


@pytest.mark.pg
def test_status_open_and_ended_are_groups_of_states(state, capsys):
    ids = seed(state)
    opened = shown(capsys, "-s", "open")
    assert all(ids[name] in opened for name in ("new", "running", "paused"))
    assert not any(ids[name] in opened for name in ("failed", "done"))
    ended = shown(capsys, "-s", "ended")
    assert ids["failed"] in ended and ids["done"] in ended
    assert not any(ids[name] in ended for name in ("new", "running", "paused"))


def test_closed_is_a_state_of_its_own_and_ended_takes_it(monkeypatch):
    real = ops.TASK_STATES
    assert cli._states("closed") == ["closed"]
    assert cli._states("ended") == ["done", "failed", "stopped", "closed"]
    assert ops.expand_states(["open"]) == ["new", "ready", "running", "waiting", "paused"]
    with pytest.raises(argparse.ArgumentTypeError, match="unknown state 'archived'"):
        cli._states("archived")

    monkeypatch.setattr(ops, "TASK_STATES", (*real, "archived"))
    assert cli._states("ended") == ["done", "failed", "stopped", "closed"], "a new state joins ended by name only"


@pytest.mark.pg
def test_status_closed_lists_closed_tasks_apart_from_failed(state, capsys):
    ids = seed(state)
    closed = store.add_task(state, "a closed task")
    store.set_state(state, closed, "closed", "merged elsewhere")
    out = shown(capsys, "--state", "closed")
    assert closed in out and "merged elsewhere" in out
    assert not any(task_id in out for task_id in ids.values())


@pytest.mark.pg
def test_an_unknown_state_is_refused_with_the_states_it_takes(state, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["status", "-s", "broken"])
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "unknown state 'broken'" in err and "failed" in err and "ended" in err


@pytest.mark.pg
def test_status_without_a_state_lists_every_state_and_says_when_a_filter_matches_nothing(state, capsys):
    ids = seed(state)
    out = shown(capsys)
    assert all(task_id in out for task_id in ids.values())

    state.execute("DELETE FROM tasks")
    store.add_task(state, "only new")
    assert shown(capsys, "-s", "stopped").splitlines()[0] == "no tasks that are stopped"


@pytest.mark.pg
def test_status_says_it_is_safe_to_restart_when_nothing_runs(state, capsys):
    seed(state)
    assert shown(capsys).splitlines()[-1].startswith("safe to restart: yes")
    assert shown(capsys, "-s", "failed").splitlines()[-1].startswith("safe to restart: yes")


@pytest.mark.pg
def test_status_says_it_is_not_safe_to_restart_and_names_what_runs(state, capsys, monkeypatch):
    task_id = store.add_task(state, "a task")
    state.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'develop', 'running')", (task_id,))
    monkeypatch.setattr(cli, "_daemon_pid", os.getpid)
    paths.home().mkdir(parents=True, exist_ok=True)
    restart.write_report({"explain": [], "notify": [7], "inputs": False}, datetime.now(UTC))
    last = shown(capsys).splitlines()[-1]
    assert "safe to restart: no" in last
    assert task_id in last and "develop" in last and "notify for decision 7" in last


@pytest.mark.pg
def test_restart_from_the_terminal_takes_a_timeout_and_restarts_when_the_daemon_is_down(state, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_daemon_pid", lambda: None)
    monkeypatch.setattr(cli, "down", lambda _: calls.append("down") or 0)
    monkeypatch.setattr(cli, "up", lambda _: calls.append("up") or 0)
    assert cli.main(["restart", "--timeout", "5"]) == 0
    assert "the daemon isn't running" in capsys.readouterr().out
    assert calls == ["down", "up"]
    with pytest.raises(SystemExit) as refused:
        cli.main(["restart", "--timeout", "0"])
    assert refused.value.code == 2


def failed_task(conn, **fields):
    task_id = store.add_task(conn, "x", **{"pipeline": ["develop", "checks"], **fields})
    for step, step_state in (("classify", "finished"), ("develop", "failed")):
        conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, %s, %s)", (task_id, step, step_state))
    store.set_state(conn, task_id, "failed", "develop failed: boom")
    return task_id


def task_state(conn, task_id):
    return conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]


@pytest.mark.pg
def test_retry_puts_a_failed_task_back_to_ready_as_the_cli_user(state, capsys):
    task_id = failed_task(state)
    assert cli.main(["retry", task_id]) == 0
    out = capsys.readouterr().out
    assert task_id in out and "ready" in out
    assert task_state(state, task_id) == "ready"
    by = state.execute(
        "SELECT data->>'by' FROM events WHERE task_id = %s AND kind = 'task_retried'", (task_id,)
    ).fetchone()[0]
    assert by == "cli-user"


@pytest.mark.pg
def test_retry_prints_the_pipeline_note_when_the_pipeline_drifted(state, capsys):
    task_id = failed_task(state, kind="feature", pipeline=["plan", "develop", "review", "checks", "pr", "learn"])
    assert cli.main(["retry", task_id]) == 0
    out = capsys.readouterr().out
    assert "ready" in out and "keeps the pipeline it was created with" in out


@pytest.mark.pg
def test_pause_resume_and_stop_a_task_from_the_terminal(state, capsys):
    task_id = store.add_task(state, "a task")
    store.set_state(state, task_id, "ready")
    assert cli.main(["pause", task_id]) == 0
    assert f"{task_id} paused" in capsys.readouterr().out
    assert task_state(state, task_id) == "paused"
    assert cli.main(["resume", task_id]) == 0
    assert f"{task_id} ready" in capsys.readouterr().out
    assert task_state(state, task_id) == "ready"
    assert cli.main(["stop", task_id]) == 0
    assert f"{task_id} stopped" in capsys.readouterr().out
    assert task_state(state, task_id) == "stopped"


def test_override_turns_a_repos_override_off_and_on_and_lists_it(tmp_path, capsys):
    from test_factory_md import override, write_config

    folder = override(paths.home() / "overrides/core")
    assert cli.main(["override"]) == 0
    out = capsys.readouterr().out
    assert f"overrides.dir: {paths.home() / 'overrides'}" in out
    assert "core" in out and " on " in out and str(folder) in out
    assert cli.main(["override", "off", "acme/core"]) == 0
    assert not folder.exists() and folder.with_name("core.off").is_dir()
    assert cli.main(["override", "on", "core"]) == 0
    assert folder.is_dir()

    write_config(f'[overrides.repos]\nweb = "{tmp_path}/w"\n')
    override(tmp_path / "w")
    capsys.readouterr()
    assert cli.main(["override", "status", "web"]) == 0
    out = capsys.readouterr().out
    assert f"{tmp_path}/w" in out and "overrides.repos.web" in out
    assert not any(line.startswith("core") for line in out.splitlines()), "only the repo asked for"

    assert cli.main(["override", "on", "nothing"]) == 1
    assert "cfl: no override" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["override", "on"])


@pytest.mark.pg
def test_a_refused_task_command_exits_1_and_says_why(state, capsys):
    new = store.add_task(state, "a new task")
    assert cli.main(["resume", new]) == 1
    assert "cfl: can't resume a task that is new" in capsys.readouterr().err
    assert cli.main(["retry", "t-nope"]) == 1
    assert "no task t-nope" in capsys.readouterr().err
    stopped = store.add_task(state, "a stopped task")
    store.set_state(state, stopped, "stopped")
    assert cli.main(["pause", stopped]) == 1
    assert "cfl: can't pause a task that is stopped" in capsys.readouterr().err


@pytest.mark.pg
def test_status_with_an_id_shows_that_task(state, capsys):
    task_id = store.add_task(state, "fix the split", repos=["acme/api"], project="acme")
    state.execute("INSERT INTO steps (task_id, step, state, model) VALUES (%s, 'develop', 'finished', 'sonnet')", (task_id,))
    state.execute(
        "INSERT INTO decisions (task_id, kind, question, options) VALUES (%s, 'question', 'cents or not?', '[]')",
        (task_id,),
    )
    assert cli.main(["status", task_id]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"{task_id}  fix-split  new  fix the split")
    assert "project: acme" in out and "cost: $0.00 (at API prices)" in out and "develop    finished  sonnet" in out and "waiting for you: cents or not?" in out
    assert f"/task/{task_id}" in out
    assert cli.main(["status", "t-nope"]) == 1 and "no task t-nope" in capsys.readouterr().err
    state.execute("UPDATE tasks SET state = 'done' WHERE id = %s", (task_id,))
    assert cli.main(["status", task_id]) == 0
    assert "waiting for you" not in capsys.readouterr().out  # a done task waits for nothing


@pytest.mark.pg
def test_a_task_from_before_projects_shows_its_repos_project(state, capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("CFL_REPOS_ROOT")
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text(
        f'[projects.a]\nroot = "{tmp_path}"\nallow = ["acme/api"]\n[projects.b]\nroot = "{tmp_path}"\nallow = ["acme/web"]\n'
    )
    store.add_task(state, "old one", repos=["acme/web"])
    store.add_task(state, "no repos yet")
    out = shown(capsys)
    assert "[b] old one" in out and "[-] no repos yet" in out


def two_projects(tmp_path, monkeypatch):
    monkeypatch.delenv("CFL_REPOS_ROOT")
    paths.home().mkdir(parents=True, exist_ok=True)
    (paths.home() / "config.toml").write_text(
        f'[projects.a]\nroot = "{tmp_path}"\nallow = ["acme/api"]\n[projects.b]\nroot = "{tmp_path}"\nallow = ["acme/web"]\n'
    )


@pytest.mark.pg
def test_status_project_lists_only_that_projects_tasks_and_refuses_an_unknown_one(state, capsys, tmp_path, monkeypatch):
    two_projects(tmp_path, monkeypatch)
    mine = store.add_task(state, "in a", project="a")
    theirs = store.add_task(state, "in b", project="b")
    old = store.add_task(state, "old one in a", repos=["acme/api"])
    out = shown(capsys, "--project", "a")
    assert mine in out and old in out and theirs not in out
    assert "no tasks that are failed and in project b" in shown(capsys, "-p", "b", "-s", "failed")
    assert cli.main(["status", "--project", "nope"]) == 1
    assert "nope" in capsys.readouterr().err


@pytest.mark.pg
def test_status_json_has_the_tasks_and_the_daemon_and_keeps_the_filters(state, capsys, tmp_path, monkeypatch):
    two_projects(tmp_path, monkeypatch)
    ids = seed(state)
    state.execute("UPDATE tasks SET project = 'a' WHERE id = %s", (ids["failed"],))
    data = json.loads(shown(capsys, "--json"))
    assert {t["id"] for t in data["tasks"]} == set(ids.values())
    assert set(data["tasks"][0]) == {"id", "name", "state", "reason", "title", "project", "at"}
    assert data["daemon"]["running"] is False and data["daemon"]["safe_to_restart"] is True
    assert data["daemon"]["line"].startswith("safe to restart: yes")
    failed = json.loads(shown(capsys, "--json", "-s", "failed", "-p", "a"))["tasks"]
    assert [(t["id"], t["state"], t["reason"], t["project"]) for t in failed] == [(ids["failed"], "failed", "boom", "a")]
    assert json.loads(shown(capsys, "--json", "-s", "done", "-p", "a"))["tasks"] == []


@pytest.mark.pg
def test_a_done_task_is_at_its_last_step_even_after_a_rework_round(state, capsys):
    task_id = store.add_task(state, "reworked", repos=["acme/api"])
    state.execute("UPDATE tasks SET pipeline = %s WHERE id = %s", (["develop", "pr", "ready", "learn"], task_id))
    for step in ("classify", "develop", "pr", "ready", "learn", "develop", "pr", "ready"):
        state.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, %s, 'finished')", (task_id, step))
    assert ops.task(state, task_id)["task"]["position"] == "4/5 ready", "open: where it is"
    store.set_state(state, task_id, "done", None)
    assert ops.task(state, task_id)["task"]["position"] == "5/5 learn"
    assert "5/5 learn" in shown(capsys)


@pytest.mark.pg
def test_status_shows_where_each_task_is_in_its_pipeline(state, capsys):
    task_id = store.add_task(state, "fix the split", repos=["acme/api"])
    state.execute("UPDATE tasks SET pipeline = %s WHERE id = %s", (["plan", "develop", "review", "pr"], task_id))
    for step, done in (("classify", "finished"), ("plan", "finished"), ("linear", "running")):
        state.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, %s, %s)", (task_id, step, done))
    fresh = store.add_task(state, "not classified yet")
    out = shown(capsys)
    assert f"{task_id}  fix-split           new      2/5 plan" in out, "the Linear sync isn't its step"
    assert next(line for line in out.splitlines() if line.startswith(fresh)).split()[2:4] == ["new", "not"]
    assert cli.main(["status", task_id]) == 0
    assert "step 2/5 plan:  classify → [plan] → develop → review → pr" in capsys.readouterr().out


@pytest.mark.pg
def test_a_task_name_works_as_its_id_and_rename_sets_it(state, capsys):
    task_id = store.add_task(state, "fix the split")
    assert cli.main(["pause", "fix-split"]) == 0 and capsys.readouterr().out.startswith(f"{task_id} paused")
    assert cli.main(["rename", task_id, "rounding"]) == 0 and f"{task_id}  rounding" in capsys.readouterr().out
    assert cli.main(["status", "rounding"]) == 0 and "rounding  paused" in capsys.readouterr().out
    assert cli.main(["resume", "fix-split"]) == 0, "the name it had before still finds it"
    assert cli.main(["status", "no-such-task"]) == 1 and "no task no-such-task" in capsys.readouterr().err


@pytest.mark.pg
def test_decisions_are_listed_shown_and_answered_in_the_terminal(state, capsys):
    task_id = store.add_task(state, "fix the split")
    step = state.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', %s) RETURNING id",
        (task_id, '{"markdown": "**Round the cents**"}'),
    ).fetchone()[0]
    decision = store.ask(state, task_id, "plan_approval", step, None)
    assert cli.main(["decisions"]) == 0
    listed = capsys.readouterr().out
    assert f"{decision}  fix-split  plan_approval: Approve this plan?" in listed and f"cfl answer {decision} TEXT" in listed
    assert cli.main(["decisions", str(decision)]) == 0 and "**Round the cents**" in capsys.readouterr().out
    assert cli.main(["decisions", str(decision), "approve"]) == 0 and "answered" in capsys.readouterr().out
    assert cli.main(["answer", str(decision), "approve"]) == 1 and "already answered" in capsys.readouterr().err
    assert cli.main(["decisions"]) == 0 and "nothing waits for you" in capsys.readouterr().out


@pytest.mark.pg
def test_a_checkpoint_shows_what_its_step_did_and_what_it_did_with_your_notes(state, capsys):
    task_id = store.add_task(state, "add a json flag")
    output = '{"summary": "added --json", "developer_notes": [{"note": 1, "followed": true, "how": "allow_nan=False"}]}'
    step = state.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'develop', 'finished', %s) RETURNING id",
        (task_id, output),
    ).fetchone()[0]
    decision = store.ask(state, task_id, "checkpoint", step, None)
    assert cli.main(["decisions", str(decision)]) == 0
    shown = capsys.readouterr().out
    assert "develop did: added --json" in shown and "your note 1: followed: allow_nan=False" in shown


def test_version_prints_the_installed_package_version(capsys):
    import importlib.metadata

    with pytest.raises(SystemExit) as exit_:
        cli.main(["--version"])
    assert exit_.value.code == 0
    assert capsys.readouterr().out.strip() == f"cfl {importlib.metadata.version('factory-floor')}"


@pytest.mark.pg
def test_decisions_lists_a_failed_task_with_what_you_can_do_about_it(state, capsys):
    task_id = store.add_task(state, "fix the split")
    unit = state.execute("INSERT INTO units (task_id, repo) VALUES (%s, 'acme/api') RETURNING id", (task_id,)).fetchone()[0]
    state.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'checks', 'finished', %s)",
        (task_id, unit, json.dumps({"passed": False, "failures": ["test_x"]})),
    )
    store.set_state(state, task_id, "failed", "checks failed after 2 rounds: test_x")
    (failed,) = ops.decisions(state)["failed"]
    assert failed["failed_step"] == "checks" and failed["can_accept"] is True
    assert failed["actions"]["fix"] == "cfl attach fix-split" and "accept" in failed["actions"]
    assert cli.main(["decisions"]) == 0
    out = capsys.readouterr().out
    assert "fix-split  failed at checks: checks failed after 2 rounds: test_x" in out
    assert "fix it: cfl attach fix-split" in out and "accept: cfl accept fix-split --reason TEXT" in out
    assert "nothing waits for you" not in out


def test_a_waiting_tasks_reason_reads_as_what_it_waits_for():
    assert cli.shown_reason("decision: pr_human_review") == "waits for you: review and merge the PR"
    assert cli.shown_reason("decision: something_new") == "waits for you: something new"
    assert cli.shown_reason("checks failed after 2 rounds") == "checks failed after 2 rounds"
    assert cli.shown_reason(None) == ""
