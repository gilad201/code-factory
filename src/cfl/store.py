"""Rows <-> the pipeline's snapshot, and the writes the tick makes. All SQL for tasks lives here."""

import json
import re
import secrets
from typing import TYPE_CHECKING

import psycopg
from psycopg.rows import dict_row

from cfl import config, db, pipelines, projects
from cfl.pipeline import RECHECK_STATES, Decision, Run, Settings, Snapshot, Task, Unit

if TYPE_CHECKING:
    from cfl import claude

ACTIVE = ("new", "ready", "running", "waiting")

QUESTIONS = {
    "plan_approval": ("Approve this plan?", ["approve", "reject", "<what to change>"]),
    "question": ("The step needs an answer.", []),
    "review_dispute": ("Review still asks for changes after the last round.", ["ship", "another_round"]),
    "pr_human_review": ("This PR is ready for a person to review and merge.", ["approved", "<what's wrong>"]),
    "post_review": ("Post this review?", ["post", "drop", "edit: <the review to post instead>"]),
    "claude_edits": ("Apply develop's .claude/ edits?", ["apply", "ignore"]),
    "take_issue": ("Take this Linear issue? It may already be someone else's work.", ["take", "leave"]),
    "checkpoint": (
        "Stopped after this step, as you asked (cfl hold). Go on?",
        ["continue", "skip <step>", "<an instruction for the next steps>"],
    ),
}


# A task's short name: 1-5 lowercase words joined by hyphens, at most 40 characters, never shaped like an id.
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+){0,4}")
NAME_MAX = 40
TASK_ID = re.compile(r"t-[0-9a-f]{6}")
FILLER = frozenset({
    "a", "an", "the", "to", "of", "in", "on", "for", "and", "or", "with", "when", "it", "its", "that", "this", "is",
    "are", "be", "by", "from", "as", "at", "into", "than", "then", "so", "please", "should", "would", "can",
    "could", "we", "our", "my", "i", "you", "your",
})  # fmt: skip


def name_from(text: str, words: int = 4) -> str:
    """A name from free text: its first few words that say something, kebab-case. "" when none do."""
    text = re.sub(r"['’]", "", re.sub(r"['’]s\b", "", text.lower()))  # splitbill's -> splitbill, don't -> dont
    tokens = re.findall(r"[a-z0-9]+", text)
    found = [w for w in tokens if w not in FILLER]
    name = "-".join(found[:words])[:NAME_MAX].strip("-")
    return "" if TASK_ID.fullmatch(name) else name


def free_name(conn: psycopg.Connection, base: str, task_id: str | None = None) -> str | None:
    """`base` (a valid name, or ""), or with -2, -3 ... when another task has it; None for ""."""
    if not base:
        return None
    for n in range(1, 1000):
        name = base if n == 1 else f"{base[: NAME_MAX - len(str(n)) - 1].rstrip('-')}-{n}"
        taken = conn.execute("SELECT 1 FROM tasks WHERE name = %s AND id IS DISTINCT FROM %s", (name, task_id))
        if taken.fetchone() is None:
            return name
    return None


def set_name(conn: psycopg.Connection, task_id: str, wanted: str, given: bool) -> str | None:
    """Name the task. A person's name (`given`) always wins; another (classify's) only replaces one that wasn't
    given. Returns the name it has now."""
    current, was_given = conn.execute("SELECT name, name_given FROM tasks WHERE id = %s", (task_id,)).fetchone()
    if was_given and not given:
        return current
    name = free_name(conn, wanted if given else name_from(wanted, words=5), task_id)
    if name is None or (name == current and was_given == given):
        return current
    conn.execute("UPDATE tasks SET name = %s, name_given = %s, updated_at = now() WHERE id = %s", (name, given, task_id))
    db.event(conn, "task_named", task_id=task_id, name=name, given=given, before=current)
    return name


def name_unnamed(conn: psycopg.Connection) -> int:
    """Name the tasks from before names, oldest first, from their titles (cfl up). Returns how many."""
    named = 0
    for task_id, title in conn.execute("SELECT id, title FROM tasks WHERE name IS NULL ORDER BY created_at, id").fetchall():
        if name := free_name(conn, name_from(title)):
            conn.execute("UPDATE tasks SET name = %s WHERE id = %s", (name, task_id))
            named += 1
    return named


def add_task(conn: psycopg.Connection, title: str, *, source: str = "text", body: str = "", **fields) -> str:
    task_id = "t-" + secrets.token_hex(3)
    fields.setdefault("name", free_name(conn, name_from(title)))
    columns = {"id": task_id, "title": title, "source": source, "body": body, **fields}
    names = ", ".join(columns)
    marks = ", ".join(["%s"] * len(columns))
    conn.execute(f"INSERT INTO tasks ({names}) VALUES ({marks})", list(columns.values()))
    db.event(conn, "task_added", task_id=task_id, title=title, source=source)
    return task_id


def input_claims(conn: psycopg.Connection) -> list[dict]:
    """The current `cfl claim` timers, by key: each key's latest claim event, unless that one stopped it."""
    rows = conn.cursor(row_factory=dict_row).execute(
        "SELECT DISTINCT ON (data->>'key') kind, data, at FROM events"
        " WHERE kind IN ('input_claim_set', 'input_claim_stopped') ORDER BY data->>'key', id DESC"
    )
    return [{**r["data"], "set_at": r["at"]} for r in rows if r["kind"] == "input_claim_set"]


def input_claim(conn: psycopg.Connection, key: str) -> dict | None:
    return next((c for c in input_claims(conn) if c["key"] == key), None)


def run_requests(conn: psycopg.Connection, key: str) -> list[dict]:
    """The claim's pending run requests, oldest first: those after its latest start or stop, so a start
    clears them and a stop drops them."""
    rows = conn.execute(
        "SELECT data FROM events WHERE kind = 'input_claim_run_requested' AND data->>'key' = %s"
        " AND id > coalesce((SELECT max(id) FROM events WHERE kind IN ('inputs_sync_started', 'input_claim_stopped')"
        " AND data->>'key' = %s), 0) ORDER BY id",
        (key, key),
    )
    return [r[0] for r in rows]


def due_input_claims(conn: psycopg.Connection) -> list[dict]:
    """The claims that are due: no sync started for them in the last `minutes`, or a run was requested since
    the last start."""
    sql = (
        "SELECT 1 FROM events WHERE kind = 'inputs_sync_started' AND data->>'key' = %s"
        " AND at > now() - make_interval(mins => %s::int) LIMIT 1"
    )
    return [
        c
        for c in input_claims(conn)
        if conn.execute(sql, (c["key"], c["minutes"])).fetchone() is None or run_requests(conn, c["key"])
    ]


def last_fired(conn: psycopg.Connection, key: str, minutes: int) -> dict | None:
    """The claim's latest start (when it fired, and who asked for it early), with seconds since and until its
    timer's next run; None if it never started."""
    return conn.cursor(row_factory=dict_row).execute(
        "SELECT at, data, extract(epoch FROM now() - at)::int AS ago,"
        " greatest(0, extract(epoch FROM at + make_interval(mins => %s::int) - now()))::int AS next_run_in"
        " FROM events WHERE kind = 'inputs_sync_started' AND data->>'key' = %s ORDER BY id DESC LIMIT 1",
        (minutes, key),
    ).fetchone()


def last_input_run(conn: psycopg.Connection, key: str) -> dict | None:
    """When the claim last synced or failed, and what it wrote (the listing's summary)."""
    return conn.cursor(row_factory=dict_row).execute(
        "SELECT at, data FROM events WHERE kind IN ('inputs_synced', 'inputs_sync_failed') AND data->>'key' = %s"
        " ORDER BY id DESC LIMIT 1",
        (key,),
    ).fetchone()


def input_known(conn: psycopg.Connection, input_name: str, ref: str) -> bool:
    """Whether an input's item was opened, skipped, linked or ignored before: it is never taken twice. A
    Linear issue is also known when a task came from it or is its issue."""
    sql = (
        "SELECT 1 FROM events WHERE kind IN ('input_added', 'input_skipped', 'input_linked', 'input_ignored',"
        " 'input_handled') AND data->>'input' = %s AND data->>'ref' = %s"
    )
    args = (input_name, ref)
    if input_name == "linear":
        sql += " UNION ALL SELECT 1 FROM tasks WHERE source_ref = %s OR linear_issue_id = %s"
        args += (ref, ref)
    elif input_name == "github":
        sql += " UNION ALL SELECT 1 FROM tasks WHERE source = 'github' AND source_ref = %s"
        args += (ref,)
    return conn.execute(sql + " LIMIT 1", args).fetchone() is not None


def add_input_task(conn: psycopg.Connection, identifier: str, title: str, *, kind: str | None, claim: str) -> str:
    """A task for a Linear issue this machine claimed. linear_issue_id stays NULL: classify reads the ticket."""
    with conn.transaction():
        task_id = add_task(
            conn, title[:120] or identifier, source="linear", body=identifier, source_ref=identifier, kind=kind,
            repos=[], skip=[], pipeline=[], linear=True,
        )
        db.event(conn, "input_added", task_id=task_id, input="linear", ref=identifier, claim=claim)
    return task_id


def add_github_task(
    conn: psycopg.Connection, ref: str, title: str, text: str, *, repo: str, kind: str | None, claim: str
) -> str:
    """A task for a GitHub issue this machine claimed (github_issues.py): its repo pinned, its text the issue's."""
    with conn.transaction():
        task_id = add_task(
            conn, title[:120] or ref, source="github", body=text, source_ref=ref, kind=kind,
            repos=[repo], skip=[], pipeline=[], linear=False, project=project.id if (project := projects.of_repo(repo)) else None,
        )
        db.event(conn, "input_added", task_id=task_id, input="github", ref=ref, claim=claim)
    return task_id


def add_unsure_input_task(
    conn: psycopg.Connection, identifier: str, title: str, *, kind: str | None, claim: str, question: str,
    would_have: dict,
) -> tuple[str, int]:
    """A waiting task for a Linear issue that may already be someone else's, and the `take_issue` decision
    that asks the developer: (task id, decision id). The issue is not claimed until `take` is answered."""
    with conn.transaction():
        task_id = add_task(
            conn, title[:120] or identifier, source="linear", body=identifier, source_ref=identifier, kind=kind,
            repos=[], skip=[], pipeline=[], linear=True, state="waiting", reason="decision: take_issue",
        )
        db.event(conn, "input_added", task_id=task_id, input="linear", ref=identifier, claim=claim, unsure=True)
        decision_id = conn.execute(
            "INSERT INTO decisions (task_id, kind, question, options, would_have) VALUES (%s, 'take_issue', %s, %s, %s)"
            " RETURNING id",
            (task_id, question, json.dumps(QUESTIONS["take_issue"][1]), json.dumps(would_have)),
        ).fetchone()[0]
        db.event(conn, "decision_asked", task_id=task_id, gate="take_issue", decision=decision_id)
    return task_id, decision_id


def issues_to_take(conn: psycopg.Connection) -> list[dict]:
    """The `take` answers not yet carried out: the decision, its task, the issue and the task's state. Carried
    out (or lost) once an `input_taken` or `input_take_lost` event names the decision."""
    return conn.cursor(row_factory=dict_row).execute(
        "SELECT d.id AS decision, d.task_id, t.source_ref AS ref, t.state FROM decisions d"
        " JOIN tasks t ON t.id = d.task_id WHERE d.kind = 'take_issue' AND d.answer = 'take'"
        " AND t.state NOT IN ('stopped', 'closed', 'done') AND NOT EXISTS (SELECT 1 FROM events e"
        " WHERE e.kind IN ('input_taken', 'input_take_lost') AND e.data->>'decision' = d.id::text)"
        " ORDER BY d.id"
    ).fetchall()


def _latest(conn: psycopg.Connection, field: str, where: str, value: str) -> str | None:
    """`field` of the latest event matching `where`, which holds one %s for `value`."""
    row = conn.execute(f"SELECT data->>'{field}' FROM events WHERE {where} ORDER BY id DESC LIMIT 1", (value,))
    return (row.fetchone() or [None])[0]


def slack_kind(conn: psycopg.Connection, identifier: str) -> str | None:
    """The kind (alert, bug, task) the Slack sort gave the item that became or joined this issue."""
    where = "kind = 'input_linked' AND data->>'input' = 'slack' AND data->>'issue' = %s"
    return _latest(conn, "kind", where, identifier)


def slack_cursor(conn: psycopg.Connection, channel: str) -> str | None:
    """Where the channel's last read left off (a unix-seconds string), or None before the first."""
    where = "kind = 'inputs_synced' AND data->>'input' = 'slack' AND data->>'channel' = %s"
    return _latest(conn, "cursor", where, channel)


def active_task_ids(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute("SELECT id FROM tasks WHERE state = ANY(%s) ORDER BY created_at", (list(ACTIVE),))
    return [r[0] for r in rows]


def linear_task_ids(conn: psycopg.Connection) -> list[str]:
    """Tasks that sync to Linear: the live ones, and those that ended in the last day (their last status)."""
    rows = conn.execute(
        "SELECT id FROM tasks WHERE linear AND (state = ANY(%s) OR updated_at > now() - interval '1 day')"
        " ORDER BY created_at",
        ([*ACTIVE, "paused"],),
    )
    return [r[0] for r in rows]


def set_linear_issue(
    conn: psycopg.Connection,
    task_id: str,
    issue_id: str,
    url: str,
    *,
    title: str | None = None,
    body: str | None = None,
) -> None:
    """Store the task's Linear issue, and the ticket's own title and body when it came from one."""
    row = conn.execute(
        "UPDATE tasks SET linear_issue_id = %s, linear_issue_url = %s, title = coalesce(%s, title),"
        " body = coalesce(%s, body), updated_at = now() WHERE id = %s"
        " AND (linear_issue_id IS DISTINCT FROM %s OR linear_issue_url IS DISTINCT FROM %s OR %s::text IS NOT NULL)"
        " RETURNING id",
        (issue_id, url, title, body, task_id, issue_id, url, title),
    ).fetchone()
    if row:
        db.event(conn, "linear_issue", task_id=task_id, issue=issue_id, url=url)


def snapshot(conn: psycopg.Connection, task_id: str) -> Snapshot:
    cur = conn.cursor(row_factory=dict_row)
    t = cur.execute(
        "SELECT id, state, pipeline, linear, stop_after, redo FROM tasks WHERE id = %s", (task_id,)
    ).fetchone()
    units = cur.execute("SELECT id, repo, depends_on, state FROM units WHERE task_id = %s ORDER BY id", (task_id,))
    units = tuple(
        Unit(u["id"], u["repo"], tuple(u["depends_on"]), merged=u["state"] == "merged", closed=u["state"] == "closed")
        for u in units
    )
    runs = cur.execute(
        "SELECT id, step, state, unit_id, round, retry_of, output, error FROM steps WHERE task_id = %s",
        (task_id,),
    )
    runs = tuple(
        Run(
            r["id"],
            r["step"],
            r["state"],
            r["unit_id"],
            r["round"],
            r["retry_of"],
            r["output"] or {},
            r["error"],
        )
        for r in runs
    )
    decisions = cur.execute(
        "SELECT id, kind, step_id, unit_id, answer FROM decisions WHERE task_id = %s", (task_id,)
    )
    decisions = tuple(
        Decision(d["id"], d["kind"], d["step_id"], d["unit_id"], d["answer"]) for d in decisions
    )
    fence = conn.execute(
        "SELECT coalesce(max((data->>'after_step')::bigint), 0) FROM events WHERE task_id = %s AND kind = 'task_retried'",
        (task_id,),
    ).fetchone()[0]
    task = Task(
        t["id"],
        t["state"],
        tuple(t["pipeline"]),
        bool(t["linear"]),
        retried_after=fence,
        stop_after=tuple(t["stop_after"]),
        redo=tuple((s, int(after)) for s, after in t["redo"]),
    )
    return Snapshot(task, units, runs, decisions, settings(conn, task_id))


def open_prs(conn: psycopg.Connection) -> list[tuple[int, str, str]]:
    """(unit id, task id, PR url) of every unit whose PR is open as far as the state knows, in any task state:
    a done task's unit still gets its merge recorded. Merged or closed units are not checked again."""
    rows = conn.execute(
        "SELECT u.id, u.task_id, u.pr_url FROM units u WHERE u.state = 'pr' AND u.pr_url IS NOT NULL ORDER BY u.id"
    )
    return [(r[0], r[1], r[2]) for r in rows]


def recheck_units(conn: psycopg.Connection) -> list[tuple[int, str, str, str]]:
    """(unit id, task id, repo, base branch) of every unit whose PR is open as far as the state knows, in a task
    state that rechecks (pipeline.RECHECK_STATES). The base is the one its latest finished pr step merged
    (main for a row from before pr recorded it). pipeline.recheck decides which are due."""
    rows = conn.execute(
        "SELECT u.id, u.task_id, u.repo, coalesce((SELECT s.output->>'base' FROM steps s WHERE s.unit_id = u.id"
        " AND s.step = 'pr' AND s.state = 'finished' ORDER BY s.id DESC LIMIT 1), 'main')"
        " FROM units u JOIN tasks t ON t.id = u.task_id"
        " WHERE u.state = 'pr' AND u.pr_url IS NOT NULL AND t.state = ANY(%s) ORDER BY u.id",
        (sorted(RECHECK_STATES),),
    )
    return [(r[0], r[1], r[2], r[3]) for r in rows]


def record_merge(conn: psycopg.Connection, unit_id: int, merged_at: str | None, merge_commit: str | None) -> bool:
    """The unit's PR merged on GitHub: its state goes from pr to merged, once. False when it already had."""
    row = conn.execute(
        "UPDATE units SET state = 'merged' WHERE id = %s AND state = 'pr' RETURNING task_id, pr_url", (unit_id,)
    ).fetchone()
    if row is None:
        return False
    db.event(
        conn, "pr_merged", task_id=row[0], unit_id=unit_id, url=row[1], merged_at=merged_at, merge_commit=merge_commit
    )
    return True


def record_close(conn: psycopg.Connection, unit_id: int, closed_at: str | None) -> bool:
    """The unit's PR was closed on GitHub without merging: its state goes from pr to closed, once. False when it already had."""
    row = conn.execute(
        "UPDATE units SET state = 'closed' WHERE id = %s AND state = 'pr' RETURNING task_id, pr_url", (unit_id,)
    ).fetchone()
    if row is None:
        return False
    db.event(conn, "pr_closed", task_id=row[0], unit_id=unit_id, url=row[1], closed_at=closed_at)
    return True


def failed_and_merged(conn: psycopg.Connection) -> list[tuple[str, list[str]]]:
    """The failed tasks whose units (at least one) all merged, with their PR urls."""
    rows = conn.execute(
        "SELECT t.id, array_agg(u.pr_url ORDER BY u.id) FROM tasks t JOIN units u ON u.task_id = t.id"
        " WHERE t.state = 'failed' GROUP BY t.id HAVING bool_and(u.state = 'merged') ORDER BY t.id"
    )
    return [(r[0], r[1]) for r in rows]


def set_state(conn: psycopg.Connection, task_id: str, state: str, reason: str | None = None) -> None:
    row = conn.execute(
        "UPDATE tasks SET state = %s, reason = %s, updated_at = now() WHERE id = %s AND state <> %s RETURNING id",
        (state, reason, task_id, state),
    ).fetchone()
    if row:
        db.event(conn, "task_state", task_id=task_id, state=state, reason=reason)


def ask(conn: psycopg.Connection, task_id: str, kind: str, step_id: int, unit_id: int | None) -> int | None:
    """Ask at once; the explanation comes later, from `cfl explain`. The new decision's id, None when it was already asked."""
    question, options = QUESTIONS[kind]
    would_have = None
    if kind == "pr_human_review":
        question, would_have = _pr_human_review_question(conn, step_id)
    if kind == "claude_edits":
        question, would_have = _claude_edits_question(conn, step_id)
    if kind == "checkpoint" and conn.execute("SELECT step FROM steps WHERE id = %s", (step_id,)).fetchone()[0] == "explore":
        name = conn.execute("SELECT coalesce(name, id) FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
        question = (
            f"Explore is done (cfl decisions shows what it found). Talk it through first with"
            f" `cfl attach {name} explore` or `cfl ask {name} QUESTION`, then go on to plan?"
        )
    row = conn.execute(
        "INSERT INTO decisions (task_id, unit_id, step_id, kind, question, options, would_have)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (kind, step_id) DO NOTHING RETURNING id",
        (task_id, unit_id, step_id, kind, question, json.dumps(options), would_have),
    ).fetchone()
    if row:
        db.event(
            conn,
            "decision_asked",
            task_id=task_id,
            unit_id=unit_id,
            step_id=step_id,
            gate=kind,
            decision=row[0],
        )
        return row[0]
    return None


def decision_to_explain(conn: psycopg.Connection, decision_id: int) -> dict | None:
    cur = conn.cursor(row_factory=dict_row)
    return cur.execute(
        "SELECT d.task_id, d.kind, d.question, d.options, s.output AS step_output"
        " FROM decisions d LEFT JOIN steps s ON s.id = d.step_id WHERE d.id = %s",
        (decision_id,),
    ).fetchone()


def decision_to_notify(conn: psycopg.Connection, decision_id: int) -> dict | None:
    cur = conn.cursor(row_factory=dict_row)
    return cur.execute(
        "SELECT d.task_id, d.kind, d.question, d.answer, t.title, t.name"
        " FROM decisions d JOIN tasks t ON t.id = d.task_id WHERE d.id = %s",
        (decision_id,),
    ).fetchone()


def notified(conn: psycopg.Connection, decision_id: int) -> bool:
    """Whether the decision was announced, or the attempt failed: either way it isn't announced again."""
    return (
        conn.execute(
            "SELECT 1 FROM events WHERE kind IN ('decision_notified', 'decision_notify_failed')"
            " AND data->>'decision' = %s LIMIT 1",
            (str(decision_id),),
        ).fetchone()
        is not None
    )


def record_explanation(
    conn: psycopg.Connection,
    decision_id: int,
    explanation: dict | None,
    answer: "claude.Answer | None",
    error: str | None = None,
) -> bool:
    """Write a decision's explanation, or that it failed, once: a second writer changes nothing."""
    row = conn.execute(
        "UPDATE decisions SET explanation = %s, explain_model = %s, explain_cost_usd = %s,"
        " explain_tokens_in = %s, explain_tokens_out = %s, explained_at = now()"
        " WHERE id = %s AND explained_at IS NULL RETURNING task_id",
        (
            None if explanation is None else json.dumps(explanation),
            answer and answer.model,
            answer and answer.cost_usd,
            answer and answer.tokens_in,
            answer and answer.tokens_out,
            decision_id,
        ),
    ).fetchone()
    if row is None:
        return False
    if explanation is None:
        db.event(conn, "decision_explain_failed", task_id=row[0], decision=decision_id, error=(error or "")[:300])
    else:
        db.event(
            conn,
            "decision_explained",
            task_id=row[0],
            decision=decision_id,
            model=answer.model,
            cost_usd=answer.cost_usd,
        )
    return True



def _claude_edits_question(conn: psycopg.Connection, step_id: int) -> tuple[str, str]:
    """What develop changed under `.claude/`, as the question; and (as would_have) the files. The diffs are
    in the step's output, which the decision shows."""
    output = conn.execute("SELECT output FROM steps WHERE id = %s", (step_id,)).fetchone()[0] or {}
    pending = output.get("claude_pending") or []
    files = ", ".join(
        f"`{p['path']}` ({'new' if p.get('old_sha256') is None else '+{} -{}'.format(p.get('added'), p.get('removed'))})"
        for p in pending
    )
    question = (
        f"develop changed {len(pending)} file(s) under .claude/, which it can't write directly:"
        f" {output.get('claude_summary') or 'no summary'}. Files: {files}."
        " The diffs are in step_output.claude_pending. apply commits them to the branch before review;"
        " ignore drops them."
    )
    if refused := output.get("claude_refused") or []:
        question += " Refused (not asked): " + "; ".join(f"`{r['path']}`: {r['why']}" for r in refused) + "."
    return question, json.dumps({"files": [p["path"] for p in pending]})



def _pr_human_review_question(conn: psycopg.Connection, step_id: int) -> tuple[str, str | None]:
    """The ready PR, or the operator's pending edits, as the question."""
    output = conn.execute("SELECT output FROM steps WHERE id = %s", (step_id,)).fetchone()[0] or {}
    if edits := output.get("operator_edits"):
        listed = "; ".join("`{}`: {}".format(e["path"], e["change"]) for e in edits)
        question = (
            f"The factory left {len(edits)} edit(s) to decision paths for you on {output.get('pr_url')}"
            f" (still a draft): {listed}"
            " Apply them on the PR's branch, mark it ready, and approve and merge it on GitHub;"
            " answer approved when done, or say what's wrong and develop fixes it. The factory never merges."
        )
        return question, json.dumps({"operator_edits": [e["path"] for e in edits]})
    question = (
        f"{output.get('pr_url')} is ready for review. Review, approve and merge it on GitHub, or say what's wrong"
        " and develop fixes it on the same PR."
        " The factory never merges."
    )
    return question, None


def running_counts(conn: psycopg.Connection) -> tuple[int, dict[str, int]]:
    rows = conn.execute(
        "SELECT u.repo, count(*) FROM steps s LEFT JOIN units u ON u.id = s.unit_id"
        " WHERE s.state = 'running' AND s.step <> 'linear' GROUP BY u.repo"
    ).fetchall()
    return sum(n for _, n in rows), {repo: n for repo, n in rows if repo}


def running_steps(conn: psycopg.Connection) -> list[dict]:
    """Every running step with how long it has run, a Linear sync included (running_counts leaves it out of
    the slots; a restart must not cut it off)."""
    return (
        conn.cursor(row_factory=dict_row)
        .execute(
            "SELECT id, task_id, step, extract(epoch FROM now() - started_at)::int AS seconds FROM steps"
            " WHERE state = 'running' ORDER BY id"
        )
        .fetchall()
    )


def claims(conn: psycopg.Connection, task_id: str, repo: str) -> list[str] | None:
    """The files the task's latest plan claims in `repo`; None when it has no plan, a plan from before
    claims existed, or none for the repo: it stands for the whole repo (claims.py)."""
    row = conn.execute(
        "SELECT output->'claims'->%s::text FROM steps WHERE task_id = %s AND step = 'plan' AND state = 'finished'"
        " ORDER BY id DESC LIMIT 1",
        (repo, task_id),
    ).fetchone()
    return row[0] if row else None


def running_claims(conn: psycopg.Connection) -> dict[str, dict[str, list[str] | None]]:
    """repo -> task -> its claims, for every task running a step on a unit there. A pr-review changes
    nothing, so it holds nothing."""
    rows = conn.execute(
        "SELECT DISTINCT u.repo, s.task_id FROM steps s JOIN units u ON u.id = s.unit_id"
        " JOIN tasks t ON t.id = s.task_id WHERE s.state = 'running' AND t.kind IS DISTINCT FROM 'pr-review'"
    ).fetchall()
    out: dict[str, dict[str, list[str] | None]] = {}
    for repo, task_id in rows:
        out.setdefault(repo, {})[task_id] = claims(conn, task_id, repo)
    return out


def is_pr_review(conn: psycopg.Connection, task_id: str) -> bool:
    return conn.execute("SELECT kind = 'pr-review' FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] is True


def hold(conn: psycopg.Connection, task_id: str, reason: str) -> None:
    """The task is ready but waits, and says for what. Writes only when the state or the reason changes,
    so a hold that lasts many ticks is one event."""
    row = conn.execute(
        "UPDATE tasks SET state = 'ready', reason = %s, updated_at = now()"
        " WHERE id = %s AND (state <> 'ready' OR reason IS DISTINCT FROM %s) RETURNING id",
        (reason, task_id, reason),
    ).fetchone()
    if row:
        db.event(conn, "task_state", task_id=task_id, state="ready", reason=reason)


def unit_repo(conn: psycopg.Connection, unit_id: int | None) -> str | None:
    if unit_id is None:
        return None
    return conn.execute("SELECT repo FROM units WHERE id = %s", (unit_id,)).fetchone()[0]


def settings(conn: psycopg.Connection, task_id: str | None = None) -> Settings:
    """The pipeline's settings, for one task: its project's own gates and limits.cycles win (config.for_task)."""
    gates_off = frozenset(g for g in ("plan_approval", "post_review") if not config.for_task(f"gates.{g}", conn, task_id))
    try:
        loaded = pipelines.load()
        yours, rework = loaded.unit_steps, loaded.rework_steps
    except pipelines.Invalid:
        yours = rework = frozenset()  # cfl doctor names the problem; a task naming one of the steps fails with it
    return Settings(
        int(config.for_task("limits.cycles", conn, task_id)), gates_off, bool(config.get("linear.sync", conn)), yours, rework
    )
