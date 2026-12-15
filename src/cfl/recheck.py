"""recheck: a PR whose checks passed, checked again with the base branch that moved since. Plain code, no model.

The daemon starts it (daemon.sync_rechecks, by pipeline.recheck) when origin/<base> has a commit the PR's
last checks or recheck didn't see. It merges the new base into the PR's head on a detached HEAD in the
unit's worktree and runs the repo's checks (checks.check). The branch is put back afterwards, and a
worktree with uncommitted work is refused, never reset or cleaned.

A failure or a conflict is the result, not a decision: the dashboard marks the PR (ops.pr_status) and one
comment is posted on it per base sha, so the developer sees it at merge time. A merge that passes is pushed
only to a draft whose branch is GitHub's head and that has no operator edits pending.

It never merges a PR, never force-pushes, never pushes to a ready PR, and comments at most once per base
sha: a comment is found first by the earlier recheck rows, then by its marker on the PR, and it is never
posted blind when the PR's comments can't be listed.
"""

import json
import os
import subprocess
from pathlib import Path

from cfl import checks, db, develop, factory_md, pr, review, steer, workspace
from cfl.step_types import Context, Result

MARKER = "<!-- code-factory:recheck {base_sha} -->"
FAILURES_SHOWN = 5
FAILURE_CHARS = 200


def run(ctx: Context, gh: pr.Gh = pr.gh, log=print) -> Result:
    branch, url = ctx.conn.execute("SELECT branch, pr_url FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()
    repo_dir = workspace.unit_dir(ctx.conn, ctx.unit_id, log)
    spec = steer.for_task(ctx.conn, ctx.task_id, factory_md.load(repo_dir))
    base = spec.base_branch
    view = _view(gh, url, "state,isDraft,headRefOid", repo_dir)
    if view["state"] != "OPEN":
        return Result({"skipped": True, "note": f"the PR is {view['state'].lower()}"})  # sync_merges records it

    _restore(repo_dir, branch)
    workspace.fetch(repo_dir)
    base_sha = _rev(repo_dir, f"origin/{base}")
    head = _rev(repo_dir, f"origin/{branch}")  # the PR's head on GitHub
    local = _rev(repo_dir, branch)
    out = {
        "base": base,
        "base_sha": base_sha,
        "head_sha": head,
        "draft": view["isDraft"],
        "pushed": False,
        "pr_url": url,
    }
    _git(repo_dir, "checkout", "--quiet", "--detach", head)
    try:
        merged = pr._merge_base(repo_dir, base, branch)
        if isinstance(merged, dict):
            out |= merged | {"passed": False}
        else:
            out["merged_sha"] = merged or head
            brief = develop.brief(ctx)
            done = checks.check(repo_dir, spec, [a["test"] for a in brief.get("acceptance", [])])
            out |= {k: done[k] for k in ("passed", "failures", "results", "changed_files")}
            if done["passed"] and merged:
                edits = bool(brief.get("operator_edits"))
                _push(gh, url, repo_dir, branch, out, local == head, edits)
    finally:
        _restore(repo_dir, branch)
        if out["pushed"]:
            _git(repo_dir, "merge", "--ff-only", out["merged_sha"])  # a later pr step's push stays a fast-forward

    if not out["passed"]:
        _comment(ctx, gh, repo_dir, url, out)
    db.event(
        ctx.conn,
        "pr_recheck",
        task_id=ctx.task_id,
        unit_id=ctx.unit_id,
        url=url,
        base_sha=base_sha,
        passed=out["passed"],
        conflict=bool(out.get("conflict")),
        pushed=out["pushed"],
        comment_url=out.get("comment_url"),
    )
    return Result(out)


def _push(gh: pr.Gh, url: str, repo_dir: Path, branch: str, out: dict, on_head: bool, edits: bool) -> None:
    """Push the merge (a plain push, never a force) when everything allows it, else say in out["note"] why not.
    `on_head`: the local branch is the PR's head on GitHub. The draft flag is read again right before."""
    said = f"checks pass with origin/{out['base']} merged; not pushed: "
    if not out["draft"] or not _view(gh, url, "isDraft", repo_dir)["isDraft"]:
        out["note"] = said + "the PR is ready and code-factory doesn't push to a ready PR (use Update branch on GitHub)"
    elif edits:
        out["note"] = said + "operator edits are pending on this PR: they are made on the branch first"
    elif not on_head:
        out["note"] = said + "the local branch differs from the PR's head on GitHub"
    else:
        done = _git(repo_dir, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", check=False)
        if done.returncode == 0:
            out["pushed"] = True
        else:
            out["note"] = said + f"git push: {done.stderr.strip()[:300]}"


def _restore(repo_dir: Path, branch: str) -> None:
    """Repair a recheck that was cut short: abort a merge in progress, put a clean detached HEAD back on the
    branch. A worktree with uncommitted work, or on another branch, is somebody's: it is never reset."""
    if _git(repo_dir, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0:
        _git(repo_dir, "merge", "--abort")
    clean = not _git(repo_dir, "status", "--porcelain").stdout.strip()
    if clean and not _git(repo_dir, "branch", "--show-current").stdout.strip():
        _git(repo_dir, "checkout", "--quiet", branch)
    if not clean or _git(repo_dir, "branch", "--show-current").stdout.strip() != branch:
        raise RuntimeError(f"the unit's worktree has uncommitted changes or isn't on {branch}: not rechecked")


def comment_body(out: dict, task_id: str) -> str:
    """The PR comment for a failed or conflicting recheck. Nothing in it can mention anyone: an @ is
    broken with a zero-width space, so it never notifies a person or wakes a bot."""
    base, sha = _safe(out.get("base") or "the base"), out["base_sha"]
    moved = f"{base} moved to `{sha[:7]}`: "
    if out.get("conflict"):
        files = ", ".join(f"`{_safe(f)}`" for f in out.get("files", []))
        lines = [f"{moved}merging it into this branch conflicts in {files}; don't merge this PR as is."]
    else:
        lines = [f"{moved}this PR's checks now fail with it merged; don't merge this PR as is.", ""]
        shown = out.get("failures", [])[:FAILURES_SHOWN]
        lines += [f"- {_safe(' '.join(f.split())[:FAILURE_CHARS])}" for f in shown]
    lines += [
        "",
        f"_Posted by code-factory local, task `{task_id}`. It checks again when {base} moves._",
        MARKER.format(base_sha=sha),
    ]
    return "\n".join(lines)


def _comment(ctx: Context, gh: pr.Gh, repo_dir: Path, url: str, out: dict) -> None:
    """One comment per base sha; adds comment_url / comment_already, or comment_error. Never raises."""
    marker = MARKER.format(base_sha=out["base_sha"])
    try:
        earlier = ctx.conn.execute(
            "SELECT output->>'comment_url' FROM steps WHERE unit_id = %s AND step = 'recheck' AND state = 'finished'"
            " AND output->>'base_sha' = %s AND output->>'comment_url' IS NOT NULL ORDER BY id DESC LIMIT 1",
            (ctx.unit_id, out["base_sha"]),
        ).fetchone()
        if earlier:
            out |= {"comment_url": earlier[0], "comment_already": True}
            return
        found = review.PR_URL.search(url)
        if found is None:
            out["comment_error"] = f"no PR number in {url}"
            return
        listed = gh(
            [
                "api",
                f"repos/{found.group(1)}/issues/{found.group(2)}/comments",
                "--paginate",
                "--jq",
                f'.[] | select((.body // "") | contains("{marker}")) | .html_url',
            ],
            repo_dir,
        )
        if listed.returncode != 0:  # never post blind: a second comment is worse than none
            out["comment_error"] = (listed.stderr or listed.stdout).strip()[:300]
            return
        if existing := listed.stdout.strip().splitlines()[:1]:
            out |= {"comment_url": existing[0], "comment_already": True}
            return
        posted = gh(["pr", "comment", url, "--body", comment_body(out, ctx.task_id)], repo_dir)
        if posted.returncode != 0:
            out["comment_error"] = (posted.stderr or posted.stdout).strip()[:300]
            return
        out |= {"comment_url": posted.stdout.strip().splitlines()[-1], "comment_already": False}
    except (OSError, subprocess.SubprocessError, IndexError) as error:
        out["comment_error"] = str(error)[:300]


def _safe(text: str) -> str:
    return text.replace("@", "@\u200b")


def _view(gh: pr.Gh, url: str, fields: str, repo_dir: Path) -> dict:
    done = gh(["pr", "view", url, "--json", fields], repo_dir)
    if done.returncode != 0:
        raise RuntimeError(f"gh pr view: {(done.stderr or done.stdout).strip()[:300]}")
    return json.loads(done.stdout)


def _rev(repo_dir: Path, ref: str) -> str:
    return _git(repo_dir, "rev-parse", ref).stdout.strip()


def _git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if check and done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {(done.stderr or done.stdout).strip()[:300]}")
    return done
