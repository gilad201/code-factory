"""develop: Sonnet makes the unit's change in its worktree, from the brief; the harness commits it.

The brief is the approved plan's unit (or, with no plan, the task), plus on a
later round the review's findings, the failed checks and your failed `on_fail: develop` steps. Tools: read, edit, and only the repo's own
check commands in Bash (`dontAsk`: anything else is denied). Forbidden paths and the operator's are denied
to Edit and Write.

`.claude/` is edited through a staged copy, `.cfl-claude/`, because Claude Code refuses a headless
session's writes there. The harness turns the stage into a diff and removes it before anything is committed.
The diff waits for a `claude_edits` decision, and an approved one is applied by a develop run that calls no
model. Changes to settings, hooks and permission or hook frontmatter are refused before anyone is asked.

After a pr step that couldn't merge the base (a conflict), the next round starts that merge again,
uncommitted, so develop resolves the conflict in the files it edits. The harness commits the merge, and
a conflict marker left in a file aborts the merge and fails the step.

While a local FACTORY.md override is on for the repo, `docs/code-factory/**` is forbidden whatever the
override lists (`factory_md.OVERRIDE_FORBIDDEN`). A change there is restored and the step fails before
anything is committed.

The plan's edits to decision-path files that even the stage can't carry (PROTECTED, which is UNWRITABLE)
are the brief's `operator_edits`: the operator makes them on the PR. They are out of develop's files,
denied to its Edit and Write, and its questions about them go to `operator_questions`, so nothing asks
about them again.
"""

import dataclasses
import difflib
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import yaml

from cfl import agents, config, factory_md, instructions, pipelines, sessions, steer, wording, workspace
from cfl.step_types import Context, Result

BASE_TOOLS = (
    "Read",
    "Grep",
    "Glob",
    "Edit",
    "Write",
    "Bash(git status *)",
    "Bash(git diff *)",
    "Bash(git log *)",
)
# Claude Code refuses a headless dontAsk session's Edit/Write anywhere under `.claude/`, whatever
# allowedTools say, so develop edits a staged copy. A person approves its diff (a `claude_edits` decision)
# before the harness writes it.
CLAUDE_STAGE = ".cfl-claude"
# what no stage edit may change: permissions and hooks
PROTECTED = (".claude/settings*.json", ".claude/hooks/**")
UNWRITABLE = PROTECTED
# frontmatter keys that grant tools or run commands: a change to one is refused
PERMISSION_KEYS = ("hooks", "allowed-tools", "tools", "disallowedTools", "permissionMode", "mcpServers")
SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "claude_summary": {"type": "string"},
        "tests": {"type": "array", "items": {"type": "string"}},
        "outside_the_brief": {"type": "array", "items": {"type": "string"}},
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
    "required": ["summary", "claude_summary", "tests", "outside_the_brief", "questions"],
    "additionalProperties": False,
}


def run(ctx: Context, ask=agents.ask, log=print) -> Result:
    ws = workspace.for_unit(ctx.conn, ctx.unit_id, log)
    ws = dataclasses.replace(ws, spec=steer.for_task(ctx.conn, ctx.task_id, ws.spec))  # rules the developer lifted
    refuse = override_forbidden(ws.repo_dir)
    if approved := _approved_claude_edits(ctx):
        return _apply_approved(ctx, ws, *approved, refuse=refuse)
    text, sources = instructions.resolve("develop", {_repo(ctx): ws.repo_dir})
    the_brief = brief(ctx)
    if the_brief.get("merge_conflict"):
        _start_merge(ws.repo_dir, the_brief["merge_conflict"]["base"])
    stage = _stage_claude(ws)  # after the merge: a `.claude/` file in conflict is staged with its markers
    model = config.model_for(ctx.conn, ctx.task_id, "develop")
    if not agents.enforces_rules(model):
        refuse = (*refuse, *after_run_refused(ws.spec.forbidden_paths, operator_paths(the_brief)))
    prompt, wired, notes, text = steer.wire(ctx, _prompt(the_brief, ws), SCHEMA, text)
    try:
        answer = ask(
            prompt,
            model=model,
            minimal=False,
            cwd=ws.repo_dir,
            tools=("Read", "Grep", "Glob", "Edit", "Write", "Bash"),
            allowed_tools=(*BASE_TOOLS, *bash_rules(ws.spec)),
            disallowed_tools=_disallowed(ws.spec.forbidden_paths, operator_paths(the_brief)),
            permission_mode="dontAsk",
            effort=str(config.for_task("effort.develop", ctx.conn, ctx.task_id)),
            append_system=text,
            schema=wired,
            max_budget_usd=config.for_task("limits.run_cost_usd.develop", ctx.conn, ctx.task_id),
            timeout=3600,
            log=log,
            inbox=notes,
            **sessions.keep(ctx, ws.repo_dir, model),
        )
        pending, refused = _pending_claude(ws, stage, operator_paths(the_brief))
    finally:
        shutil.rmtree(stage, ignore_errors=True)  # gone before `git add -A`, whatever happened
    out = dict(answer.structured)
    out["session"] = sessions.of(answer, ws.repo_dir)
    out["claude_pending"] = pending
    out["claude_refused"] = refused
    out["claude_summary"] = out.get("claude_summary") or ""
    mine = operator_paths(the_brief)
    asked = out.get("questions") or []
    about_operator = [q for q in asked if any(p in q["question"] for p in mine)]
    out["operator_questions"] = about_operator
    out["questions"] = [q for q in asked if q not in about_operator]
    _refuse_conflict_markers(ws.repo_dir)
    out["commit"] = _commit(ws.repo_dir, lambda: _message(ctx, the_brief, out), refuse=refuse)
    out["changed"] = out["commit"] is not None
    out["instructions_from"] = sources
    out["denied_commands"] = list(answer.denied)
    return Result(out, answer.model, answer.cost_usd, answer.tokens_in, answer.tokens_out)


def after_run_refused(forbidden, operator: set[str]) -> tuple[str, ...]:
    """For a backend without per-path rules (agents.enforces_rules): what the run may have changed but the
    commit refuses, putting it back and failing the step. The forbidden and the operator's paths, and
    `.claude/` itself, which is only changed through the stage and the developer's approval."""
    globs = [factory_md.normalise(g) for g in (*forbidden, *sorted(operator))]
    return tuple(dict.fromkeys((*globs, ".claude/**")))


def _disallowed(forbidden, operator: set[str]) -> tuple[str, ...]:
    """Edit and Write rules: the forbidden and the operator's paths, the protected ones in the stage, and
    the stage form of every such path under `.claude/`, so the stage is no way round them."""
    globs = [factory_md.normalise(g) for g in (*forbidden, *sorted(operator))]
    staged = [CLAUDE_STAGE + g.removeprefix(".claude") for g in globs if g.startswith(".claude/")]
    globs += [f"{CLAUDE_STAGE}/settings*.json", f"{CLAUDE_STAGE}/hooks/**", *staged]
    return tuple(dict.fromkeys(f"{tool}({glob})" for glob in globs for tool in ("Edit", "Write")))


def _stage_claude(ws: workspace.Workspace) -> Path:
    """A copy of `.claude/` to edit, as `.cfl-claude/`, without what no edit may change (PROTECTED) and what
    the workspace stripped. It is always made, so a new file can be written. One left by a crashed run goes."""
    stage = ws.repo_dir / CLAUDE_STAGE
    shutil.rmtree(stage, ignore_errors=True)
    source = ws.repo_dir / ".claude"
    for path in sorted(source.rglob("*")) if not source.is_symlink() else []:
        rel = path.relative_to(ws.repo_dir).as_posix()
        if path.is_symlink() or not path.is_file() or factory_md.matches(rel, PROTECTED) or rel in ws.removed:
            continue
        copy = stage / path.relative_to(source)
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
    stage.mkdir(exist_ok=True)
    return stage


def _vet(ws: workspace.Workspace, rel: str, new: bytes, blocked: set[str]) -> str | None:
    """Why a change to the `.claude/` file `rel` is refused, or None."""
    if factory_md.matches(rel, PROTECTED):
        return "changes permissions or hooks"
    if factory_md.matches(rel, ws.spec.forbidden_paths) or factory_md.normalise(rel) in blocked:
        return "forbidden or the operator's"
    if rel in ws.removed:
        return "stripped from this workspace (skip-worktree)"
    target = ws.repo_dir / rel
    inside = target.resolve().is_relative_to((ws.repo_dir / ".claude").resolve())
    if target.is_symlink() or not inside or (target.exists() and not target.is_file()):
        return "not a regular file"
    try:
        new.decode()
    except UnicodeDecodeError:
        return "not text"
    if rel.endswith(".md"):
        old = target.read_bytes().decode(errors="replace") if target.is_file() else ""
        changed = _permission_frontmatter(new.decode())
        if changed is None or changed != _permission_frontmatter(old):
            return "changes permissions or hooks"
    return None


def _permission_frontmatter(text: str) -> dict | None:
    """The frontmatter keys that grant tools or run commands (all None with no frontmatter), or None when the
    frontmatter can't be read: a change that can't be read is not trusted. A BOM, CRLF or trailing spaces on
    the `---` lines don't hide it; a file that opens with `---` but never closes it can't be read."""
    data: object = {}
    lines = text.removeprefix("﻿").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[0].rstrip() == "---":
        closing = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip() == "---"), None)
        if closing is None:
            return None
        try:
            data = yaml.safe_load("\n".join(lines[1:closing]))
        except (yaml.YAMLError, ValueError):  # ValueError: a date like 2001-13-45
            return None
        data = {} if data is None else data
    if not isinstance(data, dict):
        return None
    return {key: data.get(key) for key in PERMISSION_KEYS}


def _pending_claude(ws: workspace.Workspace, stage: Path, blocked: set[str]) -> tuple[list[dict], list[dict]]:
    """What the model changed in the stage, as (pending, refused). A pending item carries the diff to show,
    the new content, and the sha256 of the file it was made against, so an apply can tell it moved. A file
    missing from the stage is never a deletion."""
    pending, refused = [], []
    for path in sorted(stage.rglob("*")):
        rel = ".claude/" + path.relative_to(stage).as_posix()
        if path.is_symlink():
            refused.append({"path": rel, "why": "not a regular file"})
            continue
        if not path.is_file():
            continue
        target = ws.repo_dir / rel
        new = path.read_bytes()
        old = target.read_bytes() if target.is_file() else None
        if old == new:
            continue
        if why := _vet(ws, rel, new, blocked):
            refused.append({"path": rel, "why": why})
            continue
        lines = list(
            difflib.unified_diff(
                (old or b"").decode(errors="replace").splitlines(keepends=True),
                new.decode().splitlines(keepends=True),
                fromfile="/dev/null" if old is None else "a/" + rel,
                tofile="b/" + rel,
            )
        )
        pending.append(
            {
                "path": rel,
                "diff": "".join(lines),
                "added": sum(line.startswith("+") for line in lines[2:]),
                "removed": sum(line.startswith("-") for line in lines[2:]),
                "content": new.decode(),
                "old_sha256": None if old is None else hashlib.sha256(old).hexdigest(),
            }
        )
    return pending, refused


def _approved_claude_edits(ctx: Context) -> tuple[int, dict] | None:
    """The develop step this run applies: the unit's latest finished one in this round whose `claude_edits`
    decision says apply, with no finished develop step since. So an approval is applied once, and a model
    run after it never applies it again. A failed apply run isn't finished: a retry applies again."""
    row = ctx.conn.execute(
        "SELECT s.id, s.output FROM steps s"
        " JOIN decisions d ON d.step_id = s.id AND d.kind = 'claude_edits' AND d.answer = 'apply'"
        " WHERE s.task_id = %s AND s.unit_id = %s AND s.step = 'develop' AND s.state = 'finished'"
        " AND s.round = %s AND s.id < %s"
        " AND NOT EXISTS (SELECT 1 FROM steps n WHERE n.task_id = s.task_id AND n.unit_id = s.unit_id"
        " AND n.step = 'develop' AND n.state = 'finished' AND n.id > s.id AND n.id < %s)"
        " ORDER BY s.id DESC LIMIT 1",
        (ctx.task_id, ctx.unit_id, ctx.round, ctx.step_id, ctx.step_id),
    ).fetchone()
    return (row[0], row[1] or {}) if row else None


def _apply_approved(ctx: Context, ws: workspace.Workspace, step_id: int, prev: dict, refuse=()) -> Result:
    """Write the approved `.claude/` diff and commit it: no model. Each file is vetted again, and refused
    when it changed since the diff was shown. A leftover change under `refuse` fails the commit."""
    blocked = operator_paths(brief(ctx))
    applied, refused = [], []
    for item in prev.get("claude_pending") or []:
        rel, new = item["path"], item["content"].encode()
        target = ws.repo_dir / rel
        why = _vet(ws, rel, new, blocked)
        current = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        if why is None and current != item["old_sha256"]:
            why = "changed since the diff was shown"
        if why:
            refused.append({"path": rel, "why": why})
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(new)
        applied.append(rel)
    commit = _commit(
        ws.repo_dir,
        f"chore: apply the approved .claude/ edits\n\ncode-factory task {ctx.task_id}, round {ctx.round}.",
        refuse=refuse,
    )
    out = {
        "summary": f"{prev.get('summary') or ''} (.claude/ edits applied after approval)",
        "tests": prev.get("tests") or [],
        "outside_the_brief": prev.get("outside_the_brief") or [],
        "questions": [],
        "operator_questions": [],
        "applied_claude_from": step_id,
        "claude_edits": sorted(applied),
        "claude_refused": refused,
        "commit": commit,
        "changed": commit is not None,
        "instructions_from": [],
        "denied_commands": [],
    }
    return Result(out, None, 0.0, 0, 0)


def operator_edits(files: list[dict], decision_paths) -> list[dict]:
    """The plan's edits to decision-path files develop can't write (UNWRITABLE): the operator's, on the PR.
    Other decision-path files stay with develop (a person is asked at plan approval), `.claude/` ones
    through its stage."""
    return [
        {"path": f["path"], "change": f["change"]}
        for f in files
        if factory_md.matches(f["path"], decision_paths) and factory_md.matches(f["path"], UNWRITABLE)
    ]


def operator_paths(the_brief: dict) -> set[str]:
    return {factory_md.normalise(e["path"]) for e in the_brief.get("operator_edits") or []}


def brief(ctx: Context) -> dict:
    """What develop follows. Item text stays data: it is quoted, never written as instructions."""
    repo = _repo(ctx)
    title, body = ctx.conn.execute("SELECT title, body FROM tasks WHERE id = %s", (ctx.task_id,)).fetchone()
    plan = ctx.conn.execute(
        "SELECT s.output FROM steps s JOIN decisions d ON d.step_id = s.id AND d.kind = 'plan_approval'"
        " WHERE s.task_id = %s AND s.step = 'plan' AND d.answer = 'approve' ORDER BY s.id DESC LIMIT 1",
        (ctx.task_id,),
    ).fetchone()
    out: dict = {"repo": repo, "task": {"title": title, "text": body}}
    if plan:
        unit = next((u for u in plan[0]["units"] if u["repo"] == repo), None)
        if unit:
            out |= {k: unit[k] for k in ("goal", "files", "acceptance", "same_elsewhere", "do_not_touch")}
            edits = unit.get("operator_edits") or []  # plans approved before operator_edits have none
            if edits:
                out["operator_edits"] = edits
                mine = operator_paths(out)
                out["files"] = [f for f in out["files"] if factory_md.normalise(f["path"]) not in mine]
    if ctx.round > 1:
        review = _last_output(ctx, "review", ctx.round - 1)
        if review and review.get("verdict") == "changes":
            mine = operator_paths(out)  # a review written before operator_edits may list them
            out["review_findings"] = [
                f
                for f in review.get("findings", [])
                if f["severity"] != "nit"
                and not f["already_on_base"]
                and factory_md.normalise(f["file"]) not in mine
            ]
        checks = _last_output(ctx, "checks", ctx.round - 1)
        if checks and not checks.get("passed", True):
            out["failed_checks"] = {
                "failures": checks["failures"],
                "results": [r for r in checks["results"] if not r["ok"]],
            }
        if failed := _failed_steps(ctx):
            out["failed_steps"] = failed
        prev_pr = _last_output(ctx, "pr", ctx.round - 1)
        if prev_pr and prev_pr.get("conflict"):
            out["merge_conflict"] = {"base": prev_pr["base"], "files": prev_pr["files"]}
        elif conflict := _recheck_conflict(ctx):
            out["merge_conflict"] = conflict
    answers = ctx.conn.execute(
        "SELECT question, answer FROM decisions WHERE task_id = %s AND unit_id = %s AND kind = 'question'"
        " AND answer IS NOT NULL ORDER BY id",
        (ctx.task_id, ctx.unit_id),
    ).fetchall()
    if answers:
        out["answers_from_the_developer"] = [{"question": q, "answer": a} for q, a in answers]
    return out



def bash_guide(spec, allowed: tuple[str, ...], full_tests: bool) -> str:
    """How develop and review may use Bash: only the allowed prefixes, one command per call, from the
    repo root. A `cd`, `&&`, `;` or `|` makes a command fail under dontAsk (measured: even with a cd
    rule), so a compound FACTORY.md command is listed split, and directories go through flags."""
    prefixes = [rule[5:-3] for rule in allowed if rule.startswith("Bash(") and rule.endswith(" *)")]
    lines = [
        "Bash: one command per call, run from the repo root, starting with one of: "
        + ", ".join(f"`{p}`" for p in prefixes)
        + ". A command with `cd`, `&&`, `;` or `|` is denied: use "
        "`git -C <dir>`, `uv run --directory <dir>` (or the tool's own flag) instead of changing directory.",
        f"One test file, as FACTORY.md says (replace {{path}}): `{spec.test_one}`. "
        + "If that is a shell snippet you can't run as one plain command, run the same test with an allowed prefix.",
    ]
    if full_tests:
        parts = [p.strip() for p in spec.checks["test"].split("&&")]
        lines.append(
            "The full tests, one command at a time: " + "; then ".join(f"`{p}`" for p in parts) + "."
        )
    return "\n".join(lines)


def bash_rules(spec) -> list[str]:
    """`Bash(<cmd> <sub> *)` for each of the repo's own check commands, so develop can run its tests.

    A command with an environment prefix (`env A=1 uv run pytest`, `A=1 uv run pytest`) gets the
    rule with that prefix as written, since that is the command develop is told to run, and the
    rule without it. A rule built from `env` alone (`Bash(env uv *)`) matches nothing.
    """
    rules = []
    commands = [
        part.strip() for command in [*spec.checks.values(), spec.test_one] for part in command.split("&&")
    ]
    for command in commands:
        words = command.split()
        at = 0
        while at < len(words) and (words[at] == "env" or re.match(r"^[A-Za-z_]\w*=", words[at])):
            at += 1
        if len(words) - at < 2:
            continue
        for prefix in {" ".join(words[: at + 2]), " ".join(words[at : at + 2])}:
            if not any(c in prefix for c in "$;|&`()<>\"'\\"):
                rules.append(f"Bash({prefix} *)")
    return sorted(set(rules))


def _prompt(the_brief: dict, ws: workspace.Workspace) -> str:
    spec = ws.spec
    parts = [
        f"<brief>\n{json.dumps(the_brief, indent=1)}\n</brief>",
        f"Acceptance convention here: {spec.acceptance}",
        bash_guide(spec, (*BASE_TOOLS, *bash_rules(spec)), full_tests=True),
        f"Forbidden paths (never edit): {', '.join(spec.forbidden_paths) or 'none'}. "
        + f"Decision paths (a person decides; avoid unless the brief's files name them): {', '.join(spec.decision_paths) or 'none'}.",
        "Files under `.claude/` can't be edited in place, because Claude Code protects that folder. Read them "
        f"there, and make every change, new files included, in `{CLAUDE_STAGE}/<path under .claude>`; e.g. "
        f"`.claude/patterns/x.md` is edited as `{CLAUDE_STAGE}/patterns/x.md`. The developer sees the diff and "
        "decides whether it is applied. Put one short line on what you changed there in `claude_summary` "
        "(empty if nothing). Changes to `.claude/settings*.json`, `.claude/hooks/`, or the "
        + "/".join(PERMISSION_KEYS)
        + " frontmatter are refused. Files can't be deleted this way.",
    ]
    if the_brief.get("operator_edits"):
        parts.append(
            "operator_edits are edits to decision-path files that the operator makes on the PR before merge. "
            "They are not yours: don't make them, don't change those files, and don't ask about them. "
            "Your edits to them are denied."
        )
    if conflict := the_brief.get("merge_conflict"):
        parts.append(
            f"The branch is mid-merge of origin/{conflict['base']}: resolve every conflict in the "
            "merge_conflict files, keeping both sides' changes, and leave no conflict markers. Run no git "
            "command that changes state: the harness commits the merge."
        )
    return "\n\n".join(parts)


def _message(ctx: Context, the_brief: dict, out: dict) -> str:
    """`<type>: <what>` (wording.py), then the round and the task in the body."""
    kind = ctx.conn.execute("SELECT kind FROM tasks WHERE id = %s", (ctx.task_id,)).fetchone()[0]
    about = {"goal": the_brief.get("goal") or the_brief["task"]["title"], "this_round": out["summary"][:2000]}
    subject = wording.line(ctx.conn, kind, "commit", about, the_brief["task"]["title"])
    return f"{subject}\n\ncode-factory task {ctx.task_id}, round {ctx.round}."


def _commit(repo_dir, message, refuse=()) -> str | None:
    """Commit what develop left, with a message made only when there is something to commit. A change
    under a `refuse` glob is restored and fails the step first (_refuse_forbidden)."""
    _refuse_forbidden(repo_dir, refuse)
    git = ["git", "-C", str(repo_dir)]
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    # a merge in progress is concluded by the commit, even when it staged nothing new
    if not _merging(repo_dir) and subprocess.run([*git, "diff", "--cached", "--quiet"], check=False).returncode == 0:
        return None
    message = message() if callable(message) else message
    subprocess.run(
        [*git, "-c", "core.hooksPath=/dev/null", "commit", "--no-verify", "-qm", message],
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def _merging(repo_dir) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _start_merge(repo_dir, base: str) -> None:
    """The pr step couldn't merge origin/<base>: start that merge again, uncommitted, so the conflicts are
    in the files develop edits. A conflict exit is expected. Already mid-merge (a re-run) is left as is."""
    if _merging(repo_dir):
        return
    workspace.fetch(repo_dir)
    done = subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "core.hooksPath=/dev/null", "merge", "--no-ff", "--no-commit", f"origin/{base}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if not _merging(repo_dir) and "Already up to date" not in done.stdout:
        raise RuntimeError(f"git merge origin/{base}: {(done.stderr or done.stdout).strip()[:300]}")


def _refuse_conflict_markers(repo_dir) -> None:
    """Mid-merge, a file still holding conflict markers is not a resolution: abort the merge and fail."""
    if not _merging(repo_dir):
        return
    git = ["git", "-C", str(repo_dir)]
    unmerged = subprocess.run(
        [*git, "diff", "--name-only", "--diff-filter=U"], capture_output=True, text=True, check=False
    ).stdout.split()
    left = [
        name
        for name in unmerged
        if (repo_dir / name).is_file()
        and any(
            line.startswith(("<<<<<<< ", ">>>>>>> "))
            for line in (repo_dir / name).read_text(errors="replace").splitlines()
        )
    ]
    if left:
        subprocess.run([*git, "merge", "--abort"], capture_output=True, check=False)
        raise RuntimeError(f"conflict markers left in {left}")


def override_forbidden(repo_dir: Path) -> tuple[str, ...]:
    """What develop may never change in the repo while a local FACTORY.md override is on for it."""
    return factory_md.OVERRIDE_FORBIDDEN if factory_md.override_dir(repo_dir) is not None else ()


def _refuse_forbidden(repo_dir: Path, globs) -> None:
    """Put back every change under the globs, as it was at HEAD, and fail: nothing is committed. Mid-merge,
    a path that equals MERGE_HEAD's came from the base being merged, not from develop, and stays."""
    if not globs:
        return
    git = ["git", "-C", str(repo_dir)]

    def out(*args) -> list[str]:
        done = subprocess.run([*git, *args], capture_output=True, text=True, check=True)
        return [p for p in done.stdout.split("\0") if p]

    changed = {*out("diff", "--name-only", "-z", "HEAD"), *out("ls-files", "--others", "--exclude-standard", "-z")}
    found = sorted(p for p in changed if factory_md.matches(p, globs))
    if found and _merging(repo_dir):
        tracked = set(out("diff", "--name-only", "-z", "HEAD"))
        found = [
            p
            for p in found
            if p not in tracked
            or subprocess.run([*git, "diff", "--quiet", "MERGE_HEAD", "--", p], capture_output=True, check=False).returncode != 0
        ]
    if not found:
        return
    subprocess.run([*git, "reset", "-q", "--", *found], capture_output=True, check=True)
    for p in found:
        in_head = subprocess.run([*git, "cat-file", "-e", f"HEAD:{p}"], capture_output=True, check=False).returncode == 0
        if in_head:
            subprocess.run([*git, "checkout", "HEAD", "--", p], capture_output=True, check=True)
        else:
            (repo_dir / p).unlink(missing_ok=True)
    raise RuntimeError(
        f"develop changed {found} under docs/code-factory/, which is forbidden while a local FACTORY.md "
        "override is on for this repo; restored, nothing committed"
    )


def _repo(ctx: Context) -> str:
    return ctx.conn.execute("SELECT repo FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()[0]


def _recheck_conflict(ctx: Context) -> dict | None:
    """The unit's latest recheck, when it found the PR conflicts with its moved base and no pr run merged the
    base since: develop resolves it in this round, as it does a pr step's conflict."""
    row = ctx.conn.execute(
        "SELECT s.output FROM steps s WHERE s.task_id = %s AND s.unit_id = %s AND s.step = 'recheck'"
        " AND s.state = 'finished' AND NOT EXISTS (SELECT 1 FROM steps p WHERE p.unit_id = s.unit_id"
        " AND p.step = 'pr' AND p.state = 'finished' AND p.id > s.id) ORDER BY s.id DESC LIMIT 1",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()
    out = row[0] if row else None
    if not out or not out.get("conflict"):
        return None
    return {"base": out.get("base") or "main", "files": out.get("files") or []}


def _failed_steps(ctx: Context) -> list[dict]:
    """The developer's own steps with `on_fail: develop` that failed last round: what each found, to fix."""
    try:
        rework = pipelines.load().rework_steps
    except pipelines.Invalid:
        return []
    found = []
    for name in sorted(rework):
        out = _last_output(ctx, name, ctx.round - 1)
        if not out or out.get("passed", True):
            continue
        keep = ("command", "exit_code", "tail") if "command" in out else ("summary", "findings")
        found.append({"step": name} | {k: out[k] for k in keep if out.get(k) not in (None, "", [])})
    return found


def _last_output(ctx: Context, step: str, rnd: int | None) -> dict | None:
    row = ctx.conn.execute(
        "SELECT output FROM steps WHERE task_id = %s AND step = %s AND state = 'finished'"
        " AND (unit_id = %s OR unit_id IS NULL) AND (%s::int IS NULL OR round = %s) ORDER BY id DESC LIMIT 1",
        (ctx.task_id, step, ctx.unit_id, rnd, rnd),
    ).fetchone()
    return row[0] if row else None
