"""ready: mark the unit's draft PR ready for a person to review and merge.

After it, the pipeline asks pr_human_review (pipeline.needs_person): the PR is a person's to approve and merge
on GitHub. When the plan left edits to decision paths for the operator (the brief's `operator_edits`), the
PR stays a draft and the same question lists the edits: the operator applies them on the PR's branch, marks
it ready and approves it.

It never merges, reviews, edits the PR or pushes: the developer merges by hand, and code-factory doesn't
push to a ready PR. A rerun after `lost` finds the PR ready already and doesn't mark it again.
"""

import json
from pathlib import Path

from cfl import config, db, develop, pr, review, workspace
from cfl.step_types import Context, Result


def run(ctx: Context, gh: pr.Gh = pr.gh, log=print) -> Result:
    repo, url = ctx.conn.execute("SELECT repo, pr_url FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()
    if not review.PR_URL.search(url or ""):
        raise RuntimeError(f"the pr step left no PR URL for {repo}")
    cwd = workspace.unit_dir(ctx.conn, ctx.unit_id, log)
    edits = develop.brief(ctx).get("operator_edits") or []

    if not config.get("pr.ready_after_review", ctx.conn):
        note = "pr.ready_after_review is off: the PR stays a draft"
        pending = {"operator_edits": edits} if edits else {}
        return Result({"skipped": True, "marked_ready": False, "pr_url": url, "note": note, **pending})

    seen = _view(gh, url, cwd, "isDraft,state,headRefOid")
    if seen["state"] == "CLOSED":
        raise RuntimeError(f"{url} is closed")
    if seen["state"] == "MERGED":
        return Result({"skipped": True, "marked_ready": False, "pr_url": url, "note": "already merged"})
    if passed_over := pr.skipped_safety(ctx.conn, ctx.task_id):
        note = f"the developer skipped {' and '.join(passed_over)}: the PR stays a draft for a person to check"
        return Result({"skipped": False, "marked_ready": False, "pr_url": url, "note": note, "skipped_steps": passed_over})
    if edits:
        note = "operator edits pending: the PR stays a draft until the operator applies them and marks it ready"
        return Result({"skipped": False, "marked_ready": False, "pr_url": url, "operator_edits": edits, "note": note})
    if seen["isDraft"]:
        done = gh(["pr", "ready", url], cwd)
        if done.returncode != 0:
            raise RuntimeError(f"gh pr ready: {(done.stderr or done.stdout).strip()[:300]}")
        db.event(ctx.conn, "pr_ready", task_id=ctx.task_id, unit_id=ctx.unit_id, url=url)
    return Result(
        {
            "skipped": False,
            "marked_ready": True,
            "pr_url": url,
            "head_sha": seen.get("headRefOid"),
            "note": "ready for a person to review and merge",
        }
    )


def _view(gh: pr.Gh, url: str, cwd: Path, fields: str) -> dict:
    done = gh(["pr", "view", url, "--json", fields], cwd)
    if done.returncode != 0:
        raise RuntimeError(f"gh pr view: {(done.stderr or done.stdout).strip()[:300]}")
    return json.loads(done.stdout)
