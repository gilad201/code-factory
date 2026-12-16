"""What the MCP's tools do, as plain functions on a connection. Each returns a JSON-ready dict.

A request this refuses raises Refused with the reason; the MCP turns it into a tool error.
"""

import json
import re
from collections import deque
from collections.abc import Iterable
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from cfl import agents, config, db, pipelines, projects, sessions, steer, store, workspace
from cfl.pipeline import DEFAULT_PIPELINES, EXPLORE, REDO_STEPS
from cfl.runner import Runner, inputs_log_dir, side_log

ACTIVE = ("new", "ready", "running", "waiting")
CLI_USER = "cli-user"
DASHBOARD_USER = "dashboard-user"
GITHUB_USER = "github"  # who a close by a merge is recorded as
TASK_STATES = ("new", "ready", "running", "waiting", "paused", "done", "failed", "stopped", "closed")  # the schema's CHECK
CLOSABLE = ("failed", "paused")
ENDED_STATES = ("done", "failed", "stopped", "closed")
# a task in these states never runs again, so a decision still open on it is a leftover: not listed, not counted,
# and answering it moves nothing
LEFTOVER = ("stopped", "closed")
STATUS_LIMIT = 20  # a filtered status, like cfl status, shows the latest 20
EXPLAIN_WAIT = "5 minutes"
EXPLANATION_STATE = (
    "CASE WHEN d.explanation IS NOT NULL THEN 'ready'"
    f" WHEN d.explained_at IS NULL AND d.created_at > now() - interval '{EXPLAIN_WAIT}' THEN 'explaining'"
    " ELSE 'none' END AS explanation_state"
)
# Every model run: the steps' (not a running one: it has its model from the start but no cost yet), each decision's
# explanation (`cfl explain`) and each Slack announcement (`cfl notify`, notify.via = slack), which are not steps.
# Also each `cfl claim` sync (step 'inputs'), which belongs to no task.
MODEL_RUNS = (
    "(SELECT task_id, step, model, cost_usd, tokens_in, tokens_out, started_at FROM steps WHERE state <> 'running'"
    " UNION ALL SELECT task_id, 'explain', explain_model, explain_cost_usd, explain_tokens_in,"
    " explain_tokens_out, explained_at FROM decisions WHERE explained_at IS NOT NULL"
    " UNION ALL SELECT task_id, 'notify', data->>'model', (data->>'cost_usd')::numeric,"
    " (data->>'tokens_in')::bigint, (data->>'tokens_out')::bigint, at"
    " FROM events WHERE kind = 'decision_notified' AND data ? 'cost_usd'"
    " UNION ALL SELECT task_id, 'ask', data->>'model', (data->>'cost_usd')::numeric,"
    " (data->>'tokens_in')::bigint, (data->>'tokens_out')::bigint, at"
    " FROM events WHERE kind = 'task_asked' AND data ? 'cost_usd'"
    " UNION ALL SELECT NULL::text, 'inputs', data->>'model', (data->>'cost_usd')::numeric,"
    " (data->>'tokens_in')::bigint, (data->>'tokens_out')::bigint, at"
    " FROM events WHERE kind = 'inputs_synced' AND data ? 'cost_usd')"
)
# The step a task is at: its running step, else the one it ran last (beside-the-pipeline runs left out).
# where a task is: the running step, else the latest step run; a done task passed them all, so its last step
# (after a rework round the latest run can be ready, though learn ran before it)
AT_STEP = (
    "(CASE WHEN t.state = 'done' AND cardinality(t.pipeline) > 0 THEN t.pipeline[cardinality(t.pipeline)]"
    " ELSE (SELECT s.step FROM steps s WHERE s.task_id = t.id AND s.step NOT IN ('linear', 'recheck')"
    " ORDER BY s.state = 'running' DESC, s.id DESC LIMIT 1) END)"
)
TASK_COLUMNS = (
    f"t.id, t.name, t.title, t.state, t.reason, t.kind, t.repos, t.pipeline, {AT_STEP} AS at_step, t.created_at, t.updated_at,"
    " t.linear_issue_id, t.linear_issue_url, t.project,"
    " extract(epoch FROM now() - t.created_at)::int AS age_seconds,"
    " (SELECT step FROM steps s WHERE s.task_id = t.id AND s.state = 'running' AND s.step <> 'linear'"
    " LIMIT 1) AS running_step,"
    " (SELECT extract(epoch FROM now() - s.started_at)::int FROM steps s WHERE s.task_id = t.id"
    " AND s.state = 'running' AND s.step <> 'linear' LIMIT 1) AS running_seconds,"
    " (SELECT coalesce(array_agg(u.pr_url ORDER BY u.id), '{}') FROM units u WHERE u.task_id = t.id"
    " AND u.pr_url IS NOT NULL) AS pr_urls"
)
# An open decision: not on a stopped or closed task (LEFTOVER), and not on a unit whose PR merged or was closed (the unit is over). Both queries join tasks as t.
OPEN_DECISION = (
    "d.answer IS NULL AND t.state NOT IN ('stopped', 'closed')"
    " AND NOT EXISTS (SELECT 1 FROM units u WHERE u.id = d.unit_id AND u.state IN ('merged', 'closed'))"
)
PR_DAYS = 7  # a done task's PRs stay on the PRs list this long after it ended
PR_LIMIT = 500
# Also the dashboard's sort order: what needs a person first.
PR_STATUSES = (
    "needs_you", "in_pipeline", "draft", "stalled", "approved", "answered", "merged", "closed"
)
PR_RECHECKS = ("none", "running", "passed", "failed", "conflict", "broken")  # the PR's latest recheck with its base
STEP_KEYS = frozenset({s for p in DEFAULT_PIPELINES.values() for s in p})
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
# A PR URL is the work only alone, when the text opens by asking to review it, or when it says it
# follows up on / builds on it; anywhere else it is a reference. The words ignore case, the URL
# does not (as with PR_URL), so `PR_URL.search` on a matched span always finds it.
_URL = f"(?-i:{PR_URL.pattern})"
PR_URL_ONLY = re.compile(_URL + r"(?:/(?:files|commits|checks))?/?(?:[?#]\S*)?", re.IGNORECASE)
REVIEW_ASK = re.compile(r"\A(?:(?:please|pls|can you|could you)\s+)?(?:re-)?review\b[^\n]*?" + _URL, re.IGNORECASE)
BUILD_ON = re.compile(
    r"\b(?:follow[- ]?up(?:\s+(?:to|on|of|for))?|builds?\s+on(?:\s+top\s+of)?|building\s+on(?:\s+top\s+of)?"
    r"|on\s+top\s+of|stack(?:ed)?\s+on)\b[^\n.!?]{0,40}?" + _URL,
    re.IGNORECASE,
)
LINEAR = re.compile(r"(?:https://linear\.app/\S+/issue/)?\b([A-Z][A-Z0-9]{1,9}-\d+)\b")
SLACK = re.compile(r"https://[\w-]+\.slack\.com/archives/\S+")
PR_REVIEW_NEEDS_PR = (
    "kind pr-review reviews someone else's PR: the task text must be its GitHub PR URL"
    " (https://github.com/<owner>/<repo>/pull/<n>); for work on a change, use bug, feature or chore"
)


class Refused(ValueError):
    """The request can't be done; the message says why."""


def add_tasks(conn: psycopg.Connection, items: list[dict]) -> dict:
    added = []
    for item in items:
        text = (item.get("text") or "").strip()
        if not text:
            raise Refused("every item needs text: a sentence, a Linear id, a PR URL or an alert's Slack link")
        source, ref, kind, repos = _source(text)
        kind = item.get("kind") or kind
        if kind is not None and kind not in DEFAULT_PIPELINES:
            raise Refused(f"kind {kind!r}: expected one of {sorted(DEFAULT_PIPELINES)}")
        if kind == "pr-review" and source != "pr" and (m := PR_URL.search(text)):
            source, ref, repos = "pr", m.group(0), [m.group(1)]
        if kind == "pr-review" and source != "pr":
            raise Refused(PR_REVIEW_NEEDS_PR)
        skip, only = tuple(item.get("skip") or ()), tuple(item.get("only") or ())
        if unknown := (set(skip) | set(only)) - (names := pipelines.step_names()):
            raise Refused(f"unknown step(s) {sorted(unknown)}; steps are {sorted(names)}")
        repos = list(item.get("repos") or repos)
        stop_after = list(item.get("stop_after") or ())
        for step in stop_after:
            known_step(step)
        project = item.get("project")
        if project is not None:
            try:
                project = projects.get(project).id
            except config.Invalid as error:
                raise Refused(str(error)) from None
        fields = {
            "project": project,
            "source_ref": ref,
            "kind": kind,
            "repos": repos,
            "skip": list(skip),
            "stop_after": stop_after,
            "explore": bool(item.get("explore")),
            "linear": bool(item.get("linear", True)),
            "pipeline": list(pipelines.for_kind(kind, skip, only)) if kind else [],
        }
        if fields["explore"] and fields["pipeline"] and EXPLORE not in fields["pipeline"]:
            fields["pipeline"].insert(0, EXPLORE)
        task_id = store.add_task(conn, text.splitlines()[0][:120], source=source, body=text, **fields)
        added.append({
            "id": task_id,
            "name": conn.execute("SELECT name FROM tasks WHERE id = %s", (task_id,)).fetchone()[0],
            "source": source,
            "kind": kind,
            "repos": repos,
            "pipeline": fields["pipeline"],
        })
    return {"added": added, "note": "classify runs first and fills in what wasn't given; status() shows it"}


def state_groups() -> dict[str, tuple[str, ...]]:
    """The shortcuts a state filter takes; a function so `ended` reads TASK_STATES when it is called."""
    return {"open": (*ACTIVE, "paused"), "ended": tuple(s for s in ENDED_STATES if s in TASK_STATES)}


def expand_states(names: Iterable[str]) -> list[str]:
    """State names and groups (open, ended), comma-separated or not, as the states they stand for."""
    choices = f"{', '.join(TASK_STATES)}, open or ended"
    wanted: list[str] = []
    for name in names:
        for part in (p.strip().lower() for p in name.split(",")):
            if not part:
                continue
            if part in (groups := state_groups()):
                wanted.extend(groups[part])
            elif part in TASK_STATES:
                wanted.append(part)
            else:
                raise Refused(f"unknown state {part!r}: expected one of {choices}")
    if not wanted:
        raise Refused(f"no state given: expected one of {choices}")
    return list(dict.fromkeys(wanted))


def position(pipeline, step) -> str:
    """Where a task is in its pipeline, as `2/10 plan`: the step's place among classify and the task's steps.
    `1/? classify` before classify chose the steps, the bare name for a step outside them, "" before any step."""
    if not step:
        return ""
    steps = ["classify", *(s for s in pipeline or () if s != "classify")]
    if step not in steps:
        return str(step)
    return f"{steps.index(step) + 1}/{len(steps) if pipeline else '?'} {step}"


def _positioned(row: dict) -> dict:
    row = _jsonable(row)
    row["position"] = position(row.get("pipeline"), row.get("running_step") or row.get("at_step"))
    return row


def status(conn: psycopg.Connection, states: list[str] | None = None) -> dict:
    cur = conn.cursor(row_factory=dict_row)
    wanted = expand_states(states) if states else None
    if wanted is None:
        tasks = cur.execute(
            f"SELECT {TASK_COLUMNS} FROM tasks t WHERE t.state = ANY(%s) OR t.updated_at > now() - interval '1 day'"
            " ORDER BY t.created_at",
            ([*ACTIVE, "paused"],),
        ).fetchall()
    else:
        tasks = cur.execute(
            f"SELECT * FROM (SELECT {TASK_COLUMNS} FROM tasks t WHERE t.state = ANY(%s)"
            " ORDER BY t.created_at DESC, t.id LIMIT %s) f ORDER BY f.created_at, f.id",
            (wanted, STATUS_LIMIT),
        ).fetchall()
    by_state: dict[str, list] = {}
    for t in tasks:
        by_state.setdefault(t["state"], []).append(_positioned(t))
    cost = conn.execute(
        f"SELECT coalesce(sum(s.cost_usd), 0)::float FROM {MODEL_RUNS} s WHERE s.started_at > date_trunc('day', now())"
    ).fetchone()[0]
    open_decisions = conn.execute(
        f"SELECT count(*) FROM decisions d JOIN tasks t ON t.id = d.task_id WHERE {OPEN_DECISION}"
    ).fetchone()[0]
    paused_all = bool(config.get("paused", conn))
    reply = {
        "tasks_by_state": by_state,
        "open_decisions": open_decisions,
        "cost_today_usd": round(cost, 4),
        "factory_paused": paused_all,
    }
    if wanted is not None:
        reply["states"] = wanted
    return reply


def task(conn: psycopg.Connection, task_id: str, log_lines: int = 20, step_log_lines: int = 0) -> dict:
    cur = conn.cursor(row_factory=dict_row)
    row = cur.execute("SELECT * FROM tasks WHERE id = %s", (task_id,)).fetchone()
    if row is None:
        raise Refused(f"no task {task_id}")
    units = cur.execute(
        "SELECT id, repo, depends_on, branch, pr_url, state FROM units WHERE task_id = %s ORDER BY id",
        (task_id,),
    ).fetchall()
    runs = cur.execute(
        "SELECT id, step, round, unit_id, state, model, cost_usd::float AS cost_usd, error, started_at, finished_at,"
        " extract(epoch FROM coalesce(finished_at, now()) - started_at)::float AS duration_s, log_path,"
        " CASE WHEN step = 'checks' THEN (output->>'passed')::boolean END AS checks_passed,"
        " CASE WHEN step = 'checks' THEN output ? 'accepted' END AS checks_accepted"
        " FROM steps WHERE task_id = %s ORDER BY id",
        (task_id,),
    ).fetchall()
    for run in runs:
        log_path = run.pop("log_path")
        if step_log_lines > 0:
            run["log_tail"] = _tail(log_path, step_log_lines)
    decisions = cur.execute(
        "SELECT d.id, d.kind, d.question, d.options, d.answer, d.answered_at, d.explanation,"
        f" d.explain_cost_usd::float AS explain_cost_usd, {EXPLANATION_STATE}"
        " FROM decisions d WHERE d.task_id = %s ORDER BY d.id",
        (task_id,),
    ).fetchall()
    log = conn.execute(
        "SELECT log_path FROM steps WHERE task_id = %s AND step <> 'linear' ORDER BY id DESC LIMIT 1", (task_id,)
    ).fetchone()
    asked = conn.execute(
        "SELECT coalesce(sum((data->>'cost_usd')::numeric), 0)::float FROM events"
        " WHERE task_id = %s AND kind = 'task_asked'",
        (task_id,),
    ).fetchone()[0]
    at = next((r["step"] for r in runs if r["state"] == "running" and r["step"] not in ("linear", "recheck")), None)
    at = at or next((r["step"] for r in reversed(runs) if r["step"] not in ("linear", "recheck")), None)
    if row.get("state") == "done" and row.get("pipeline"):
        at = row["pipeline"][-1]  # it passed them all (after a rework round the latest run can be ready): AT_STEP
    return {
        "task": _jsonable(row) | {"position": position(row.get("pipeline"), at)},
        "units": [_jsonable(u) for u in units],
        "steps": [_jsonable(r) for r in runs],
        "decisions": [_jsonable(d) for d in decisions],
        "notes": steer.notes(conn, task_id),
        "cost_usd": round(
            sum(r["cost_usd"] or 0 for r in runs) + sum(d["explain_cost_usd"] or 0 for d in decisions) + asked, 4
        ),
        "asked_cost_usd": round(asked, 4),
        "explore_found": _explore_found(conn, task_id),
        "asks": [
            {"at": _jsonable({"at": at})["at"], **{k: data.get(k) for k in ("question", "answer", "step", "cost_usd")}}
            for at, data in conn.execute(
                "SELECT at, data FROM events WHERE task_id = %s AND kind = 'task_asked' ORDER BY id DESC LIMIT 10",
                (task_id,),
            ).fetchall()
        ],
        "log_tail": _tail(log[0] if log else None, log_lines),
    }


def _explore_found(conn: psycopg.Connection, task_id: str) -> str | None:
    """The latest finished explore's findings, as markdown."""
    row = conn.execute(
        "SELECT output->>'markdown' FROM steps WHERE task_id = %s AND step = 'explore' AND state = 'finished'"
        " ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return row and row[0]


def tasks(
    conn: psycopg.Connection,
    state: str | None = None,
    page: int = 1,
    per_page: int = 50,
    *,
    among: tuple[str, ...] = TASK_STATES,
    project: str | None = None,
) -> dict:
    """Every task in the `among` states, newest first, by state (and project) and paged: the dashboard's lists
    (status() keeps its 24 h window)."""
    if state is not None and state not in among:
        raise Refused(f"state {state!r}: expected one of {list(among)}")
    if page < 1:
        raise Refused(f"page {page}: pages start at 1")
    cur = conn.cursor(row_factory=dict_row)
    rows = cur.execute(
        f"SELECT {TASK_COLUMNS} FROM tasks t WHERE (%(state)s::text IS NULL OR t.state = %(state)s)"
        " AND t.state = ANY(%(among)s) AND (%(project)s::text IS NULL OR t.project = %(project)s)"
        " ORDER BY t.created_at DESC, t.id LIMIT %(limit)s OFFSET %(offset)s",
        {"state": state, "among": list(among), "project": project, "limit": per_page, "offset": (page - 1) * per_page},
    ).fetchall()
    by_state = dict(conn.execute(
        "SELECT state, count(*) FROM tasks WHERE %s::text IS NULL OR project = %s GROUP BY state", (project, project)
    ).fetchall())
    counts = {s: by_state.get(s, 0) for s in among}
    return {
        "tasks": [_positioned(t) for t in rows],
        "state": state,
        "page": page,
        "per_page": per_page,
        "total": sum(counts.values()) if state is None else counts[state],
        "counts": counts,
        "among": list(among),
        "project": project,
        "projects": project_ids(),
    }


def board(conn: psycopg.Connection, task_ids: list[str]) -> dict:
    """The dashboard board's extra reads: the state of the latest run of each step of these tasks (for their
    lanes), and the tasks that finished today (done or closed since midnight, the day cost_today_usd counts) with
    their PRs and what they cost."""
    steps: dict[str, dict[str, str]] = {}
    for task_id, step, state in conn.execute(
        "SELECT DISTINCT ON (task_id, step) task_id, step, state FROM steps"
        " WHERE task_id = ANY(%s) AND step NOT IN ('linear', 'recheck') ORDER BY task_id, step, id DESC",
        (list(task_ids),),
    ).fetchall():
        steps.setdefault(task_id, {})[step] = state
    finished = conn.cursor(row_factory=dict_row).execute(
        "SELECT t.id, t.name, t.title, t.state, t.project,"
        " extract(epoch FROM now() - t.updated_at)::int AS ended_seconds,"
        " (SELECT coalesce(array_agg(u.pr_url ORDER BY u.id), '{}') FROM units u WHERE u.task_id = t.id"
        " AND u.pr_url IS NOT NULL) AS pr_urls,"
        f" (SELECT coalesce(sum(r.cost_usd), 0)::float FROM {MODEL_RUNS} r WHERE r.task_id = t.id) AS cost_usd"
        " FROM tasks t WHERE t.state IN ('done', 'closed') AND t.updated_at >= date_trunc('day', now())"
        " ORDER BY t.updated_at DESC"
    ).fetchall()
    return {"steps": steps, "finished": [_jsonable(f) for f in finished]}


def project_ids() -> list[str]:
    """The projects' ids, for filters; none when config.toml can't be read (doctor says why)."""
    try:
        return list(projects.all_projects())
    except config.Invalid:
        return []


def running(conn: psycopg.Connection, busy: dict | None = None, log_lines: int = 5) -> dict:
    """What runs now: each running step with its task, round, model, age and log tail, and the daemon's other
    children (`busy`, restart.read_report: explain and notify by decision id, the claim sync). Only reads."""
    cur = conn.cursor(row_factory=dict_row)
    steps = cur.execute(
        "SELECT s.id, s.task_id, t.name, t.title, t.pipeline, s.step, s.round, u.repo, s.model, s.started_at,"
        " extract(epoch FROM now() - s.started_at)::int AS elapsed_seconds, s.log_path"
        " FROM steps s JOIN tasks t ON t.id = s.task_id LEFT JOIN units u ON u.id = s.unit_id"
        " WHERE s.state = 'running' ORDER BY s.started_at, s.id"
    ).fetchall()
    for s in steps:
        s["log_tail"] = _tail(s.pop("log_path"), log_lines)
        s["position"] = position(s.pop("pipeline"), s["step"])
    side = []
    for kind in ("explain", "notify"):
        ids = (busy or {}).get(kind) or []
        rows = cur.execute(
            "SELECT d.id, d.task_id, t.title, extract(epoch FROM now() - d.created_at)::int AS elapsed"
            " FROM decisions d JOIN tasks t ON t.id = d.task_id WHERE d.id = ANY(%s)",
            (ids,),
        ).fetchall()
        side += [
            {
                "kind": kind,
                "decision_id": d["id"],
                "task_id": d["task_id"],
                "title": d["title"],
                "model": str(config.get("models.wording", conn)),
                "elapsed_seconds": d["elapsed"],
                "log_tail": _tail(str(side_log(d["task_id"], kind, d["id"])), log_lines),
            }
            for d in rows
        ]
    if (busy or {}).get("inputs"):
        started = conn.execute(
            "SELECT extract(epoch FROM now() - max(at))::int FROM events WHERE kind = 'inputs_sync_started'"
        ).fetchone()[0]
        newest = max(inputs_log_dir().glob("*.log"), default=None, key=lambda p: p.name)
        side.append({
            "kind": "claim sync",
            "decision_id": None,
            "task_id": None,
            "title": None,
            "model": str(config.get("models.inputs", conn)),
            "elapsed_seconds": started,
            "log_tail": _tail(str(newest) if newest else None, log_lines),
        })
    return {
        "steps": [_jsonable(s) for s in steps],
        "side": [_jsonable(s) for s in side],
        "slots_total": int(config.get("concurrency.total", conn)),
    }


DECISION_COLUMNS = (
    "d.id, d.created_at, d.task_id, t.name, t.title, d.kind, d.question, d.options, d.default_answer,"
    f" s.step, s.round, s.output AS step_output, d.explanation, {EXPLANATION_STATE},"
    # develop's reply in the review's round: what review._previous passes on, the author's side of a dispute
    " CASE WHEN d.kind = 'review_dispute' THEN (SELECT o.output->>'summary' FROM steps o"
    " WHERE o.task_id = s.task_id AND o.unit_id IS NOT DISTINCT FROM s.unit_id AND o.step = 'develop'"
    " AND o.state = 'finished' AND o.round = s.round ORDER BY o.id DESC LIMIT 1) END AS develop_reply"
)
DECISION_FROM = "FROM decisions d JOIN tasks t ON t.id = d.task_id LEFT JOIN steps s ON s.id = d.step_id"


def decisions(conn: psycopg.Connection) -> dict:
    """What waits for a person: the open decisions, and the failed tasks (failed()), each a thing to act on."""
    cur = conn.cursor(row_factory=dict_row)
    rows = cur.execute(
        f"SELECT {DECISION_COLUMNS} {DECISION_FROM} WHERE {OPEN_DECISION} ORDER BY d.created_at"
    ).fetchall()
    return {"decisions": [_jsonable(r) for r in rows], "failed": failed(conn)}


def failed(conn: psycopg.Connection) -> list[dict]:
    """The failed tasks, oldest first, as things a person acts on: the step it failed at and why, and what
    they can do. `fix`: `cfl attach` opens that step (its session, or one told the failure) to fix it, and the
    fix continues the task. `retry` runs the step again as it is, `accept` (failed checks only) lets them
    through with a reason, `close` ends it with one."""
    rows = conn.cursor(row_factory=dict_row).execute(
        "SELECT t.id, t.name, t.title, t.reason, t.project, t.updated_at,"
        " (SELECT s.step FROM steps s WHERE s.task_id = t.id AND s.step NOT IN ('linear', 'recheck')"
        " ORDER BY s.id DESC LIMIT 1) AS failed_step,"
        " EXISTS (SELECT 1 FROM (SELECT DISTINCT ON (unit_id) output FROM steps WHERE task_id = t.id"
        " AND step = 'checks' AND state = 'finished' ORDER BY unit_id, id DESC) c"
        " WHERE (c.output->>'passed')::boolean IS FALSE AND NOT c.output ? 'accepted') AS can_accept"
        " FROM tasks t WHERE t.state = 'failed' ORDER BY t.updated_at"
    ).fetchall()
    out = []
    for row in rows:
        ref = row["name"] or row["id"]
        actions = {"fix": f"cfl attach {ref}", "retry": f"cfl retry {ref}", "close": f"cfl close {ref} --reason TEXT"}
        if row["can_accept"]:
            actions["accept"] = f"cfl accept {ref} --reason TEXT"
        out.append(_jsonable(row) | {"actions": actions})
    return out


def decision(conn: psycopg.Connection, decision_id: int) -> dict:
    """One decision, open or answered."""
    cur = conn.cursor(row_factory=dict_row)
    row = cur.execute(
        f"SELECT {DECISION_COLUMNS}, d.answer, d.answered_by, d.answered_at {DECISION_FROM} WHERE d.id = %s",
        (decision_id,),
    ).fetchone()
    if row is None:
        raise Refused(f"no decision {decision_id}")
    return _jsonable(row)


PR_SQL = """
SELECT u.id AS unit_id, u.task_id, t.title, t.state AS task_state, u.repo, u.pr_url, u.state AS unit_state,
       'ready' = ANY(t.pipeline) AS has_ready, p.id AS pr_step_id,
       r.id AS ready_step_id, r.state AS ready_state, r.output AS ready_output,
       d.id AS review_decision_id, d.answer AS review_answer,
       k.id AS recheck_step_id, k.state AS recheck_state, k.output AS recheck_output, k.error AS recheck_error
FROM units u JOIN tasks t ON t.id = u.task_id
LEFT JOIN LATERAL (SELECT id FROM steps WHERE unit_id = u.id AND step = 'pr' ORDER BY id DESC LIMIT 1) p ON true
LEFT JOIN LATERAL (SELECT id, state, output FROM steps WHERE unit_id = u.id AND step = 'ready' ORDER BY id DESC LIMIT 1) r ON true
LEFT JOIN LATERAL (SELECT id, answer FROM decisions WHERE step_id = r.id AND kind = 'pr_human_review' ORDER BY id DESC LIMIT 1) d ON true
LEFT JOIN LATERAL (SELECT id, state, output, error FROM steps WHERE unit_id = u.id AND step = 'recheck' ORDER BY id DESC LIMIT 1) k ON true
WHERE u.pr_url IS NOT NULL AND t.state <> 'stopped'
  AND (%(days)s::int IS NULL OR t.state <> 'done' OR t.updated_at > now() - make_interval(days => %(days)s::int))
ORDER BY t.created_at DESC, u.id
LIMIT %(limit)s
"""


def prs(conn: psycopg.Connection, days: int | None = PR_DAYS) -> dict:
    """Every PR the factory opened, with how its latest recheck with the base
    went (recheck.py) and whether a person must act. A done task's PRs drop off after `days` (None: never).
    Merges and closes are recorded by the daemon (sync_merges); judged and still open is a person's."""
    rows = conn.cursor(row_factory=dict_row).execute(PR_SQL, {"days": days, "limit": PR_LIMIT}).fetchall()
    return {"prs": [{**row, **pr_status(row)} for row in map(_jsonable, rows)]}


def pr_status(row: dict) -> dict:
    """A PR row's status (one of PR_STATUSES), whether a person must act, and why. Pure."""
    ready_id, pr_id, ready_state = row.get("ready_step_id"), row.get("pr_step_id"), row.get("ready_state")
    # a ready step older than the PR's latest push saw an earlier head: it says nothing about this one
    fresh = ready_id is not None and (pr_id is None or pr_id <= ready_id)
    out = (row.get("ready_output") or {}) if fresh else {}
    answer = row.get("review_answer")
    recheck, recheck_base, recheck_note = recheck_status(row)
    comment_url = (row.get("recheck_output") or {}).get("comment_url") if recheck != "none" else None

    def result(status: str, needs: bool, why: str) -> dict:
        return {
            "status": status,
            "needs_you": needs,
            "why": why,
            "recheck": recheck,
            "recheck_base": recheck_base,
            "recheck_note": recheck_note,
            "recheck_comment_url": comment_url,
        }

    if row.get("unit_state") == "merged" or out.get("note") == "already merged":
        return result("merged", False, "merged")
    if row.get("unit_state") == "closed":
        return result("closed", False, "closed on GitHub without merging")
    if recheck in ("conflict", "failed"):
        return result("needs_you", True, recheck_note)
    if fresh and row.get("review_decision_id") is not None and answer is None:
        return result("needs_you", True, _review_why(out))
    if fresh and ready_state == "running":
        return result("in_pipeline", False, "marking it ready")
    if not fresh:
        if row.get("task_state") == "failed":
            return result("stalled", False, "the task failed before the PR was marked ready: see the task")
        if row.get("has_ready") and row.get("task_state") in (*ACTIVE, "paused"):
            return result("in_pipeline", False, "ready still to run")
        return result("draft", True, "a draft no step marks ready: review it and mark it ready on GitHub")
    if ready_state in ("failed", "lost", "killed"):
        return result("stalled", False, f"ready {ready_state}: see the task")
    if answer == "approved":
        return result("approved", False, "you approved it: merge it on GitHub")
    if answer is not None:
        return result("answered", False, "you said what's wrong: develop fixes it on this PR, then it asks again")
    if out.get("skipped") and not out.get("marked_ready"):
        return result("draft", True, "a draft (pr.ready_after_review is off): mark it ready on GitHub")
    return result("needs_you", True, _review_why(out))


def recheck_status(row: dict) -> tuple[str, str | None, str | None]:
    """(tag, short base sha, note) of a PR row's latest recheck with its base branch, the tag one of
    PR_RECHECKS. A recheck older than the PR's latest push, or one that found the PR no longer open, is none.
    A failed or conflicting one is the PR's mark (pr_status). Pure."""
    step_id, state, out = row.get("recheck_step_id"), row.get("recheck_state"), row.get("recheck_output") or {}
    pr_id = row.get("pr_step_id")
    if step_id is None or (pr_id is not None and step_id < pr_id) or out.get("skipped"):
        return "none", None, None
    if state == "running":
        return "running", None, "rechecking with the new base"
    if state != "finished":
        return "broken", None, f"the recheck with main couldn't run: {(row.get('recheck_error') or '')[:200]}"
    base, short = out.get("base") or "main", (out.get("base_sha") or "")[:7] or None
    commented = " (commented on the PR)" if out.get("comment_url") else ""
    if out.get("conflict"):
        files = ", ".join(out.get("files") or [])
        why = f"{base} moved ({short}): merging it conflicts in {files}; don't merge this PR as is"
        return "conflict", short, why + commented
    if out.get("passed") is False:
        failures = "; ".join(out.get("failures") or [])[:300]
        why = f"{base} moved ({short}): checks fail with it merged ({failures}); don't merge this PR as is"
        return "failed", short, why + commented
    if out.get("pushed"):
        return "passed", short, f"checks pass; {base} ({short}) merged and pushed"
    return "passed", short, out.get("note") or f"checks pass with {base} ({short})"


def _review_why(out: dict) -> str:
    if out.get("operator_edits"):
        return "operator edits pending: apply them on the branch, mark it ready, then approve and merge it on GitHub"
    return "ready for review: approve and merge it on GitHub, or say what's wrong"


def answer(conn: psycopg.Connection, decision_id: int, text: str, who: str = CLI_USER) -> dict:
    text = (text or "").strip()
    if not text:
        raise Refused("an answer can't be empty")
    kind_row = conn.execute("SELECT kind, would_have FROM decisions WHERE id = %s", (decision_id,)).fetchone()
    kind, would_have = kind_row or (None, None)
    if kind == "post_review":
        text = post_review_answer(text)
    if kind == "pr_human_review":
        text = pr_human_review_answer(text)
    if kind == "plan_approval":
        text = plan_approval_answer(text)
    if kind == "claude_edits":
        text = claude_edits_answer(text)
    if kind == "take_issue":
        text = take_issue_answer(text)
    if kind == "checkpoint":
        if conn.execute("SELECT answer FROM decisions WHERE id = %s", (decision_id,)).fetchone()[0] is not None:
            raise Refused(f"decision {decision_id} is already answered")
        text = checkpoint_answer(conn, decision_id, text, who)
    row = conn.execute(
        "UPDATE decisions SET answer = %s, answered_by = %s, answered_at = now()"
        " WHERE id = %s AND answer IS NULL RETURNING task_id, kind",
        (text, who, decision_id),
    ).fetchone()
    if row is None:
        exists = conn.execute("SELECT answer FROM decisions WHERE id = %s", (decision_id,)).fetchone()
        raise Refused(f"decision {decision_id} " + ("is already answered" if exists else "doesn't exist"))
    task_id, kind = row
    seen = would_have or {}
    db.event(conn, "decision_answered", task_id=task_id, decision=decision_id, gate=kind, answer=text)
    if kind == "pr_human_review" and text != "approved":
        state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
        if state in ACTIVE:  # develop's next round reads it (pipeline._after_gate starts that round)
            tell(conn, task_id, f"What's wrong with the PR, from its review: {text}", who)
    if kind == "take_issue":
        return _take_issue_answered(conn, task_id, seen, text, who)
    still_open = conn.execute(
        "SELECT count(*) FROM decisions WHERE task_id = %s AND answer IS NULL", (task_id,)
    ).fetchone()[0]
    continues = False
    if not still_open:
        # a stopped, closed or done task never runs again: a decision left open then is recorded, nothing more
        state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
        continues = state not in (*LEFTOVER, "done")
        if continues:
            store.set_state(conn, task_id, "ready", f"answered {kind}")
    return {"task_id": task_id, "recorded": True, "continues": continues}


def set_pipeline(
    conn: psycopg.Connection,
    task_id: str,
    kind: str | None = None,
    repos: list[str] | None = None,
    skip: list[str] | None = None,
    only: list[str] | None = None,
) -> dict:
    """Change a task's kind, repos or steps between steps. Steps already run stay in the record."""
    _require(conn, task_id, (*ACTIVE, "paused"), "change")
    if conn.execute(
        "SELECT 1 FROM steps WHERE task_id = %s AND state = 'running' AND step <> 'linear'", (task_id,)
    ).fetchone():
        raise Refused("a step is running: change it once it ends, or pause the task first")
    row = conn.execute("SELECT kind, repos, skip, source FROM tasks WHERE id = %s", (task_id,)).fetchone()
    kind = kind or row[0]
    if kind not in DEFAULT_PIPELINES:
        raise Refused(f"kind {kind!r}: expected one of {sorted(DEFAULT_PIPELINES)}")
    if kind == "pr-review" and row[3] != "pr":
        raise Refused(PR_REVIEW_NEEDS_PR)
    skip_, only_ = tuple(skip if skip is not None else row[2]), tuple(only or ())
    if unknown := (set(skip_) | set(only_)) - (names := pipelines.step_names()):
        raise Refused(f"unknown step(s) {sorted(unknown)}; steps are {sorted(names)}")
    repos = list(repos if repos is not None else row[1])
    pipeline = list(pipelines.for_kind(kind, skip_, only_))
    conn.execute(
        "UPDATE tasks SET kind = %s, repos = %s, skip = %s, pipeline = %s, updated_at = now() WHERE id = %s",
        (kind, repos, list(skip_), pipeline, task_id),
    )
    for repo in repos:
        conn.execute(
            "INSERT INTO units (task_id, repo) VALUES (%s, %s) ON CONFLICT DO NOTHING", (task_id, repo)
        )
    conn.execute(
        "DELETE FROM units u WHERE u.task_id = %s AND NOT (u.repo = ANY(%s))"
        " AND NOT EXISTS (SELECT 1 FROM steps s WHERE s.unit_id = u.id)",
        (task_id, repos),
    )
    db.event(conn, "pipeline_set", task_id=task_id, kind=kind, repos=repos, pipeline=pipeline)
    return {"task_id": task_id, "kind": kind, "repos": repos, "pipeline": pipeline}


def show_config(conn: psycopg.Connection) -> dict:
    return {"settings": config.effective(conn), "file": str(config.file_path())}


def set_config(conn: psycopg.Connection, key: str, value=None, unset: bool = False) -> dict:
    """A runtime change, over config.toml, until unset; refused for an unknown key or a wrong type."""
    try:
        if unset:
            config.unset_runtime(conn, key)
        else:
            config.set_runtime(conn, key, value)
    except config.Invalid as error:
        raise Refused(str(error)) from None
    db.event(conn, "config_set", key=key, value=None if unset else value)
    return {"key": key, **config.effective(conn).get(key, {"value": None, "from": "default"})}


EDIT = "edit:"


def plan_approval_answer(text: str) -> str:
    """Approve and reject however they are typed ('Approve', 'approve.', ' APPROVE '); anything else is an
    edit and is kept as written, because the plan re-runs with it."""
    word = text.strip().strip(".!").strip().lower()
    return word if word in ("approve", "reject") else text


def post_review_answer(text: str) -> str:
    """`post`, `drop`, or `edit: <the review>`: nothing else, because the post step publishes on someone's
    PR under the developer's login, and a "yes" or "ok" read as an edited review would be posted as the
    review (and the marker would then block the real one)."""
    word = text.strip().strip(".!").strip().lower()
    if word in ("post", "drop"):
        return word
    if text.lower().startswith(EDIT) and text[len(EDIT) :].strip():
        return text
    raise Refused(
        f"post_review takes 'post', 'drop', or 'edit: ' followed by the review to post instead; got {text[:60]!r}"
    )


def claude_edits_answer(text: str) -> str:
    """`apply` or `ignore` (a few ways to say each): nothing else, because `apply` writes `.claude/` and
    commits it, and an unclear reply must not."""
    word = text.strip().strip(".!").strip().lower()
    if word in ("apply", "ok", "approve", "yes"):
        return "apply"
    if word in ("ignore", "no", "reject", "drop"):
        return "ignore"
    raise Refused(f"claude_edits takes 'apply' or 'ignore'; got {text[:60]!r}")


def take_issue_answer(text: str) -> str:
    """`take` or `leave` (a few ways to say each): nothing else, because `take` claims someone's issue on
    Linear and assigns it to the developer, and an unclear reply must not."""
    word = text.strip().strip(".!").strip().lower()
    if word in ("take", "yes", "ok", "mine"):
        return "take"
    if word in ("leave", "no", "skip", "drop"):
        return "leave"
    raise Refused(f"take_issue takes 'take' or 'leave'; got {text[:60]!r}")


def _take_issue_answered(conn: psycopg.Connection, task_id: str, would_have: dict, choice: str, who: str) -> dict:
    """`leave` stops the task and the issue is never offered again; `take` pauses it until the next claim run
    claims the issue on Linear (run at once if the claim exists). A stopped or closed task changes nothing."""
    state = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    if state in (*LEFTOVER, "done"):
        return {"task_id": task_id, "recorded": True, "continues": False}
    issue, claim_key = would_have.get("issue"), would_have.get("claim_key")
    if choice == "leave":
        store.set_state(conn, task_id, "stopped", f"left: {issue} may be someone else's")
        db.event(conn, "input_left", task_id=task_id, input="linear", ref=issue, by=who)
        return {"task_id": task_id, "recorded": True, "continues": False}
    store.set_state(conn, task_id, "paused", f"taking {issue} on Linear: the next claim run claims it")
    if claim_key and store.input_claim(conn, claim_key):
        run_claim_now(conn, claim_key, who=who)
    return {"task_id": task_id, "recorded": True, "continues": True}


APPROVALS = ("approve", "approved", "lgtm", "merged", "merge it", "ok", "yes", "done")


def pr_human_review_answer(text: str) -> str:
    """`approved` (typed `approve`, `Approved.`, `merged`, `lgtm`...) once the developer approved the PR on
    GitHub, or any other text, kept as written: what's wrong, which sends the unit back to develop with it
    (pipeline._after_gate) and pushes the fix to the same PR."""
    word = text.strip().strip(".!").strip().lower()
    return "approved" if word in APPROVALS else text


def pause(conn: psycopg.Connection, task_id: str) -> dict:
    _require(conn, task_id, ACTIVE, "pause")
    store.set_state(conn, task_id, "paused", "paused by a person")
    return {"task_id": task_id, "state": "paused", "note": "a running step finishes; nothing new starts"}


def resume(conn: psycopg.Connection, task_id: str) -> dict:
    _require(conn, task_id, ("paused",), "resume")
    store.set_state(conn, task_id, "ready", "resumed")
    return {"task_id": task_id, "state": "ready"}


def retry(conn: psycopg.Connection, task_id: str, who: str = CLI_USER) -> dict:
    """Move a failed task back to ready, to run again from the step that failed. The `task_retried` event
    fences the runs so far (pipeline.py); nothing is deleted: its worktree, branch and runs stay."""
    _require(conn, task_id, ("failed",), "retry")
    rebuilds, reasons = [], []
    for repo, worktree, branch in conn.execute(
        "SELECT repo, worktree, branch FROM units WHERE task_id = %s AND worktree IS NOT NULL"
        " AND state NOT IN ('merged', 'closed', 'stopped')",
        (task_id,),
    ).fetchall():
        if Path(worktree).exists():
            continue
        branch = branch or f"factory/{task_id}"
        if reason := workspace.missing_branch(repo, branch, worktree):
            reasons.append(reason)
        rebuilds.append({"repo": repo, "worktree": worktree, "branch": branch})
    if reasons:
        raise Refused("can't retry: " + "; ".join(reasons))
    with conn.transaction():  # a tick never sees the state change without the fence
        old, kind, skip, pipeline = conn.execute(
            "SELECT reason, kind, skip, pipeline FROM tasks WHERE id = %s", (task_id,)
        ).fetchone()
        after = conn.execute(
            "SELECT coalesce(max(id), 0) FROM steps WHERE task_id = %s", (task_id,)
        ).fetchone()[0]
        reason = f"retried by {who}"
        row = conn.execute(
            "UPDATE tasks SET state = 'ready', reason = %s, updated_at = now() WHERE id = %s AND state = 'failed'"
            " RETURNING id",
            (reason, task_id),
        ).fetchone()
        if row is None:
            now = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
            raise Refused(f"can't retry a task that is {now}")
        db.event(conn, "task_state", task_id=task_id, state="ready", reason=reason)
        db.event(conn, "task_retried", task_id=task_id, by=who, after_step=after, failed_because=old)
    reply = {
        "task_id": task_id,
        "state": "ready",
        "retried_by": who,
        "note": "reruns from the step that failed on the next tick (failed checks or a merge conflict on the last"
        " round: one more develop round instead); its worktree, branch and earlier runs stay",
    }
    if rebuilds:
        reply["rebuilds"] = rebuilds
        reply["rebuild_note"] = (
            "these worktrees are gone: the next step rebuilds each from its branch (setup runs again)"
        )
    drift = pipeline_drift(kind, skip, pipeline)
    if drift is not None:
        reply.update(drift, pipeline_note=_drift_note(task_id, kind, drift))
    return reply


def accept_checks(conn: psycopg.Connection, task_id: str, reason: str, who: str = CLI_USER) -> dict:
    """A person accepts a failed task's failed checks anyway: each unit's latest checks run that failed is
    marked accepted (who, why, when), then the task is retried, so it goes on to pr as if they passed. The
    failures stay in the run's output, and the PR lists them with the reason."""
    reason = (reason or "").strip()
    if not reason:
        raise Refused("accepting failed checks needs a reason: it goes into the PR")
    _require(conn, task_id, ("failed",), "accept checks for")
    runs = conn.execute(
        "SELECT DISTINCT ON (unit_id) id, unit_id, output FROM steps WHERE task_id = %s AND step = 'checks'"
        " AND state = 'finished' ORDER BY unit_id, id DESC",
        (task_id,),
    ).fetchall()
    failed = [(i, u, o) for i, u, o in runs if o and o.get("passed") is False and not o.get("accepted")]
    if not failed:
        raise Refused(f"{task_id} has no failed checks to accept: retry it instead")
    stamp = {"by": who, "reason": reason, "at": conn.execute("SELECT now()::text").fetchone()[0]}
    with conn.transaction():
        for step_id, unit_id, output in failed:
            conn.execute(
                "UPDATE steps SET output = output || jsonb_build_object('accepted', %s::jsonb) WHERE id = %s",
                (json.dumps(stamp), step_id),
            )
            failures = output.get("failures", [])
            db.event(
                conn, "checks_accepted", task_id=task_id, unit_id=unit_id, step_id=step_id, by=who, reason=reason,
                failures=failures,
            )
    reply = retry(conn, task_id, who)
    reply["accepted_checks"] = [{"step_id": i, "failures": o.get("failures", [])} for i, _, o in failed]
    reply["note"] = "the failed checks are accepted: it goes on to pr on the next tick, and the PR lists them"
    return reply


def pipeline_drift(kind: str | None, skip: list[str] | None, stored: list[str]) -> dict | None:
    """How a task's stored pipeline differs from today's default for its kind, or None when it doesn't.
    classify drops `plan` from bug and alert pipelines on purpose, so its absence there is no drift.
    A task narrowed with `only` looks the same as an old one (only `skip` is stored): the note says so."""
    if kind is None or kind not in DEFAULT_PIPELINES:
        return None
    default = list(pipelines.for_kind(kind, tuple(skip or ())))
    expected_gaps = {"plan"} if kind in ("bug", "alert") else set()
    missing = [s for s in default if s not in stored and s not in expected_gaps]
    extra = [s for s in stored if s not in pipelines.load().by_kind[kind]]
    if not missing and not extra:
        return None
    return {"pipeline": stored, "default_pipeline": default, "missing_steps": missing, "extra_steps": extra}


def _drift_note(task_id: str, kind: str, drift: dict) -> str:
    also = f"which also has {', '.join(drift['missing_steps'])}" if drift["missing_steps"] else "which"
    if drift["extra_steps"]:
        also += f"{' and' if drift['missing_steps'] else ''} doesn't have {', '.join(drift['extra_steps'])}"
    return (
        f"This task keeps the pipeline it was created with ({' → '.join(drift['pipeline'])}); today's default "
        f"for a {kind} task is ({' → '.join(drift['default_pipeline'])}), {also}. The retry runs the stored "
        f"pipeline. If the developer narrowed it on purpose (only), keep it: only `skip` is stored, so "
        f"set_pipeline without `only` would rebuild the full default. To use today's: pause({task_id}), "
        f"set_pipeline({task_id}, kind='{kind}'), resume({task_id})."
    )


def close(conn: psycopg.Connection, task_id: str, reason: str, who: str = CLI_USER) -> dict:
    """End a failed or paused task a person has already dealt with (its work was merged in another PR, say).
    Terminal: `failed` then only means nobody has looked at it yet. The original failure stays in the
    `task_closed` event, so `cfl learn tasks` and the record keep it; nothing is deleted but the worktrees."""
    reason = (reason or "").strip()
    if not reason:
        raise Refused("closing needs a reason: what dealt with it, e.g. merged in another PR")
    _require(conn, task_id, CLOSABLE, "close")
    if conn.execute("SELECT 1 FROM steps WHERE task_id = %s AND state = 'running'", (task_id,)).fetchone():
        raise Refused("a step is running: close it once it ends")
    with conn.transaction():
        old_state, old_reason = conn.execute("SELECT state, reason FROM tasks WHERE id = %s", (task_id,)).fetchone()
        failed_because = old_reason if old_state == "failed" else None
        if old_state != "failed":
            row = conn.execute(
                "SELECT data->>'reason' FROM events WHERE task_id = %s AND kind = 'task_state'"
                " AND data->>'state' = 'failed' ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            failed_because = row[0] if row else None
        row = conn.execute(
            "UPDATE tasks SET state = 'closed', reason = %s, updated_at = now()"
            " WHERE id = %s AND state = ANY(%s) RETURNING id",
            (reason, task_id, list(CLOSABLE)),
        ).fetchone()
        if row is None:
            now = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
            raise Refused(f"can't close a task that is {now}")
        db.event(conn, "task_state", task_id=task_id, state="closed", reason=reason)
        db.event(
            conn, "task_closed", task_id=task_id, by=who, reason=reason, was=old_state, failed_because=failed_because
        )
    workspace.remove(task_id)
    sessions.forget(conn, task_id)
    return {
        "task_id": task_id,
        "state": "closed",
        "closed_by": who,
        "reason": reason,
        "failed_because": failed_because,
        "note": "a terminal state: it never runs again; its worktrees are removed, branches, PRs and runs stay; "
        "if it syncs to Linear, the next sync comments why and moves its issue to completed",
    }


def stop(conn: psycopg.Connection, task_id: str, runner: Runner | None = None) -> dict:
    _require(conn, task_id, (*ACTIVE, "paused"), "stop")
    (runner or Runner()).stop_task(conn, task_id)
    store.set_state(conn, task_id, "stopped", "stopped by a person")
    workspace.remove(task_id)
    sessions.forget(conn, task_id)
    return {"task_id": task_id, "state": "stopped", "note": "its worktrees are removed; branches stay"}


def watch(conn: psycopg.Connection, task_id: str, lines: int = 50) -> dict:
    row = conn.execute(
        "SELECT id, step, state, log_path FROM steps WHERE task_id = %s ORDER BY (state = 'running') DESC, id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        raise Refused(f"task {task_id} has run no step yet")
    step_id, step, state, log_path = row
    return {"step_id": step_id, "step": step, "state": state, "log": _tail(log_path, lines)}


PERIODS = {
    "today": "date_trunc('day', now())",
    "7d": "now() - interval '7 days'",
    "30d": "now() - interval '30 days'",
    "all": "'-infinity'::timestamptz",
}
COST_NOTE = (
    "Notional: what each claude -p run reports it would cost at API prices. On a subscription no money is "
    "spent per run; use it to compare models and steps."
)


def costs(conn: psycopg.Connection, period: str = "today", task_id: str | None = None) -> dict:
    """Model runs' cost, tokens and count: in total, and by task, step and model."""
    if period not in PERIODS:
        raise Refused(f"period {period!r}: expected one of {sorted(PERIODS)}")
    where = f"s.started_at >= {PERIODS[period]} AND s.model IS NOT NULL"
    args: list = []
    if task_id is not None:
        where += " AND s.task_id = %s"
        args.append(task_id)
    measures = (
        "count(*) AS runs, round(coalesce(sum(s.cost_usd), 0), 4)::float AS cost_usd,"
        " round(coalesce(avg(s.cost_usd), 0), 4)::float AS avg_cost_usd,"
        " coalesce(sum(s.tokens_in), 0)::bigint AS tokens_in, coalesce(sum(s.tokens_out), 0)::bigint AS tokens_out"
    )
    cur = conn.cursor(row_factory=dict_row)

    def by(group: str, columns: str) -> list[dict]:
        return cur.execute(
            f"SELECT {columns}, {measures} FROM {MODEL_RUNS} s LEFT JOIN tasks t ON t.id = s.task_id"
            f" WHERE {where} GROUP BY {group} ORDER BY cost_usd DESC",
            args,
        ).fetchall()

    total = cur.execute(f"SELECT {measures} FROM {MODEL_RUNS} s WHERE {where}", args).fetchone()
    return {
        "period": period,
        "task_id": task_id,
        "total": total,
        "by_task": [row for row in by("s.task_id, t.title", "s.task_id, t.title") if row["task_id"]],  # not the sync's
        "by_step": by("s.step", "s.step"),
        "by_model": by("s.model", "s.model"),
        "by_step_and_model": by("s.step, s.model", "s.step, s.model"),
        "note": COST_NOTE,
    }


def claim_summary(data: dict) -> str:
    """What a claim's run did, in a few words, from its `inputs_synced` / `inputs_sync_failed` data."""
    if "error" in data:
        return f"failed: {data['error']}"
    if "added" in data:
        return f"claimed {len(data['added'])}, skipped {len(data['skipped'])}, failed {data['failed']}"
    if "linked" in data:
        return f"linked {len(data['linked'])}, ignored {len(data['ignored'])}, failed {data['failed']}"
    return "nothing"


def input_claims(conn: psycopg.Connection) -> dict:
    """Every `cfl claim` with when it last fired (its latest start), its last run's result and its next run.
    Only reads. Not `cfl.inputs`: inputs imports this module."""
    now = conn.execute("SELECT now()").fetchone()[0]
    due = {c["key"] for c in store.due_input_claims(conn)}
    claims = []
    for claim in store.input_claims(conn):
        name, selector = claim["key"], claim["selector"]
        fired = store.last_fired(conn, name, claim["minutes"])
        run = store.last_input_run(conn, name)
        asked = store.run_requests(conn, name)
        lookbacks = [r["lookback_minutes"] for r in asked if r.get("lookback_minutes")]
        fired_data = fired["data"] if fired else {}
        labels = None
        if claim["source"] in ("linear", "github"):  # the set the sync searches: its labels and the claimant's
            labels = sorted(set(filter(None, selector.split(","))) | {claim["claimant"]})
        claims.append({
            "key": name,
            "source": claim["source"],
            "selector": selector,
            "labels": labels,
            "kinds": claim.get("kinds"),
            "minutes": claim["minutes"],
            "claimant": claim["claimant"],
            "set_at": claim["set_at"].isoformat(),
            "last_fired_at": fired["at"].isoformat() if fired else None,
            "last_fired_ago": fired["ago"] if fired else None,
            "last_fired_by": fired_data.get("requested_by"),
            "last_fired_lookback": fired_data.get("lookback_minutes"),
            "next_run_in": fired["next_run_in"] if fired else None,
            "last_run_at": run["at"].isoformat() if run else None,
            "last_run_ago": int((now - run["at"]).total_seconds()) if run else None,
            "last_run": claim_summary(run["data"]) if run else None,
            "requested": bool(asked),
            "requested_lookback": max(lookbacks, default=None),
            "due": name in due,
        })
    return {"claims": claims, "factory_paused": bool(config.get("paused", conn))}


def run_claim_now(conn: psycopg.Connection, key: str, lookback_minutes: int | None = None, who: str = CLI_USER) -> dict:
    """Ask for the claim's run before its timer: the daemon starts it on its next tick (store.due_input_claims).
    Not refused while paused: the request waits and runs on resume. A second request before the run is
    harmless: the run happens once and takes the largest lookback."""
    claim = store.input_claim(conn, key)
    if claim is None:
        raise Refused(f"no {key} claim: cfl claim lists them")
    if lookback_minutes is not None:
        if claim["source"] != "slack":
            raise Refused("lookback_minutes is for a Slack claim only")
        if (
            not isinstance(lookback_minutes, int)
            or isinstance(lookback_minutes, bool)
            or not 1 <= lookback_minutes <= config.LOOKBACK_MAX
        ):
            raise Refused(
                f"lookback_minutes: expected whole minutes from 1 to {config.LOOKBACK_MAX}, got {lookback_minutes!r}"
            )
    db.event(conn, "input_claim_run_requested", key=key, by=who, lookback_minutes=lookback_minutes)
    return {
        "key": key,
        "requested": True,
        "lookback_minutes": lookback_minutes,
        "factory_paused": bool(config.get("paused", conn)),
    }


def task_id(conn: psycopg.Connection, ref: str) -> str:
    """The id of the task `ref` names: its id or its short name."""
    ref = str(ref).strip()
    row = conn.execute("SELECT id FROM tasks WHERE id = %s OR name = %s ORDER BY id = %s DESC LIMIT 1", (ref, ref, ref))
    found = row.fetchone() or conn.execute(  # a name it had before (classify renames what cfl add named)
        "SELECT task_id FROM events WHERE kind = 'task_named' AND data->>'before' = %s ORDER BY id DESC LIMIT 1", (ref,)
    ).fetchone()
    if found is None:
        raise Refused(f"no task {ref}: give its id (t-...) or its name (cfl status lists both)")
    return found[0]


# Steering a task (steer.py): notes, skipping steps, and holding it after steps. --------------------------

NOTE_STEPS = ("explore", "plan", "develop", "review")  # the steps that read notes
NO_TELL = ("done", "stopped", "closed")


def tell(
    conn: psycopg.Connection,
    ref: str,
    text: str,
    who: str = CLI_USER,
    allow: list[str] | None = None,
    limits: list[str] | None = None,
) -> dict:
    """Give a task the developer's note: the running plan, develop or review run gets it live (a Claude one, at
    its next tool call), else the next one reads it. It stays inside FACTORY.md's rules, unless the developer
    lifts some for this task: `allow` names forbidden or decision path entries exactly as the repos' FACTORY.md
    has them, and `limits` are KEY=VALUE (max_files=40, new_dependencies=true)."""
    tid = task_id(conn, ref)
    text = str(text or "").strip()
    if not text:
        raise Refused("a note can't be empty")
    _require(conn, tid, tuple(s for s in TASK_STATES if s not in NO_TELL), "tell")
    if allow or limits:
        lifted_now = _lift(conn, tid, list(allow or ()), list(limits or ()), who)
        text += "\n\n(The developer lifted for this task: " + "; ".join(steer.describe(lifted_now)) + ".)"
    note_id = conn.execute(
        "INSERT INTO notes (task_id, text, by_who) VALUES (%s, %s, %s) RETURNING id", (tid, text, who)
    ).fetchone()[0]
    db.event(conn, "note_added", task_id=tid, note=note_id, by=who)
    running = conn.execute(
        "SELECT step, model FROM steps WHERE task_id = %s AND state = 'running' AND step = ANY(%s) LIMIT 1",
        (tid, list(NOTE_STEPS)),
    ).fetchone()
    if running and agents.backend_of(running[1] or "") == "claude":
        delivery = f"the running {running[0]} gets it now, at its next tool call"
    else:
        delivery = "the next plan, develop or review run reads it"
    reply = {"task_id": tid, "note": note_id, "delivery": delivery}
    if allow or limits:
        reply["lifted"] = steer.lifted(conn, tid)
    return reply


def _lift(conn: psycopg.Connection, tid: str, allow: list[str], limits: list[str], who: str) -> dict:
    """Record the rules the developer lifts for the task; returns just these. Refuses a path no FACTORY.md of
    the task's repos has, so a lift is always a rule the developer read."""
    repos = conn.execute("SELECT repos FROM tasks WHERE id = %s", (tid,)).fetchone()[0]
    if allow and not repos:
        raise Refused("the task has no repos yet: lift a path once classify has named them")
    entries = steer.rule_entries(list(repos))
    now: dict = {"forbidden_paths": [], "decision_paths": [], "limits": {}}
    for path in allow:
        kinds = [k for k in ("forbidden_paths", "decision_paths") if path in entries[k]]
        if not kinds:
            listed = sorted(entries["forbidden_paths"] | entries["decision_paths"])
            raise Refused(f"no FACTORY.md of {', '.join(repos)} has {path!r} as a forbidden or decision path; they have: {listed}")
        for kind in kinds:
            now[kind].append(path)
    for item in limits:
        try:
            key, value = steer.parse_limit(item)
        except ValueError as error:
            raise Refused(str(error)) from None
        now["limits"][key] = value
    before = steer.lifted(conn, tid)
    merged = {
        "forbidden_paths": sorted({*before.get("forbidden_paths", ()), *now["forbidden_paths"]}),
        "decision_paths": sorted({*before.get("decision_paths", ()), *now["decision_paths"]}),
        "limits": {**before.get("limits", {}), **now["limits"]},
    }
    conn.execute("UPDATE tasks SET lifted = %s, updated_at = now() WHERE id = %s", (json.dumps(merged), tid))
    db.event(conn, "rules_lifted", task_id=tid, by=who, **now)
    return now


def skip(conn: psycopg.Connection, ref: str, steps: list[str], who: str = CLI_USER) -> dict:
    """Take steps out of a task's pipeline, even while another of its steps runs. Skipping review or checks
    keeps its PR a draft that says so."""
    tid = task_id(conn, ref)
    _require(conn, tid, (*ACTIVE, "paused", "failed"), "change")
    pipeline, skipped = _route(conn, tid)
    for step in steps:
        known_step(step)
        if conn.execute(
            "SELECT 1 FROM steps WHERE task_id = %s AND step = %s AND state = 'running'", (tid, step)
        ).fetchone():
            raise Refused(f"{step} is running: skip it once it ends, or stop it")
    pipeline = [s for s in pipeline if s not in steps]
    skipped = list(dict.fromkeys([*skipped, *steps]))
    return _set_route(conn, tid, pipeline, skipped, who, "skipped", steps)


def unskip(conn: psycopg.Connection, ref: str, steps: list[str], who: str = CLI_USER) -> dict:
    """Put skipped steps back, each where its kind's pipeline has it."""
    tid = task_id(conn, ref)
    _require(conn, tid, (*ACTIVE, "paused", "failed"), "change")
    pipeline, skipped = _route(conn, tid)
    kind = conn.execute("SELECT kind FROM tasks WHERE id = %s", (tid,)).fetchone()[0]
    order = list(pipelines.for_kind(kind)) if kind else []
    if EXPLORE not in order:
        order.insert(0, EXPLORE)  # optional, and always first
    for step in steps:
        known_step(step)
        if kind and step not in order:
            raise Refused(f"{step} isn't in a {kind} task's pipeline")
        if pipeline and step not in pipeline:
            later = order[order.index(step) + 1 :]
            at = next((i for i, s in enumerate(pipeline) if s in later), len(pipeline))
            pipeline.insert(at, step)
    skipped = [s for s in skipped if s not in steps]
    return _set_route(conn, tid, pipeline, skipped, who, "unskipped", steps)


def hold(conn: psycopg.Connection, ref: str, steps: list[str], who: str = CLI_USER) -> dict:
    """Stop the task after each run of these steps with a checkpoint decision (continue, skip <step>, or a note)."""
    tid = task_id(conn, ref)
    _require(conn, tid, (*ACTIVE, "paused", "failed"), "hold")
    if not steps:
        raise Refused("name the steps to stop after, e.g. plan develop (cfl pause stops it now)")
    for step in steps:
        known_step(step)
    held = conn.execute("SELECT stop_after FROM tasks WHERE id = %s", (tid,)).fetchone()[0]
    held = list(dict.fromkeys([*held, *steps]))
    conn.execute("UPDATE tasks SET stop_after = %s, updated_at = now() WHERE id = %s", (held, tid))
    db.event(conn, "task_held", task_id=tid, after=held, by=who)
    return {"task_id": tid, "stop_after": held}


def unhold(conn: psycopg.Connection, ref: str, steps: list[str] | None = None, who: str = CLI_USER) -> dict:
    """Stop holding the task after these steps, or after any."""
    tid = task_id(conn, ref)
    held = conn.execute("SELECT stop_after FROM tasks WHERE id = %s", (tid,)).fetchone()[0]
    held = [s for s in held if steps and s not in steps]
    conn.execute("UPDATE tasks SET stop_after = %s, updated_at = now() WHERE id = %s", (held, tid))
    db.event(conn, "task_unheld", task_id=tid, after=held, by=who)
    return {"task_id": tid, "stop_after": held}


# decisions a redo closes, as replaced by it; any other open one is answered first
REDO_CLOSES = ("checkpoint", "pr_human_review", "review_dispute", "plan_approval")


def redo(conn: psycopg.Connection, ref: str, step: str, note: str | None = None, who: str = CLI_USER) -> dict:
    """Run a step of the task again, once, with an optional note: plan and develop as their next round (a new
    plan is approved again, then develop gets a round), review and checks in theirs. What follows comes from
    the pipeline's usual loops, and the PR updates. A done task whose PR is still open (not merged or closed on
    GitHub) can be redone too: it opens again."""
    tid = task_id(conn, ref)
    reopen = _done_with_open_pr(conn, tid)
    if not reopen:
        _require(conn, tid, (*ACTIVE, "paused", "failed"), "redo a step of")
    if step not in REDO_STEPS:
        raise Refused(f"redo {' | '.join(REDO_STEPS)}; {step!r} isn't one")
    pipeline, _ = _route(conn, tid)
    if step not in pipeline:
        raise Refused(f"{step} isn't in the task's steps ({' → '.join(pipeline)}): `cfl unskip` or `cfl add-step` it")
    if running := conn.execute(
        "SELECT step FROM steps WHERE task_id = %s AND state = 'running' AND step <> 'linear' LIMIT 1", (tid,)
    ).fetchone():
        raise Refused(f"{running[0]} is running: redo once it ends, or `cfl pause` the task first")
    if not conn.execute("SELECT 1 FROM steps WHERE task_id = %s AND step = %s", (tid, step)).fetchone():
        raise Refused(f"{step} hasn't run yet: it runs when the task gets there")
    open_ = conn.execute(
        "SELECT id, kind FROM decisions WHERE task_id = %s AND answer IS NULL ORDER BY id", (tid,)
    ).fetchall()
    for decision_id, kind in open_:
        if kind not in REDO_CLOSES or (kind == "plan_approval" and step != "plan"):
            raise Refused(f"decision {decision_id} ({kind}) is open: answer it first (cfl decisions {decision_id})")
    if reopen:
        store.set_state(conn, tid, "ready", f"redo {step}: its PR is still open")
    if note:
        tell(conn, tid, note, who)
    for decision_id, kind in open_:  # replaced by the redo; a plan's: its edit, so the new plan has the note
        answer_text = (note or f"redo {step}") if kind == "plan_approval" else f"replaced: redo {step}"
        conn.execute(
            "UPDATE decisions SET answer = %s, answered_by = %s, answered_at = now() WHERE id = %s",
            (answer_text, who, decision_id),
        )
    after = conn.execute("SELECT coalesce(max(id), 0) FROM steps WHERE task_id = %s", (tid,)).fetchone()[0]
    marks = [[step, after]]
    ran = {s for (s,) in conn.execute("SELECT DISTINCT step FROM steps WHERE task_id = %s", (tid,)).fetchall()}
    replan = step == "plan" or (step == EXPLORE and "plan" in ran and "plan" in pipeline)
    if step == EXPLORE and replan:
        marks.append(["plan", after])  # new findings, a new plan (approved again), then a develop round
    if replan and "develop" in pipeline and "develop" in ran:
        marks.append(["develop", after])  # the new plan gets a new develop round, and so the rest
    if step in ("review", "checks") and conn.execute(
        "SELECT 1 FROM steps WHERE task_id = %s AND step = 'ready'", (tid,)
    ).fetchone():
        marks.append(["ready", after])  # the PR is looked at again, and a person reviews it again
    conn.execute(
        "UPDATE tasks SET redo = redo || %s::jsonb, updated_at = now() WHERE id = %s", (json.dumps(marks), tid)
    )
    state = conn.execute("SELECT state FROM tasks WHERE id = %s", (tid,)).fetchone()[0]
    if state != "paused":
        store.set_state(conn, tid, "ready", f"redo {step}")
    db.event(conn, "step_redone", task_id=tid, step=step, after=after, by=who, note=bool(note))
    then = {"explore": "new findings at a checkpoint, then a new plan if one was made", "plan": "a new plan to approve, then a new develop round", "develop": "a new develop round, then review, checks and the PR"}
    return {"task_id": tid, "redo": step, "next": then.get(step, f"{step} runs again on the same code"), "state": state}


def _done_with_open_pr(conn: psycopg.Connection, tid: str) -> bool:
    """A done task with a unit whose PR is open: its work isn't merged, so a redo may open it again."""
    return bool(
        conn.execute(
            "SELECT 1 FROM tasks t JOIN units u ON u.task_id = t.id WHERE t.id = %s AND t.state = 'done'"
            " AND u.state = 'pr' AND u.pr_url IS NOT NULL",
            (tid,),
        ).fetchone()
    )


def add_step(conn: psycopg.Connection, ref: str, step: str, after: str | None = None, who: str = CLI_USER) -> dict:
    """Add a step to the task's pipeline: after `after` (classify: first), else where its kind has it."""
    tid = task_id(conn, ref)
    _require(conn, tid, (*ACTIVE, "paused", "failed"), "change")
    known_step(step)
    pipeline, skipped = _route(conn, tid)
    if step in pipeline:
        raise Refused(f"{step} is already in the task's steps (cfl redo runs it again)")
    if after is None:
        return unskip(conn, tid, [step], who)
    if after == "classify":
        at = 0
    elif after in pipeline:
        at = pipeline.index(after) + 1
    else:
        raise Refused(f"{after} isn't in the task's steps ({' → '.join(pipeline)})")
    pipeline.insert(at, step)
    return _set_route(conn, tid, pipeline, [s for s in skipped if s != step], who, "added", [step])


def checkpoint_answer(conn: psycopg.Connection, decision_id: int, text: str, who: str) -> str:
    """A checkpoint's answer, applied: `continue`, `skip <step> ...`, or anything else as a note for the next steps."""
    task = conn.execute("SELECT task_id FROM decisions WHERE id = %s", (decision_id,)).fetchone()[0]
    words = text.split()
    if text.lower() in ("continue", "go", "go on", "ok", "yes", "y"):
        return "continue"
    if words[0].lower() == "skip" and len(words) > 1:
        skip(conn, task, [w.strip(",") for w in words[1:]], who)
        return text
    tell(conn, task, text, who)
    return f"continue, with a note: {text}"


def known_step(step: str) -> None:
    if step == "classify":
        raise Refused("classify always runs")
    if step not in (names := pipelines.step_names()):
        raise Refused(f"unknown step {step!r}; steps are {sorted(names)}")


def _route(conn: psycopg.Connection, tid: str) -> tuple[list[str], list[str]]:
    pipeline, skipped = conn.execute("SELECT pipeline, skip FROM tasks WHERE id = %s", (tid,)).fetchone()
    return list(pipeline), list(skipped)


def _set_route(conn, tid: str, pipeline: list[str], skipped: list[str], who: str, verb: str, steps) -> dict:
    conn.execute(
        "UPDATE tasks SET pipeline = %s, skip = %s, updated_at = now() WHERE id = %s", (pipeline, skipped, tid)
    )
    db.event(conn, f"steps_{verb}", task_id=tid, steps=list(steps), pipeline=pipeline, by=who)
    return {"task_id": tid, "pipeline": pipeline, "skip": skipped}


def rename(conn: psycopg.Connection, ref: str, name: str) -> dict:
    """Give a task the developer's own short name; classify never changes it after that."""
    tid = task_id(conn, ref)
    wanted = str(name).strip().lower()
    if not store.NAME.fullmatch(wanted) or len(wanted) > store.NAME_MAX or store.TASK_ID.fullmatch(wanted):
        raise Refused(f"name {name!r}: expected 1-5 lowercase words joined by hyphens, like split-rounding")
    if conn.execute("SELECT 1 FROM tasks WHERE name = %s AND id <> %s", (wanted, tid)).fetchone():
        raise Refused(f"name {wanted!r}: another task has it")
    return {"id": tid, "name": store.set_name(conn, tid, wanted, given=True)}


def _source(text: str) -> tuple[str, str | None, str | None, list[str]]:
    stripped = text.strip()
    if m := PR_URL_ONLY.fullmatch(stripped) or REVIEW_ASK.search(stripped):
        url = PR_URL.search(m.group(0))
        return "pr", url.group(0), "pr-review", [url.group(1)]
    if m := BUILD_ON.search(text):
        url = PR_URL.search(m.group(0))
        return "pr", url.group(0), None, [url.group(1)]
    if m := SLACK.search(text):
        return "alert", m.group(0), "alert", []
    if (m := LINEAR.search(text)) and (text.startswith("https://linear.app/") or text.strip() == m.group(1)):
        return "linear", m.group(1), None, []
    return "text", None, None, []


def _require(conn, task_id: str, states: tuple[str, ...], verb: str) -> None:
    row = conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()
    if row is None:
        raise Refused(f"no task {task_id}")
    if row[0] not in states:
        raise Refused(f"can't {verb} a task that is {row[0]}")


def _tail(path: str | None, lines: int) -> str:
    if not path or not Path(path).is_file():
        return ""
    with Path(path).open(errors="replace") as f:
        return "".join(deque(f, maxlen=lines))


def _jsonable(row: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}
