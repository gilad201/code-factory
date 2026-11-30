"""`cfl claim`: timers per input, who you are, the Linear claim, and Slack messages turned into Linear issues.
No model runs: a scripted fake stands for claude.ask, and picks its reply by the system prompt it was given."""

import itertools
import json
import re
import time
from typing import ClassVar

import pytest

from cfl import claude, cli, config, explain, inputs, learn, linear, ops, store


class Fake:
    """A scripted `claude.ask`. `on[role]` is a function of the call's JSON (or an exception to raise); every
    call is recorded as (role, json, connector_tools)."""

    ROLES: ClassVar[dict[str, str]] = {
        "LIST_SYSTEM": "list",
        "READ_CLAIM_SYSTEM": "read",
        "CLAIM_SYSTEM": "claim",
        "TAKE_SYSTEM": "take",
        "WORK_SYSTEM": "work",
        "SLACK_READ_SYSTEM": "slack",
        "SORT_SYSTEM": "sort",
        "FIND_SYSTEM": "find",
        "SLACK_LINK_SYSTEM": "link",
        "DUPLICATE_SYSTEM": "duplicate",
    }

    def __init__(self):
        self.calls = []
        self.issues = []  # what the Linear list returns; the link reply adds the issues it creates
        self.messages = []  # what the Slack read returns
        self.next_id = itertools.count(1)
        self.on = {
            "list": lambda data: {"issues": list(self.issues)},
            "read": read_of,
            "claim": lambda data: {"identifier": data["issue"], "state_type": "unstarted", "claims": [data["comment"]]},
            "take": lambda data: issue_ref(data["issue"]),
            "work": lambda data: {"started": "no", "by": "", "reason": "scripted"},
            "explain": lambda data: {"meaning": "m", "options": []},
            "slack": lambda data: {"messages": list(self.messages)},
            "sort": lambda data: {"messages": []},
            "find": lambda data: {"issues": []},
            "link": self.create,
            "duplicate": lambda data: issue_ref(data["keep"]),
        }

    def create(self, data):
        if data["issue"]:
            return issue_ref(data["issue"])
        made = issue_ref(f"ALI-{next(self.next_id)}")
        self.issues.append({**made, "title": data["title"], "state_type": "unstarted"})
        return made

    def __call__(self, prompt, *, model, system=None, schema=None, connector_tools=(), timeout=300, **_):
        if system.startswith(explain.SYSTEM):  # SYSTEM plus the default style's rules
            role = "explain"
        else:
            role = self.ROLES[next(name for name in self.ROLES if getattr(inputs, name) == system)]
        data = json.loads(prompt)
        self.calls.append((role, data, connector_tools))
        reply = self.on[role](data)
        if isinstance(reply, Exception):
            raise reply
        return claude.Answer(structured=reply, text="", model="claude-haiku-5-5", cost_usd=0.01, tokens_in=10, tokens_out=5)

    def called(self, role):
        return [data for r, data, _ in self.calls if r == role]


def issue_ref(identifier):
    return {"identifier": identifier, "url": f"https://linear.app/acme/issue/{identifier}/x"}


def read_of(data, **seen):
    """The read of an unstarted, unassigned issue with no comments; `seen` changes what it shows."""
    return {
        "identifier": data["issue"], "state_type": "unstarted", "assignee": "", "assignee_is_me": False,
        "claims": [], "comments": [], **seen,
    }


def issue(n, state="unstarted", prefix="CF"):
    return {**issue_ref(f"{prefix}-{n}"), "title": f"issue {n}", "state_type": state}


def message(ts, text, channel_id="C0123ABCD"):
    permalink = f"https://acme.slack.com/archives/{channel_id}/p{ts.replace('.', '')}"
    return {"channel_id": channel_id, "ts": ts, "permalink": permalink, "text": text}


def sorting(items_by_text):
    """A sort reply: for each message, the items its text maps to (none when it isn't listed)."""

    def sort(data):
        return {
            "messages": [
                {"ref": m["ref"], "items": items_by_text.get(m["text"], []), "reason": "scripted"}
                for m in data["messages"]
            ]
        }

    return sort


def item(kind, title, text=None):
    return {"kind": kind, "title": title, "text": text or title}


def events(conn, kind):
    return [row[0] for row in conn.execute("SELECT data FROM events WHERE kind = %s ORDER BY id", (kind,))]


@pytest.fixture(autouse=True)
def sam(monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "sam")  # so no gh runs


@pytest.fixture
def fake():
    return Fake()


# who you are -------------------------------------------------------------------------------------------


@pytest.mark.pg
@pytest.mark.parametrize(
    ("env", "configured", "gh", "tag", "origin"),
    [
        ("Dana", "sam", "x", "cf-dana", "CFL_DEVELOPER"),
        (None, "sam", "x", "cf-sam", "learn.developer"),
        (None, None, "Sam-W", "cf-sam-w", "your GitHub login"),
    ],
)
def test_the_developer_tag_order(conn, monkeypatch, env, configured, gh, tag, origin):
    if env is None:
        monkeypatch.delenv("CFL_DEVELOPER")
    else:
        monkeypatch.setenv("CFL_DEVELOPER", env)
    if configured:
        config.set_runtime(conn, "learn.developer", configured)
    assert inputs.developer_tag(conn, gh_login=lambda: gh) == (tag, origin)


@pytest.mark.pg
def test_the_developer_tag_falls_back_to_the_git_email(conn, monkeypatch):
    monkeypatch.delenv("CFL_DEVELOPER")
    try:
        handle = learn.developer(conn)
    except learn.Refused:
        pytest.skip("no git user.email on this machine")
    assert inputs.developer_tag(conn, gh_login=lambda: "") == ("cf-" + handle, "git user.email")


@pytest.mark.pg
def test_a_handle_that_cannot_be_a_label_is_misconfigured(conn, monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "!!!")
    with pytest.raises(inputs.Misconfigured):
        inputs.developer_tag(conn)


# the claims: one timer per input ---------------------------------------------------------------------


@pytest.mark.pg
def test_one_timer_per_source_and_overwrite_replaces_it(conn):
    claim = inputs.set_claim(conn, "slack", "#backend")
    assert (claim["minutes"], claim["kinds"], claim["claimant"]) == (15, ["alert", "bug", "task"], "cf-sam")
    with pytest.raises(inputs.Exists) as exists:
        inputs.set_claim(conn, "slack", "#backend", minutes=5)
    assert exists.value.claim["minutes"] == 15
    assert store.input_claim(conn, "slack:#backend")["minutes"] == 15

    claim = inputs.set_claim(conn, "slack", "#backend", minutes=5, kinds=["task"], overwrite=True)
    assert (claim["minutes"], claim["kinds"]) == (5, ["task"])
    assert claim["replaced"]["minutes"] == 15 and "replaced" not in claim["replaced"]
    assert [c["key"] for c in store.input_claims(conn)] == ["slack:#backend"]

    inputs.set_claim(conn, "linear", "cf-sam")
    with pytest.raises(inputs.Exists):
        inputs.set_claim(conn, "linear", "cf-backend")
    assert [c["key"] for c in store.input_claims(conn)] == ["linear", "slack:#backend"]

    inputs.stop_claim(conn, "slack", "#backend")
    assert store.input_claim(conn, "slack:#backend") is None
    with pytest.raises(inputs.NoClaim):
        inputs.stop_claim(conn, "slack", "#backend")
    assert [c["key"] for c in store.input_claims(conn)] == ["linear"]


@pytest.mark.pg
def test_a_claim_is_checked_before_it_is_stored(conn):
    for source, selector, kinds, minutes in [
        ("linear", "bug", None, None),
        ("linear", "", ["bug"], None),
        ("slack", "general", None, None),
        ("slack", None, None, None),
        ("slack", "#backend", ["chat"], None),
        ("slack", "#backend", None, 0),
        ("slack", "#backend", None, config.TIMER_MAX + 1),
    ]:
        with pytest.raises(inputs.Misconfigured):
            inputs.set_claim(conn, source, selector, kinds=kinds, minutes=minutes)
    assert store.input_claims(conn) == []
    assert inputs.set_claim(conn, "linear", " cf-b , cf-a,cf-b ")["selector"] == "cf-a,cf-b"
    assert inputs.set_claim(conn, "linear", "", overwrite=True)["selector"] == "", "your own tag only"


@pytest.mark.pg
def test_a_claim_is_due_again_after_its_timer(conn):
    inputs.set_claim(conn, "linear", "")
    assert [c["key"] for c in store.due_input_claims(conn)] == ["linear"], "never run: due"
    start = "INSERT INTO events (kind, at, data) VALUES ('inputs_sync_started', now() - %s::interval, %s)"
    conn.execute(start, ("20 minutes", '{"key": "linear"}'))
    assert [c["key"] for c in store.due_input_claims(conn)] == ["linear"], "20 minutes ago, every 15"
    conn.execute(start, ("5 minutes", '{"key": "linear"}'))
    assert store.due_input_claims(conn) == [], "5 minutes ago, every 15"
    conn.execute(start, ("5 minutes", '{"key": "slack:#other"}'))
    assert store.last_input_run(conn, "linear") is None, "started is not run"


START = "INSERT INTO events (kind, at, data) VALUES ('inputs_sync_started', now() - %s::interval, %s)"


def due_keys(conn):
    return [c["key"] for c in store.due_input_claims(conn)]


@pytest.mark.pg
def test_a_requested_claim_is_due_at_once_and_until_it_starts(conn):
    inputs.set_claim(conn, "linear", "")
    conn.execute(START, ("5 minutes", '{"key": "linear"}'))
    assert store.due_input_claims(conn) == []
    ops.run_claim_now(conn, "linear", who="dashboard-user")
    assert due_keys(conn) == ["linear"]
    (asked,) = store.run_requests(conn, "linear")
    assert asked["by"] == "dashboard-user"
    conn.execute(START, ("0 minutes", '{"key": "linear"}'))
    assert store.due_input_claims(conn) == [] and store.run_requests(conn, "linear") == []

    inputs.set_claim(conn, "slack", "#backend")
    conn.execute(START, ("0 minutes", '{"key": "slack:#backend"}'))
    ops.run_claim_now(conn, "slack:#backend")
    assert store.run_requests(conn, "slack:#backend") != []
    inputs.stop_claim(conn, "slack", "#backend")
    assert store.run_requests(conn, "slack:#backend") == []


@pytest.mark.pg
def test_run_claim_now_checks_the_claim_and_the_lookback(conn):
    with pytest.raises(ops.Refused, match="no slack:#nope claim"):
        ops.run_claim_now(conn, "slack:#nope")
    inputs.set_claim(conn, "linear", "")
    inputs.set_claim(conn, "slack", "#backend")
    with pytest.raises(ops.Refused, match="Slack claim only"):
        ops.run_claim_now(conn, "linear", 60)
    for bad in (0, config.LOOKBACK_MAX + 1, True):
        with pytest.raises(ops.Refused, match="lookback_minutes"):
            ops.run_claim_now(conn, "slack:#backend", bad)
    assert events(conn, "input_claim_run_requested") == []

    ops.set_config(conn, "paused", True)
    reply = ops.run_claim_now(conn, "slack:#backend", 1440)
    assert reply["requested"] is True and reply["lookback_minutes"] == 1440 and reply["factory_paused"] is True
    assert len(events(conn, "input_claim_run_requested")) == 1


@pytest.mark.pg
def test_run_due_runs_a_requested_slack_claim_with_the_largest_lookback(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    inputs.set_claim(conn, "slack", "#backend")
    conn.execute(START, ("1 minute", '{"key": "slack:#backend"}'))
    ops.run_claim_now(conn, "slack:#backend", 60, who="dashboard-user")
    ops.run_claim_now(conn, "slack:#backend", 1440, who="dashboard-user")
    fake.messages = [message("1732900001.000100", THANKS)]
    before = time.time()
    assert list(inputs.run_due(conn, fake)) == ["slack:#backend"]
    assert abs(float(fake.called("slack")[0]["oldest"]) - (before - 1440 * 60)) < 2
    started = events(conn, "inputs_sync_started")[-1]
    assert started["requested_by"] == "dashboard-user" and started["lookback_minutes"] == 1440
    assert inputs.run_due(conn, fake) == {}


@pytest.mark.pg
def test_a_lookback_reads_further_back_than_the_cursor_never_less(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend", minutes=5)
    fake.messages = [message("1732900001.000100", THANKS)]
    before = time.time()
    report = inputs.slack_sync(conn, fake, claim | {"lookback_minutes": 1440}, False)
    assert abs(float(fake.called("slack")[0]["oldest"]) - (before - 86400)) < 2
    assert report["lookback_minutes"] == 1440

    cursor = {"input": "slack", "key": "slack:#backend", "channel": "#backend", "cursor": "1000.000000"}
    conn.execute("INSERT INTO events (kind, data) VALUES ('inputs_synced', %s)", (json.dumps(cursor),))
    inputs.slack_sync(conn, fake, claim | {"lookback_minutes": 60}, False)
    assert fake.called("slack")[1]["oldest"] == "1000.000000", "the older cursor wins"


@pytest.mark.pg
def test_the_claims_listing_says_last_fired_last_run_and_next_run(conn):
    inputs.set_claim(conn, "slack", "#backend", minutes=15, kinds=["bug"])
    (row,) = ops.input_claims(conn)["claims"]
    assert row["last_fired_at"] is None and row["last_run"] is None and row["next_run_in"] is None
    assert row["due"] is True and row["requested"] is False and row["kinds"] == ["bug"] and row["labels"] is None

    fired = {"key": "slack:#backend", "requested_by": "cli-user", "lookback_minutes": 1440}
    conn.execute(START, ("5 minutes", json.dumps(fired)))
    synced = {"key": "slack:#backend", "linked": [{}], "ignored": [], "failed": 0}
    conn.execute("INSERT INTO events (kind, at, data) VALUES ('inputs_synced', now() - interval '4 minutes', %s)", (json.dumps(synced),))
    (row,) = ops.input_claims(conn)["claims"]
    assert 299 <= row["last_fired_ago"] <= 302 and row["last_fired_by"] == "cli-user"
    assert row["last_fired_lookback"] == 1440 and row["last_run"] == "linked 1, ignored 0, failed 0"
    assert row["due"] is False and 590 <= row["next_run_in"] <= 600

    inputs.set_claim(conn, "linear", "cf-b")
    linear = next(c for c in ops.input_claims(conn)["claims"] if c["key"] == "linear")
    assert linear["labels"] == ["cf-b", "cf-sam"]
    assert ops.input_claims(conn)["factory_paused"] is False


@pytest.mark.pg
def test_the_cli_runs_a_claim_now_and_lists_when_it_fired(conn, pg_dsn, monkeypatch, capsys):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    assert cli.main(["claim", "slack", "#backend", "--timer", "5"]) == 0
    assert cli.main(["claim", "slack", "#backend", "--now", "--lookback", "1440"]) == 0
    assert "slack:#backend: run requested, reading back 1440 min" in capsys.readouterr().out
    (asked,) = events(conn, "input_claim_run_requested")
    assert asked["by"] == "cli-user" and asked["lookback_minutes"] == 1440
    assert cli.main(["claim"]) == 0
    listing = capsys.readouterr().out
    assert "last fired never" in listing and "run requested" in listing
    assert cli.main(["claim", "linear", "--now"]) == 1
    assert "no linear claim" in capsys.readouterr().err

    fired = {"key": "slack:#backend", "requested_by": "cli-user"}
    conn.execute(START, ("0 minutes", json.dumps(fired)))
    assert cli.main(["claim"]) == 0
    listing = capsys.readouterr().out
    assert "last fired 20" in listing and "(run now by cli-user)" in listing


@pytest.mark.pg
def test_the_cli_asks_for_overwrite_and_lists_claims(conn, pg_dsn, monkeypatch, capsys):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    assert cli.main(["claim", "slack", "#backend", "--timer", "5"]) == 0
    assert cli.main(["claim", "slack", "#backend", "--timer", "10"]) == 1
    assert "--overwrite" in capsys.readouterr().err
    assert cli.main(["claim", "slack", "#backend", "--timer", "5", "--overwrite"]) == 0
    capsys.readouterr()
    assert cli.main(["claim"]) == 0
    listing = capsys.readouterr().out
    assert "you are cf-sam (from CFL_DEVELOPER)" in listing
    assert "slack #backend every 5 min" in listing
    assert cli.main(["claim", "linear", "--kinds", "bug"]) == 1
    assert cli.main(["claim", "linear", "bug"]) == 1
    assert [c["key"] for c in store.input_claims(conn)] == ["slack:#backend"]
    assert cli.main(["claim", "slack", "#backend", "--stop"]) == 0
    assert cli.main(["claim", "slack", "#backend", "--stop"]) == 1
    assert cli.main(["claim"]) == 0
    assert "no claims: every input is off" in capsys.readouterr().out


@pytest.mark.pg
def test_the_cli_dry_run_and_the_daemons_form_call_the_runner(conn, pg_dsn, monkeypatch, capsys):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    seen = []
    would = {"found": 1, "known": 0, "would_claim": [{"ref": "CF-1", "title": "t", "state_type": "unstarted"}]}

    def run_once(conn, source, selector, kinds, lookback_minutes=None):
        seen.append((source, selector, kinds, lookback_minutes))
        return would

    monkeypatch.setattr(inputs, "run_once", run_once)
    monkeypatch.setattr(inputs, "run_due", lambda: {"linear": {"added": ["CF-1"], "skipped": [], "failed": 0}})
    assert cli.main(["claim", "linear", "cf-x", "--dry-run"]) == 0
    assert seen == [("linear", "cf-x", None, None)] and "CF-1" in capsys.readouterr().out
    assert cli.main(["claim", "slack", "#backend", "--dry-run", "--lookback", "60"]) == 0
    assert seen[-1] == ("slack", "#backend", None, 60)
    assert store.input_claims(conn) == [], "a dry run registers nothing"
    assert cli.main(["claim", "--due"]) == 0
    assert "linear" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["claim", "linear", "cf-a", "--stop", "--overwrite"],
        ["claim", "linear", "--dry-run", "--timer", "5"],
        ["claim", "slack"],
        ["claim", "#backend"],
        ["claim", "--timer", "5"],
        ["claim", "--stop"],
        ["claim", "--dry-run"],
        ["claim", "--overwrite"],
        ["claim", "--kinds", "bug"],
        ["claim", "--now"],
        ["claim", "--due", "--now"],
        ["claim", "linear", "--now", "--stop"],
        ["claim", "linear", "--now", "--timer", "5"],
        ["claim", "linear", "--now", "--lookback", "60"],
        ["claim", "linear", "cf-x", "--now"],
        ["claim", "slack", "#backend", "--lookback", "60"],
    ],
)
def test_claim_arguments_that_make_no_sense_are_refused(argv, capsys):
    with pytest.raises(SystemExit) as refused:
        cli.main(argv)
    assert refused.value.code == 2


# Linear ------------------------------------------------------------------------------------------------


@pytest.mark.pg
def test_a_labelled_issue_is_claimed_then_added_once(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend,cf-sam")
    fake.issues = [issue(1)]
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["added"] == ["CF-1"]
    assert conn.execute("SELECT source, source_ref, linear_issue_id FROM tasks").fetchall() == [
        ("linear", "CF-1", None)
    ]
    (listed,) = fake.called("list")
    assert listed["labels"] == ["cf-backend", "cf-sam"] and listed["team"] is None
    assert listed["state_types"] == ["triage", "backlog", "unstarted", "started"]
    (posted,) = fake.called("claim")
    assert posted["comment"].startswith("cfl claim cf-sam") and "status_type" not in posted, "the comment only"
    (taken,) = fake.called("take")
    assert taken == {"issue": "CF-1", "status_type": "started", "assignee": "me"}
    assert [tools for role, _, tools in fake.calls if role == "claim"] == [inputs.CLAIM_TOOLS]
    assert [tools for role, _, tools in fake.calls if role == "take"] == [inputs.TAKE_TOOLS]
    assert [tools for role, _, tools in fake.calls if role == "list"] == [inputs.LIST_TOOLS]

    again = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert again["added"] == [] and again["known"] == 1
    assert len(fake.called("read")) == 1 and conn.execute("SELECT count(*) FROM tasks").fetchone() == (1,)
    assert events(conn, "inputs_synced")[0]["added"] == ["CF-1"]


@pytest.mark.pg
def test_a_shared_label_still_has_one_claimant(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    inputs.run_claim(conn, claim, fake, dry_run=False)
    (listed,) = fake.called("list")
    assert "cf-sam" in listed["labels"] and "cf-backend" in listed["labels"]
    (posted,) = fake.called("claim")
    assert posted["comment"].startswith("cfl claim cf-sam")


@pytest.mark.pg
@pytest.mark.parametrize("started_without_a_claim", [False, True])
def test_an_issue_another_factory_claimed_first_is_skipped_for_good(conn, fake, started_without_a_claim):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    if started_without_a_claim:
        fake.on["read"] = lambda data: {**read_of(data), "state_type": "started"}
        by, why = "someone (no cfl claim)", "started without a cfl claim"
    else:
        fake.on["claim"] = lambda data: {
            "identifier": data["issue"],
            "state_type": "unstarted",
            "claims": ["cfl claim cf-dana: first", data["comment"]],
        }
        by, why = "cf-dana", "claimed by cf-dana"
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["added"] == [] and report["skipped"] == [{"ref": "CF-1", "by": by, "why": why}]
    assert conn.execute("SELECT count(*) FROM tasks").fetchone() == (0,)
    assert (fake.called("claim") == []) is started_without_a_claim
    assert fake.called("take") == []
    (skipped,) = events(conn, "input_skipped")
    assert skipped == {"input": "linear", "ref": "CF-1", "reason": f"taken by {by}", "why": why}
    asked = len(fake.calls)
    inputs.run_claim(conn, claim, fake, dry_run=False)
    assert [role for role, *_ in fake.calls[asked:]] == ["list"], "the issue is never asked about again"


@pytest.mark.pg
def test_a_started_issue_this_machine_claimed_before_a_timeout_is_picked_up(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1, "started")]
    fake.on["read"] = lambda data: {
        **read_of(data),
        "state_type": "started",
        "claims": ["cfl claim cf-sam: this developer's local code factory took this issue (labels cf-sam)."],
    }
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["added"] == ["CF-1"] and fake.called("claim") == [], "no claim is posted again"
    assert [t["assignee"] for t in fake.called("take")] == ["me"], "the assignee may still be missing"


@pytest.mark.pg
def test_an_unposted_claim_is_a_failure_and_is_retried(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    fake.on["claim"] = lambda data: {"identifier": data["issue"], "state_type": "unstarted", "claims": []}
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["added"] == [] and report["failed"] == 1
    (failed,) = events(conn, "inputs_sync_failed")
    assert failed["ref"] == "CF-1" and "not posted" in failed["error"]
    fake.on["claim"] = lambda data: {"identifier": data["issue"], "state_type": "unstarted", "claims": [data["comment"]]}
    assert inputs.run_claim(conn, claim, fake, dry_run=False)["added"] == ["CF-1"]


@pytest.mark.pg
def test_an_issue_someone_says_they_started_is_skipped_and_nothing_is_written(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    fake.on["read"] = lambda data: read_of(
        data,
        assignee="Dana",
        comments=[
            {"author": "Dana", "body": "I'm on it", "mine": False},
            {"author": "Sam", "body": "my own note", "mine": True},
        ],
    )
    fake.on["work"] = lambda data: {"started": "yes", "by": "Dana", "reason": "said they are on it"}
    report = inputs.run_claim(conn, claim, fake, dry_run=False)

    assert report["added"] == [] and report["skipped"][0]["by"] == "Dana"
    (skipped,) = events(conn, "input_skipped")
    assert skipped["reason"] == "taken by Dana" and skipped["ref"] == "CF-1" and skipped["why"]
    assert fake.called("claim") == [] and fake.called("take") == []
    assert conn.execute("SELECT count(*) FROM tasks").fetchone() == (0,)
    (judged,) = [(data, tools) for role, data, tools in fake.calls if role == "work"]
    assert judged[1] == (), "the judgement has no tools"
    assert [c["author"] for c in judged[0]["comments"]] == ["Dana"], "the developer's own comments are not sent"
    assert "my own note" not in json.dumps(judged[0])

    asked = len(fake.calls)
    inputs.run_claim(conn, claim, fake, dry_run=False)
    assert [role for role, *_ in fake.calls[asked:]] == ["list"], "a second run only lists"


@pytest.mark.pg
def test_an_issue_assigned_to_someone_else_but_not_started_asks_the_developer(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    fake.on["read"] = lambda data: read_of(data, assignee="Dana")
    report = inputs.run_claim(conn, claim, fake, dry_run=False)

    assert report["asked"] == ["CF-1"] and report["added"] == []
    assert fake.called("claim") == [] and fake.called("take") == []
    assert conn.execute("SELECT state FROM tasks").fetchall() == [("waiting",)]
    ((kind, question, options, would_have),) = conn.execute(
        "SELECT kind, question, options, would_have FROM decisions WHERE answer IS NULL"
    ).fetchall()
    assert kind == "take_issue" and options == ["take", "leave"] and "Dana" in question and "CF-1" in question
    assert would_have["claim_key"] == "linear" and would_have["issue"] == "CF-1" and would_have["by"] == "Dana"
    (shown,) = ops.decisions(conn)["decisions"]
    explanation = shown["explanation"]
    assert shown["kind"] == "take_issue" and explanation["meaning"] == "m" and explanation["options"] == []
    assert not explanation.get("summary") and not explanation.get("recommendation"), "optional, empty here"

    asked = len(fake.calls)
    again = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert again["asked"] == [] and [role for role, *_ in fake.calls[asked:]] == ["list"]
    assert conn.execute("SELECT count(*) FROM decisions").fetchone() == (1,), "the question is asked once"


@pytest.mark.pg
@pytest.mark.parametrize("answer", ["take", "lost", "completed", "leave"])
def test_answering_take_claims_assigns_and_releases_the_task_and_leave_stops_it(conn, fake, answer):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    fake.on["read"] = lambda data: read_of(data, assignee="Dana")
    inputs.run_claim(conn, claim, fake, dry_run=False)
    ((task_id, decision_id),) = conn.execute("SELECT task_id, id FROM decisions").fetchall()

    reply = ops.answer(conn, decision_id, "leave" if answer == "leave" else "take")

    def state():
        return conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]

    if answer == "leave":
        assert reply["continues"] is False and state() == "stopped"
        assert events(conn, "input_left")[0]["ref"] == "CF-1"
    else:
        assert reply["continues"] is True and state() == "paused"
        assert [e["key"] for e in events(conn, "input_claim_run_requested")] == ["linear"]
        assert fake.called("claim") == [] and fake.called("take") == [], "answering writes nothing to Linear"
    if answer == "lost":
        fake.on["claim"] = lambda data: {
            "identifier": data["issue"], "state_type": "unstarted",
            "claims": ["cfl claim cf-dana: first", data["comment"]],
        }
    if answer == "completed":  # a colleague finished it while the question waited
        fake.on["claim"] = lambda data: {"identifier": data["issue"], "state_type": "completed", "claims": [data["comment"]]}

    report = inputs.run_claim(conn, claim, fake, dry_run=False)

    if answer == "take":
        (posted,) = fake.called("claim")
        assert posted["comment"].startswith("cfl claim cf-sam")
        (taken,) = fake.called("take")
        assert taken["assignee"] == "me" and taken["status_type"] == "started"
        assert report["taken_after_asking"] == ["CF-1"] and state() == "ready"
        (event,) = events(conn, "input_taken")
        assert event["ref"] == "CF-1" and event["decision"] == decision_id
    elif answer == "lost":
        assert fake.called("take") == [] and state() == "stopped"
        (event,) = events(conn, "input_take_lost")
        assert event["by"] == "cf-dana" and event["decision"] == decision_id
        assert events(conn, "input_taken") == []
    elif answer == "completed":
        assert fake.called("take") == [], "a finished issue is not reopened"
        assert state() == "stopped" and report["taken_after_asking"] == []
        (event,) = events(conn, "input_take_lost")
        assert event["decision"] == decision_id and "completed" in event["reason"]
        assert events(conn, "input_taken") == []
    else:
        assert fake.called("claim") == [] and fake.called("take") == [] and report["taken_after_asking"] == []
    again = len(fake.calls)
    inputs.run_claim(conn, claim, fake, dry_run=False)
    assert [role for role, *_ in fake.calls[again:]] == ["list"], "nothing is claimed or taken twice"


@pytest.mark.pg
def test_a_started_issue_assigned_to_me_without_a_cfl_claim_asks_the_developer(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1, "started")]
    fake.on["read"] = lambda data: read_of(data, state_type="started", assignee="Sam", assignee_is_me=True)
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["asked"] == ["CF-1"] and fake.called("claim") == [] and fake.called("take") == []


@pytest.mark.pg
def test_a_hint_in_a_comment_is_asked_about_not_decided(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    fake.on["read"] = lambda data: read_of(data, comments=[{"author": "Dana", "body": "I'll have a look", "mine": False}])
    fake.on["work"] = lambda data: {"started": "unclear", "by": "Dana", "reason": "only a hint"}
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["asked"] == ["CF-1"] and report["skipped"] == []
    (question,) = conn.execute("SELECT question FROM decisions").fetchone()
    assert "only a hint" in question


@pytest.mark.pg
def test_an_issue_assigned_to_me_and_started_is_not_taken_again(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1, "started")]
    fake.on["read"] = lambda data: read_of(
        data, state_type="started", assignee="Sam", assignee_is_me=True,
        claims=["cfl claim cf-sam: this developer's local code factory took this issue (labels cf-sam)."],
    )
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["added"] == ["CF-1"] and fake.called("claim") == [] and fake.called("take") == []


@pytest.mark.pg
def test_an_issue_a_task_already_has_is_not_claimed(conn, fake):
    store.add_task(conn, "one", source="linear", linear_issue_id="CF-9")
    store.add_task(conn, "two", source="linear", source_ref="ENG-5")
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(9), issue(5, prefix="ENG"), {"identifier": "bad", "url": "nope", "title": "x", "state_type": "unstarted"}]
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    assert report["added"] == [] and report["known"] == 2 and report["found"] == 2
    assert fake.called("read") == [] and fake.called("claim") == []
    assert conn.execute("SELECT count(*) FROM tasks").fetchone() == (2,)


@pytest.mark.pg
def test_dry_run_runs_once_unclaimed_and_writes_nothing(conn, fake):
    fake.issues = [issue(1)]
    report = inputs.run_once(conn, "linear", "cf-x", None, ask=fake)
    assert report["would_claim"] == [{"ref": "CF-1", "title": "issue 1", "state_type": "unstarted"}]
    assert {tools for _, _, tools in fake.calls} == {inputs.LIST_TOOLS}
    (listed,) = fake.called("list")
    assert listed["labels"] == ["cf-sam", "cf-x"]
    assert conn.execute("SELECT count(*) FROM tasks").fetchone() == (0,)
    assert store.input_claims(conn) == []
    assert conn.execute("SELECT count(*) FROM events WHERE kind LIKE 'input%'").fetchone() == (0,)


@pytest.mark.pg
def test_the_sync_cost_is_counted_under_inputs(conn, fake):
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1)]
    inputs.run_claim(conn, claim, fake, dry_run=False)
    assert [role for role, *_ in fake.calls] == ["list", "read", "claim", "take"]
    by_step = {row["step"]: row for row in ops.costs(conn, "today")["by_step"]}
    assert by_step["inputs"]["cost_usd"] == pytest.approx(0.04)
    assert by_step["inputs"]["runs"] == 1
    assert all(row["task_id"] is not None for row in ops.costs(conn, "today")["by_task"])
    assert ops.status(conn)["cost_today_usd"] == pytest.approx(0.04)


# Slack -------------------------------------------------------------------------------------------------

ALERT = "ALERT firing: payments 5xx above 5%"
RESOLVED = "RESOLVED: payments 5xx back to normal"
THANKS = "thanks!"
LIST = "todo: 1. add retries 2. fix the dashboard"


def slack_messages():
    return [message("1732900001.000100", ALERT), message("1732900002.000100", RESOLVED),
            message("1732900003.000100", THANKS), message("1732900004.000100", LIST)]


@pytest.mark.pg
def test_slack_keeps_only_messages_that_ask_for_work(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = slack_messages()
    fake.on["sort"] = sorting({
        ALERT: [item("alert", "payments 5xx firing")],
        LIST: [item("task", "add retries"), item("task", "fix the dashboard")],
    })
    report = inputs.run_claim(conn, claim, fake, dry_run=False)

    (sorted_,) = [(data, tools) for role, data, tools in fake.calls if role == "sort"]
    assert sorted_[1] == (), "the sort has no tools"
    assert [m["text"] for m in sorted_[0]["messages"]] == [ALERT, RESOLVED, THANKS, LIST]
    assert sorted_[0]["kinds"] == ["alert", "bug", "task"]
    links = fake.called("link")
    assert len(links) == 3 and all(
        link["label"] == "cf-sam" and link["team"] == "ALI" and link["project"] is None for link in links
    )
    assert "https://acme.slack.com/archives/C0123ABCD/p1732900001000100" in links[0]["description"]
    assert re.search(r"cfl slack ref C0123ABCD:1732900001\.000100:\d+", links[0]["description"])
    assert "The whole message:" not in links[0]["description"] and "The whole message:" in links[1]["description"]
    assert [tools for role, _, tools in fake.calls if role == "slack"] == [inputs.SLACK_TOOLS]
    assert [tools for role, _, tools in fake.calls if role == "link"] == [inputs.LINK_TOOLS] * 3
    assert len(events(conn, "input_ignored")) == 2
    assert len(events(conn, "input_handled")) == 2, "the alert, and the message that listed two tasks"
    assert report["slack"]["cursor"] and report["linear"]["added"] == ["ALI-1", "ALI-2", "ALI-3"]
    assert conn.execute("SELECT kind FROM tasks ORDER BY source_ref").fetchall() == [("alert",), (None,), (None,)]

    calls = len(fake.calls)
    inputs.run_claim(conn, claim, fake, dry_run=False)
    later = [role for role, *_ in fake.calls[calls:]]
    assert "sort" not in later and "link" not in later


@pytest.mark.pg
def test_slack_needs_a_team_before_any_model_call(conn, fake):
    claim = inputs.set_claim(conn, "slack", "#backend")
    with pytest.raises(inputs.Misconfigured, match=r"linear\.team"):
        inputs.run_claim(conn, claim, fake, dry_run=False)
    assert fake.calls == []


@pytest.mark.pg
def test_a_claims_kinds_limit_what_is_linked(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend", kinds=["alert"])
    fake.messages = [message("1732900001.000100", ALERT), message("1732900002.000100", "please add retries")]
    fake.on["sort"] = sorting({ALERT: [item("alert", "firing")], "please add retries": [item("task", "retries")]})
    report = inputs.slack_sync(conn, fake, claim, False)
    assert fake.called("sort")[0]["kinds"] == ["alert"]
    assert [link["title"] for link in fake.called("link")] == ["firing"]
    assert [row["kind"] for row in report["linked"]] == ["alert"] and len(report["ignored"]) == 1


@pytest.mark.pg
def test_the_slack_window_is_the_timer_plus_one_minute(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend", minutes=5)
    fake.messages = [message("1732900001.000100", THANKS)]
    before = time.time()
    inputs.slack_sync(conn, fake, claim, False)
    after = time.time()
    assert abs(float(fake.called("slack")[0]["oldest"]) - (before - 360)) < 2
    inputs.slack_sync(conn, fake, claim, False)
    second = float(fake.called("slack")[1]["oldest"])
    assert before - 60 - 0.01 <= second <= after - 60 + 0.01
    assert fake.called("slack")[0]["channel"] == "#backend" and fake.called("slack")[0]["limit"] == inputs.READ_LIMIT


@pytest.mark.pg
def test_the_slack_read_limit_keeps_the_cursor_at_the_last_handled_message(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message(f"17329000{n:02d}.000100", THANKS + str(n)) for n in range(inputs.READ_LIMIT)]
    report = inputs.slack_sync(conn, fake, claim, False)
    assert report["cursor"] == fake.messages[-1]["ts"], "a full page may have more behind it"


@pytest.mark.pg
def test_messages_that_are_not_slack_links_are_dropped(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [{**message("1732900001.000100", ALERT), "permalink": "https://evil.example/archives/x"}]
    report = inputs.slack_sync(conn, fake, claim, False)
    assert report["found"] == 0 and fake.called("sort") == []


@pytest.mark.pg
def test_an_item_with_an_open_issue_only_labels_it(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message("1732900001.000100", ALERT)]
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    fake.on["find"] = lambda data: {
        "issues": [{**issue_ref("ALI-3"), "title": "other", "description": f"x\n\n{data['marker']}\nmore",
                    "created_at": "2026-11-29T10:00:00Z"}]
    }
    report = inputs.slack_sync(conn, fake, claim, False)
    (link,) = fake.called("link")
    assert [role for role, *_ in fake.calls if role in ("find", "read", "link")] == ["find", "read", "link"]
    assert fake.called("read") == [{"issue": "ALI-3"}], "the issue is read once, before it is labelled"
    assert link["issue"] == "ALI-3" and len(fake.called("find")) == 1
    assert fake.called("find")[0]["marker"].startswith("cfl slack ref C0123ABCD:1732900001.000100:")
    (linked,) = events(conn, "input_linked")
    assert linked["created"] is False and linked["issue"] == "ALI-3" and linked["kind"] == "alert"
    assert report["linked"][0]["created"] is False


@pytest.mark.pg
def test_a_slack_item_whose_open_issue_is_taken_is_not_labelled(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message("1732900001.000100", ALERT)]
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    fake.on["find"] = lambda data: {
        "issues": [{**issue_ref("ALI-3"), "title": "other", "description": f"x\n\n{data['marker']}\nmore",
                    "created_at": "2026-11-29T10:00:00Z"}]
    }
    fake.on["read"] = lambda data: read_of(data, state_type="started", assignee="Dana")
    report = inputs.slack_sync(conn, fake, claim, False)

    assert fake.called("link") == [] and events(conn, "input_linked") == []
    (skipped,) = events(conn, "input_skipped")
    assert skipped["input"] == "slack" and skipped["issue"] == "ALI-3" and skipped["reason"] == "ALI-3 taken by Dana"
    assert skipped["ref"] == "C0123ABCD:1732900001.000100:0" and skipped["why"]
    assert [(t["ref"], t["issue"], t["by"]) for t in report["taken"]] == [(skipped["ref"], "ALI-3", "Dana")]
    assert report["linked"] == [] and float(report["cursor"]) > 1732900001, "the cursor moves past the message"
    assert store.input_known(conn, "slack", skipped["ref"]), "it is not offered again"


@pytest.mark.pg
def test_a_slack_item_whose_open_issue_another_factory_claimed_is_not_labelled(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message("1732900001.000100", ALERT)]
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    fake.on["find"] = lambda data: {
        "issues": [{**issue_ref("ALI-3"), "title": "other", "description": data["marker"],
                    "created_at": "2026-11-29T10:00:00Z"}]
    }
    fake.on["read"] = lambda data: read_of(data, claims=["cfl claim cf-dana: first"])
    report = inputs.slack_sync(conn, fake, claim, False)
    assert fake.called("link") == [] and fake.called("work") == []
    assert report["taken"][0]["by"] == "cf-dana"


@pytest.mark.pg
def test_a_slack_item_whose_open_issue_is_unclear_is_still_labelled(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message("1732900001.000100", ALERT)]
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    fake.on["find"] = lambda data: {
        "issues": [{**issue_ref("ALI-3"), "title": "other", "description": data["marker"],
                    "created_at": "2026-11-29T10:00:00Z"}]
    }
    fake.on["read"] = lambda data: read_of(data, assignee="Dana")
    report = inputs.slack_sync(conn, fake, claim, False)
    assert [link["issue"] for link in fake.called("link")] == ["ALI-3"] and report["taken"] == []


@pytest.mark.pg
def test_issues_the_claim_opens_or_takes_are_assigned_to_the_developer(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message("1732900001.000100", ALERT)]
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    report = inputs.run_claim(conn, claim, fake, dry_run=False)
    (link,) = fake.called("link")
    assert link["issue"] is None and link["assignee"] == linear.ASSIGNEE == "me"
    assert "assignee" in inputs.SLACK_LINK_SYSTEM
    (taken,) = fake.called("take")
    assert taken == {"issue": "ALI-1", "status_type": "started", "assignee": "me"}
    assert report["linear"]["added"] == ["ALI-1"]


@pytest.mark.pg
def test_a_marker_that_is_only_a_prefix_is_not_a_match(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message("1732900001.000100", ALERT)]
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    fake.on["find"] = lambda data: {
        "issues": [{**issue_ref("ALI-3"), "title": "other", "description": f"{data['marker']}7",
                    "created_at": "2026-11-29T10:00:00Z"}]
    }
    inputs.slack_sync(conn, fake, claim, False)
    assert fake.called("link")[0]["issue"] is None


@pytest.mark.pg
def test_two_factories_creating_an_issue_for_one_item_close_the_newer(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    fake.messages = [message("1732900001.000100", ALERT)]
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    fake.next_id = itertools.count(8)
    finds = []

    def find(data):
        finds.append(data)
        if len(finds) == 1:
            return {"issues": []}
        marked = f"x\n\n{data['marker']}\n"
        return {"issues": [
            {**issue_ref("ALI-8"), "title": "t", "description": marked, "created_at": "2026-11-29T10:00:02Z"},
            {**issue_ref("ALI-6"), "title": "t", "description": marked, "created_at": "2026-11-29T10:00:01Z"},
        ]}

    fake.on["find"] = find
    inputs.slack_sync(conn, fake, claim, False)
    (dup,) = fake.called("duplicate")
    assert (dup["keep"], dup["drop"], dup["label"]) == ("ALI-6", "ALI-8", "cf-sam")
    assert dup["comment"] == "cfl: duplicate of ALI-6, opened for the same Slack item at the same time; closed."
    (linked,) = events(conn, "input_linked")
    assert linked["issue"] == "ALI-6" and linked["duplicate_of"] == "ALI-8"


@pytest.mark.pg
def test_the_slack_cursor_never_passes_a_failed_message(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    claim = inputs.set_claim(conn, "slack", "#backend")
    t1, t2, t3 = "1732900001.000100", "1732900002.000100", "1732900003.000100"
    fake.messages = [message(t1, "fix one"), message(t2, "fix two"), message(t3, "fix three")]
    fake.on["sort"] = sorting({text: [item("task", text)] for text in ("fix one", "fix two", "fix three")})
    create = fake.create
    fake.on["link"] = lambda data: claude.ClaudeFailed("Linear is down") if data["title"] == "fix two" else create(data)
    report = inputs.slack_sync(conn, fake, claim, False)
    assert report["cursor"] == t1 and report["failed"] == 1
    (failed,) = events(conn, "inputs_sync_failed")
    assert failed["input"] == "slack" and failed["ref"] == f"C0123ABCD:{t2}:0" and "Linear is down" in failed["error"]

    fake.on["link"] = create
    sorted_before, linked_before = len(fake.called("sort")), len(fake.called("link"))
    report = inputs.slack_sync(conn, fake, claim, False)
    assert fake.called("slack")[1]["oldest"] == t1, "the cursor stopped at the last message before the failure"
    assert [m["text"] for m in fake.called("sort")[sorted_before]["messages"]] == ["fix two"]
    assert [link["title"] for link in fake.called("link")[linked_before:]] == ["fix two"]
    assert float(report["cursor"]) > float(t3), "every message is handled now"


@pytest.mark.pg
def test_slack_dry_run_writes_nothing(conn, fake):
    config.set_runtime(conn, "linear.team", "ALI")
    fake.messages = slack_messages()
    fake.on["sort"] = sorting({ALERT: [item("alert", "payments 5xx firing")]})
    report = inputs.run_once(conn, "slack", "#backend", None, ask=fake)["slack"]
    assert [w["kind"] for w in report["would_link"]] == ["alert"] and len(report["ignored"]) == 3
    assert fake.called("link") == [] and fake.called("find") == []
    assert conn.execute("SELECT count(*) FROM events WHERE kind LIKE 'input%'").fetchone() == (0,)


# the timer ---------------------------------------------------------------------------------------------


@pytest.mark.pg
def test_run_due_runs_each_due_claim_once_and_failures_are_events(conn, fake):
    inputs.set_claim(conn, "linear", "cf-backend")
    inputs.set_claim(conn, "slack", "#backend")
    fake.issues = [issue(1)]
    reports = inputs.run_due(conn, fake)
    assert list(reports) == ["linear", "slack:#backend"], "in key order"
    assert fake.called("slack") == [] and fake.called("sort") == [], "no model call for the Slack claim"
    assert reports["linear"]["added"] == ["CF-1"] and "linear.team" in reports["slack:#backend"]["error"]
    failed = [e for e in events(conn, "inputs_sync_failed") if e["key"] == "slack:#backend"]
    assert len(failed) == 1 and failed[0]["input"] == "slack" and "linear.team" in failed[0]["error"]
    assert [e["key"] for e in events(conn, "inputs_sync_started")] == ["linear", "slack:#backend"]
    calls = len(fake.calls)
    assert inputs.run_due(conn, fake) == {} and len(fake.calls) == calls, "not due yet"


@pytest.mark.pg
def test_max_per_sync_caps_what_one_run_claims_and_the_next_takes_the_rest(conn, fake):
    config.set_runtime(conn, "inputs.max_per_sync", 2)
    claim = inputs.set_claim(conn, "linear", "cf-backend")
    fake.issues = [issue(1), issue(2), issue(3)]
    assert inputs.run_due(conn, fake)["linear"]["added"] == ["CF-1", "CF-2"]
    assert inputs.run_claim(conn, claim, fake, dry_run=False)["added"] == ["CF-3"]


@pytest.mark.pg
def test_paused_stops_every_claim(conn, fake):
    inputs.set_claim(conn, "linear", "")
    config.set_runtime(conn, "paused", True)
    assert inputs.run_due(conn, fake) == {} and fake.calls == []
    assert events(conn, "inputs_sync_started") == []


@pytest.mark.pg
def test_run_due_opens_and_closes_its_own_connection(conn, pg_dsn, monkeypatch, fake):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    inputs.set_claim(conn, "linear", "")
    assert inputs.run_due(None, fake)["linear"]["added"] == []
    assert len(events(conn, "inputs_synced")) == 1
