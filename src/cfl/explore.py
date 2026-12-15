"""explore: an optional read-only run before plan (`cfl add --explore`, or `cfl add-step ID explore`).

It reads the repos the task may touch and says where the code is, what matters, the options and the
questions only the developer can answer. Its Claude session is kept, so `cfl attach ID explore` continues
it with the developer, and `cfl ask` can ask it more. The pipeline stops after it with a checkpoint: go on
to plan, add a note, or attach first. Plan reads its findings.
"""

import json

from cfl import agents, config, instructions, steer, workspace
from cfl.step_types import Context, Result

TOOLS = ("Read", "Grep", "Glob")
SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "where": {"type": "array", "items": {"type": "string"}},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"finding": {"type": "string"}, "where": {"type": "string"}},
                "required": ["finding", "where"],
                "additionalProperties": False,
            },
        },
        "options": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "option": {"type": "string"},
                    "tradeoffs": {"type": "string"},
                    "recommended": {"type": "boolean"},
                },
                "required": ["option", "tradeoffs", "recommended"],
                "additionalProperties": False,
            },
        },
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
    "required": ["summary", "where", "findings", "options", "questions"],
    "additionalProperties": False,
}


def run(ctx: Context, ask=agents.ask, log=print) -> Result:
    title, body, kind, repos = ctx.conn.execute(
        "SELECT title, body, kind, repos FROM tasks WHERE id = %s", (ctx.task_id,)
    ).fetchone()
    root, read_at = workspace.prepare_readonly(ctx.task_id, sorted(repos), log)
    dirs = {repo: root / repo.split("/", 1)[1] for repo in repos}
    text, sources = instructions.resolve("explore", dirs)
    read = ", ".join(f"{r.split('/', 1)[1]} at {v['ref']} {v['commit']}" for r, v in sorted(read_at.items()))
    prompt = (
        f"Task kind: {kind}. Repos, as classified: {', '.join(repos)} (folders in your working directory, read"
        f" at: {read}).\n\n<task>\n{json.dumps({'title': title, 'text': body})}\n</task>"
    )
    prompt, wired, notes, text = steer.wire(ctx, prompt, SCHEMA, text)
    answer = ask(
        prompt,
        model=config.model_for(ctx.conn, ctx.task_id, "explore"),
        minimal=False,
        cwd=root,
        tools=TOOLS,
        permission_mode="plan",
        effort=str(config.for_task("effort.explore", ctx.conn, ctx.task_id)),
        append_system=text,
        schema=wired,
        max_budget_usd=config.for_task("limits.run_cost_usd.explore", ctx.conn, ctx.task_id),
        timeout=1800,
        log=log,
        inbox=notes,
        keep_session=True,
    )
    found = answer.structured
    found["instructions_from"] = sources
    found["read_at"] = read_at
    found["session"] = {"id": answer.session_id, "cwd": str(root)} if answer.session_id else None
    found["markdown"] = markdown(found)
    return Result(found, answer.model, answer.cost_usd, answer.tokens_in, answer.tokens_out)


def markdown(found: dict) -> str:
    """What explore found, as the developer reads it at the checkpoint (`cfl decisions N`)."""
    lines = [f"**{found['summary']}**", ""]
    if found["where"]:
        lines += ["**Where**", *(f"- {w}" for w in found["where"]), ""]
    if found["findings"]:
        lines += ["**Findings**", *(f"- {f['finding']} ({f['where']})" for f in found["findings"]), ""]
    if found["options"]:
        lines.append("**Options**")
        lines += [
            f"- {o['option']}{' (recommended)' if o['recommended'] else ''}: {o['tradeoffs']}" for o in found["options"]
        ]
        lines.append("")
    if found["questions"]:
        lines += ["**Questions**", *(f"- {q['question']} (suggested: {q['suggested_answer']})" for q in found["questions"])]
    return "\n".join(lines).rstrip()


def for_plan(conn, task_id: str) -> dict | None:
    """The latest explore's findings, for the plan's prompt (without its own bookkeeping)."""
    row = conn.execute(
        "SELECT output FROM steps WHERE task_id = %s AND step = 'explore' AND state = 'finished'"
        " ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    keep = ("summary", "where", "findings", "options", "questions", "developer_notes")
    return {k: row[0][k] for k in keep if k in row[0]}
