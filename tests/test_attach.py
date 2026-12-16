"""cfl attach: a task's plan or develop session continued by the developer as a fork, or an explore session of
their own; the task waits meanwhile, their changes go to review and checks, and what they decided becomes notes."""

import json
import subprocess
from pathlib import Path

import pytest
from conftest import make_repo

from cfl import attach, ops, steer, store
from cfl.claude import Answer

pytestmark = pytest.mark.pg
RULES = (Path(attach.__file__).parent / "try_repo/docs/code-factory/FACTORY.md").read_text()  # forbids uv.lock


@pytest.fixture
def task(conn, pg_dsn, monkeypatch, tmp_path):
    """fix-split: a develop run whose session is kept, in a real worktree with splitbill's FACTORY.md."""
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    worktree = make_repo(tmp_path, "api", {"docs/code-factory/FACTORY.md": RULES, "core.py": "x = 1\n"})
    task_id = store.add_task(conn, "fix the split", repos=["acme/api"], pipeline=["develop", "review", "checks", "pr"])
    store.set_state(conn, task_id, "waiting")
    unit = conn.execute(
        "INSERT INTO units (task_id, repo, worktree, branch) VALUES (%s, 'acme/api', %s, 'factory/x') RETURNING id",
        (task_id, str(worktree)),
    ).fetchone()[0]
    session = {"id": "s-dev", "cwd": str(worktree)}
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'develop', 'finished', %s)",
        (task_id, unit, json.dumps({"summary": "fixed it", "session": session})),
    )
    return task_id, worktree, unit


class Terminal:
    """The developer's interactive claude: records the argv and the task's state while it runs, makes their
    edits, and writes the forked session's file as Claude Code would."""

    def __init__(self, conn, task_id, edit=None):
        self.conn, self.task_id, self.edit, self.argv, self.state = conn, task_id, edit, None, None

    def __call__(self, argv, cwd, env):
        self.argv = argv
        self.state = self.conn.execute("SELECT state FROM tasks WHERE id = %s", (self.task_id,)).fetchone()[0]
        if self.edit:
            for path, text in self.edit.items():
                (Path(cwd) / path).write_text(text)
        folder = attach.sessions_root() / attach.re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        folder.mkdir(parents=True, exist_ok=True)
        named = argv[argv.index("--session-id") + 1] if "--session-id" in argv else None
        (folder / f"{named or 's-fork'}.jsonl").write_text("{}\n")
        return subprocess.CompletedProcess(argv, 0)


def answers(*typed):
    queue = list(typed)
    return lambda _question: queue.pop(0)


def summary(*notes, seen=None):
    def ask(prompt, **kw):
        if seen is not None:
            seen.append(kw)
        return Answer({"notes": list(notes)}, "", "haiku", 0.0, 0, 0)

    return ask


def test_attaching_to_develop_forks_it_your_changes_go_to_review_and_your_decisions_become_notes(conn, task):
    task_id, worktree, _ = task
    terminal, seen, lines = Terminal(conn, task_id, {"core.py": "x = 2\n"}), [], []
    code = attach.run("fix-split", ask=answers("", "", "y"), out=lines.append, sh=terminal,
                      summarize=summary("keep x an int", seen=seen))
    assert code == 0 and terminal.state == "paused", "nothing starts while you work"
    assert terminal.argv[1:] == ["--resume", "s-dev", "--fork-session"], "a copy, and develop can edit"
    assert seen[0]["resume"] == "s-fork", "the notes come from your session, not the factory's"
    person = conn.execute(
        "SELECT round, model, output FROM steps WHERE task_id = %s AND model = 'person'", (task_id,)
    ).fetchone()
    assert person[:2] == (2, "person") and person[2]["by_person"] and person[2]["commit"]
    assert subprocess.run(["git", "-C", str(worktree), "status", "--porcelain"], check=True, capture_output=True, text=True).stdout == ""
    assert "keep x an int" in steer.notes(conn, task_id)[0]["text"]
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] == "ready"


def test_a_forbidden_change_isnt_committed_and_stays_yours(conn, task):
    task_id, worktree, _ = task
    lines = []
    attach.run(task_id, ask=answers("n"), out=lines.append, sh=Terminal(conn, task_id, {"uv.lock": "x"}), summarize=summary())
    assert any("Not committed: uv.lock" in line for line in lines)
    assert (worktree / "uv.lock").read_text() == "x", "your file is never put back"
    assert conn.execute("SELECT count(*) FROM steps WHERE model = 'person'").fetchone() == (0,)
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] == "ready"


def test_a_plan_session_opens_read_only(conn, task):
    task_id, worktree, _ = task
    conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', %s)",
        (task_id, json.dumps({"session": {"id": "s-plan", "cwd": str(worktree)}})),
    )
    terminal = Terminal(conn, task_id)
    attach.run(task_id, "plan", ask=answers("n"), out=lambda _: None, sh=terminal, summarize=summary())
    assert terminal.argv[1:] == ["--resume", "s-plan", "--fork-session", "--permission-mode", "plan"]


def test_explore_is_your_own_read_only_session_and_can_be_continued(conn, task):
    task_id, _, _ = task
    first = Terminal(conn, task_id)
    attach.run(task_id, explore=True, ask=answers("n"), out=lambda _: None, sh=first, summarize=summary())
    assert first.argv[1] == "--session-id" and first.argv[3:5] == ["--permission-mode", "plan"]
    assert "fix the split" in first.argv[-1] and "fixed it" in first.argv[-1], "it starts from what the task knows"
    again = Terminal(conn, task_id)
    attach.run(task_id, explore=True, ask=answers("", "n"), out=lambda _: None, sh=again, summarize=summary())
    assert again.argv[1:3] == ["--resume", first.argv[2]]


def test_attach_waits_for_a_running_step_with_the_task_paused_so_nothing_new_starts(conn, task):
    task_id, _, unit = task
    review = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step) VALUES (%s, %s, 'review') RETURNING id", (task_id, unit)
    ).fetchone()[0]
    states, lines = [], []

    def ask(question):
        if question.startswith("review is running"):
            return ""
        states.append(conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0])
        conn.execute("UPDATE steps SET state = 'finished' WHERE id = %s", (review,))  # the step ends meanwhile
        return "n"

    terminal = Terminal(conn, task_id)
    attach.run(
        task_id, ask=ask, out=lines.append, sh=terminal, summarize=summary(), poll=0, sleep=lambda _s: ask("tick")
    )
    assert states[0] == "paused" and terminal.state == "paused", "paused while it waits and while you work"
    assert "Waiting for review to finish" in lines[0]
    assert lines[-1] == "fix-split is resumed: its next step starts on the factory's next tick."


def test_a_task_you_paused_stays_paused_and_you_are_told(conn, task):
    task_id, _, _ = task
    ops.pause(conn, task_id)
    lines = []
    attach.run(task_id, ask=answers("n"), out=lines.append, sh=Terminal(conn, task_id), summarize=summary())
    assert lines[-1] == "fix-split is still paused, as it was before you attached: `cfl resume fix-split` continues it."


def test_a_claude_that_ends_at_once_is_reported_and_asks_nothing(conn, task):
    task_id, _, _ = task
    lines = []
    quick = lambda argv, cwd, env: subprocess.CompletedProcess(argv, 1)  # saves no session
    attach.run(task_id, ask=answers(), out=lines.append, sh=quick, summarize=summary())
    assert any(line.startswith("Claude ended after 0s (exit code 1) without a session") for line in lines)


def test_attach_refuses_while_a_step_runs_and_without_a_session(conn, task):
    task_id, _, unit = task
    conn.execute("INSERT INTO steps (task_id, unit_id, step) VALUES (%s, %s, 'review')", (task_id, unit))
    asked = []
    no = lambda question: asked.append(question) or "n"
    assert attach.run(task_id, ask=no, sh=Terminal(conn, task_id)) == 1
    assert asked == ["review is running. Wait for it to finish, then attach? [Y/n] "]
    other = store.add_task(conn, "y")
    with pytest.raises(attach.Refused, match="no saved explore, plan or develop session"):
        attach.run(other, sh=Terminal(conn, other))
    store.set_state(conn, other, "done")
    with pytest.raises(attach.Refused, match="is done"):
        attach.run(other, sh=Terminal(conn, other))
    assert ops.task(conn, task_id)["task"]["state"] == "waiting", "a refused attach changes nothing"


def test_on_exit_it_says_what_the_task_waits_for_and_that_no_message_means_no_notes(conn, task):
    task_id, _, _ = task
    step = conn.execute("SELECT id FROM steps WHERE task_id = %s", (task_id,)).fetchone()[0]
    decision = store.ask(conn, task_id, "checkpoint", step, None)
    lines = []

    looked_only = lambda argv, cwd, env: subprocess.CompletedProcess(argv, 0)  # no message sent: no fork saved
    attach.run(task_id, ask=answers(), out=lines.append, sh=looked_only, summarize=summary(), quick_exit=0.0)
    assert "No message was sent in the session, so there is nothing to summarize." in lines
    assert lines[-1] == f"fix-split is resumed and waits for decision {decision} (checkpoint): `cfl decisions {decision}`."


# A failed task: attach opens the step that failed, to fix it ----------------------------------------------------


def failing(conn, task_id, unit, step, output=None, error="", reason="it failed"):
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output, error) VALUES (%s, %s, %s, 'failed', %s, %s)",
        (task_id, unit, step, json.dumps(output) if output is not None else None, error),
    )
    store.set_state(conn, task_id, "failed", reason)


def test_a_failed_command_step_opens_a_new_session_told_the_failure_and_your_fix_continues_the_task(conn, task):
    task_id, _, unit = task
    failing(conn, task_id, unit, "checks", {"command": "uv run pytest", "tail": "FAILED test_core.py::test_x"},
            reason="checks failed after 2 rounds: test_x")  # fmt: skip
    terminal, lines = Terminal(conn, task_id, {"core.py": "x = 3\n"}), []
    assert attach.run("fix-split", ask=answers("", "n"), out=lines.append, sh=terminal, summarize=summary()) == 0
    assert "--session-id" in terminal.argv and "--resume" not in terminal.argv and "plan" not in terminal.argv
    message = terminal.argv[-1]
    assert "failed at its checks step" in message and "FAILED test_core.py::test_x" in message and "uv run pytest" in message
    assert "fix it here" in message and "checks failed after 2 rounds" in message
    assert "Attaching to fix-split's failed checks step (a new session told the failure), you can edit" in lines[0]
    by_you = conn.execute("SELECT model FROM steps WHERE task_id = %s AND step = 'develop' ORDER BY id DESC LIMIT 1", (task_id,))
    assert by_you.fetchone() == ("person",)
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("ready",), "it goes on"
    assert not any("Retry" in line for line in lines), "a fix is no retry"


def test_a_failed_claude_step_resumes_its_own_session_and_no_change_offers_a_retry(conn, task):
    task_id, worktree, unit = task
    folder = attach.sessions_root() / attach.re.sub(r"[^A-Za-z0-9]", "-", str(worktree))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "s-review.jsonl").write_text("{}\n")
    failing(conn, task_id, unit, "review", {"session": {"id": "s-review", "cwd": str(worktree)}},
            error="ClaudeFailed: over the budget")  # fmt: skip
    terminal, lines = Terminal(conn, task_id), []
    assert attach.run("fix-split", ask=answers("n", "y"), out=lines.append, sh=terminal, summarize=summary()) == 0
    assert terminal.argv[1:4] == ["--resume", "s-review", "--fork-session"] and "plan" not in terminal.argv
    assert "over the budget" in terminal.argv[-1]
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("ready",)
    assert lines[-1] == "fix-split is retried: review runs again on the factory's next tick."


def test_a_failed_plan_opens_read_only_and_saying_no_leaves_it_failed(conn, task):
    task_id, _, _ = task
    failing(conn, task_id, None, "plan", error="ClaudeFailed: no answer")
    terminal, lines = Terminal(conn, task_id), []
    assert attach.run("fix-split", ask=answers("n", ""), out=lines.append, sh=terminal, summarize=summary()) == 0
    assert terminal.argv[terminal.argv.index("--permission-mode") + 1] == "plan", "plan has no worktree to fix"
    assert "don't edit files" in terminal.argv[-1]
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("failed",)
    assert "stays failed" in lines[-1] and "cfl close fix-split" in lines[-1]


def test_attach_names_review_and_your_agent_steps_too(conn, task):
    task_id, worktree, unit = task
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'review', 'finished', %s)",
        (task_id, unit, json.dumps({"session": {"id": "s-rev", "cwd": str(worktree)}})),
    )
    terminal = Terminal(conn, task_id)
    attach.run("fix-split", "review", ask=answers("n"), out=lambda _: None, sh=terminal, summarize=summary())
    assert terminal.argv[1:3] == ["--resume", "s-rev"] and terminal.argv[-1] == "plan", "review is read-only"
    with pytest.raises(attach.Refused, match="attach to explore, plan, develop, review"):
        attach.run("fix-split", "deploy", ask=answers(), out=lambda _: None, sh=terminal)
