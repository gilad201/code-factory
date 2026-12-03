"""cfl claim github: open issues with the claim's labels become tasks through `gh` alone. The earliest
`cfl claim` comment owns an issue, one assigned to someone else is left, nothing is taken twice, and the
PR closes the issue."""

import json
import subprocess

import pytest

from cfl import config, github_issues, inputs, ops, pr, store
from cfl.step_types import Context

ME = "dana"
TAG = "cf-dana"


class FakeGitHub:
    """`gh` over a dict of issues: lists by label, shows comments, takes comments and assignees."""

    def __init__(self, issues: dict[str, dict]):
        self.issues = issues  # "owner/repo#N" -> {title, body, labels, assignees, comments}
        self.calls: list[list[str]] = []
        self.race: str | None = None  # a tag that comments first, at the moment this machine does

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["api", "user"]:
            return self._ok({"login": ME})
        verb, repo = args[1], args[args.index("-R") + 1]
        if verb == "list":
            label = args[args.index("--label") + 1]
            return self._ok([self._listed(ref) for ref, i in self.issues.items() if ref.startswith(repo + "#") and label in i["labels"]])
        issue = self.issues[f"{repo}#{args[2]}"]
        if verb == "view":
            return self._ok({"state": "OPEN", "assignees": [{"login": a} for a in issue["assignees"]], "comments": issue["comments"]})
        if verb == "comment":
            if self.race:
                issue["comments"].append({"body": f"cfl claim {self.race}"})
            issue["comments"].append({"body": args[args.index("--body") + 1]})
            return self._ok(None)
        if verb == "edit":
            issue["assignees"].append(ME)
            return self._ok(None)
        raise AssertionError(args)

    def _listed(self, ref):
        i, number = self.issues[ref], int(ref.split("#")[1])
        return {
            "number": number, "title": i["title"], "body": i.get("body", ""), "url": f"https://github.com/{ref.replace('#', '/issues/')}",
            "labels": [{"name": n} for n in i["labels"]], "assignees": [{"login": a} for a in i["assignees"]],
        }

    @staticmethod
    def _ok(value):
        return subprocess.CompletedProcess([], 0, json.dumps(value), "")


def issue(title, labels=(TAG,), assignees=(), comments=(), body="steps to reproduce"):
    return {"title": title, "body": body, "labels": list(labels), "assignees": list(assignees), "comments": [{"body": c} for c in comments]}


@pytest.fixture
def allowed(conn):
    config.set_runtime(conn, "repos.allow", ["acme/app"])
    return conn


def run(conn, gh, selector="", dry_run=False):
    claim = {"key": "github", "source": "github", "selector": selector, "claimant": TAG}
    return github_issues.sync(conn, claim, dry_run, gh=gh)


def test_a_free_issue_is_claimed_assigned_and_becomes_a_task_with_its_repo_pinned(allowed):
    gh = FakeGitHub({"acme/app#7": issue("Crash on empty cart", labels=(TAG, "bug"), body="Click checkout with nothing in it.")})
    report = run(allowed, gh)
    assert report["added"] == ["acme/app#7"] and report["failed"] == 0
    comments = gh.issues["acme/app#7"]["comments"]
    assert comments[0]["body"].startswith(f"cfl claim {TAG}\n")
    assert gh.issues["acme/app#7"]["assignees"] == [ME]
    row = allowed.execute("SELECT source, source_ref, title, body, kind, repos, linear FROM tasks").fetchone()
    assert row[:3] == ("github", "acme/app#7", "Crash on empty cart")
    assert "Click checkout with nothing in it." in row[3] and row[3].endswith("https://github.com/acme/app/issues/7")
    assert row[4:] == ("bug", ["acme/app"], False)


def test_an_issue_is_never_taken_twice(allowed):
    gh = FakeGitHub({"acme/app#7": issue("x")})
    run(allowed, gh)
    again = run(allowed, gh)
    assert again["added"] == [] and again["known"] == 1
    assert len(gh.issues["acme/app#7"]["comments"]) == 1


def test_an_issue_claimed_by_another_tag_or_assigned_to_someone_else_is_left(allowed):
    gh = FakeGitHub({
        "acme/app#1": issue("theirs", comments=["looks bad", "cfl claim cf-sam"]),
        "acme/app#2": issue("assigned", assignees=["sam"]),
    })
    report = run(allowed, gh)
    assert report["added"] == []
    assert {s["ref"]: s["why"] for s in report["skipped"]} == {"acme/app#1": "claimed by cf-sam", "acme/app#2": "assigned to sam"}
    assert not any(c[1] in ("comment", "edit") for c in gh.calls if c[0] == "issue"), "nothing written to theirs"
    assert store.input_known(allowed, "github", "acme/app#1")


def test_when_two_factories_comment_at_once_the_earliest_comment_wins(allowed):
    gh = FakeGitHub({"acme/app#3": issue("race")})
    gh.race = "cf-sam"
    report = run(allowed, gh)
    assert report["added"] == [] and report["skipped"][0]["by"] == "cf-sam"
    assert allowed.execute("SELECT count(*) FROM tasks").fetchone() == (0,)


def test_my_own_earlier_claim_is_mine(allowed):
    gh = FakeGitHub({"acme/app#4": issue("mine", comments=[f"cfl claim {TAG}"], assignees=[ME])})
    assert run(allowed, gh)["added"] == ["acme/app#4"]
    assert not any(c[:2] == ["issue", "comment"] for c in gh.calls)


def test_any_of_the_labels_matches_and_the_claimant_tag_always_does(allowed):
    gh = FakeGitHub({"acme/app#5": issue("a", labels=("factory",)), "acme/app#6": issue("b", labels=(TAG,)), "acme/app#8": issue("c", labels=("other",))})
    report = run(allowed, gh, selector="factory")
    assert sorted(report["added"]) == ["acme/app#5", "acme/app#6"] and report["labels"] == [TAG, "factory"]


def test_a_dry_run_writes_nothing(allowed):
    gh = FakeGitHub({"acme/app#7": issue("x")})
    report = run(allowed, gh, dry_run=True)
    assert report["would_claim"] == [{"ref": "acme/app#7", "title": "x"}]
    assert gh.issues["acme/app#7"]["comments"] == [] and allowed.execute("SELECT count(*) FROM tasks").fetchone() == (0,)


def test_one_failing_issue_never_stops_the_others(allowed):
    gh = FakeGitHub({"acme/app#1": issue("broken"), "acme/app#2": issue("fine")})
    real = gh.__call__

    def flaky(args):
        if args[:3] == ["issue", "view", "1"]:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        return real(args)

    report = run(allowed, flaky)
    assert report["added"] == ["acme/app#2"] and report["failed"] == 1
    assert not store.input_known(allowed, "github", "acme/app#1"), "the next run tries it again"


def test_the_claim_registers_like_the_others(allowed, monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "dana")
    claim = inputs.set_claim(allowed, "github", "factory, cf-dana")
    assert (claim["key"], claim["selector"], claim["claimant"]) == ("github", "cf-dana,factory", TAG)
    assert ops.input_claims(allowed)["claims"][0]["labels"] == [TAG, "factory"]
    with pytest.raises(inputs.Misconfigured, match="slack only"):
        inputs.set_claim(allowed, "github", "", kinds=["bug"], overwrite=True)


def test_labels_are_checked():
    assert github_issues.labels(" bug , good first issue,bug") == ["bug", "good first issue"]
    with pytest.raises(config.Invalid):
        github_issues.labels("ok,$(rm -rf)")


def test_the_pr_fixes_the_issue_in_its_own_repo_and_only_refers_to_it_elsewhere(allowed):
    task_id = store.add_github_task(allowed, "acme/app#7", "x", "x", repo="acme/app", kind="bug", claim=TAG)
    ctx = Context(allowed, task_id, None, None, 1, None)
    assert pr.closes(ctx, "acme/app") == "Fixes acme/app#7"
    assert pr.closes(ctx, "acme/api") == "Part of acme/app#7"
    text = store.add_task(allowed, "plain")
    assert pr.closes(Context(allowed, text, None, None, 1, None), "acme/app") is None
