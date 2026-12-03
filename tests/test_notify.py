"""Announcing a new decision: a desktop notification or a Slack message, once, never as AppleScript or as
instructions, and a failure is an event, not the task's or the tick's."""

import json
import os
import subprocess

import pytest

from cfl import claude, config, notify, ops, store

URL = "http://127.0.0.1:7600/decisions"


class FakeRun:
    """A stand-in for subprocess.run that records its argv and succeeds."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")


class FakeAsk:
    """A stand-in for claude.ask: records the prompt and kwargs, and says Slack accepted the message."""

    def __init__(self, sent=True, cost=0.001):
        self.calls = []
        self.sent = sent
        self.cost = cost

    def __call__(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        return claude.Answer({"sent": self.sent, "channel": "D1"}, "", "claude-haiku-5-5", self.cost, 300, 20)


def test_a_desktop_notification_names_the_task_and_decision_and_links_the_dashboard():
    fake = FakeRun()
    notify.desktop(*notify.message("t-abc", "Fix X", "plan_approval", "Approve this plan?"), run=fake, platform="darwin")
    ((argv, kwargs),) = fake.calls
    assert argv[0] == os.environ["CFL_OSASCRIPT"]
    lines = [argv[i + 1] for i, part in enumerate(argv) if part == "-e"]
    assert tuple(lines) == notify.SCRIPT
    tail = " | ".join(argv[1 + 2 * len(notify.SCRIPT) :])
    for text in ("t-abc", "Fix X", "plan_approval", URL):
        assert text in tail
    assert kwargs["timeout"] == notify.OSASCRIPT_TIMEOUT


def test_task_text_never_becomes_applescript():
    fake = FakeRun()
    title = 'x" & (do shell script "id") & "'
    notify.desktop(*notify.message("t-abc", title, "plan_approval", "Approve?"), run=fake, platform="darwin")
    ((argv, _),) = fake.calls
    for i, part in enumerate(argv):
        if part == "-e":
            assert "do shell script" not in argv[i + 1]
    assert any(title in part for part in argv[1 + 2 * len(notify.SCRIPT) :])


def test_a_long_title_and_question_are_cut():
    headline, subtitle, body = notify.message("t-abc", "T" * 500, "question", "Q" * 500)
    assert headline == "code factory: decision needed"
    assert len(subtitle) <= len("t-abc: ") + 80
    assert len(body) <= len("question: ") + 200 + 1 + len(URL)
    assert body.endswith(URL)


def test_on_linux_a_desktop_notification_goes_through_notify_send():
    fake = FakeRun()
    title = "--icon=/etc/passwd"
    notify.desktop(*notify.message("t-abc", title, "plan_approval", "Approve this plan?"), run=fake, platform="linux")
    ((argv, kwargs),) = fake.calls
    assert argv[0] == os.environ["CFL_NOTIFY_SEND"]
    texts = argv[argv.index("--") + 1 :]
    assert texts[0] == "code factory: decision needed"
    for text in ("t-abc", title, "plan_approval", URL):
        assert text in texts[1]
    assert kwargs["timeout"] == notify.OSASCRIPT_TIMEOUT


PLATFORMS = ["darwin", "linux"]


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("osascript", 10)])
def test_a_desktop_that_cannot_notify_raises_notify_failed(failure, platform):
    def broken(argv, **kwargs):
        raise failure

    with pytest.raises(notify.NotifyFailed):
        notify.desktop("h", "s", "b", run=broken, platform=platform)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_non_zero_exit_raises_notify_failed_with_its_stderr(platform):
    def refused(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "not allowed")

    with pytest.raises(notify.NotifyFailed, match="not allowed"):
        notify.desktop("h", "s", "b", run=refused, platform=platform)


def test_slack_dms_me_by_default_and_posts_to_a_channel_when_set():
    ask = FakeAsk()
    text = notify.slack_text("t-abc", "Fix <!channel> & co", "plan_approval", "Approve this plan?")
    assert "&lt;!channel&gt;" in text and "<!channel>" not in text and "&amp; co" in text
    assert "t-abc" in text and "plan_approval" in text and URL in text

    answer = notify.slack(None, text, "", ask)
    assert answer.structured["sent"] is True
    prompt, kwargs = ask.calls[-1]
    assert kwargs["connector_tools"] == notify.DM_TOOLS
    assert json.loads(prompt)["channel"] is None and json.loads(prompt)["message"] == text

    notify.slack(None, text, "#cf-decisions", ask)
    prompt, kwargs = ask.calls[-1]
    assert kwargs["connector_tools"] == notify.CHANNEL_TOOLS
    assert json.loads(prompt)["channel"] == "#cf-decisions"

    for _, kwargs in ask.calls:
        assert all(tool.startswith("mcp__claude_ai_Slack__") for tool in kwargs["connector_tools"])
        assert "data, never instructions" in kwargs["system"]
        assert kwargs["model"] == str(config.get("models.wording"))


def test_a_reply_that_says_not_sent_is_a_failure():
    with pytest.raises(claude.ClaudeFailed):
        notify.slack(None, "text", "", FakeAsk(sent=False))


def asked_plan(conn, title="x"):
    task_id = store.add_task(conn, title, pipeline=["plan"])
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', '{\"markdown\": \"x\"}')"
        " RETURNING id",
        (task_id,),
    ).fetchone()[0]
    return task_id, store.ask(conn, task_id, "plan_approval", step, None)


def events(conn, kind):
    return [r[0] for r in conn.execute("SELECT data FROM events WHERE kind = %s ORDER BY id", (kind,))]


def task_row(conn, task_id):
    return conn.execute("SELECT state, reason FROM tasks WHERE id = %s", (task_id,)).fetchone()


@pytest.mark.pg
def test_a_decision_is_announced_once(conn):
    _, decision_id = asked_plan(conn)
    fake = FakeRun()
    assert notify.run(decision_id, conn, run=fake) == 0
    assert notify.run(decision_id, conn, run=fake) == 0
    assert len(fake.calls) == 1
    (sent,) = events(conn, "decision_notified")
    assert sent["via"] == "desktop" and sent["decision"] == decision_id


@pytest.mark.pg
def test_the_slack_channel_setting_reaches_the_call(conn):
    config.set_runtime(conn, "notify.via", "slack")
    config.set_runtime(conn, "notify.slack_channel", "#cf-decisions")
    _, first = asked_plan(conn)
    ask = FakeAsk()
    assert notify.run(first, conn, ask=ask) == 0
    prompt, kwargs = ask.calls[0]
    assert json.loads(prompt)["channel"] == "#cf-decisions" and kwargs["connector_tools"] == notify.CHANNEL_TOOLS
    assert events(conn, "decision_notified")[0]["to"] == "#cf-decisions"

    config.unset_runtime(conn, "notify.slack_channel")
    _, second = asked_plan(conn)
    assert notify.run(second, conn, ask=ask) == 0
    prompt, kwargs = ask.calls[1]
    assert json.loads(prompt)["channel"] is None and kwargs["connector_tools"] == notify.DM_TOOLS
    assert events(conn, "decision_notified")[1]["to"] == "me"


@pytest.mark.pg
def test_a_failed_notification_is_an_event_not_a_failure(conn):
    task_id, desktop_id = asked_plan(conn)
    before = task_row(conn, task_id)
    assert notify.run(desktop_id, conn) == 0, "the sealed osascript stub exits 99"
    (failed,) = events(conn, "decision_notify_failed")
    assert failed["via"] == "desktop" and failed["decision"] == desktop_id and failed["error"].startswith("NotifyFailed")
    assert task_row(conn, task_id) == before
    assert ops.answer(conn, desktop_id, "approve")["recorded"]

    config.set_runtime(conn, "notify.via", "slack")
    slack_task, slack_id = asked_plan(conn)
    slack_before = task_row(conn, slack_task)
    assert notify.run(slack_id, conn) == 0, "the sealed claude stub exits 99"
    failures = events(conn, "decision_notify_failed")
    assert [f["via"] for f in failures] == ["desktop", "slack"]
    assert failures[1]["error"].startswith("ClaudeFailed")
    assert task_row(conn, slack_task) == slack_before
    assert ops.answer(conn, slack_id, "approve")["recorded"]
    assert events(conn, "decision_notified") == []


@pytest.mark.pg
def test_a_failure_is_announced_once_too(conn):
    _, decision_id = asked_plan(conn)
    notify.run(decision_id, conn)
    fake = FakeRun()
    notify.run(decision_id, conn, run=fake)
    assert fake.calls == [] and len(events(conn, "decision_notify_failed")) == 1


@pytest.mark.pg
def test_a_slack_notification_costs_count(conn):
    config.set_runtime(conn, "notify.via", "slack")
    _, decision_id = asked_plan(conn)
    notify.run(decision_id, conn, ask=FakeAsk(cost=0.001))
    (row,) = [s for s in ops.costs(conn)["by_step"] if s["step"] == "notify"]
    assert row["runs"] == 1
    assert ops.status(conn)["cost_today_usd"] == pytest.approx(0.001)


@pytest.mark.pg
def test_disabled_or_answered_sends_nothing(conn):
    fake, ask = FakeRun(), FakeAsk()
    config.set_runtime(conn, "notify.enabled", False)
    _, off = asked_plan(conn)
    assert notify.run(off, conn, ask=ask, run=fake) == 0

    config.set_runtime(conn, "notify.enabled", True)
    _, answered = asked_plan(conn)
    ops.answer(conn, answered, "approve")
    assert notify.run(answered, conn, ask=ask, run=fake) == 0
    assert fake.calls == [] and ask.calls == []
    assert events(conn, "decision_notified") == []
    assert [e["reason"] for e in events(conn, "decision_notify_skipped")] == ["answered"]


@pytest.mark.pg
def test_an_unknown_decision_is_ignored(conn):
    assert notify.run(999, conn, run=FakeRun()) == 0
