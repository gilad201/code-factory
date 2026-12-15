"""plan: a read-only Opus run over every repo the task may touch; its output is the brief develop follows.

The plan is shown to the developer as a plan_approval decision (the tick asks after this step).
An edit answer re-runs the plan with the edit and the previous plan; approve lets the units start.
Units follow the plan: one per repo it changes, with depends_on. The output's `claims` (repo -> the files
its unit lists, without shared docs) is what the tick holds the plan to when tasks share a repo (claims.py).
Each unit's `operator_edits` (the harness's, never the model's) are its edits to decision-path files develop
can't write (develop.UNWRITABLE: settings*.json and hooks under `.claude/`): the plan shows them for the
operator to make on the PR. Other `.claude/` files go through develop's stage and the `claude_edits` decision.
"""

import json

from cfl import (
    agents,
    claims,
    config,
    develop,
    explore,
    factory_md,
    instructions,
    paths,
    projects,
    steer,
    workspace,
)
from cfl.step_types import Context, Result

TOOLS = ("Read", "Grep", "Glob")
UNIT = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "goal": {"type": "string"},
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "change": {"type": "string"}},
                "required": ["path", "change"],
                "additionalProperties": False,
            },
        },
        "acceptance": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"test": {"type": "string"}, "fails_today_because": {"type": "string"}},
                "required": ["test", "fails_today_because"],
                "additionalProperties": False,
            },
        },
        "same_elsewhere": {"type": "string"},
        "do_not_touch": {"type": "array", "items": {"type": "string"}},
        "depends_on": {"type": "array", "items": {"type": "string"}},
        "why_order": {"type": "string"},
        "touches_decision_paths": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "repo",
        "goal",
        "files",
        "acceptance",
        "same_elsewhere",
        "do_not_touch",
        "depends_on",
        "why_order",
        "touches_decision_paths",
    ],
    "additionalProperties": False,
}


def schema(repos: list[str]) -> dict:
    unit = json.loads(json.dumps(UNIT))
    unit["properties"]["repo"]["enum"] = repos
    unit["properties"]["depends_on"]["items"]["enum"] = repos
    return {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "units": {"type": "array", "items": unit, "minItems": 1},
            "questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"question": {"type": "string"}, "suggested_answer": {"type": "string"}},
                    "required": ["question", "suggested_answer"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["summary", "units", "questions"],
        "additionalProperties": False,
    }


def run(ctx: Context, ask=agents.ask, log=print) -> Result:
    title, body, kind, repos = ctx.conn.execute(
        "SELECT title, body, kind, repos FROM tasks WHERE id = %s", (ctx.task_id,)
    ).fetchone()
    readable = sorted(set(repos) | _context_repos(repos))
    root, read_at = workspace.prepare_readonly(ctx.task_id, readable, log)
    dirs = {repo: root / repo.split("/", 1)[1] for repo in readable}
    text, sources = instructions.resolve("plan", {r: dirs[r] for r in repos})
    prompt, wired, notes, text = steer.wire(
        ctx,
        _prompt(ctx, title, body, kind, repos, readable, read_at),
        schema(sorted(set(_project_repos(ctx)) | set(readable))),
        text,
    )
    answer = ask(
        prompt,
        model=config.model_for(ctx.conn, ctx.task_id, "plan"),
        minimal=False,
        cwd=root,
        tools=TOOLS,
        permission_mode="plan",
        effort=str(config.for_task("effort.plan", ctx.conn, ctx.task_id)),
        append_system=text,
        schema=wired,
        max_budget_usd=config.for_task("limits.run_cost_usd.plan", ctx.conn, ctx.task_id),
        timeout=1800,
        log=log,
        inbox=notes,
        keep_session=True,
    )
    plan = answer.structured
    _sync_units(ctx, plan["units"])
    specs = {repo: steer.for_task(ctx.conn, ctx.task_id, spec) for repo, spec in _specs(plan["units"], dirs).items()}
    plan["claims"] = claims.for_units(
        plan["units"],
        {repo: spec.shared_paths if spec else [] for repo, spec in specs.items()},
        lambda repo, path: repo in dirs and (dirs[repo] / path).exists(),
    )
    for unit in plan["units"]:
        spec = specs[unit["repo"]]
        unit["operator_edits"] = develop.operator_edits(unit["files"], spec.decision_paths) if spec else []
    plan["no_factory_md"] = [u["repo"] for u in plan["units"] if not _has_factory_md(u["repo"], dirs)]
    plan["instructions_from"] = sources
    plan["read_at"] = read_at
    plan["denied_commands"] = list(answer.denied)
    plan["session"] = {"id": answer.session_id, "cwd": str(root)} if answer.session_id else None
    plan["markdown"] = markdown(plan)
    return Result(plan, answer.model, answer.cost_usd, answer.tokens_in, answer.tokens_out)


def markdown(plan: dict) -> str:
    """The plan as the developer reads it in decisions()."""
    lines = [f"**{plan['summary']}**", ""]
    for unit in plan["units"]:
        after = f" (after {', '.join(unit['depends_on'])})" if unit["depends_on"] else ""
        lines += [f"### {unit['repo']}{after}", unit["goal"]]
        lines += [f"- `{f['path']}`: {f['change']}" for f in unit["files"]]
        lines += [
            f"- test `{a['test']}`: fails today because {a['fails_today_because']}"
            for a in unit["acceptance"]
        ]
        if unit.get("operator_edits"):
            lines.append(
                "- for the operator, on the PR before merge (decision paths develop can't write;"
                " the factory won't edit them):"
            )
            lines += [f"  - `{e['path']}`: {e['change']}" for e in unit["operator_edits"]]
        if unit["touches_decision_paths"]:
            lines.append(f"- needs a person: {', '.join(unit['touches_decision_paths'])}")
        lines.append("")
    if plan["questions"]:
        lines.append("**Questions**")
        lines += [f"- {q['question']} (suggested: {q['suggested_answer']})" for q in plan["questions"]]
    if plan.get("no_factory_md"):
        lines.append(f"\nNo FACTORY.md, so no PR from the factory: {', '.join(plan['no_factory_md'])}")
    if plan.get("read_at"):
        read = ", ".join(f"{repo} {v['ref']}@{v['commit'][:12]}" for repo, v in sorted(plan["read_at"].items()))
        lines.append(f"\nRead at: {read}")
    return "\n".join(lines)


def _prompt(
    ctx: Context,
    title: str,
    body: str,
    kind: str,
    repos: list[str],
    readable: list[str],
    read_at: dict[str, dict[str, str]],
) -> str:
    folders = ", ".join(r.split("/", 1)[1] for r in readable)
    read = ", ".join(f"{r.split('/', 1)[1]} at {read_at[r]['ref']} {read_at[r]['commit']}" for r in readable)
    parts = [
        f"Task kind: {kind}. Repos to change, as classified: {', '.join(repos)}. "
        + f"Readable here (folders in your working directory): {folders}."
        + f" Each folder was fetched and moved just before this run: {read}.",
        f"<task>\n{json.dumps({'title': title, 'text': body})}\n</task>",
    ]
    if (found := explore.for_plan(ctx.conn, ctx.task_id)) is not None:
        parts.append(
            "An explore run read the code before you, and the developer has seen what it found. Build on it,"
            " check what you rely on, and where the developer's notes differ from it, the notes win:\n"
            f"<explore>\n{json.dumps(found)}\n</explore>"
        )
    if ctx.round > 1:
        previous, edit = ctx.conn.execute(
            "SELECT s.output, d.answer FROM steps s JOIN decisions d ON d.step_id = s.id AND d.kind = 'plan_approval'"
            " WHERE s.task_id = %s AND s.step = 'plan' AND s.round = %s ORDER BY s.id DESC LIMIT 1",
            (ctx.task_id, ctx.round - 1),
        ).fetchone()
        previous = {k: v for k, v in previous.items() if k != "markdown"}
        parts += [
            f"<previous_plan>\n{json.dumps(previous)}\n</previous_plan>",
            "The developer asked for this change to the previous plan; write the new plan with it:\n"
            + f"<developer_edit>\n{json.dumps(edit)}\n</developer_edit>",
        ]
    return "\n\n".join(parts)


def _has_factory_md(repo: str, dirs: dict) -> bool:
    try:
        if repo in dirs:
            return factory_md.load(dirs[repo]) is not None
        checkout = paths.known_repos().get(repo)
        return checkout is not None and factory_md.load_published(checkout, fetch=False) is not None
    except factory_md.Invalid:
        return False


def _specs(units: list[dict], dirs: dict) -> dict[str, factory_md.FactoryMd | None]:
    """Each planned repo's FACTORY.md: its shared_paths never count as overlap between tasks, and its
    decision_paths decide the operator's edits. None for a repo with no (or an invalid) FACTORY.md."""
    out: dict[str, factory_md.FactoryMd | None] = {}
    for repo in {u["repo"] for u in units}:
        try:
            if repo in dirs:
                spec = factory_md.load(dirs[repo])
            else:
                checkout = paths.known_repos().get(repo)
                spec = factory_md.load_published(checkout, fetch=False) if checkout else None
        except factory_md.Invalid:
            spec = None
        out[repo] = spec
    return out


def _context_repos(repos: list[str]) -> set[str]:
    known = paths.known_repos()
    out: set[str] = set()
    for repo in repos:
        if repo in known:
            try:
                spec = factory_md.load_published(known[repo], fetch=False)
            except factory_md.Invalid:
                continue
            out |= set(spec.context_repos) if spec else set()
    return out


def _sync_units(ctx: Context, units: list[dict]) -> None:
    planned = [u["repo"] for u in units]
    for unit in units:
        ctx.conn.execute(
            "INSERT INTO units (task_id, repo, depends_on) VALUES (%s, %s, %s)"
            " ON CONFLICT (task_id, repo) DO UPDATE SET depends_on = EXCLUDED.depends_on",
            (ctx.task_id, unit["repo"], unit["depends_on"]),
        )
    ctx.conn.execute(
        "DELETE FROM units u WHERE u.task_id = %s AND NOT (u.repo = ANY(%s))"
        " AND NOT EXISTS (SELECT 1 FROM steps s WHERE s.unit_id = u.id)",
        (ctx.task_id, planned),
    )
    ctx.conn.execute("UPDATE tasks SET repos = %s, updated_at = now() WHERE id = %s", (planned, ctx.task_id))


def _project_repos(ctx: Context) -> dict:
    """The repos a plan may name: its task's project's, else every project's."""
    project = projects.of_task(ctx.conn, ctx.task_id)
    return project.known_repos() if project else paths.known_repos()
