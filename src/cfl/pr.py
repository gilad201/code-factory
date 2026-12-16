"""pr: merge the latest base into the unit's branch, push it and open a draft PR, under the developer's own GitHub login.

A base that conflicts opens no PR and pushes nothing: the step finishes with `conflict` and the files,
and the tick sends the unit back to develop for one more round (pipeline.py). The merge is a plain
`git merge`, never a rebase, a reset or a force-push.

Never ready, never merged: marking ready is a later step (`ready`), and merging is a person's. The body is built from what the task already holds (the task, the
plan's goal, the checks, a short form of the review, cost per step, and which FACTORY.md was used, when
it was a local override): no model call, and no second review. A unit that depends on another links its PR, and the other PR gets a link back.
"""

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

from cfl import (
    agent_step,
    agents,
    db,
    develop,
    factory_md,
    github_issues,
    projects,
    steer,
    wording,
    workspace,
)
from cfl.pipeline import DEFAULT_PIPELINES
from cfl.step_types import Context, Result

LINKS = "<!-- code-factory:links -->"
OVERRIDE_LINE = "**FACTORY.md:** a local override"

Gh = Callable[[list[str], Path], subprocess.CompletedProcess]


steps_built_in = frozenset({"classify", "linear", "recheck"}) | {s for p in DEFAULT_PIPELINES.values() for s in p}


def gh(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, check=False, timeout=120)


def run(ctx: Context, gh: Gh = gh, ask=agents.ask) -> Result:
    repo, branch, depends_on = ctx.conn.execute(
        "SELECT repo, branch, depends_on FROM units WHERE id = %s", (ctx.unit_id,)
    ).fetchone()
    repo_dir = workspace.unit_dir(ctx.conn, ctx.unit_id)
    if not projects.allows(repo, ctx.conn):
        raise RuntimeError(f"{repo} isn't in repos.allow or any project's allow list: no PR from this machine")
    spec = factory_md.load(repo_dir)
    merged = _merge_base(repo_dir, spec.base_branch, branch)
    if isinstance(merged, dict):
        db.event(
            ctx.conn,
            "merge_conflict",
            task_id=ctx.task_id,
            unit_id=ctx.unit_id,
            base=merged["base"],
            files=merged["files"],
        )
        return Result(merged)
    # the base this push holds: the recheck (recheck.py) compares against it
    base_sha = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", f"origin/{spec.base_branch}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    _push(repo_dir, branch)
    existing = gh(["pr", "view", branch, "--repo", repo, "--json", "url,state"], repo_dir)
    if existing.returncode == 0 and json.loads(existing.stdout)["state"] == "OPEN":
        url = json.loads(existing.stdout)["url"]
    else:
        title, body = title_for(ctx, ask), body_for(ctx, repo, depends_on, repo_dir=repo_dir)
        created = gh(
            [
                "pr",
                "create",
                "--draft",
                "--repo",
                repo,
                "--base",
                spec.base_branch,
                "--head",
                branch,
                "--title",
                title,
                "--body",
                body,
            ],
            repo_dir,
        )
        if created.returncode != 0:
            raise RuntimeError(f"gh pr create: {(created.stderr or created.stdout).strip()[:300]}")
        url = created.stdout.strip().splitlines()[-1]
    ctx.conn.execute("UPDATE units SET pr_url = %s, state = 'pr' WHERE id = %s", (url, ctx.unit_id))
    db.event(ctx.conn, "pr_opened", task_id=ctx.task_id, unit_id=ctx.unit_id, url=url)
    for dep_url in _dependency_prs(ctx, depends_on):
        _link_back(dep_url, url, repo_dir, gh)
    return Result(
        {
            "url": url,
            "branch": branch,
            "draft": True,
            "merged_base": merged,
            "base": spec.base_branch,
            "base_sha": base_sha,
        }
    )


def closes(ctx: Context, repo: str) -> str | None:
    """For a task from a GitHub issue: `Fixes owner/repo#N` in a PR to that repo, so merging it closes the
    issue; `Part of owner/repo#N` in a PR to another repo, which must not close it alone."""
    source, ref = ctx.conn.execute("SELECT source, source_ref FROM tasks WHERE id = %s", (ctx.task_id,)).fetchone()
    if source != "github" or not ref or not (m := github_issues.REF.fullmatch(ref)):
        return None
    return f"Fixes {ref}" if m["repo"].lower() == repo.lower() else f"Part of {ref}"


SAFETY_STEPS = ("review", "checks")  # skipping either keeps the PR a draft (ready.py) and the body says so


def skipped_safety(conn, task_id: str) -> list[str]:
    """review and checks, when the developer skipped them for the task (cfl skip)."""
    skipped = conn.execute("SELECT skip FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    return [s for s in SAFETY_STEPS if s in skipped]


def body_for(ctx: Context, repo: str, depends_on: list[str], repo_dir: Path | None = None) -> str:
    brief = develop.brief(ctx)
    task = brief["task"]
    lines = [brief["goal"], ""] if brief.get("goal") else []
    if task["text"]:
        lines += [
            "<details><summary>The task, as given</summary>",
            "",
            _quote(task["text"]),
            "",
            "</details>",
            "",
        ]
    if issue := closes(ctx, repo):
        lines += [issue, ""]
    if dep_prs := _dependency_prs(ctx, depends_on):
        lines += ["**Depends on:** " + ", ".join(dep_prs), ""]
    if repo_dir is not None and factory_md.override_dir(repo_dir) is not None:
        # never its path: the folder is under the developer's home, and the body is published
        where = f"`cfl override status {repo_dir.name}` shows where"
        lines += [f"{OVERRIDE_LINE} on the developer's machine ({where}), not this repo's docs/code-factory/FACTORY.md.", ""]
    if lifts := steer.describe(steer.lifted(ctx.conn, ctx.task_id)):
        lines += ["**Rules the developer lifted for this task:**", *[f"- {line}" for line in lifts], ""]
    if passed_over := skipped_safety(ctx.conn, ctx.task_id):
        lines += [
            f"**The developer skipped {' and '.join(passed_over)}** for this task: this PR stays a draft. "
            + "Check it as those steps would have before marking it ready.",
            "",
        ]
    if brief.get("operator_edits"):
        lines += [
            "### For the operator, before merge",
            "",
            "Edits to decision paths the factory can't make; apply them on this branch, then mark the PR ready:",
            *[f"- `{e['path']}`: {e['change']}" for e in brief["operator_edits"]],
            *[
                f"- review on `{f['file']}:{f['line']}`: {f['text']}"
                for f in (_last(ctx, "review") or {}).get("operator_edit_findings") or []
            ],
            "",
        ]
    lines += _checks(ctx) + _your_steps(ctx) + _review(ctx) + _runs(ctx)
    lines += [
        LINKS,
        "",
        f"Opened by code-factory local, task `{ctx.task_id}`. Draft until the ready step.",
        "",
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)",
    ]
    return "\n".join(lines)


def _checks(ctx: Context) -> list[str]:
    checks = _last(ctx, "checks")
    if not checks:
        return []
    marks = []
    for r in checks["results"]:
        if r["check"].startswith("before the fix: "):
            marks.append(
                f"- {'✅' if not r['ok'] else '❌'} fails without the fix: {r['check'].removeprefix('before the fix: ')}"
            )
        else:
            marks.append(f"- {'✅' if r['ok'] else '❌'} {r['check']}")
    out = ["### Checks", *marks]
    if checks["decision_paths_touched"]:
        out.append(f"- ⚠️ decision paths touched: {', '.join(checks['decision_paths_touched'])}")
    if accepted := checks.get("accepted"):
        out.append(f"- ⚠️ these checks failed and {accepted.get('by')} accepted them: {accepted.get('reason')}")
        out += [f"  - {failure}" for failure in checks.get("failures", [])]
    if manual := checks.get("manual_check"):
        out.append(
            f"- 👀 no test can cover this (FACTORY.md untested_paths): check it in the running app: {', '.join(manual)}"
        )
    return [*out, ""]


def _review(ctx: Context) -> list[str]:
    review = _last(ctx, "review")
    if not review:
        return []
    out = [f"### Review (code-factory, round {review['round']}): {review['verdict']}"]
    if review.get("previous_findings"):
        out += [f"- {p['id']}: {p['status']}" for p in review["previous_findings"]]
    for f in review["findings"]:
        if f["severity"] != "nit":
            out.append(f"- **{f['severity']}** `{f['file']}:{f['line']}`: {f['text']}")
    nits = sum(f["severity"] == "nit" for f in review["findings"])
    if nits:
        out.append(f"- {nits} nit(s), not blocking")
    out += [
        f"- risk ({r['severity']}): {r['what_breaks']}" for r in review["risks"] if r["severity"] != "nit"
    ]
    out += [f"- **Before merge:** {review['before_merge']}", ""]
    return out


def _runs(ctx: Context) -> list[str]:
    rows = ctx.conn.execute(
        "SELECT step, round, model, cost_usd::float, extract(epoch FROM finished_at - started_at)::int FROM steps"
        " WHERE task_id = %s AND (unit_id = %s OR unit_id IS NULL) AND state = 'finished' ORDER BY id",
        (ctx.task_id, ctx.unit_id),
    ).fetchall()
    if not rows:
        return []
    total = sum(r[3] or 0 for r in rows)
    out = [
        "<details><summary>Runs and cost</summary>",
        "",
        "| Step | Round | Model | Time | Cost |",
        "|---|---|---|---|---|",
    ]
    out += [
        f"| {s} | {rnd} | {m or '-'} | {secs or 0}s | {'-' if c is None else f'${c:.2f}'} |"
        for s, rnd, m, c, secs in rows
    ]
    return [*out, f"| **total** | | | | **${total:.2f}** |", "", "</details>", ""]


def title_for(ctx: Context, ask=agents.ask) -> str:
    kind, title = ctx.conn.execute("SELECT kind, title FROM tasks WHERE id = %s", (ctx.task_id,)).fetchone()
    brief = develop.brief(ctx)
    about = {"task": brief["task"]["text"] or title, "goal": brief.get("goal", "")}
    return wording.line(ctx.conn, kind, "title", about, title, ask=ask)


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.splitlines())


def _merge_base(repo_dir: Path, base: str, branch: str) -> str | dict | None:
    """Plans are predictions: merge the latest origin/<base> into the branch before it is pushed.
    None when the branch already has it; the new HEAD when the merge went through; a conflict dict
    (base, files, branch) when it didn't, with the merge aborted: develop resolves it in another round.
    Never a rebase, a reset or a force."""
    workspace.fetch(repo_dir)
    git = ["git", "-C", str(repo_dir), "-c", "core.hooksPath=/dev/null"]
    if subprocess.run([*git, "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"], check=False).returncode == 0:
        return None
    done = subprocess.run(
        [*git, "merge", "--no-ff", "--no-edit", f"origin/{base}"], capture_output=True, text=True, check=False
    )
    if done.returncode == 0:
        return subprocess.run(
            [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    unmerged = subprocess.run(
        [*git, "diff", "--name-only", "--diff-filter=U"], capture_output=True, text=True, check=False
    ).stdout.split()
    subprocess.run([*git, "merge", "--abort"], capture_output=True, check=False)
    if not unmerged:
        raise RuntimeError(f"git merge origin/{base}: {(done.stderr or done.stdout).strip()[:300]}")
    return {"conflict": True, "base": base, "files": unmerged, "branch": branch}


def _push(repo_dir: Path, branch: str) -> None:
    """A plain push: the branch only ever gains commits (the base is merged, never rebased), so a
    non-fast-forward means someone else pushed to it, and fails loudly instead of overwriting."""
    done = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "core.hooksPath=/dev/null",
            "push",
            "--quiet",
            "-u",
            "origin",
            branch,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if done.returncode != 0:
        raise RuntimeError(f"git push: {done.stderr.strip()[:300]}")


def _dependency_prs(ctx: Context, depends_on: list[str]) -> list[str]:
    if not depends_on:
        return []
    rows = ctx.conn.execute(
        "SELECT pr_url FROM units WHERE task_id = %s AND repo = ANY(%s) AND pr_url IS NOT NULL",
        (ctx.task_id, depends_on),
    ).fetchall()
    return [r[0] for r in rows]


def _link_back(dep_url: str, url: str, repo_dir: Path, gh: Gh) -> None:
    """The dependency's PR says which PR uses it (best effort: a failed edit doesn't fail this step)."""
    body = gh(["pr", "view", dep_url, "--json", "body", "-q", ".body"], repo_dir)
    if body.returncode != 0 or url in body.stdout:
        return
    edited = (
        body.stdout.replace(LINKS, f"**Used by:** {url}\n\n{LINKS}")
        if LINKS in body.stdout
        else f"{body.stdout}\n\n**Used by:** {url}"
    )
    gh(["pr", "edit", dep_url, "--body", edited], repo_dir)


def _your_steps(ctx: Context) -> list[str]:
    """The task's own steps (pipelines.yaml) and how each went in this unit's latest run of it."""
    pipeline = ctx.conn.execute("SELECT pipeline FROM tasks WHERE id = %s", (ctx.task_id,)).fetchone()[0]
    marks = []
    for step in pipeline:
        if step in steps_built_in:
            continue
        out = _last(ctx, step)
        if out is None:
            continue
        agent = "prompt" in out  # an agent step's (agent_step.py), else a command's (command_step.py)
        if out.get("skipped"):
            marks.append(f"- ⏭️ {step}: skipped ({out['skipped']})")
        elif out.get("passed"):
            marks.append(f"- ✅ {step}: {out.get('summary')}" if agent else f"- ✅ {step}: `{out.get('command')}`")
        elif agent:
            found = [f for f in out.get("findings", []) if f.get("severity") != "nit"]
            marks.append(f"- ⚠️ {step} found {len(found)} problem(s) and `on_fail: continue` let it through: {out.get('summary')}")
            marks += [f"  - {agent_step.line(f)}" for f in found[: agent_step.FAILURES_SHOWN]]
        else:
            marks.append(f"- ⚠️ {step} failed (exit {out.get('exit_code')}) and `on_fail: continue` let it through: `{out.get('command')}`")
    return ["### Your steps", *marks, ""] if marks else []


def _last(ctx: Context, step: str) -> dict | None:
    row = ctx.conn.execute(
        "SELECT output, round FROM steps WHERE task_id = %s AND unit_id = %s AND step = %s AND state = 'finished'"
        " ORDER BY id DESC LIMIT 1",
        (ctx.task_id, ctx.unit_id, step),
    ).fetchone()
    return {**row[0], "round": row[1]} if row else None
