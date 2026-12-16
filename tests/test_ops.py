"""What the developer's Claude can do through the MCP, against a real state."""

import asyncio
import json

import pytest
from conftest import git, make_repo
from mcp.server.mcpserver.exceptions import ToolError

from cfl import cli, config, db, inputs, mcp_server, ops, runner, store
from cfl.pipeline import DEFAULT_PIPELINES, Start, next_step

pytestmark = pytest.mark.pg


def test_add_tasks_reads_the_source_from_the_text(conn):
    added = ops.add_tasks(
        conn,
        [
            {"text": "the KPI resolver crashes on cost"},
            {"text": "https://github.com/acme/actions/pull/504"},
            {"text": "ENG-123"},
            {"text": "https://acme.slack.com/archives/C0BACKEND1/p1793261000000000"},
            {
                "text": "bump ruff",
                "kind": "chore",
                "repos": ["acme/actions"],
                "skip": ["review"],
                "linear": False,
            },
        ],
    )["added"]
    assert [a["source"] for a in added] == ["text", "pr", "linear", "alert", "text"]
    assert added[1]["kind"] == "pr-review" and added[1]["repos"] == ["acme/actions"]
    assert added[1]["pipeline"] == ["review", "post"]
    assert added[4]["pipeline"] == ["develop", "checks", "pr", "learn"], "review skipped"
    assert added[0]["pipeline"] == [], "no kind: classify decides"
    assert conn.execute("SELECT linear FROM tasks WHERE id = %s", (added[4]["id"],)).fetchone() == (False,)


def test_a_pr_url_in_a_sentence_is_a_reference_not_the_work(conn):
    text = (
        "Bug: the dashboard counts closed tasks; seen on https://github.com/acme/code-factory/pull/141, "
        "https://github.com/acme/code-factory/pull/143 and https://github.com/acme/code-factory/pull/149"
    )
    added = ops.add_tasks(conn, [{"text": text}])["added"][0]
    assert added["source"] == "text" and added["kind"] is None
    assert added["repos"] == [] and added["pipeline"] == []
    row = conn.execute("SELECT source_ref FROM tasks WHERE id = %s", (added["id"],)).fetchone()
    assert row == (None,)


def test_review_mentioned_mid_text_does_not_make_a_pr_task(conn):
    text = "Bug: review compared https://github.com/acme/code-factory/pull/149 twice instead of our change"
    added = ops.add_tasks(conn, [{"text": text}])["added"][0]
    assert added["source"] == "text" and added["kind"] is None


def test_a_follow_up_to_a_pr_is_on_that_pr_and_classify_names_its_kind(conn):
    url = "https://github.com/acme/actions/pull/504"
    added = ops.add_tasks(conn, [{"text": f"Follow-up to {url}: also handle tags"}])["added"][0]
    assert added["source"] == "pr" and added["kind"] is None
    assert added["repos"] == ["acme/actions"] and added["pipeline"] == []
    row = conn.execute("SELECT source_ref FROM tasks WHERE id = %s", (added["id"],)).fetchone()
    assert row == (url,)


@pytest.mark.parametrize(
    "text",
    [
        "https://github.com/acme/actions/pull/504/files",
        "Please review https://github.com/acme/actions/pull/504",
        "review this PR: https://github.com/acme/actions/pull/504",
        "https://github.com/acme/actions/pull/504/",
    ],
)
def test_a_pr_url_is_the_work_when_it_is_alone_or_asked_to_be_reviewed(conn, text):
    added = ops.add_tasks(conn, [{"text": text}])["added"][0]
    assert added["source"] == "pr" and added["kind"] == "pr-review"
    assert added["repos"] == ["acme/actions"] and added["pipeline"] == ["review", "post"]


@pytest.mark.parametrize(
    "text",
    [
        "HTTPS://GITHUB.COM/acme/x/pull/1",
        "Review https://GitHub.com/acme/x/pull/1",
        "Follow-up to https://GitHub.com/acme/x/pull/1: more",
    ],
)
def test_a_mixed_case_pr_url_is_not_a_pr_task_and_does_not_crash(conn, text):
    added = ops.add_tasks(conn, [{"text": text}])["added"][0]
    assert added["source"] == "text" and added["kind"] is None and added["repos"] == []


def test_an_explicit_pr_review_on_a_sentence_still_reviews_the_url_in_it(conn):
    url = "https://github.com/acme/actions/pull/9"
    added = ops.add_tasks(conn, [{"text": f"look at {url} when you can", "kind": "pr-review"}])["added"][0]
    assert added["source"] == "pr" and added["repos"] == ["acme/actions"]
    row = conn.execute("SELECT source_ref FROM tasks WHERE id = %s", (added["id"],)).fetchone()
    assert row == (url,)


@pytest.mark.parametrize(
    ("item", "why"),
    [
        ({"text": ""}, "needs text"),
        ({"text": "x", "kind": "epic"}, "kind"),
        ({"text": "x", "skip": ["deploy"]}, "unknown step"),
        ({"text": "review the login flow", "kind": "pr-review"}, "PR URL"),
        ({"text": "ENG-123", "kind": "pr-review"}, "PR URL"),
    ],
)
def test_a_bad_item_is_refused_with_why(conn, item, why):
    with pytest.raises(ops.Refused, match=why):
        ops.add_tasks(conn, [item])


def test_set_pipeline_refuses_pr_review_for_a_task_without_a_pr(conn):
    task_id = store.add_task(
        conn, "fix the README", kind="chore", repos=["acme/actions"], pipeline=["develop"]
    )
    with pytest.raises(ops.Refused, match="PR URL"):
        ops.set_pipeline(conn, task_id, kind="pr-review")
    assert conn.execute("SELECT kind FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("chore",)


def open_decision(conn):
    task_id = store.add_task(conn, "x", pipeline=["plan"])
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', '{\"plan\": \"two units\"}') RETURNING id",
        (task_id,),
    ).fetchone()[0]
    store.ask(conn, task_id, "plan_approval", step, None)
    store.set_state(conn, task_id, "waiting", "decision: plan_approval")
    return task_id, conn.execute("SELECT id FROM decisions").fetchone()[0]


def test_decisions_show_what_the_step_produced_and_an_answer_lets_the_task_continue(conn):
    task_id, decision_id = open_decision(conn)
    (shown,) = ops.decisions(conn)["decisions"]
    assert shown["kind"] == "plan_approval" and shown["step_output"] == {"plan": "two units"}
    assert "approve" in shown["options"]
    assert shown["explanation"] is None and shown["explanation_state"] == "explaining"

    assert ops.answer(conn, decision_id, "approve")["continues"]
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("ready",)
    assert ops.decisions(conn)["decisions"] == []
    with pytest.raises(ops.Refused, match="already answered"):
        ops.answer(conn, decision_id, "reject")
    with pytest.raises(ops.Refused, match="doesn't exist"):
        ops.answer(conn, 999, "approve")


def test_a_pr_human_review_names_the_pr_and_takes_approved_or_whats_wrong(conn):
    task_id = store.add_task(conn, "x", pipeline=["ready"])
    output = {"marked_ready": True, "pr_url": "https://github.com/acme/calc/pull/12"}
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'ready', 'finished', %s) RETURNING id",
        (task_id, json.dumps(output)),
    ).fetchone()[0]
    store.ask(conn, task_id, "pr_human_review", step, None)
    question = conn.execute("SELECT question FROM decisions").fetchone()[0]
    assert output["pr_url"] in question and "merge it on GitHub" in question and "never merges" in question

    decision_id = conn.execute("SELECT id FROM decisions").fetchone()[0]
    ops.answer(conn, decision_id, "Approved.")
    assert conn.execute("SELECT answer FROM decisions").fetchone() == ("approved",)
    data = conn.execute("SELECT data FROM events WHERE kind = 'decision_answered'").fetchone()[0]
    assert data["gate"] == "pr_human_review" and data["answer"] == "approved"
    assert ops.pr_human_review_answer("approve") == "approved"
    assert ops.pr_human_review_answer("Merged.") == "approved" and ops.pr_human_review_answer("LGTM") == "approved"
    assert ops.pr_human_review_answer("the migration is wrong") == "the migration is wrong"
    assert ops.task(conn, task_id)["notes"] == [], "approved is no note"


def test_whats_wrong_with_a_ready_pr_reaches_develop_as_a_note(conn):
    task_id = store.add_task(conn, "x", pipeline=["develop", "pr", "ready"])
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'ready', 'finished', '{}') RETURNING id", (task_id,)
    ).fetchone()[0]
    store.set_state(conn, task_id, "waiting", "decision: pr_human_review")
    decision_id = store.ask(conn, task_id, "pr_human_review", step, None)
    assert ops.answer(conn, decision_id, "has conflicts")["continues"]
    assert [n["text"] for n in ops.task(conn, task_id)["notes"]] == ["What's wrong with the PR, from its review: has conflicts"]

def test_a_review_dispute_carries_develops_reply_from_its_round(conn):
    task_id = store.add_task(conn, "x", pipeline=["develop", "review"])
    unit_id = conn.execute(
        "INSERT INTO units (task_id, repo) VALUES (%s, 'acme/calc') RETURNING id", (task_id,)
    ).fetchone()[0]

    def add_step(step, round_, output):
        return conn.execute(
            "INSERT INTO steps (task_id, unit_id, step, round, state, output) VALUES (%s, %s, %s, %s, 'finished', %s)"
            " RETURNING id",
            (task_id, unit_id, step, round_, json.dumps(output)),
        ).fetchone()[0]

    add_step("develop", 1, {"summary": "old"})
    add_step("develop", 2, {"summary": "fixed A; B is on base"})
    review_step = add_step("review", 2, {"summary": "still missing a test", "findings": []})
    dispute = store.ask(conn, task_id, "review_dispute", review_step, unit_id)
    plan = store.ask(conn, task_id, "plan_approval", review_step, None)

    assert ops.decision(conn, dispute)["develop_reply"] == "fixed A; B is on base"
    listed = {d["id"]: d for d in ops.decisions(conn)["decisions"]}
    assert listed[dispute]["develop_reply"] == "fixed A; B is on base"
    assert listed[plan]["develop_reply"] is None
    assert ops.decision(conn, plan)["develop_reply"] is None


def claude_edits_decision(conn):
    task_id = store.add_task(conn, "x", pipeline=["develop"])
    output = {
        "claude_summary": "the pattern says why",
        "claude_pending": [
            {
                "path": ".claude/patterns/x.md",
                "diff": "--- a/.claude/patterns/x.md\n+++ b/.claude/patterns/x.md\n-old\n+new\n",
                "added": 1,
                "removed": 1,
                "old_sha256": "ab",
            },
            {"path": ".claude/README.md", "diff": "--- /dev/null\n+++ b/.claude/README.md\n+hi\n", "added": 1,
             "removed": 0, "old_sha256": None},
        ],
        "claude_refused": [{"path": ".claude/settings.json", "why": "changes permissions or hooks"}],
    }
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'develop', 'finished', %s) RETURNING id",
        (task_id, json.dumps(output)),
    ).fetchone()[0]
    store.ask(conn, task_id, "claude_edits", step, None)
    return output, conn.execute("SELECT id FROM decisions").fetchone()[0]


def test_claude_edits_takes_apply_or_ignore_and_refuses_anything_else(conn):
    for typed in ("OK.", "apply", " Approve ", "yes!"):
        assert ops.claude_edits_answer(typed) == "apply"
    for typed in ("Ignore", "no", "reject.", "drop"):
        assert ops.claude_edits_answer(typed) == "ignore"

    _, decision_id = claude_edits_decision(conn)
    with pytest.raises(ops.Refused, match="claude_edits takes 'apply' or 'ignore'"):
        ops.answer(conn, decision_id, "maybe later")
    assert conn.execute("SELECT answer FROM decisions").fetchone() == (None,), "an unclear reply writes nothing"
    ops.answer(conn, decision_id, "OK.")
    assert conn.execute("SELECT answer FROM decisions").fetchone() == ("apply",)


def test_take_issue_takes_take_or_leave_and_refuses_anything_else(conn):
    for typed in ("Take.", "yes", " OK ", "mine!"):
        assert ops.take_issue_answer(typed) == "take"
    for typed in ("Leave", "no", "skip.", "drop"):
        assert ops.take_issue_answer(typed) == "leave"

    task_id, decision_id = store.add_unsure_input_task(
        conn, "CF-1", "issue 1", kind=None, claim="cf-sam", question="CF-1 may be Dana's: x",
        would_have={"issue": "CF-1", "by": "Dana", "why": "x", "claim_key": None},
    )
    assert conn.execute("SELECT state, reason FROM tasks WHERE id = %s", (task_id,)).fetchone() == (
        "waiting", "decision: take_issue"
    )
    with pytest.raises(ops.Refused, match="take_issue takes 'take' or 'leave'"):
        ops.answer(conn, decision_id, "perhaps")
    assert conn.execute("SELECT answer FROM decisions").fetchone() == (None,), "an unclear reply writes nothing"
    ops.answer(conn, decision_id, "Leave.")
    assert conn.execute("SELECT answer FROM decisions").fetchone() == ("leave",)


def test_a_claude_edits_decision_says_what_changed_and_carries_the_diff(conn):
    output, _ = claude_edits_decision(conn)
    question, options, would_have = conn.execute("SELECT question, options, would_have FROM decisions").fetchone()
    for shown in (
        "the pattern says why",
        "`.claude/patterns/x.md` (+1 -1)",
        "`.claude/README.md` (new)",
        "`.claude/settings.json`: changes permissions or hooks",
    ):
        assert shown in question
    assert options == ["apply", "ignore"]
    assert would_have == {"files": [".claude/patterns/x.md", ".claude/README.md"]}
    (shown,) = ops.decisions(conn)["decisions"]
    assert [p["diff"] for p in shown["step_output"]["claude_pending"]] == [
        p["diff"] for p in output["claude_pending"]
    ]


def test_a_plan_approval_is_read_however_it_is_typed(conn):
    for typed in ("Approve", "approve.", " APPROVE "):
        assert ops.plan_approval_answer(typed) == "approve"
    assert ops.plan_approval_answer("Reject!") == "reject"
    assert ops.plan_approval_answer("approve, but split unit 2") == "approve, but split unit 2"

    task_id, decision_id = open_decision(conn)
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'finished')", (task_id,))
    ops.answer(conn, decision_id, " Approve. ")
    assert conn.execute("SELECT answer FROM decisions").fetchone() == ("approve",)
    actions = next_step(store.snapshot(conn, task_id))
    assert not any(isinstance(a, Start) and a.step == "plan" for a in actions), "no second plan round"


def test_an_answer_says_where_it_came_from(conn, pg_dsn, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    _, first = open_decision(conn)
    asyncio.run(mcp_server.build().call_tool("answer", {"decision_id": first, "answer": "approve"}))
    assert conn.execute("SELECT answered_by FROM decisions WHERE id = %s", (first,)).fetchone() == ("cli-user",)

    task_id = store.add_task(conn, "second", pipeline=["plan"])
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state) VALUES (%s, 'plan', 'finished') RETURNING id", (task_id,)
    ).fetchone()[0]
    other = store.ask(conn, task_id, "plan_approval", step, None)
    ops.answer(conn, other, "approve", who=ops.DASHBOARD_USER)
    assert conn.execute("SELECT answered_by FROM decisions WHERE id = %s", (other,)).fetchone() == (
        "dashboard-user",
    )


def test_tasks_lists_every_task_by_state_and_page(conn):
    waiting, done, failed = (store.add_task(conn, name) for name in ("waiting", "done", "failed"))
    store.set_state(conn, waiting, "waiting", "decision: plan_approval")
    store.set_state(conn, done, "done")
    conn.execute("UPDATE tasks SET updated_at = now() - interval '3 days' WHERE id = %s", (done,))
    store.set_state(conn, failed, "failed", "boom")
    conn.execute("UPDATE tasks SET created_at = now() + interval '1 minute' WHERE id = %s", (failed,))

    everything = ops.tasks(conn)
    assert everything["tasks"][0]["id"] == failed, "newest first"
    assert {t["id"] for t in everything["tasks"]} == {waiting, done, failed}
    assert everything["total"] == 3 and everything["page"] == 1 and everything["state"] is None
    assert isinstance(everything["tasks"][0]["created_at"], str), "JSON-ready"
    assert [t["id"] for t in ops.tasks(conn, state="done")["tasks"]] == [done]
    second = ops.tasks(conn, per_page=2, page=2)
    assert len(second["tasks"]) == 1 and second["total"] == 3
    assert everything["counts"]["done"] == 1 and everything["counts"]["paused"] == 0
    assert set(everything["counts"]) == set(ops.TASK_STATES)
    with pytest.raises(ops.Refused, match="state"):
        ops.tasks(conn, state="nope")
    with pytest.raises(ops.Refused, match="page"):
        ops.tasks(conn, page=0)
    assert done not in [t["id"] for ts in ops.status(conn)["tasks_by_state"].values() for t in ts]


def test_tasks_among_limits_the_states_and_counts(conn):
    ids = {name: store.add_task(conn, name) for name in ("done", "failed", "closed", "running")}
    for name, task_id in ids.items():
        store.set_state(conn, task_id, name)
    ended = ops.tasks(conn, among=ops.ENDED_STATES)
    assert {t["id"] for t in ended["tasks"]} == {ids["done"], ids["failed"], ids["closed"]}
    assert set(ended["counts"]) == set(ops.ENDED_STATES) and ended["total"] == 3
    assert ended["among"] == list(ops.ENDED_STATES)
    assert [t["id"] for t in ops.tasks(conn, "done", among=ops.ENDED_STATES)["tasks"]] == [ids["done"]]
    with pytest.raises(ops.Refused, match="state"):
        ops.tasks(conn, "running", among=ops.ENDED_STATES)
    assert set(ops.tasks(conn)["counts"]) == set(ops.TASK_STATES)


def test_running_lists_each_step_and_side_process_with_its_model_and_log(conn, tmp_path):
    task_id = store.add_task(conn, "busy", models=json.dumps({"develop": "opus"}))
    store.set_state(conn, task_id, "running")
    log = tmp_path / "develop.log"
    log.write_text("".join(f"line {i}\n" for i in range(10)))
    insert = (
        "INSERT INTO steps (task_id, step, state, started_at, log_path, model)"
        " VALUES (%s, %s, %s, now() - %s::interval, %s, %s)"
    )
    conn.execute(insert, (task_id, "develop", "running", "3 minutes", str(log), "opus"))
    conn.execute(insert, (task_id, "review", "running", "2 minutes", None, config.get("models.review", conn)))
    conn.execute(insert, (task_id, "checks", "running", "1 minute", None, None))
    plan = conn.execute(
        insert + " RETURNING id", (task_id, "plan", "finished", "9 minutes", None, None)
    ).fetchone()[0]
    decision = store.ask(conn, task_id, "plan_approval", plan, None)
    side = runner.side_log(task_id, "explain", decision)
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text("a\nb\nc\n")
    db.event(conn, "inputs_sync_started", key="linear", source="linear", selector="")

    out = ops.running(conn, {"explain": [decision], "notify": [], "inputs": True}, 5)
    assert [s["step"] for s in out["steps"]] == ["develop", "review", "checks"]
    assert [s["model"] for s in out["steps"]] == ["opus", config.get("models.review", conn), None]
    assert out["steps"][0]["log_tail"] == "".join(f"line {i}\n" for i in range(5, 10))
    assert out["steps"][0]["elapsed_seconds"] >= 180 and "log_path" not in out["steps"][0]
    explain, sync = out["side"]
    assert (explain["kind"], explain["task_id"], explain["decision_id"]) == ("explain", task_id, decision)
    assert explain["model"] == config.get("models.wording", conn) and explain["log_tail"] == "a\nb\nc\n"
    assert sync["kind"] == "claim sync" and sync["task_id"] is None
    assert sync["model"] == config.get("models.inputs", conn) and sync["elapsed_seconds"] is not None
    assert out["slots_total"] == 3
    assert ops.running(conn, None)["side"] == []


def test_status_with_states_lists_only_those_states_of_any_age(conn):
    running, failed, done = (store.add_task(conn, name) for name in ("running", "failed", "done"))
    store.set_state(conn, running, "running")
    store.set_state(conn, failed, "failed", "boom")
    store.set_state(conn, done, "done")
    conn.execute("UPDATE tasks SET updated_at = now() - interval '3 days' WHERE id = %s", (done,))

    only_done = ops.status(conn, ["done"])
    assert list(only_done["tasks_by_state"]) == ["done"] and only_done["states"] == ["done"]
    assert [t["id"] for t in only_done["tasks_by_state"]["done"]] == [done]
    assert set(ops.status(conn, ["ended"])["tasks_by_state"]) == {"done", "failed"}
    unfiltered = ops.status(conn)
    assert "states" not in unfiltered
    assert done not in [t["id"] for ts in unfiltered["tasks_by_state"].values() for t in ts]

    more = [store.add_task(conn, f"failed {n}") for n in range(21)]
    for n, task_id in enumerate(more):
        store.set_state(conn, task_id, "failed", "boom")
        conn.execute("UPDATE tasks SET created_at = now() + make_interval(mins => %s) WHERE id = %s", (n + 1, task_id))
    newest = ops.status(conn, ["failed"])["tasks_by_state"]["failed"]
    assert [t["id"] for t in newest] == more[1:], "the newest 20, oldest to newest"
    with pytest.raises(ops.Refused, match="unknown state 'broken'"):
        ops.status(conn, ["broken"])


def test_pause_resume_and_stop_follow_the_task_state(conn):
    task_id = store.add_task(conn, "x")
    assert ops.pause(conn, task_id)["state"] == "paused"
    with pytest.raises(ops.Refused, match="can't pause a task that is paused"):
        ops.pause(conn, task_id)
    assert ops.resume(conn, task_id)["state"] == "ready"
    assert ops.stop(conn, task_id)["state"] == "stopped"
    with pytest.raises(ops.Refused, match="can't resume"):
        ops.resume(conn, task_id)


def failed_task(conn, title="x"):
    task_id = store.add_task(conn, title, pipeline=["develop", "checks"])
    for step, state in (("classify", "finished"), ("develop", "failed")):
        conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, %s, %s)", (task_id, step, state))
    store.set_state(conn, task_id, "failed", "develop failed: boom")
    return task_id


def test_retry_refuses_up_front_when_a_units_worktree_and_its_branch_are_gone(conn, tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    checkout = make_repo(tmp_path, "calc", {"README.md": "x"})
    task_id = failed_task(conn)
    worktree = str(tmp_path / "home/work" / task_id / "calc")
    conn.execute(
        "INSERT INTO units (task_id, repo, branch, worktree, state) VALUES (%s, 'acme/calc', %s, %s, 'failed')",
        (task_id, f"factory/{task_id}", worktree),
    )
    with pytest.raises(ops.Refused, match="is gone and its branch factory/"):
        ops.retry(conn, task_id)
    assert conn.execute("SELECT state, reason FROM tasks WHERE id = %s", (task_id,)).fetchone() == (
        "failed",
        "develop failed: boom",
    )
    assert conn.execute("SELECT count(*) FROM events WHERE task_id = %s AND kind = 'task_retried'", (task_id,)).fetchone()[0] == 0

    git(checkout, "branch", f"factory/{task_id}")
    result = ops.retry(conn, task_id)
    assert result["state"] == "ready"
    assert result["rebuilds"] == [{"repo": "acme/calc", "worktree": worktree, "branch": f"factory/{task_id}"}]
    assert "rebuild_note" in result


def test_retry_accepts_a_unit_whose_branch_is_only_on_origin(conn, tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    checkout = make_repo(tmp_path, "calc", {"README.md": "x"})
    task_id = failed_task(conn)
    worktree = str(tmp_path / "home/work" / task_id / "calc")
    conn.execute(
        "INSERT INTO units (task_id, repo, branch, worktree, state) VALUES (%s, 'acme/calc', %s, %s, 'failed')",
        (task_id, f"factory/{task_id}", worktree),
    )
    git(tmp_path / "seed/calc", "push", "-q", "origin", f"main:refs/heads/factory/{task_id}")  # never fetched here
    result = ops.retry(conn, task_id)
    assert result["state"] == "ready"
    assert result["rebuilds"] == [{"repo": "acme/calc", "worktree": worktree, "branch": f"factory/{task_id}"}]
    assert git(checkout, "for-each-ref", f"refs/remotes/origin/factory/{task_id}") == "", "retry doesn't fetch"


def test_retry_reopens_only_a_failed_task_and_records_who(conn):
    fresh, finished = store.add_task(conn, "new"), store.add_task(conn, "done")
    store.set_state(conn, finished, "done")
    for task_id, state in ((fresh, "new"), (finished, "done")):
        with pytest.raises(ops.Refused, match=f"can't retry a task that is {state}"):
            ops.retry(conn, task_id)
    with pytest.raises(ops.Refused, match="no task t-nope"):
        ops.retry(conn, "t-nope")

    task_id = failed_task(conn)
    rows = conn.execute("SELECT * FROM steps WHERE task_id = %s ORDER BY id", (task_id,)).fetchall()
    last = rows[-1][0]
    result = ops.retry(conn, task_id)
    assert result["state"] == "ready" and result["retried_by"] == "cli-user"
    assert conn.execute("SELECT state, reason FROM tasks WHERE id = %s", (task_id,)).fetchone() == (
        "ready",
        "retried by cli-user",
    )
    retried = conn.execute("SELECT data FROM events WHERE task_id = %s AND kind = 'task_retried'", (task_id,))
    assert retried.fetchone()[0] == {"by": "cli-user", "after_step": last, "failed_because": "develop failed: boom"}
    assert store.snapshot(conn, task_id).task.retried_after == last
    assert conn.execute("SELECT * FROM steps WHERE task_id = %s ORDER BY id", (task_id,)).fetchall() == rows
    with pytest.raises(ops.Refused, match="can't retry a task that is ready"):
        ops.retry(conn, task_id)

    other = failed_task(conn, "other")
    ops.retry(conn, other, who=ops.DASHBOARD_USER)
    by = conn.execute("SELECT data->>'by' FROM events WHERE task_id = %s AND kind = 'task_retried'", (other,))
    assert by.fetchone() == ("dashboard-user",)


def test_close_ends_a_failed_or_paused_task_and_keeps_why_it_failed(conn):
    task_id = failed_task(conn)
    rows = conn.execute("SELECT * FROM steps WHERE task_id = %s ORDER BY id", (task_id,)).fetchall()
    result = ops.close(conn, task_id, " merged in acme/x#12 ")
    assert result["state"] == "closed" and result["closed_by"] == "cli-user" and result["note"]
    assert result["reason"] == "merged in acme/x#12" and result["failed_because"] == "develop failed: boom"
    assert conn.execute("SELECT state, reason FROM tasks WHERE id = %s", (task_id,)).fetchone() == (
        "closed",
        "merged in acme/x#12",
    )
    closed = conn.execute("SELECT data FROM events WHERE task_id = %s AND kind = 'task_closed'", (task_id,))
    assert closed.fetchone()[0] == {
        "by": "cli-user",
        "reason": "merged in acme/x#12",
        "was": "failed",
        "failed_because": "develop failed: boom",
    }
    assert conn.execute("SELECT * FROM steps WHERE task_id = %s ORDER BY id", (task_id,)).fetchall() == rows
    with pytest.raises(ops.Refused, match="can't retry a task that is closed"):
        ops.retry(conn, task_id)
    with pytest.raises(ops.Refused, match="can't close a task that is closed"):
        ops.close(conn, task_id, "again")

    paused = store.add_task(conn, "paused one")
    ops.pause(conn, paused)
    assert ops.close(conn, paused, "not needed")["state"] == "closed"
    was = conn.execute("SELECT data->>'was' FROM events WHERE task_id = %s AND kind = 'task_closed'", (paused,))
    assert was.fetchone() == ("paused",)

    fresh = store.add_task(conn, "new one")
    with pytest.raises(ops.Refused, match="can't close a task that is new"):
        ops.close(conn, fresh, "x")
    with pytest.raises(ops.Refused, match="needs a reason"):
        ops.close(conn, failed_task(conn, "other"), "  ")
    with pytest.raises(ops.Refused, match="no task t-nope"):
        ops.close(conn, "t-nope", "x")

    running = failed_task(conn, "busy")
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'linear', 'running')", (running,))
    with pytest.raises(ops.Refused, match="a step is running"):
        ops.close(conn, running, "x")

    listing = ops.tasks(conn, state="closed")
    assert {t["id"] for t in listing["tasks"]} == {task_id, paused}
    assert listing["counts"]["closed"] == 2
    assert listing["counts"]["failed"] == 2, "only the two failed tasks nobody has dealt with"


def test_answering_a_closed_tasks_leftover_decision_never_brings_it_back(conn):
    task_id, decision_id = open_decision(conn)
    ops.pause(conn, task_id)
    assert ops.status(conn)["open_decisions"] == 1
    ops.close(conn, task_id, "merged in acme/x#12")
    assert ops.decisions(conn)["decisions"] == [], "a closed task asks nothing"
    assert ops.status(conn)["open_decisions"] == 0, "and status counts only the decisions decisions() lists"

    result = ops.answer(conn, decision_id, "approve")
    assert result["recorded"] and not result["continues"]
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("closed",)
    assert next_step(store.snapshot(conn, task_id)) == []


def test_answering_a_stopped_tasks_leftover_decision_never_brings_it_back(conn):
    task_id, decision_id = open_decision(conn)
    assert ops.status(conn)["open_decisions"] == 1
    ops.stop(conn, task_id)
    assert ops.decisions(conn)["decisions"] == [], "a stopped task asks nothing"
    assert ops.status(conn)["open_decisions"] == 0, "and status counts only the decisions decisions() lists"
    assert ops.decision(conn, decision_id)["task_id"] == task_id, "a single lookup still finds it"

    result = ops.answer(conn, decision_id, "approve")
    assert result["recorded"] and not result["continues"]
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("stopped",)
    assert next_step(store.snapshot(conn, task_id)) == []


def test_answering_a_merged_units_leftover_decision_never_reopens_a_done_task(conn):
    task_id, decision_id = open_decision(conn)
    unit = conn.execute(
        "INSERT INTO units (task_id, repo, state) VALUES (%s, 'acme/x', 'merged') RETURNING id", (task_id,)
    ).fetchone()[0]
    conn.execute("UPDATE decisions SET unit_id = %s WHERE id = %s", (unit, decision_id))
    store.set_state(conn, task_id, "done")
    assert ops.decisions(conn)["decisions"] == [], "a merged unit's decision is not asked any more"
    assert ops.status(conn)["open_decisions"] == 0, "and status counts only what decisions() lists"

    result = ops.answer(conn, decision_id, "approve")
    assert result["recorded"] and not result["continues"]
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("done",)


def failed_task_with(conn, kind, pipeline, **fields):
    task_id = store.add_task(conn, "x", kind=kind, pipeline=pipeline, **fields)
    for step, state in (("classify", "finished"), ("develop", "failed")):
        conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, %s, %s)", (task_id, step, state))
    store.set_state(conn, task_id, "failed", "develop failed: boom")
    return task_id


def test_retry_says_when_the_tasks_pipeline_differs_from_todays_default(conn):
    old = ["plan", "develop", "review", "checks", "pr", "learn"]
    task_id = failed_task_with(conn, "feature", old)
    result = ops.retry(conn, task_id)
    assert result["pipeline"] == old
    assert result["missing_steps"] == ["ready"] and result["extra_steps"] == []
    assert result["default_pipeline"] == list(DEFAULT_PIPELINES["feature"])
    assert "ready" in result["pipeline_note"] and "set_pipeline" in result["pipeline_note"]
    assert task_id in result["pipeline_note"]
    assert result["state"] == "ready" and result["retried_by"] == "cli-user" and result["note"]

    same = failed_task_with(conn, "feature", list(DEFAULT_PIPELINES["feature"]))
    assert "pipeline_note" not in ops.retry(conn, same)
    bug = [s for s in DEFAULT_PIPELINES["bug"] if s != "plan"]  # classify drops plan for bugs on purpose
    assert "pipeline_note" not in ops.retry(conn, failed_task_with(conn, "bug", bug))
    skipped = [s for s in DEFAULT_PIPELINES["feature"] if s != "learn"]
    assert "pipeline_note" not in ops.retry(conn, failed_task_with(conn, "feature", skipped, skip=["learn"]))


def test_the_drift_note_says_a_pipeline_narrowed_with_only_may_be_meant(conn):
    narrowed = ["develop", "review", "checks", "pr"]  # add_tasks(only=...): only `skip` is stored
    note = ops.retry(conn, failed_task_with(conn, "feature", narrowed))["pipeline_note"]
    assert "narrowed it on purpose (only), keep it" in note
    assert "set_pipeline without `only` would rebuild the full default" in note


def test_status_task_and_watch(conn, tmp_path):
    task_id, _ = open_decision(conn)
    log = tmp_path / "plan.log"
    log.write_text("".join(f"line {i}\n" for i in range(100)))
    conn.execute("UPDATE steps SET log_path = %s, cost_usd = 0.42", (str(log),))
    status = ops.status(conn)
    assert status["open_decisions"] == 1 and status["cost_today_usd"] == pytest.approx(0.42)
    assert [t["id"] for t in status["tasks_by_state"]["waiting"]] == [task_id]
    waiting = status["tasks_by_state"]["waiting"][0]
    assert waiting["age_seconds"] >= 0 and isinstance(waiting["created_at"], str), "JSON-ready"
    detail = ops.task(conn, task_id)
    assert detail["cost_usd"] == pytest.approx(0.42) and detail["log_tail"].endswith("line 99\n")
    assert detail["steps"][0]["duration_s"] >= 0 and "log_path" not in detail["steps"][0]
    assert "log_tail" not in detail["steps"][0]
    assert ops.task(conn, task_id, step_log_lines=2)["steps"][0]["log_tail"] == "line 98\nline 99\n"
    assert ops.watch(conn, task_id, lines=2)["log"] == "line 98\nline 99\n"
    with pytest.raises(ops.Refused, match="no task"):
        ops.task(conn, "t-nope")


def test_the_mcp_serves_the_tools_and_a_refusal_is_a_tool_error_with_why(conn, pg_dsn, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    server = mcp_server.build()
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == {
        "add_tasks",
        "rename",
        "tell",
        "skip",
        "unskip",
        "hold",
        "unhold",
        "redo",
        "ask",
        "add_step",
        "status",
        "task",
        "decisions",
        "answer",
        "set_pipeline",
        "pause",
        "resume",
        "retry",
        "accept_checks",
        "close",
        "stop",
        "watch",
        "costs",
        "config",
        "set_config",
        "claims",
        "run_claim",
    }
    with pytest.raises(ToolError, match="no task t-nope"):
        asyncio.run(server.call_tool("task", {"task_id": "t-nope"}))
    added = asyncio.run(server.call_tool("add_tasks", {"items": [{"text": "hello"}]}))
    assert not added.is_error and added.structured_content["added"][0]["source"] == "text"
    with pytest.raises(ToolError, match="can't retry a task that is new"):
        asyncio.run(server.call_tool("retry", {"task_id": added.structured_content["added"][0]["id"]}))
    failed = failed_task(conn)
    retried = asyncio.run(server.call_tool("retry", {"task_id": failed}))
    assert retried.structured_content["retried_by"] == "cli-user"
    failed_again = failed_task(conn, "again")
    only_failed = asyncio.run(server.call_tool("status", {"states": ["failed"]}))
    by_state = only_failed.structured_content["tasks_by_state"]
    assert list(by_state) == ["failed"] and [t["id"] for t in by_state["failed"]] == [failed_again]
    with pytest.raises(ToolError, match="unknown state 'broken'"):
        asyncio.run(server.call_tool("status", {"states": ["broken"]}))
    closed = asyncio.run(server.call_tool("close", {"task_id": failed_task(conn, "y"), "reason": "merged elsewhere"}))
    assert closed.structured_content["state"] == "closed"
    with pytest.raises(ToolError, match="needs a reason"):
        asyncio.run(server.call_tool("close", {"task_id": failed_task(conn, "z"), "reason": ""}))


def test_the_mcp_lists_claims_and_runs_one_now(conn, pg_dsn, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    monkeypatch.setenv("CFL_DEVELOPER", "sam")
    server = mcp_server.build()
    inputs.set_claim(conn, "linear", "")
    listed = asyncio.run(server.call_tool("claims", {}))
    assert listed.structured_content["claims"][0]["key"] == "linear"
    ran = asyncio.run(server.call_tool("run_claim", {"key": "linear"}))
    assert ran.structured_content["requested"] is True
    (by,) = conn.execute("SELECT data->>'by' FROM events WHERE kind = 'input_claim_run_requested'").fetchone()
    assert by == "cli-user"
    with pytest.raises(ToolError, match="no slack:#nope claim"):
        asyncio.run(server.call_tool("run_claim", {"key": "slack:#nope"}))
    with pytest.raises(ToolError, match="Slack claim only"):
        asyncio.run(server.call_tool("run_claim", {"key": "linear", "lookback_minutes": 60}))


def test_cfl_close_closes_from_the_command_line(conn, pg_dsn, monkeypatch, capsys):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    task_id = failed_task(conn)
    assert cli.main(["close", task_id, "--reason", "done elsewhere"]) == 0
    assert capsys.readouterr().out.strip() == f"{task_id} closed"
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("closed",)
    assert cli.main(["status"]) == 0
    (line,) = [row for row in capsys.readouterr().out.splitlines() if row.startswith(task_id)]
    assert "closed" in line and "done elsewhere" in line
    assert cli.main(["close", task_id, "--reason", "x"]) == 1
    assert "can't close" in capsys.readouterr().err


def test_costs_are_broken_down_by_task_step_and_model_and_say_they_are_notional(conn):
    first, second = store.add_task(conn, "first"), store.add_task(conn, "second")
    runs = [
        (first, "classify", "claude-haiku-5-5", 0.002, 1200, 200, "now()"),
        (first, "plan", "claude-opus-5-5", 1.0, 90000, 4000, "now()"),
        (second, "plan", "claude-opus-5-5", 0.5, 60000, 3000, "now()"),
        (second, "develop", "claude-sonnet-5-5", 0.3, 50000, 3000, "now()"),
        (second, "develop", "claude-sonnet-5-5", 0.4, 10, 10, "now() - interval '3 days'"),
    ]
    for task_id, step, model, cost, tin, tout, at in runs:
        conn.execute(
            "INSERT INTO steps (task_id, step, state, model, cost_usd, tokens_in, tokens_out, started_at)"
            f" VALUES (%s, %s, 'finished', %s, %s, %s, %s, {at})",
            (task_id, step, model, cost, tin, tout),
        )
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'checks', 'finished')", (second,))
    conn.execute(  # in flight: it carries its model but is not a run with a cost yet
        "INSERT INTO steps (task_id, step, state, model) VALUES (%s, 'review', 'running', 'claude-opus-5-5')",
        (second,),
    )

    today = ops.costs(conn)
    assert today["total"] == {
        "runs": 4,
        "cost_usd": pytest.approx(1.802),
        "avg_cost_usd": pytest.approx(0.4505),
        "tokens_in": 201200,
        "tokens_out": 10200,
    }
    assert [(s["step"], s["runs"]) for s in today["by_step"]] == [
        ("plan", 2),
        ("develop", 1),
        ("classify", 1),
    ]
    assert today["by_model"][0]["model"] == "claude-opus-5-5" and today["by_model"][0][
        "cost_usd"
    ] == pytest.approx(1.5)
    assert {t["title"] for t in today["by_task"]} == {"first", "second"}
    assert "subscription" in today["note"]
    week = ops.costs(conn, "7d", task_id=second)
    assert week["total"]["runs"] == 3 and week["total"]["cost_usd"] == pytest.approx(1.2)
    with pytest.raises(ops.Refused, match="period"):
        ops.costs(conn, "year")


def test_task_rows_carry_the_running_steps_age_and_their_prs(conn):
    busy, bare = store.add_task(conn, "busy", pipeline=["develop"]), store.add_task(conn, "bare")
    store.set_state(conn, busy, "running")
    conn.execute(
        "INSERT INTO steps (task_id, step, state, started_at) VALUES (%s, 'develop', 'running', now() - interval '2 minutes')",
        (busy,),
    )
    conn.execute("INSERT INTO units (task_id, repo, pr_url) VALUES (%s, 'a/x', 'https://github.com/a/x/pull/1')", (busy,))
    conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, 'a/y')", (busy,))

    listed = {t["id"]: t for t in ops.tasks(conn)["tasks"]}
    in_status = {t["id"]: t for ts in ops.status(conn)["tasks_by_state"].values() for t in ts}
    for rows in (listed, in_status):
        assert rows[busy]["running_seconds"] >= 120
        assert rows[busy]["pr_urls"] == ["https://github.com/a/x/pull/1"]
        assert rows[bare]["running_seconds"] is None and rows[bare]["pr_urls"] == []


def pr_task(conn, title, state="done", pipeline=("develop", "pr", "ready"), ready=None, pr_first=True):
    """A task with one unit that has a PR and a finished `pr` step; `ready` is (state, output) for its ready step."""
    task_id = store.add_task(conn, title, pipeline=list(pipeline))
    store.set_state(conn, task_id, state)
    url = f"https://github.com/acme/calc/pull/{conn.execute('SELECT count(*) + 1 FROM units').fetchone()[0]}"
    unit = conn.execute(
        "INSERT INTO units (task_id, repo, pr_url, state) VALUES (%s, 'acme/calc', %s, 'pr') RETURNING id",
        (task_id, url),
    ).fetchone()[0]

    def add(step, step_state, output=None):
        return conn.execute(
            "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (task_id, unit, step, step_state, None if output is None else json.dumps(output)),
        ).fetchone()[0]

    if pr_first:
        add("pr", "finished")
    ready_id = add("ready", *ready) if ready else None
    if not pr_first:
        add("pr", "finished")
    return {"task": task_id, "unit": unit, "url": url, "ready": ready_id}


def test_prs_say_which_need_a_person(conn):
    marked = {"marked_ready": True, "skipped": False, "pr_url": "https://github.com/acme/calc/pull/1"}
    a = pr_task(conn, "A", ready=("finished", marked))
    a2 = pr_task(conn, "A2", ready=("finished", marked))
    conn.execute("UPDATE units SET state = 'merged' WHERE id = %s", (a2["unit"],))
    b = pr_task(conn, "B", state="waiting", ready=("finished", marked))
    store.ask(conn, b["task"], "pr_human_review", b["ready"], b["unit"])
    c = pr_task(conn, "C", ready=("finished", marked))
    store.ask(conn, c["task"], "pr_human_review", c["ready"], c["unit"])
    ops.answer(conn, conn.execute("SELECT id FROM decisions WHERE task_id = %s", (c["task"],)).fetchone()[0], "approved")
    store.set_state(conn, c["task"], "done")
    d = pr_task(conn, "D", pipeline=("develop", "pr"))
    e = pr_task(conn, "E", state="running", ready=("running", None))
    i = pr_task(conn, "I", state="running", ready=("finished", marked), pr_first=False)
    g = pr_task(conn, "G", state="stopped", ready=("finished", marked))
    h = pr_task(conn, "H", ready=("finished", marked))
    conn.execute("UPDATE tasks SET updated_at = now() - interval '8 days' WHERE id = %s", (h["task"],))
    store.add_task(conn, "no PR")
    conn.execute("INSERT INTO units (task_id, repo) SELECT id, 'a/b' FROM tasks WHERE title = 'no PR'")

    rows = {r["task_id"]: r for r in ops.prs(conn)["prs"]}
    assert g["task"] not in rows and h["task"] not in rows and len(rows) == 7
    assert rows[a["task"]]["status"] == "needs_you" and rows[a["task"]]["needs_you"] is True
    assert "approve and merge it on GitHub" in rows[a["task"]]["why"]
    assert rows[a2["task"]]["status"] == "merged" and rows[a2["task"]]["needs_you"] is False
    assert rows[b["task"]]["status"] == "needs_you" and rows[b["task"]]["review_decision_id"] is not None
    assert rows[c["task"]]["status"] == "approved" and rows[c["task"]]["needs_you"] is False
    assert rows[d["task"]]["status"] == "draft" and rows[d["task"]]["needs_you"] is True
    assert rows[e["task"]]["status"] == "in_pipeline" and rows[e["task"]]["needs_you"] is False
    assert rows[i["task"]]["status"] == "in_pipeline" and rows[i["task"]]["needs_you"] is False
    assert rows[a["task"]]["pr_url"] == a["url"] and isinstance(rows[a["task"]]["task_state"], str)
    assert h["task"] in {r["task_id"] for r in ops.prs(conn, days=None)["prs"]}
    assert g["task"] not in {r["task_id"] for r in ops.prs(conn, days=None)["prs"]}

def test_review_why_says_approve_and_merge_on_github():
    outs = [
        {"operator_edits": ["a.py"]},
        {"marked_ready": True},
    ]
    for out in outs:
        why = ops._review_why(out)
        assert "approve and merge it on GitHub" in why, why


def pr_row(**changes):
    row = {
        "unit_state": "pr",
        "task_state": "done",
        "has_ready": True,
        "pr_step_id": 1,
        "ready_step_id": 2,
        "ready_state": "finished",
        "ready_output": {},
        "review_decision_id": None,
        "review_answer": None,
    }
    return row | changes


def test_pr_status_marks_a_pr_whose_recheck_with_main_fails():
    def status(output, state="finished", step_id=3, error=None, **changes):
        recheck = {"recheck_step_id": step_id, "recheck_state": state, "recheck_output": output, "recheck_error": error}
        return ops.pr_status(pr_row(**recheck, **changes))

    failed = status({"passed": False, "failures": ["test failed: `x`"], "base_sha": "abcdef1234", "comment_url": "u"})
    assert (failed["status"], failed["needs_you"], failed["recheck"]) == ("needs_you", True, "failed")
    assert "main moved (abcdef1)" in failed["why"] and "test failed: `x`" in failed["why"]
    assert "commented on the PR" in failed["why"] and failed["recheck_comment_url"] == "u"
    assert failed["recheck_base"] == "abcdef1" and failed["recheck_note"] == failed["why"]

    uncommented = status({"passed": False, "failures": ["f"], "base_sha": "abcdef1234"})
    assert "commented on the PR" not in uncommented["why"] and uncommented["recheck_comment_url"] is None

    conflict = status({"conflict": True, "passed": False, "files": ["src/a.py", "b.py"], "base_sha": "abcdef1234"})
    assert (conflict["status"], conflict["needs_you"], conflict["recheck"]) == ("needs_you", True, "conflict")
    assert "src/a.py, b.py" in conflict["why"] and "don't merge this PR as is" in conflict["why"]

    old = status({"passed": False, "failures": ["f"], "base_sha": "abcdef1234"}, step_id=0)
    plain = ops.pr_status(pr_row())
    assert old["recheck"] == "none" and old["status"] == plain["status"] and old["why"] == plain["why"]
    skipped = status({"skipped": True, "note": "the PR is closed"})
    assert skipped["recheck"] == "none" and skipped["status"] == plain["status"]
    assert plain["recheck"] == "none" and plain["recheck_base"] is None and plain["recheck_comment_url"] is None

    approved = {"marked_ready": True}
    passed = status({"passed": True, "base_sha": "abcdef1234"}, ready_output=approved, review_answer="approved")
    assert (passed["status"], passed["recheck"]) == ("approved", "passed")
    assert "checks pass with main (abcdef1)" in passed["recheck_note"]
    pushed = status({"passed": True, "pushed": True, "base_sha": "abcdef1234"})
    assert "merged and pushed" in pushed["recheck_note"]
    held = status({"passed": True, "base_sha": "abcdef1234", "note": "not pushed: the PR is ready"})
    assert held["recheck_note"] == "not pushed: the PR is ready"

    running = status(None, state="running")
    assert running["recheck"] == "running" and running["status"] == plain["status"]
    for state in ("failed", "lost", "killed"):
        broken = status(None, state=state, error="gh: not logged in")
        assert broken["recheck"] == "broken" and broken["status"] == plain["status"]
        assert "couldn't run: gh: not logged in" in broken["recheck_note"]

    assert status({"passed": False, "failures": ["f"]}, unit_state="merged")["status"] == "merged"
    assert status({"conflict": True, "files": ["f"]}, unit_state="closed")["status"] == "closed"
    for row in (failed, conflict, old, passed, running, broken):
        assert row["recheck"] in ops.PR_RECHECKS


def test_the_prs_query_carries_each_units_latest_recheck(conn):
    task_id = store.add_task(conn, "x", kind="chore", repos=["acme/x"], pipeline=["develop", "pr"])
    unit = conn.execute(
        "INSERT INTO units (task_id, repo, state, pr_url) VALUES (%s, 'acme/x', 'pr', 'https://github.com/acme/x/pull/7')"
        " RETURNING id",
        (task_id,),
    ).fetchone()[0]
    for step, state, output in (
        ("pr", "finished", {}),
        ("recheck", "finished", {"passed": True, "base_sha": "a" * 40}),
        ("recheck", "finished", {"passed": False, "failures": ["f"], "base_sha": "b" * 40}),
    ):
        conn.execute(
            "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, %s, %s, %s)",
            (task_id, unit, step, state, json.dumps(output)),
        )
    (row,) = [p for p in ops.prs(conn)["prs"] if p["unit_id"] == unit]
    assert row["recheck"] == "failed" and row["recheck_base"] == "bbbbbbb" and row["needs_you"] is True


def test_the_operator_skill_names_only_tools_the_mcp_serves():
    """The skill is the operator's guide; a tool it names that the MCP doesn't serve is a broken step."""
    import re
    from pathlib import Path

    skill = (
        Path(mcp_server.__file__).resolve().parents[2] / ".claude/skills/use-code-factory/SKILL.md"
    ).read_text()
    named = set(re.findall(r"`(\w+)\(", skill))
    served = {t.name for t in asyncio.run(mcp_server.build().list_tools())}
    assert named and named <= served, sorted(named - served)
    assert skill.startswith("---\nname: use-code-factory\ndescription: ")
    assert "use-code-factory" in mcp_server.INSTRUCTIONS


def test_accepting_failed_checks_marks_them_and_sends_the_task_on(conn):
    task_id = store.add_task(conn, "x", kind="chore", pipeline=["develop", "checks", "pr"])
    unit = conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, 'acme/calc') RETURNING id", (task_id,)).fetchone()[0]
    failures = ["forbidden paths changed: pnpm-lock.yaml", "2889 lines changed outside tests; the limit is 600"]
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'classify', 'finished')", (task_id,))
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state) VALUES (%s, %s, 'develop', 'finished')", (task_id, unit)
    )
    step = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'checks', 'finished', %s) RETURNING id",
        (task_id, unit, json.dumps({"passed": False, "failures": failures, "results": []})),
    ).fetchone()[0]
    store.set_state(conn, task_id, "failed", "checks failed after 2 rounds")

    with pytest.raises(ops.Refused, match="needs a reason"):
        ops.accept_checks(conn, task_id, "  ")
    reply = ops.accept_checks(conn, task_id, "the lockfile is part of the SDK upgrade", "dana")

    assert reply["state"] == "ready" and reply["accepted_checks"] == [{"step_id": step, "failures": failures}]
    output = conn.execute("SELECT output FROM steps WHERE id = %s", (step,)).fetchone()[0]
    assert output["passed"] is False and output["failures"] == failures, "the failures are kept"
    assert output["accepted"]["by"] == "dana" and output["accepted"]["reason"].startswith("the lockfile")
    event = conn.execute("SELECT data FROM events WHERE kind = 'checks_accepted'").fetchone()[0]
    assert event["by"] == "dana" and event["failures"] == failures
    snap = store.snapshot(conn, task_id)
    assert next_step(snap) == [Start("pr", unit, 1)], "on to pr, not another develop round"

    with pytest.raises(ops.Refused, match="can't accept checks for a task that is ready"):
        ops.accept_checks(conn, task_id, "again")
    store.set_state(conn, task_id, "failed", "x")
    with pytest.raises(ops.Refused, match="no failed checks to accept"):
        ops.accept_checks(conn, task_id, "again")


@pytest.mark.parametrize(
    ("pipeline", "step", "shown"),
    [
        (["plan", "develop", "review", "checks", "pr"], "develop", "3/6 develop"),
        (["plan", "develop"], "classify", "1/3 classify"),
        ([], "classify", "1/? classify"),
        (["develop"], "recheck", "recheck"),
        (["develop"], None, ""),
    ],
)
def test_position_is_the_steps_place_among_classify_and_the_pipeline(pipeline, step, shown):
    assert ops.position(pipeline, step) == shown


@pytest.mark.pg
def test_a_task_has_a_unique_short_name_that_works_wherever_its_id_does(conn):
    first = store.add_task(conn, "Fix: the split's rounding loses a cent")
    second = store.add_task(conn, "fix the split rounding, loses a cent")
    names = dict(conn.execute("SELECT id, name FROM tasks").fetchall())
    assert names[first] == "fix-split-rounding-loses" and names[second] == "fix-split-rounding-loses-2"
    third = store.add_task(conn, "fix: split’s rounding")
    assert conn.execute("SELECT name FROM tasks WHERE id = %s", (third,)).fetchone() == ("fix-split-rounding",)
    assert ops.task_id(conn, "fix-split-rounding-loses") == first and ops.task_id(conn, first) == first
    with pytest.raises(ops.Refused, match="no task nope"):
        ops.task_id(conn, "nope")
    assert ops.rename(conn, "fix-split-rounding", "short-one") == {"id": third, "name": "short-one"}
    for bad, why in (("Two Words", "lowercase"), ("t-abc123", "lowercase"), ("fix-split-rounding-loses", "another task")):
        with pytest.raises(ops.Refused, match=why):
            ops.rename(conn, third, bad)
    assert store.add_task(conn, "t-abc123") and store.name_from("t-abc123") == ""
    assert store.name_from("fix: splitbill's shares don't add up") == "fix-splitbill-shares-dont"


@pytest.mark.pg
def test_tasks_from_before_names_get_one_from_their_title(conn):
    task_id = store.add_task(conn, "add a --json flag", name=None)
    assert store.name_unnamed(conn) == 1
    assert conn.execute("SELECT name FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("add-json-flag",)


@pytest.mark.pg
def test_the_name_cfl_add_printed_still_finds_the_task_after_classify_renames_it(conn):
    task_id = store.add_task(conn, "add a --json flag")
    store.set_name(conn, task_id, "json-flag", given=False)
    assert ops.task_id(conn, "add-json-flag") == task_id == ops.task_id(conn, "json-flag")
