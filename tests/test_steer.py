"""Steering a task: notes (cfl tell) reach its steps, before and while they run; skip, unskip and hold change
its route; a checkpoint's answer is applied."""

import json
import subprocess
import sys
import textwrap

import pytest

from cfl import claude, ops, steer, steps, store

FAKE_CLAUDE = textwrap.dedent(
    """
    import json, sys
    def out(event):
        print(json.dumps(event), flush=True)
    got = [json.loads(sys.stdin.readline())["message"]["content"]]
    out({"type": "system", "subtype": "init"})
    got.append(json.loads(sys.stdin.readline())["message"]["content"])  # a note, sent while it runs
    out({"type": "result", "is_error": False, "result": "", "structured_output": {"got": got},
         "session_id": "s-1", "total_cost_usd": 0.001, "modelUsage": {}})
    rest = sys.stdin.read()  # stdin closes after the result
    sys.exit(0 if rest == "" else 3)
    """
)


def test_a_running_claude_gets_the_prompt_then_each_note_and_ends_when_it_answers(tmp_path):
    script = tmp_path / "claude.py"
    script.write_text(FAKE_CLAUDE)
    queue = [[], ["use the retry helper"]]
    events = []
    code, _, _, timed_out = claude.stream(
        [sys.executable, str(script)],
        cwd=tmp_path,
        timeout=20,
        popen=subprocess.Popen,
        on_event=events.append,
        first="the task",
        inbox=lambda: queue.pop(0) if queue else [],
        poll=0.05,
    )
    assert (code, timed_out) == (0, False)
    assert events[-1]["structured_output"] == {"got": ["the task", "use the retry helper"]}


def test_a_kept_session_has_no_no_persistence_flag_and_comes_back_with_its_id():
    seen = []

    class Child:
        def __init__(self):
            import io

            done = {"type": "result", "is_error": False, "result": "", "session_id": "s-9", "modelUsage": {}}
            self.stdout, self.returncode = io.StringIO(json.dumps(done) + "\n"), 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def popen(argv, **kw):
        seen.append(argv)
        return Child()

    kept = claude.ask("p", model="sonnet", popen=popen, keep_session=True)
    gone = claude.ask("p", model="sonnet", popen=popen)
    assert "--no-session-persistence" not in seen[0] and "--no-session-persistence" in seen[1]
    assert (kept.session_id, gone.session_id) == ("s-9", None)
    named = claude.ask("p", model="sonnet", popen=popen, keep_session=True, session_id="s-given")
    assert seen[2][seen[2].index("--session-id") + 1] == "s-given", "its id known before it runs"
    assert named.session_id == "s-9", "the reply's id wins (they are the same in a real run)"


@pytest.mark.pg
def test_notes_go_into_the_prompt_once_and_new_ones_arrive_live(conn, pg_dsn, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    task_id = store.add_task(conn, "fix the split")
    first = ops.tell(conn, task_id, "keep the public API")
    assert first["delivery"] == "the next plan, develop or review run reads it"
    step_id = conn.execute("INSERT INTO steps (task_id, step, model) VALUES (%s, 'develop', 'sonnet') RETURNING id", (task_id,)).fetchone()[0]
    ctx = steps.Context(conn, task_id, None, step_id, 1, None)
    prompt, schema, inbox, system = steer.wire(ctx, "do it", {"type": "object", "properties": {"summary": {}}}, "rules")
    assert "keep the public API" in prompt and "developer_notes" in schema["properties"]
    assert inbox() == [], "the note in the prompt isn't sent again"
    assert "gets it now" in ops.tell(conn, "fix-split", "and add a test for 3 people")["delivery"]
    live = inbox()
    assert len(live) == 1 and live[0].endswith("and add a test for 3 people") and "FACTORY.md" in live[0]
    token = live[0].removeprefix("[developer note ").split("]")[0]
    assert len(token) == 12 and system.startswith("rules\n\n") and f"`[developer note {token}]`" in system
    assert token not in prompt, "only the system prompt and the live notes carry the token"
    assert steer.wire(ctx, "again", {"type": "object", "properties": {}})[3] != system, "a new token each run"
    assert conn.execute("SELECT step_id, live FROM notes ORDER BY id").fetchall() == [(step_id, False), (step_id, True)]
    assert [n["text"] for n in ops.task(conn, task_id)["notes"]] == ["keep the public API", "and add a test for 3 people"]


@pytest.mark.pg
def test_tell_refuses_an_empty_note_and_an_ended_task(conn):
    task_id = store.add_task(conn, "x")
    with pytest.raises(ops.Refused, match="empty"):
        ops.tell(conn, task_id, "  ")
    store.set_state(conn, task_id, "done")
    with pytest.raises(ops.Refused, match="can't tell a task that is done"):
        ops.tell(conn, task_id, "more")


@pytest.mark.pg
def test_skip_and_unskip_keep_the_kinds_order_and_never_touch_a_running_step(conn):
    task_id = store.add_task(conn, "x", kind="bug", pipeline=["plan", "develop", "review", "checks", "pr", "ready", "learn"])
    assert ops.skip(conn, task_id, ["review", "learn"])["pipeline"] == ["plan", "develop", "checks", "pr", "ready"]
    assert ops.unskip(conn, task_id, ["review"]) == {
        "task_id": task_id, "pipeline": ["plan", "develop", "review", "checks", "pr", "ready"], "skip": ["learn"],
    }  # fmt: skip
    conn.execute("INSERT INTO steps (task_id, step) VALUES (%s, 'develop')", (task_id,))
    with pytest.raises(ops.Refused, match="develop is running"):
        ops.skip(conn, task_id, ["develop"])
    assert "review" not in ops.skip(conn, task_id, ["review"])["pipeline"], "another step may run meanwhile"
    for bad, why in ((["classify"], "always runs"), (["nope"], "unknown step")):
        with pytest.raises(ops.Refused, match=why):
            ops.skip(conn, task_id, bad)


@pytest.mark.pg
def test_a_checkpoint_answer_continues_skips_or_becomes_a_note(conn):
    task_id = store.add_task(conn, "x", kind="bug", pipeline=["plan", "develop", "review", "checks", "pr"])
    assert ops.hold(conn, task_id, ["develop", "review"])["stop_after"] == ["develop", "review"]
    asked = []
    for answer in ("continue", "skip review", "use smaller commits"):
        step_id = conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'develop', 'finished') RETURNING id", (task_id,)).fetchone()[0]
        decision = store.ask(conn, task_id, "checkpoint", step_id, None)
        ops.answer(conn, decision, answer)
        asked.append(conn.execute("SELECT answer FROM decisions WHERE id = %s", (decision,)).fetchone()[0])
    assert asked == ["continue", "skip review", "continue, with a note: use smaller commits"]
    assert "review" not in conn.execute("SELECT pipeline FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    assert [n["text"] for n in steer.notes(conn, task_id)] == ["use smaller commits"]
    assert ops.unhold(conn, task_id)["stop_after"] == []


SPLITBILL_RULES = (steps.__file__.rsplit("/", 1)[0] + "/try_repo/docs/code-factory/FACTORY.md")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """acme/api with splitbill's FACTORY.md on origin/main: forbidden .github/** and uv.lock, decision
    pyproject.toml, max_files 10."""
    from conftest import make_repo

    from cfl import paths

    with open(SPLITBILL_RULES) as rules:
        checkout = make_repo(tmp_path, "api", {"docs/code-factory/FACTORY.md": rules.read()})
    monkeypatch.setattr(paths, "known_repos", lambda root=None: {"acme/api": checkout})
    return checkout


@pytest.mark.pg
def test_only_the_developer_lifts_a_named_rule_for_one_task_and_every_step_sees_it(conn, repo):
    from cfl import factory_md

    task_id = store.add_task(conn, "update the CI", repos=["acme/api"])
    other = store.add_task(conn, "something else", repos=["acme/api"])
    reply = ops.tell(conn, task_id, "fix the workflow", allow=[".github/**", "pyproject.toml"], limits=["max_files=40"])
    assert reply["lifted"] == {"forbidden_paths": [".github/**"], "decision_paths": ["pyproject.toml"], "limits": {"max_files": 40}}
    assert "lifted for this task" in steer.notes(conn, task_id)[0]["text"], "the step reads it in the note too"
    spec = steer.for_task(conn, task_id, factory_md.load(repo))
    assert spec.forbidden_paths == ["uv.lock"] and spec.decision_paths == [] and spec.limits["max_files"] == 40
    assert steer.for_task(conn, other, factory_md.load(repo)).forbidden_paths == [".github/**", "uv.lock"], "one task only"
    assert steer.describe(steer.lifted(conn, task_id)) == [
        "forbidden path `.github/**` may be edited",
        "decision path `pyproject.toml` needs no person first",
        "limit `max_files` is 40",
    ]


@pytest.mark.pg
def test_a_lift_must_name_a_rule_the_repos_have_and_a_real_limit(conn, repo):
    task_id = store.add_task(conn, "x", repos=["acme/api"])
    for allow, limits, why in (
        ([".github/workflows/ci.yml"], [], "have: \\['.github/\\*\\*', 'pyproject.toml', 'uv.lock'\\]"),
        ([], ["max_files=0"], "whole number above 0"),
        ([], ["speed=fast"], "expected KEY=VALUE"),
        ([], ["new_dependencies=maybe"], "true or false"),
    ):
        with pytest.raises(ops.Refused, match=why):
            ops.tell(conn, task_id, "go", allow=allow, limits=limits)
    assert steer.lifted(conn, task_id) == {} and steer.notes(conn, task_id) == [], "a refused lift adds no note"
    unclassified = store.add_task(conn, "y")
    with pytest.raises(ops.Refused, match="no repos yet"):
        ops.tell(conn, unclassified, "go", allow=[".github/**"])


@pytest.mark.pg
def test_redo_marks_the_step_closes_what_it_replaces_and_keeps_the_note(conn):
    task_id = store.add_task(conn, "x", kind="bug", pipeline=["plan", "develop", "review", "checks", "pr", "ready"])
    with pytest.raises(ops.Refused, match="develop hasn't run yet"):
        ops.redo(conn, task_id, "develop")
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state) VALUES (%s, 'develop', 'finished') RETURNING id", (task_id,)
    ).fetchone()[0]
    checkpoint = store.ask(conn, task_id, "checkpoint", step, None)
    reply = ops.redo(conn, task_id, "develop", "use a dataclass")
    assert reply["next"].startswith("a new develop round")
    row = conn.execute("SELECT redo, state FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row == ([["develop", step]], "ready")
    assert conn.execute("SELECT answer FROM decisions WHERE id = %s", (checkpoint,)).fetchone()[0] == "replaced: redo develop"
    assert [n["text"] for n in ops.task(conn, task_id)["notes"]] == ["use a dataclass"]
    question = store.ask(conn, task_id, "question", step, None)
    with pytest.raises(ops.Refused, match=f"decision {question} \\(question\\) is open"):
        ops.redo(conn, task_id, "develop")
    for bad, why in (("pr", "redo explore"), ("learn", "redo explore")):
        with pytest.raises(ops.Refused, match=why):
            ops.redo(conn, task_id, bad)


@pytest.mark.pg
def test_redo_opens_a_done_task_whose_pr_is_still_open_and_not_a_merged_one(conn):
    task_id = store.add_task(conn, "x", kind="bug", pipeline=["develop", "pr", "ready", "learn"])
    unit = conn.execute(
        "INSERT INTO units (task_id, repo, state, pr_url) VALUES (%s, 'acme/calc', 'pr', %s) RETURNING id",
        (task_id, "https://github.com/acme/calc/pull/5"),
    ).fetchone()[0]
    conn.execute("INSERT INTO steps (task_id, unit_id, step, state) VALUES (%s, %s, 'develop', 'finished')", (task_id, unit))
    store.set_state(conn, task_id, "done", None)
    ops.redo(conn, task_id, "develop", "merge main and fix the conflict")
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] == "ready"
    assert [n["text"] for n in ops.task(conn, task_id)["notes"]] == ["merge main and fix the conflict"]
    store.set_state(conn, task_id, "done", None)
    conn.execute("UPDATE units SET state = 'merged' WHERE id = %s", (unit,))
    with pytest.raises(ops.Refused, match="can't redo a step of a task that is done"):
        ops.redo(conn, task_id, "develop")


@pytest.mark.pg
def test_add_step_puts_it_after_the_step_named_or_where_its_kind_has_it(conn):
    task_id = store.add_task(conn, "x", kind="bug", pipeline=["plan", "develop", "checks", "pr"])
    assert ops.add_step(conn, task_id, "review")["pipeline"] == ["plan", "develop", "review", "checks", "pr"]
    assert ops.add_step(conn, task_id, "learn", after="pr")["pipeline"][-1] == "learn"
    with pytest.raises(ops.Refused, match="already in"):
        ops.add_step(conn, task_id, "review")
    with pytest.raises(ops.Refused, match="isn't in the task's steps"):
        ops.add_step(conn, task_id, "ready", after="post")
