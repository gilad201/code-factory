"""Your own agent step (pipelines.yaml `prompt:`): a model with your prompt looks at the unit's change, read-only.

It runs where your command steps do: per repo, in the unit's worktree, after develop and before pr, again each
develop round, and only in the step's `repos` when it names some. The model is the step's `model`, else the
task's review model, on any backend (agents.ask). It gets your prompt file as its instructions and the change
(`git diff base..HEAD`, the task and develop's brief) to look at, with the review step's read-only tools: it
can read and search the worktree and run git diff, log and show, nothing that writes. On Codex that is its
read-only sandbox.

It answers with a summary and findings, each with a severity. As in review, the harness decides: a blocking
or should-fix finding fails the step, a nit doesn't. A failed step fails the task (retry it), unless the
step says `on_fail: continue`: then it finishes with passed false and the PR lists the findings; or `on_fail:
develop`: develop gets another round to fix them (pipeline._your_step_loop).
"""

import json
from pathlib import Path

from cfl import agents, config, develop, factory_md, pipelines, review, sessions, steer, workspace
from cfl.step_types import Context, Result

SEVERITIES = review.SEVERITIES
SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "text": {"type": "string"},
                },
                "required": ["severity", "file", "line", "text"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "findings"],
    "additionalProperties": False,
}
FAILURES_SHOWN = 10


def run(ctx: Context, name: str, ask=agents.ask, log=print) -> Result:
    step = pipelines.load().steps.get(name)
    if step is None or not step.agent:
        raise RuntimeError(f"the {name} agent step isn't in {pipelines.path()} any more")
    repo = ctx.conn.execute("SELECT repo FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()[0]
    model = step.model or config.model_for(ctx.conn, ctx.task_id, "review")
    out = {"step": name, "prompt": str(step.prompt), "on_fail": step.on_fail}
    if step.repos and repo not in step.repos:
        return Result(out | {"skipped": f"{repo} isn't in its repos", "passed": True})
    repo_dir = workspace.unit_dir(ctx.conn, ctx.unit_id, log)
    spec = _spec(repo_dir)
    base = review._git(repo_dir, "merge-base", f"origin/{spec.base_branch if spec else 'main'}", "HEAD").strip()
    head = review._git(repo_dir, "rev-parse", "HEAD").strip()
    prompt, wired, notes, system = steer.wire(ctx, _prompt(ctx, base, head), SCHEMA, step.prompt.read_text())
    log(f"{name}: {model}, {step.prompt}")
    answer = ask(
        prompt,
        model=model,
        minimal=False,
        cwd=repo_dir,
        tools=("Read", "Grep", "Glob", "Bash"),
        allowed_tools=review.ALLOWED,
        permission_mode="dontAsk",
        append_system=system,
        schema=wired,
        max_budget_usd=config.for_task("limits.run_cost_usd.review", ctx.conn, ctx.task_id),
        timeout=step.timeout,
        log=log,
        inbox=notes,
        **sessions.keep(ctx, repo_dir, model),
    )
    found = dict(answer.structured)
    blocking = [f for f in found["findings"] if f["severity"] != "nit"]
    out |= found | {"model": answer.model, "reviewed_sha": head, "passed": not blocking, "denied_commands": list(answer.denied)}
    out["session"] = sessions.of(answer, repo_dir)
    if blocking and step.on_fail == "fail":
        shown = "\n".join(f"- {line(f)}" for f in blocking[:FAILURES_SHOWN])
        raise RuntimeError(f"{name} found {len(blocking)} problem(s): {found['summary']}\n{shown}")
    return Result(out, answer.model, answer.cost_usd, answer.tokens_in, answer.tokens_out)


def line(finding: dict) -> str:
    return f"{finding['severity']}: {finding['file']}:{finding['line']}: {finding['text']}"


def _prompt(ctx: Context, base: str, head: str) -> str:
    title, body = ctx.conn.execute("SELECT title, body FROM tasks WHERE id = %s", (ctx.task_id,)).fetchone()
    about = {"task": {"title": title, "text": body}, "brief": develop.brief(ctx)}
    look = (
        f"Look at the change on this branch, as your instructions say: `git diff {base}..{head}`."
        " You can read and search the worktree and run git diff, log and show. Change nothing."
    )
    answer = (
        "Answer with a short summary and your findings, each with a severity: blocking or should-fix for a"
        " problem this change brings that must be fixed before merge, nit for the rest. No findings is a pass."
    )
    return "\n\n".join([look, f"<about>\n{json.dumps(about, indent=1)}\n</about>", answer])


def _spec(repo_dir: Path):
    try:
        return factory_md.load(repo_dir)
    except factory_md.Invalid:
        return None
