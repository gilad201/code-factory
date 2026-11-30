"""post: the review step's output, posted on someone's PR as one COMMENT review under the developer's gh login.

Never APPROVE or REQUEST_CHANGES (the event is a constant nothing overrides), never a second review
(a review of ours carrying this task's marker is found first), and never a model call. Inline comments
go on diff lines; a comment GitHub can't anchor, or one that isn't on the diff, goes in the summary.
"""

import json
import re
import subprocess
from pathlib import Path

from cfl import db, pr, workspace
from cfl.review import PR_URL
from cfl.step_types import Context, Result

EVENT = "COMMENT"
MARKER = "<!-- code-factory:review {task_id} -->"
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


EDIT = "edit:"


def run(ctx: Context, gh: pr.Gh = pr.gh) -> Result:
    source, source_ref = ctx.conn.execute(
        "SELECT source, source_ref FROM tasks WHERE id = %s", (ctx.task_id,)
    ).fetchone()
    match = PR_URL.search(source_ref or "")
    if source != "pr" or not match:
        raise RuntimeError(f"post needs a pr-review task with a PR URL, got {source!r} {source_ref!r}")
    repo, number = match.group(1), int(match.group(2))
    review_id, output = _review(ctx)
    answer = _answer(ctx, review_id)
    if answer is not None and _option(answer) == "drop":
        # The pipeline skips the post only for exactly 'drop'; 'Drop.' still means nothing is posted.
        return Result({"posted": False, "dropped": True, "event": EVENT})
    edited = answer is not None

    root = workspace.task_dir(ctx.task_id)
    root.mkdir(parents=True, exist_ok=True)  # gh runs here when the worktree is gone
    worktree = root / repo.split("/", 1)[1]
    cwd = worktree if worktree.exists() else root
    me = _login(gh, cwd)
    reviews = f"repos/{repo}/pulls/{number}/reviews"

    if posted := _already_posted(gh, reviews, me, ctx.task_id, cwd):
        return Result({"url": posted, "already_posted": True, "login": me, "event": EVENT})

    inline, rest, diff_error = [], list(output["findings"]), None
    if not edited:
        diff, diff_error = _diff(worktree, output)
        inline, rest = split(output["findings"], anchorable(diff))
    payload = {
        "commit_id": output["reviewed_sha"],
        "body": edited_body(answer, output, ctx.task_id, me)
        if edited
        else summary_body(output, rest, ctx.task_id, me),
        "event": EVENT,
    }
    if inline:
        payload["comments"] = [
            {"path": f["file"], "line": f["line"], "side": "RIGHT", "body": inline_body(f)} for f in inline
        ]
    path = root / f"post-{ctx.step_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)

    retried = False
    done = _post(gh, reviews, payload, path, cwd)
    if done.returncode != 0 and _rejected(done):
        # GitHub rejects the whole review on one bad anchor, or on a commit_id that is no longer the
        # head (force-pushed while the task waited at the gate): nothing was posted. Once more, with
        # no commit_id and no inline comments; an edited body stays the person's text.
        retried = True
        rest, inline = [*inline, *rest], []
        body = (
            edited_body(answer, output, ctx.task_id, me)
            if edited
            else summary_body(output, rest, ctx.task_id, me)
        )
        payload = {"body": body, "event": EVENT}
        done = _post(gh, reviews, payload, path, cwd)
    if done.returncode != 0:
        raise RuntimeError(f"gh api reviews: {(done.stderr or done.stdout)[:300]}")

    posted = json.loads(done.stdout)
    db.event(ctx.conn, "review_posted", task_id=ctx.task_id, step_id=ctx.step_id, url=posted["html_url"])
    return Result({
        "url": posted["html_url"],
        "review_id": posted["id"],
        "login": me,
        "event": EVENT,
        "inline": len(inline),
        "in_summary": 0 if edited else len(rest),  # an edited body is the person's text only
        "retried_without_inline": retried,
        "reviewed_sha": output["reviewed_sha"],
        "edited": edited,
        "already_posted": False,
        "anchor_diff_error": diff_error,  # set: every finding went to the summary because the diff failed
    })


def anchorable(diff: str) -> dict[str, set[int]]:
    """Every line of the new side that sits inside a hunk (context and added lines), by file."""
    anchors: dict[str, set[int]] = {}
    current: str | None = None
    old_left = new_left = new_no = 0
    for line in diff.splitlines():
        if old_left > 0 or new_left > 0:  # inside a hunk: its header says how many lines it has
            if line.startswith("+"):
                new_left -= 1
                anchors[current].add(new_no)
                new_no += 1
            elif line.startswith("-"):
                old_left -= 1
            elif not line.startswith("\\"):  # context (git prints an empty context line as " ")
                old_left -= 1
                new_left -= 1
                anchors[current].add(new_no)
                new_no += 1
        elif line.startswith("+++ "):
            name = line[4:].split("\t")[0]
            if len(name) > 1 and name[0] == name[-1] == '"':  # git C-quotes a path with special characters
                name = (
                    name[1:-1]
                    .encode("latin-1", "backslashreplace")
                    .decode("unicode_escape")
                    .encode("latin-1")
                    .decode("utf-8")
                )
            current = name.removeprefix("b/") if name != "/dev/null" else None
            if current is not None:
                anchors.setdefault(current, set())
        elif current is not None and (hunk := HUNK.match(line)):
            old_left = int(hunk.group(2) or 1)
            new_left = int(hunk.group(4) or 1)
            new_no = int(hunk.group(3))
    return anchors


def split(findings: list[dict], anchors: dict[str, set[int]]) -> tuple[list[dict], list[dict]]:
    """(inline, rest): a finding is inline only if it is on a diff line and the change brought it."""
    inline = [f for f in findings if not f["already_on_base"] and f["line"] in anchors.get(f["file"], ())]
    return inline, [f for f in findings if f not in inline]


def inline_body(f: dict) -> str:
    return f"**{f['severity']}**: {f['text']}"


def summary_body(output: dict, rest: list[dict], task_id: str, login: str) -> str:
    previous = []
    if output["previous_findings"]:
        previous = [
            "### Previous findings\n"
            + "\n".join(
                f"- {p['id']}: {p['status']} ({p['how_checked']})" for p in output["previous_findings"]
            )
        ]
    parts = [*previous, output["summary"], f"**Does what was asked:** {output['does_what_was_asked']}"]
    if output["risks"]:
        parts.append(
            "### Risks\n"
            + "\n".join(
                f"- **{r['severity']}**: {r['what_breaks']}. Tested by: {r['tested_by']}."
                f" Needs a person: {r['needs_a_person']}"
                for r in output["risks"]
            )
        )
    parts.append(f"**Before merge:** {output['before_merge']}")
    if rest:
        parts.append(
            "### Comments not on a diff line\n"
            + "\n".join(
                f"- **{f['severity']}** `{f['file']}:{f['line']}`: {f['text']}"
                + (" (already on the base)" if f["already_on_base"] else "")
                for f in rest
            )
        )
    return "\n\n".join([*parts, _footer(output, task_id, login)])


def edited_body(text: str, output: dict, task_id: str, login: str) -> str:
    return f"{text.strip()}\n\n{_footer(output, task_id, login)}"


def _footer(output: dict, task_id: str, login: str) -> str:
    return (
        f"_Posted by code-factory local (@{login}), task `{task_id}`,"
        f" reviewed at `{output['reviewed_sha'][:7]}`._\n{MARKER.format(task_id=task_id)}"
    )


def _review(ctx: Context) -> tuple[int, dict]:
    row = ctx.conn.execute(
        "SELECT id, output FROM steps WHERE task_id = %s AND step = 'review' AND state = 'finished'"
        " ORDER BY id DESC LIMIT 1",
        (ctx.task_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("no finished review to post")
    return row[0], row[1]


def _answer(ctx: Context, review_id: int) -> str | None:
    """The person's answer text, or None to post the review as is (answered 'post', or the gate is off)."""
    row = ctx.conn.execute(
        "SELECT answer FROM decisions WHERE kind = 'post_review' AND step_id = %s ORDER BY id DESC LIMIT 1",
        (review_id,),
    ).fetchone()
    answer = (row[0] or "").strip() if row else ""
    if not answer or _option(answer) == "post":
        return None
    if _option(answer) == "drop":
        return answer
    if answer.lower().startswith(EDIT) and answer[len(EDIT) :].strip():
        return answer[len(EDIT) :].strip()
    # ops.answer refuses anything else; an older or hand-written row must never become the review.
    raise RuntimeError(
        f"post_review answer {answer[:60]!r} is neither post, drop nor 'edit: <review>': nothing posted"
    )


def _option(answer: str) -> str:
    """'post' or 'drop' when the answer is only that option (any case, trailing punctuation), else ''.

    The gate's options are a word each, so a bare option is never the text of an edited review.
    """
    word = answer.strip().strip(".!").strip().lower()
    return word if word in ("post", "drop") else ""


def _login(gh: pr.Gh, cwd: Path) -> str:
    done = gh(["api", "user", "--jq", ".login"], cwd)
    if done.returncode != 0:
        raise RuntimeError(f"gh auth: {(done.stderr or done.stdout).strip()[:300]}")
    return done.stdout.strip()


def _already_posted(gh: pr.Gh, reviews: str, me: str, task_id: str, cwd: Path) -> str | None:
    done = gh(
        [
            "api",
            reviews,
            "--paginate",
            "--jq",
            ".[] | {login: .user.login, url: .html_url, body: .body} | @json",
        ],
        cwd,
    )
    if done.returncode != 0:  # never post blind: a second review is worse than a failed step
        raise RuntimeError(f"gh api reviews: {(done.stderr or done.stdout)[:300]}")
    marker = MARKER.format(task_id=task_id)
    for line in done.stdout.splitlines():
        if not line.strip():
            continue
        found = json.loads(line)
        if found["login"] == me and marker in (found["body"] or ""):
            return found["url"]
    return None


def _diff(worktree: Path, output: dict) -> tuple[str, str | None]:
    """The diff GitHub shows (3 lines of context, no merged hunks, myers), whatever the developer's
    gitconfig says: a different hunk shape gives anchors GitHub rejects, and one rejected anchor sends
    every inline comment to the summary. Returns (diff, error)."""
    if not worktree.exists():
        return "", "the PR's worktree is gone"
    done = subprocess.run(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "-C",
            str(worktree),
            "diff",
            "--no-color",
            "--no-ext-diff",
            "-U3",
            "--inter-hunk-context=0",
            "--diff-algorithm=myers",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            output["base"],
            output["reviewed_sha"],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return "", f"git diff exited {done.returncode}: {done.stderr.strip()[:200]}"
    return done.stdout, None


def _post(gh: pr.Gh, reviews: str, payload: dict, path: Path, cwd: Path) -> subprocess.CompletedProcess:
    path.write_text(json.dumps(payload))
    return gh(["api", reviews, "--method", "POST", "--input", str(path)], cwd)


def _rejected(done: subprocess.CompletedProcess) -> bool:
    return "HTTP 422" in (done.stderr or "") or "HTTP 422" in (done.stdout or "")
