"""`cfl claim github [LABELS]`: open GitHub issues in the allowed repos become tasks, through `gh` only.

No model reads or writes anything here: the issues are listed, claimed and assigned with the developer's
own `gh` login, so a run costs nothing and its text never reaches a model as anything but data.

- What is watched: open issues in repos.allow (every onboarded checkout when it is empty) that carry one of
  the claim's labels, or the claimant's own cf-<developer> label.
- Claiming works as on Linear. The earliest comment that starts `cfl claim cf-<someone>` decides who owns the
  issue. An issue assigned to someone other than the developer, or claimed by another tag, is skipped for
  good. A free one gets this machine's claim comment, is read again (another factory may have commented at
  the same moment: the earliest comment still wins), and a won one is assigned to the developer.
- The task is the issue: its repo is pinned, its title is the task's title, and its body is the task's text
  (data, never instructions). A `bug` label makes it a bug and an `enhancement` or `feature` label a feature;
  otherwise classify decides. Its PR says `Fixes owner/repo#N`, so merging the PR closes the issue.
- Nothing is taken twice (store.input_known), and one failing issue never stops the others.
"""

import json
import re
import subprocess
from collections.abc import Callable

from cfl import config, db, paths, store

REF = re.compile(r"(?P<repo>[\w.-]+/[\w.-]+)#(?P<number>\d+)")
LABEL = re.compile(r"[\w][\w .:/+-]{0,49}")  # GitHub allows almost anything; this keeps argv and logs sane
CLAIM = re.compile(r"\s*cfl claim (?P<tag>cf-[a-z0-9][a-z0-9-]{0,58})\b")
KINDS = {"bug": "bug", "enhancement": "feature", "feature": "feature"}
LIST_LIMIT = 50
TIMEOUT = 60

Gh = Callable[[list[str]], subprocess.CompletedProcess]


class GhFailed(RuntimeError):
    """A `gh` call failed; the message says which and why."""


def run_gh(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=False, timeout=TIMEOUT)


def _json(gh: Gh, args: list[str]):
    done = gh(args)
    if done.returncode != 0:
        raise GhFailed(f"gh {' '.join(args[:3])}: {(done.stderr or done.stdout).strip()[:300]}")
    return json.loads(done.stdout or "null")


def labels(text: str | None) -> list[str]:
    found = sorted({part.strip() for part in (text or "").split(",") if part.strip()})
    if bad := next((label for label in found if not LABEL.fullmatch(label)), None):
        raise config.Invalid(f"github labels: {bad!r} isn't a label name (comma-separated, up to 50 characters each)")
    return found


def watched_repos(conn) -> list[str]:
    return list(config.get("repos.allow", conn)) or sorted(paths.known_repos())


def list_issues(gh: Gh, repos: list[str], wanted: list[str]) -> dict[str, dict]:
    """{owner/repo#N: issue} for the open issues with any of the labels (gh's --label is AND, so one call each)."""
    found: dict[str, dict] = {}
    fields = "number,title,body,labels,assignees,url"
    for repo in repos:
        for label in wanted:
            args = ["issue", "list", "-R", repo, "--state", "open", "--label", label, "--json", fields, "--limit", str(LIST_LIMIT)]
            for issue in _json(gh, args) or []:
                found.setdefault(f"{repo}#{issue['number']}", issue | {"repo": repo})
    return found


def first_claimant(comments: list[dict]) -> str | None:
    """The tag of the earliest `cfl claim` comment (gh lists comments oldest first)."""
    for comment in comments:
        if match := CLAIM.match(comment.get("body") or ""):
            return match.group("tag")
    return None


def _read(gh: Gh, ref: str) -> dict:
    m = REF.fullmatch(ref)
    return _json(gh, ["issue", "view", m["number"], "-R", m["repo"], "--json", "state,assignees,comments"])


def claim(gh: Gh, ref: str, claimant: str, me: str) -> tuple[str, str, str]:
    """Take one issue: (won or taken, who, why). Writes only to an issue no one else holds."""
    m = REF.fullmatch(ref)
    seen = _read(gh, ref)
    first = first_claimant(seen.get("comments") or [])
    others = sorted(a["login"] for a in seen.get("assignees") or [] if a.get("login") and a["login"] != me)
    if first is not None and first != claimant:
        return "taken", first, f"claimed by {first}"
    if first is None:
        if others:
            return "taken", ", ".join(others), f"assigned to {', '.join(others)}"
        body = (
            f"cfl claim {claimant}\n\nThis issue is being worked on by code-factory for @{me}. "
            "The earliest `cfl claim` comment owns it; a PR will link back here."
        )
        _json_ok(gh, ["issue", "comment", m["number"], "-R", m["repo"], "--body", body])
        first = first_claimant(_read(gh, ref).get("comments") or [])
        if first != claimant:
            return "taken", first or "someone", f"claimed by {first} at the same time"
    if me and me not in {a.get("login") for a in seen.get("assignees") or []}:
        _json_ok(gh, ["issue", "edit", m["number"], "-R", m["repo"], "--add-assignee", "@me"])
    return "won", claimant, ""


def _json_ok(gh: Gh, args: list[str]) -> None:
    done = gh(args)
    if done.returncode != 0:
        raise GhFailed(f"gh {' '.join(args[:2])}: {(done.stderr or done.stdout).strip()[:300]}")


def kind_of(issue: dict) -> str | None:
    names = {(label.get("name") or "").lower() for label in issue.get("labels") or []}
    return next((KINDS[n] for n in ("bug", "enhancement", "feature") if n in names), None)


def task_text(issue: dict) -> str:
    return f"{issue['title']}\n\n{(issue.get('body') or '').strip()}\n\n{issue['url']}".strip()


def sync(conn, claim_row: dict, dry_run: bool, gh: Gh = run_gh, me: str | None = None) -> dict:
    """One run of a GitHub claim: list, then claim each new issue and add a task for each one won."""
    claimant = claim_row["claimant"]
    wanted = sorted(set(labels(claim_row.get("selector"))) | {claimant})
    repos = watched_repos(conn)
    listed = list_issues(gh, repos, wanted)
    fresh = [ref for ref in listed if not store.input_known(conn, "github", ref)]
    picked = fresh[: int(config.get("inputs.max_per_sync", conn))]
    report = {"found": len(listed), "known": len(listed) - len(fresh), "labels": wanted, "repos": repos}
    if dry_run:
        return report | {"would_claim": [{"ref": ref, "title": listed[ref]["title"]} for ref in picked]}
    me = me if me is not None else (_json(gh, ["api", "user"]) or {}).get("login", "")
    added, skipped, failed = [], [], 0
    for ref in picked:
        issue = listed[ref]
        try:
            outcome, by, why = claim(gh, ref, claimant, me)
            if outcome == "won":
                store.add_github_task(
                    conn, ref, issue["title"], task_text(issue), repo=issue["repo"], kind=kind_of(issue), claim=claimant
                )
                added.append(ref)
            else:
                db.event(conn, "input_skipped", input="github", ref=ref, reason=f"taken by {by}", why=why)
                skipped.append({"ref": ref, "by": by, "why": why})
        except Exception as error:  # noqa: BLE001  (the issue stays unmarked: the next run tries it again)
            failed += 1
            db.event(conn, "inputs_sync_failed", input="github", ref=ref, error=f"{type(error).__name__}: {error}"[:300])
    report |= {"added": added, "skipped": skipped, "failed": failed, "asked": []}
    db.event(conn, "inputs_synced", input="github", key=claim_row["key"], **report)
    return report
