"""review: a separate session (Opus by default, not develop's model) reviews the unit's change, headless.

The same review as the `pr-review` skill: context first, then the diff against the brief, risk, and
the testing it needs; nothing is posted. Read-only: Read/Grep/Glob, git diff/log/show, and the repo's
one-file test command. A second round gets the first round's review and the diff since it, and must
mark every earlier finding.

Two kinds of change: the factory's own (the unit's worktree, base..HEAD), and someone's PR (a
`pr-review` task: a worktree at the PR's head). The harness sets the verdict from the findings:
`changes` only for a blocking or should-fix finding that isn't already on the base. A finding on a file
in the brief's operator_edits is the operator's, not develop's: it moves to `operator_edit_findings` and
doesn't count toward the verdict.
"""

import json
import re
import subprocess
from pathlib import Path

from cfl import agents, config, develop, factory_md, instructions, sessions, steer, workspace
from cfl.step_types import Context, Result

SEVERITIES = ("blocking", "should-fix", "nit")
ALLOWED = ("Read", "Grep", "Glob", "Bash(git diff *)", "Bash(git log *)", "Bash(git show *)")
PR_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "does_what_was_asked": {"type": "string"},
        "previous_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["fixed", "partly fixed", "not addressed", "no longer applies"],
                    },
                    "how_checked": {"type": "string"},
                },
                "required": ["id", "status", "how_checked"],
                "additionalProperties": False,
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "text": {"type": "string"},
                    "already_on_base": {"type": "boolean"},
                },
                "required": ["id", "severity", "file", "line", "text", "already_on_base"],
                "additionalProperties": False,
            },
        },
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "what_breaks": {"type": "string"},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "tested_by": {"type": "string"},
                    "needs_a_person": {"type": "string"},
                },
                "required": ["what_breaks", "severity", "tested_by", "needs_a_person"],
                "additionalProperties": False,
            },
        },
        "before_merge": {"type": "string"},
        "tests_run": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "summary",
        "does_what_was_asked",
        "previous_findings",
        "findings",
        "risks",
        "before_merge",
        "tests_run",
    ],
    "additionalProperties": False,
}


def run(ctx: Context, ask=agents.ask, log=print) -> Result:
    repo_dir, base, about = _target(ctx, log)
    head = _git(repo_dir, "rev-parse", "HEAD").strip()
    spec = _spec(repo_dir)
    text, sources = instructions.resolve("review", {_repo(ctx): repo_dir})
    previous = _previous(ctx)
    prompt, wired, notes, text = steer.wire(ctx, _prompt(about, base, head, spec, previous), SCHEMA, text)
    model = config.model_for(ctx.conn, ctx.task_id, "review")
    answer = ask(
        prompt,
        model=model,
        minimal=False,
        cwd=repo_dir,
        tools=("Read", "Grep", "Glob", "Bash"),
        allowed_tools=(*ALLOWED, *(develop.bash_rules(spec) if spec else ())),
        permission_mode="dontAsk",
        effort=str(config.for_task("effort.review", ctx.conn, ctx.task_id)),
        append_system=text,
        schema=wired,
        max_budget_usd=config.for_task("limits.run_cost_usd.review", ctx.conn, ctx.task_id),
        timeout=3600,
        log=log,
        inbox=notes,
        **sessions.keep(ctx, repo_dir, model),
    )
    out = dict(answer.structured)
    if about["kind"] == "the code factory's change":
        # findings on the operator's edits go to the operator (the PR body), not back to develop
        mine = develop.operator_paths(about["brief"])
        out["operator_edit_findings"] = [f for f in out["findings"] if factory_md.normalise(f["file"]) in mine]
        out["findings"] = [f for f in out["findings"] if factory_md.normalise(f["file"]) not in mine]
    out["verdict"] = verdict(out["findings"])
    out |= {"reviewed_sha": head, "base": base, "instructions_from": sources}
    out["denied_commands"] = list(answer.denied)
    out["session"] = sessions.of(answer, repo_dir)
    return Result(out, answer.model, answer.cost_usd, answer.tokens_in, answer.tokens_out)


def verdict(findings: list[dict]) -> str:
    """Only a real problem this change brings sends it back; nits and old problems never do."""
    sends_back = [f for f in findings if f["severity"] != "nit" and not f["already_on_base"]]
    return "changes" if sends_back else "approve"


def _target(ctx: Context, log) -> tuple[Path, str, dict]:
    kind, source, source_ref, title, body = ctx.conn.execute(
        "SELECT kind, source, source_ref, title, body FROM tasks WHERE id = %s", (ctx.task_id,)
    ).fetchone()
    if kind == "pr-review":
        match = PR_URL.search(source_ref or "") if source == "pr" else None
        if not match:
            raise RuntimeError(
                f"a pr-review task needs a GitHub PR URL as its source, got source {source!r}, source_ref {source_ref!r}"
            )
        meta = _pr_meta(match.group(1), int(match.group(2)))
        repo_dir, base = workspace.prepare_pr(
            ctx.task_id, match.group(1), int(match.group(2)), log, base_ref=meta.get("baseRefName")
        )
        return (
            repo_dir,
            base,
            {"kind": "someone's pull request", "pr": meta, "task": {"title": title, "text": body}},
        )
    repo_dir = workspace.unit_dir(ctx.conn, ctx.unit_id, log)
    spec = factory_md.load(repo_dir)
    base = _git(repo_dir, "merge-base", f"origin/{spec.base_branch}", "HEAD").strip()
    return repo_dir, base, {"kind": "the code factory's change", "brief": develop.brief(ctx)}


def _prompt(about: dict, base: str, head: str, spec, previous: dict | None) -> str:
    parts = [
        f"You are reviewing {about['kind']}. The diff: `git diff {base}..{head}`.",
        f"<about>\n{json.dumps({k: v for k, v in about.items() if k != 'kind'}, indent=1)}\n</about>",
    ]
    if about.get("brief", {}).get("operator_edits"):
        parts.append(
            "The brief's operator_edits are edits to decision-path files that the operator makes on the PR "
            "before merge, not part of this change: don't raise their absence as a finding. Put anything the "
            "operator should know about them in before_merge."
        )
    if spec:
        parts += [
            develop.bash_guide(spec, ALLOWED + tuple(develop.bash_rules(spec)), full_tests=False),
            "Run only the targeted tests for the changed code, never the full suite.",
        ]
    if previous:
        parts += [
            "This is a second round. Your previous review, to verify finding by finding:",
            f"<previous_review>\n{json.dumps(previous['review'], indent=1)}\n</previous_review>",
            f"What changed since you reviewed it: `git diff {previous['review']['reviewed_sha']}..{head}`.",
            f"<author_reply>\n{json.dumps(previous['develop_summary'])}\n</author_reply>",
        ]
    return "\n\n".join(parts)


def _previous(ctx: Context) -> dict | None:
    if ctx.round <= 1:
        return None
    rows = ctx.conn.execute(
        "SELECT step, output FROM steps WHERE task_id = %s AND unit_id IS NOT DISTINCT FROM %s"
        " AND step IN ('review', 'develop') AND state = 'finished' AND round = %s ORDER BY id",
        (ctx.task_id, ctx.unit_id, ctx.round - 1),
    ).fetchall()
    review = next((o for s, o in reversed(rows) if s == "review"), None)
    if review is None:
        return None
    reply = ctx.conn.execute(
        "SELECT output->>'summary' FROM steps WHERE task_id = %s AND unit_id IS NOT DISTINCT FROM %s"
        " AND step = 'develop' AND state = 'finished' AND round = %s ORDER BY id DESC LIMIT 1",
        (ctx.task_id, ctx.unit_id, ctx.round),
    ).fetchone()
    return {"review": review, "develop_summary": reply[0] if reply else None}


def _pr_meta(repo: str, number: int) -> dict:
    done = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "title,body,author,baseRefName,headRefName,url",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return json.loads(done.stdout) if done.returncode == 0 else {"number": number}


def _spec(repo_dir: Path):
    try:
        return factory_md.load(repo_dir)
    except factory_md.Invalid:
        return None


def _repo(ctx: Context) -> str:
    return ctx.conn.execute("SELECT repo FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()[0]


def _git(repo_dir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args], capture_output=True, text=True, check=True
    ).stdout
