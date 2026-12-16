"""The dashboard: every value escaped, nothing external, and only an answer, a retry, a pause, resume or
stop, a claim's run request, or a tick request written."""

import base64
import hashlib
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import psycopg
import pytest

from cfl import claude, dashboard, db, inputs, ops, paths, store

XSS = "<script>alert(1)</script>"
ATTR = '"><img src=x onerror=alert(1)>'
ESCAPED_ATTR = "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;"
FORM = '<form method="post" action="/decision/1">'
PR_7 = "https://github.com/acme/actions/pull/7"
OWN = dashboard.SCRIPTS


def own(html):
    """The page without the dashboard's own two scripts, so a scan for `<script` or `http` sees only the data."""
    return html.replace(OWN, "")


def live_of(html):
    found = re.search(r'<meta name="cfl-live" content="(\w+)">', html)
    return found and found.group(1)


def hostile_status():
    waiting = hostile_listing()["tasks"][0] | {"state": "waiting", "running_seconds": 70, "pr_urls": ["javascript:alert(1)", PR_7]}
    failed = {"id": "t-2", "title": XSS, "state": "failed", "reason": ATTR, "repos": [], "pr_urls": []}
    running = {"id": "t-3", "title": "busy", "state": "running", "running_step": "develop", "running_seconds": 360}
    between = {"id": "t-4", "title": "between", "state": "running", "running_step": None, "running_seconds": None}
    ready = {
        "id": "t-5", "title": "queued", "state": "ready", "running_step": None,
        "reason": "waits for a free slot (concurrency.total = 3)",
    }  # fmt: skip
    done = {"id": "t-6", "title": "finished-and-gone", "state": "done", "running_step": None}
    return {
        "tasks_by_state": {
            "waiting": [waiting], "failed": [failed], "running": [running, between], "ready": [ready], "done": [done],
        },
        "open_decisions": 1,
        "cost_today_usd": 0.5,
        "factory_paused": True,
    }  # fmt: skip


def hostile_running():
    develop = {
        "id": 7,
        "task_id": "t-3",
        "title": XSS,
        "step": "develop",
        "round": 2,
        "repo": "acme/<b>x",
        "model": "a&b",
        "elapsed_seconds": 360,
        "log_tail": "</pre><script>alert(4)</script>",
    }
    linear = develop | {"id": 8, "task_id": "t-1", "step": "linear", "round": 1, "repo": None, "model": "haiku"}
    explain = {
        "kind": "explain",
        "decision_id": 1,
        "task_id": "t-1",
        "title": XSS,
        "model": "haiku",
        "elapsed_seconds": 12,
        "log_tail": "thinking",
    }
    sync = dict.fromkeys(("decision_id", "task_id", "title")) | {
        "kind": "claim sync", "model": "haiku", "elapsed_seconds": 30, "log_tail": "synced",
    }  # fmt: skip
    return {"steps": [develop, linear], "side": [explain, sync], "slots_total": 3}


def hostile_prs():
    base = {
        "unit_id": 1,
        "task_id": "t-1",
        "title": XSS,
        "task_state": "waiting",
        "repo": "acme/<b>x",
        "unit_state": "pr",
        "has_ready": True,
        "review_decision_id": None,
        "review_answer": None,
    }
    return [
        base
        | {
            "pr_url": PR_7,
            "status": "needs_you",
            "needs_you": True,
            "why": ATTR,
        },
        base
        | {
            "unit_id": 2,
            "pr_url": "https://evil.example/x",
            "status": "in_pipeline",
            "needs_you": False,
            "why": "waiting",
            "review_decision_id": 9,
        },
    ]


def hostile_tick():
    return {
        "last_tick_at": "2026-11-29T10:00:00+00:00",
        "last_tick_ago": 4,
        "last_tick_seconds": 0.2,
        "next_tick_in": 6,
        "requested": False,
        "last_error": XSS,
        "interval": 10,
    }


def hostile_claims():
    base = {"minutes": 15, "claimant": "cf-dana", "due": False}
    never = dict.fromkeys(("last_fired_ago", "last_fired_by", "last_fired_lookback", "last_run_ago", "last_run", "next_run_in"))
    linear = base | {
        "key": "linear",
        "source": "linear",
        "selector": "",
        "labels": [XSS, "cf-dana"],
        "kinds": None,
        "last_fired_ago": 300,
        "last_fired_by": ATTR,
        "last_fired_lookback": None,
        "last_run_ago": 290,
        "last_run": ATTR,
        "next_run_in": 600,
        "requested": False,
        "requested_lookback": None,
    }
    slack = base | never | {
        "key": 'slack:#a"><b>',
        "source": "slack",
        "selector": ATTR,
        "labels": None,
        "kinds": ["alert", "bug"],
        "requested": True,
        "requested_lookback": 1440,
        "due": True,
    }
    return [linear, slack]


def hostile_listing():
    task = {
        "id": "t-1",
        "title": XSS,
        "state": "waiting",
        "reason": ATTR,
        "kind": "bug",
        "repos": ["acme/<b>x"],
        "running_step": None,
        "age_seconds": 3700,
    }
    counts = dict.fromkeys(ops.ENDED_STATES, 0) | {"done": 120}
    return {
        "tasks": [task | {"state": "done"}],
        "state": "done",
        "page": 2,
        "per_page": 50,
        "total": 120,
        "counts": counts,
        "among": list(ops.ENDED_STATES),
    }


def hostile_decision(explanation_state="ready"):
    explanation = {
        "meaning": XSS,
        "summary": [XSS],
        "recommendation": ATTR,
        "options": [
            {"option": "<b>yes</b>", "pros": [ATTR], "cons": ["<i>slow</i>"]},
            {"option": "no", "pros": ["<u>safe</u>"], "cons": [XSS]},
        ],
    }
    return {
        "id": 1,
        "created_at": "2026-11-22T10:00:00+00:00",
        "task_id": "t-1",
        "title": XSS,
        "kind": "plan_approval",
        "question": "<b>why</b>?",
        "options": ["<b>yes</b>", "no"],
        "default_answer": ATTR,
        "step": "plan",
        "round": 1,
        "step_output": {
            "markdown": "</pre><script>x</script>",
            "summary": XSS,
            "units": [{"repo": XSS, "goal": XSS, "files": [], "depends_on": [], "touches_decision_paths": []}],
            "questions": [{"question": XSS, "suggested_answer": ATTR}],
        },
        "explanation": explanation if explanation_state == "ready" else None,
        "explanation_state": explanation_state,
        "answer": None,
        "answered_by": None,
        "answered_at": None,
    }


def hostile_task():
    return {
        "task": {
            "id": "t-1",
            "title": XSS,
            "body": ATTR,
            "reason": ATTR,
            "state": "waiting",
            "kind": "bug",
            "source": "pr",
            "source_ref": "https://evil.example/x",
            "repos": ["acme/actions"],
            "pipeline": ["plan", "develop"],
        },
        "log_tail": "</pre><script>alert(3)</script>",
        "units": [
            {"repo": "a", "branch": "b<b>", "pr_url": "javascript:alert(1)", "state": "pr"},
            {"repo": "a", "branch": "c", "pr_url": "https://github.com/acme/actions/pull/7"},
        ],
        "steps": [
            {
                "id": 1,
                "step": "plan",
                "round": 1,
                "state": "failed",
                "model": "a&b",
                "cost_usd": 0.1,
                "error": "<i>boom</i>",
                "started_at": "2026-11-22T10:00:00+00:00",
                "duration_s": 61.0,
                "log_tail": "</pre><script>alert(2)</script>",
            }
        ],
        "decisions": [
            {
                "id": 1,
                "kind": "question",
                "question": "<b>why</b>?",
                "options": ["<b>yes</b>", "no"],
                "answer": None,
                "answered_at": None,
            }
        ],
        "cost_usd": 0.1,
    }


def hostile_decisions():
    return {
        "decisions": [
            {
                "id": 1,
                "created_at": "2026-11-22T10:00:00+00:00",
                "task_id": "t-1",
                "title": XSS,
                "kind": "question",
                "question": "<b>why</b>?",
                "options": ["<b>yes</b>"],
                "default_answer": ATTR,
                "step": "plan",
                "round": 1,
                "step_output": {"plan": "</pre><script>x</script>"},
                "explanation": {"meaning": "<b>means</b>", "options": []},
                "explanation_state": "ready",
            },
            {**hostile_decision("explaining"), "id": 2},
        ]
    }


def hostile_costs():
    row = {"runs": 1, "cost_usd": 0.1, "avg_cost_usd": 0.1, "tokens_in": 10, "tokens_out": 5}
    return {
        "total": row,
        "by_step": [{"step": "<b>plan</b>", **row}],
        "by_model": [{"model": "a&b", **row}],
        "by_step_and_model": [{"step": "plan", "model": "a&b", **row}],
    }


def list_pages():
    failed = hostile_status()["tasks_by_state"]["failed"]
    return [
        dashboard.render_status(
            hostile_status(),
            hostile_running(),
            hostile_decisions()["decisions"],
            hostile_prs(),
            failed,
            ATTR,
            hostile_tick(),
            hostile_claims(),
        ),
        dashboard.render_task(hostile_task()),
        dashboard.render_decisions(hostile_decisions()),
        dashboard.render_costs(hostile_costs(), hostile_costs()),
        dashboard.render_prs(hostile_prs()),
        dashboard.render_history(hostile_listing(), [*hostile_prs(), pr_row(7, status="merged", needs_you=False)]),
        dashboard.render_claims(hostile_claims()),
    ]


def decision_pages():
    return [
        dashboard.render_decision(hostile_decision(), "tok<en>"),
        dashboard.render_decision(hostile_decision("explaining"), "tok", typed=XSS),
    ]


def all_pages():
    return [*list_pages(), *decision_pages()]


def test_untrusted_text_is_escaped_on_every_page():
    for html in all_pages():
        assert "<script" not in own(html)
        assert html.count(OWN) == 1
        assert "<img" not in html
        assert "onerror=" not in html.replace(ESCAPED_ATTR, "")
        assert "<b>" not in html and "<i>" not in html and "<u>" not in html
    status, task, decisions, costs, prs, history, claims, decision, explaining = all_pages()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in status
    assert ESCAPED_ATTR in status and ESCAPED_ATTR in task
    for shown in ("&lt;/pre&gt;&lt;script&gt;alert(4)&lt;/script&gt;", "acme/&lt;b&gt;x", "a&amp;b"):
        assert shown in status, shown
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in history and ESCAPED_ATTR in history
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in claims and ESCAPED_ATTR in claims
    assert "&lt;/pre&gt;&lt;script&gt;alert(2)&lt;/script&gt;" in task
    assert "&lt;b&gt;why&lt;/b&gt;?" in task and "&lt;b&gt;yes&lt;/b&gt;" in task
    assert "&lt;/pre&gt;&lt;script&gt;x&lt;/script&gt;" in decisions
    assert "&lt;b&gt;means&lt;/b&gt;" in decisions and "explaining" in decisions
    assert "a&amp;b" in costs and "&lt;b&gt;plan&lt;/b&gt;" in costs
    assert "acme/&lt;b&gt;x" in prs and ESCAPED_ATTR in prs
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in prs
    assert "&lt;/pre&gt;&lt;script&gt;x&lt;/script&gt;" in decision
    for shown in ("&lt;b&gt;yes&lt;/b&gt;", "&lt;i&gt;slow&lt;/i&gt;", "&lt;u&gt;safe&lt;/u&gt;", "&lt;b&gt;why&lt;/b&gt;?"):
        assert shown in decision, shown
    assert ESCAPED_ATTR in decision and "tok&lt;en&gt;" in decision
    assert "explaining…" in explaining and ESCAPED_ATTR in explaining
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in explaining, "what was typed comes back escaped"


def test_only_a_github_pr_url_becomes_a_link():
    html = own(dashboard.render_task(hostile_task()))
    assert 'href="https://github.com/acme/actions/pull/7"' in html
    assert 'href="javascript' not in html
    assert 'href="https://evil.example' not in html
    assert "https://evil.example/x" in html, "shown as escaped text"


def test_pages_push_updates_by_script_and_load_nothing_external():
    for html in all_pages():
        assert "http-equiv" not in html, "no timed reload: the page is pushed what changed"
        assert OWN in html
        assert live_of(html) in ("state", "tick")
        assert '<a class="refresh btn btn-small btn-quiet" href=""' in html and 'id="cfl-updates"' in html
    for html in list_pages():
        assert "<form" not in own(html) and "<button" not in own(html)
    for html in decision_pages():
        assert re.findall(r"<form[^>]*>", html) and set(re.findall(r"<form[^>]*>", html)) == {FORM}
    for html in all_pages():
        page = own(html).replace(ESCAPED_ATTR, "")  # the hostile text, escaped
        for banned in ("<script", "src="):
            assert banned not in page
        stripped = page.replace("https://github.com/acme/actions/pull/7", "").replace(
            "https://evil.example/x", ""
        )
        assert "http://" not in stripped and "https://" not in stripped
    costs = dashboard.render_costs(hostile_costs(), hostile_costs())
    assert "Notional" in costs and ops.COST_NOTE in costs


def test_a_decision_page_has_a_form_per_literal_option_and_one_for_free_text():
    html = dashboard.render_decision(hostile_decision(), "tok")
    assert html.count(FORM) == 2, "'no' is literal; '<b>yes</b>' reads as a placeholder; plus the free text"
    assert html.count('name="csrf" value="tok"') == 2
    assert '<textarea name="answer">' in html
    answered = {**hostile_decision(), "answer": "no", "answered_by": "dashboard-user", "answered_at": "2026-11-22"}
    done = dashboard.render_decision(answered, "tok")
    assert "<form" not in done and "dashboard-user" in done


def test_a_claude_edits_decision_page_shows_each_diff():
    diff = "--- a/.claude/x.md\n+++ b/.claude/x.md\n-<b>old</b>\n+new\n"
    pending = [{"path": ".claude/<x>.md", "diff": diff}, {"path": ".claude/y.md", "diff": "+y\n"}]
    decision = {
        **hostile_decision(),
        "kind": "claude_edits",
        "options": ["apply", "ignore"],
        "step_output": {"claude_pending": pending},
    }
    html = dashboard.render_decision(decision, "tok")
    assert "<h2>Diff</h2>" in html
    assert "<h3>.claude/&lt;x&gt;.md</h3>" in html and "<h3>.claude/y.md</h3>" in html
    assert "<pre>--- a/.claude/x.md\n+++ b/.claude/x.md\n-&lt;b&gt;old&lt;/b&gt;\n+new\n</pre>" in html
    assert 'value="apply"' in html and 'value="ignore"' in html
    assert "<b>old</b>" not in html


PR_7 = "https://github.com/acme/actions/pull/7"


def decision_of(kind, output, options=("approve", "ignore"), **changes):
    """A plain (not hostile) decision of `kind` over `output`, with a ready explanation."""
    return {
        "id": 1,
        "created_at": "2026-11-22T10:00:00+00:00",
        "task_id": "t-1",
        "title": "Fix x",
        "kind": kind,
        "question": "Q?",
        "options": list(options),
        "default_answer": None,
        "step": "plan",
        "round": 1,
        "step_output": output,
        "explanation": {"meaning": "It means this.", "options": []},
        "explanation_state": "ready",
        "answer": None,
        **changes,
    }


def block(html, start, end):
    return html.split(start, 1)[1].split(end, 1)[0]


def findings_of(html):
    return re.findall(r"<li>", block(html, '<ul class="findings">', "</ul>"))


def test_a_plan_decision_page_leads_with_the_task_and_folds_the_raw_plan():
    output = {
        "summary": "Two units.",
        "units": [
            {"repo": "acme/a", "goal": "do A", "files": ["x.py"], "depends_on": [], "touches_decision_paths": []},
            {"repo": "acme/b", "goal": "do B", "files": [], "depends_on": ["acme/a"], "touches_decision_paths": []},
        ],
        "questions": [{"question": "Q1", "suggested_answer": "A1"}],
        "markdown": "RAW PLAN",
    }
    explanation = {
        "meaning": "Approving starts develop.",
        "summary": ["p1"],
        "recommendation": "approve: fits the task",
        "options": [],
    }
    d = decision_of("plan_approval", output, ["approve", "reject"], explanation=explanation)
    html = dashboard.render_decision(d, "tok")

    story = block(html, '<div class="front story">', "</p>")
    assert "<h1>Approve the plan</h1>" in story and 'href="/task/t-1"' in story
    assert html.index('<div class="front story">') < html.index("<main>") + 40, "the story leads the page"
    units = " ".join(re.findall(r'<ol class="numbered">(.*?)</ol>', html, re.DOTALL))
    for shown in ("acme/a", "do A", "acme/b", "do B", "(after acme/a)"):
        assert shown in units, shown
    assert "<summary>What the step produced</summary>" in html.split("do A")[0]
    questions = block(html, '<details class="fold" open><summary>Questions (1)</summary>', "</details>")
    assert 'Q1 <span class="arrow" aria-hidden="true">→</span> <strong>A1</strong>' in questions
    assert "<strong>My view:</strong> approve: fits the task" in html
    assert "<h2>In short</h2>" not in html and "<h2>Plan</h2>" not in html
    folded = "<summary>Full plan (markdown)</summary>"
    assert "RAW PLAN" in html and "RAW PLAN" not in html.split(folded)[0]
    assert html.index("My view") < html.index('<div class="options actions">') < html.index('<textarea name="answer">')


TWO_UNITS = [
    {"repo": "acme/a", "goal": "do A", "files": ["x.py"], "depends_on": [], "touches_decision_paths": []},
    {"repo": "acme/b", "goal": "do B", "files": [], "depends_on": ["acme/a"], "touches_decision_paths": []},
]


def storied(summary=("Planned two units.", "Dashboard: story card on top"), options=(), **output):
    explanation = {
        "meaning": "Approving starts develop.",
        "summary": list(summary),
        "recommendation": "approve: fits",
        "options": list(options),
    }
    plan = {"summary": "Two units.", "units": TWO_UNITS, "markdown": "RAW PLAN", **output}
    return decision_of("plan_approval", plan, ["approve", "reject"], explanation=explanation)


def test_a_decision_page_has_one_heading_and_a_three_line_story():
    html = dashboard.render_decision(storied(), "tok")
    assert html.count("<h1") == 1 and "<h1>Approve the plan</h1>" in html
    assert html.split("<main>", 1)[1].count("Fix x") == 1, "the task's title is shown once, beside its name"
    story = block(html, '<div class="front story">', "</div></div>")
    assert story.count("<p") == 3
    first, second, third = re.findall(r"<p[^>]*>.*?</p>", story, re.DOTALL)
    assert "Fix x" in first and 'href="/task/t-1"' in first
    assert "So far:" in second and "Planned two units." in second
    assert "Decide now:" in third and "Approving starts develop." in third
    assert "Two units." not in html.split("<summary>Full step output (JSON)</summary>")[0]


def test_changes_and_short_questions_come_before_my_view_and_the_rest_is_folded():
    output = {"questions": [{"question": "Long question one about Send it", "suggested_answer": "Long answer one"}]}
    d = storied(("Planned two units.", "Dashboard: story card on top", "Explainer: short points"), **output)
    d["explanation"]["questions"] = [{"ask": "Wait for Send it?", "answer": "No, go ahead"}]
    html = dashboard.render_decision(d, "tok")
    changes = html.split("<h2>What changes</h2>", 1)[1]
    assert changes.startswith('<ol class="numbered">')
    listed = block(changes, "<ol", "</ol>")
    assert "<strong>Dashboard</strong>: story card on top" in listed
    assert "<strong>Explainer</strong>: short points" in listed
    opened = '<details class="fold" open><summary>Questions (1)</summary>'
    short = block(html, opened, "</details>")
    assert 'Wait for Send it? <span class="arrow" aria-hidden="true">→</span> <strong>No, go ahead</strong>' in short
    assert "Long question one" not in html.split("<summary>Questions in full</summary>")[0]
    assert "Long question one" in html.split("<summary>Questions in full</summary>")[1]
    assert "do A" not in html.split("<summary>What the step produced</summary>")[0]
    marks = [
        '<div class="front story">',
        "<h2>What changes</h2>",
        opened,
        "My view",
        '<div class="options actions">',
        '<textarea name="answer">',
        "<summary>What the step produced</summary>",
    ]
    places = [html.index(mark) for mark in marks]
    assert places == sorted(places) and len(set(places)) == len(places)
    for closed in ("What the step produced", "Questions in full"):
        assert f'<details class="fold"><summary>{closed}</summary>' in html, closed
    assert html.count('<details class="fold" open>') == 1
    assert '<details class="fold" open>' not in dashboard.render_decision(storied(), "tok")


def test_options_are_a_for_against_table_with_a_legend():
    options = [{"option": "approve", "pros": ["fast", "cheap"], "cons": ["risky"]}]
    html = dashboard.render_decision(storied(options=options), "tok")
    folded = block(html, '<details class="fold"><summary>Options, for and against</summary>', "</details>")
    assert "<th>Option</th><th>For</th><th>Against</th>" in folded
    assert '<span class="pro">fast<br>cheap</span>' in folded and '<span class="con">risky</span>' in folded
    reject = folded.split("<strong>reject</strong>")[1]
    assert '<span class="quiet">none</span>' in reject
    assert "Green: for. Red: against." in folded
    assert "+ fast" not in html


def test_a_summary_point_that_repeats_the_meaning_is_cut():
    d = storied(("Planned two units.", "Approving starts develop", "Two units change x."))
    html = dashboard.render_decision(d, "tok")
    assert html.count("Approving starts develop") == 1
    assert "Two units change x." in block(html.split("<h2>What changes</h2>")[1], "<ol", "</ol>")


SUGGESTED ="Q2: include X now. Other questions: as suggested."


def suggesting(text, **changes):
    explanation = {"meaning": "m", "recommendation": "edit Q2", "suggested_answer": text, "options": []}
    output = {"questions": [{"question": "Q1", "suggested_answer": "A1"}]}
    options = ["approve", "reject", "<what to change>"]
    return decision_of("plan_approval", output, options, **{"explanation": explanation, **changes})


def test_a_suggested_answer_gets_a_send_it_box():
    html = dashboard.render_decision(suggesting(SUGGESTED), "tok")
    assert f'<textarea name="answer" class="suggested">{SUGGESTED}</textarea>' in html
    assert "Send it" in html and 'type="submit" class="btn btn-you">Send it</button>' in html
    assert html.count(FORM) == 4, "approve, reject, Send it, free text"
    assert html.index("My view") < html.index('class="suggested"')
    assert html.index('class="suggested"') < html.index('<div class="options actions">') < html.index('<textarea name="answer">')
    assert html.index('class="suggested"') < html.index("<h2>Your answer</h2>")
    answered = suggesting(SUGGESTED, answer="approve", answered_by="dashboard-user", answered_at="2026-11-22")
    done = dashboard.render_decision(answered, "tok")
    assert "<form" not in done and "Send it" not in done and 'class="suggested"' not in done


def test_a_suggested_answer_without_a_view_line_leads_the_choices():
    d = suggesting(SUGGESTED)
    d["explanation"]["recommendation"] = ""
    html = dashboard.render_decision(d, "tok")
    assert "My view" not in html
    assert html.index('class="suggested"') < html.index('<div class="options actions">')


def test_no_suggested_answer_no_send_it_button():
    cases = [
        suggesting(""),
        suggesting("   "),
        suggesting(None),
        suggesting("", explanation_state="explaining"),
        suggesting("", explanation=None),
    ]
    missing = suggesting("")
    del missing["explanation"]["suggested_answer"]
    for d in [*cases, missing]:
        html = dashboard.render_decision(d, "tok")
        assert "Send it" not in html and 'class="suggested"' not in html
        assert html.count(FORM) == 3, "approve, reject and the free text"
    explaining = suggesting(SUGGESTED, explanation_state="explaining", explanation=None)
    assert "Send it" not in dashboard.render_decision(explaining, "tok")


def test_a_suggested_answer_is_escaped():
    html = own(dashboard.render_decision(suggesting(XSS + ATTR + "</textarea>"), "tok"))
    assert "<script" not in html and "<img" not in html
    assert html.count("</textarea>") == 2, "the suggested box and the free text, no more"
    suggested = html.split('class="suggested">', 1)[1].split("</textarea>", 1)[0]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in suggested and ESCAPED_ATTR in suggested


def test_a_decision_whose_explainer_gave_no_summary_or_recommendation_shows_the_meaning_and_options():
    explanation = {
        "meaning": "It means this.",
        "summary": [],
        "recommendation": "",
        "options": [{"option": "approve", "pros": ["fast"], "cons": ["risky"]}],
    }
    d = decision_of("plan_approval", {"markdown": "x"}, ["approve", "reject"], explanation=explanation)
    html = dashboard.render_decision(d, "tok")
    assert "It means this." in html
    assert "no explanation" not in html
    assert "My view" not in html and "<h2>In short</h2>" not in html
    table = block(html, "<summary>Options, for and against</summary>", "</details>")
    assert '<span class="pro">fast</span>' in table and '<span class="con">risky</span>' in table
    page =dashboard.render_decisions({"decisions": [d]})
    assert "It means this." in page and "My view" not in page


def test_a_review_dispute_page_shows_each_finding_on_one_line_then_develops_reply():
    output = {
        "summary": "still missing a test",
        "findings": [
            {"id": "F1", "severity": "blocking", "file": "a.py", "line": 4, "text": "no test for x", "already_on_base": False},
            {"id": "F2", "severity": "nit", "file": "b.py", "line": 0, "text": "y" * 500, "already_on_base": True},
        ],
    }
    d = decision_of(
        "review_dispute",
        output,
        ["ship", "another_round"],
        step="review",
        round=3,
        develop_reply="Added the test; F2 predates this change",
    )
    html = dashboard.render_decision(d, "tok")
    assert "<blockquote>still missing a test</blockquote>" in html
    assert len(findings_of(html)) == 2
    assert "<strong>blocking</strong> a.py:4 no test for x" in html
    second = block(html, '<ul class="findings">', "</ul>").split("</li>")[1]
    assert "<strong>nit</strong> b.py " in second and "y" * dashboard.LINE_CHARS + "…" in second
    assert "(already on base)" in second
    reply = "<h3>Develop's reply</h3><p>Added the test; F2 predates this change</p>"
    assert html.index(reply) > html.index("</ul>", html.index('<ul class="findings">'))
    actions = block(html, '<div class="options actions">', "</div>")
    assert 'value="ship"' in actions and 'value="another_round"' in actions
    none = dashboard.render_decision({**d, "develop_reply": None}, "tok")
    assert "develop left no summary" in none


def test_a_pr_human_review_page_shows_the_pr_or_the_operator_edits():
    html = dashboard.render_decision(decision_of("pr_human_review", {"pr_url": PR_7}, ["approved", "<what is wrong>"]), "tok")
    assert "Ready for review" in html and f'href="{PR_7}"' in html

    edits = {"operator_edits": [{"path": ".claude/x.md", "change": "add y"}], "pr_url": PR_7}
    html = dashboard.render_decision(decision_of("pr_human_review", edits), "tok")
    numbered = " ".join(re.findall(r'<ol class="numbered">(.*?)</ol>', html, re.DOTALL))
    assert "<strong>.claude/x.md</strong>: add y" in numbered
    assert "The PR stays a draft" in html


def test_review_dispute_and_pr_human_review_pages_escape_untrusted_text():
    dispute = decision_of(
        "review_dispute",
        {"summary": XSS, "findings": [{"severity": ATTR, "file": XSS, "line": 1, "text": XSS}]},
        develop_reply=XSS,
    )
    human = decision_of(
        "pr_human_review",
        {
            "pr_url": "javascript:alert(1)",
            "note": XSS,
        },
    )
    edits = decision_of(
        "pr_human_review", {"operator_edits": [{"path": XSS, "change": XSS}], "pr_url": "javascript:alert(1)"}
    )
    for d in (dispute, human, edits):
        html = own(dashboard.render_decision(d, "tok"))
        assert "<script" not in html and "<img" not in html
        assert "onerror=" not in html.replace(ESCAPED_ATTR, "")
        assert 'href="javascript' not in html and 'href="https://evil.' not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_a_decision_without_the_new_fields_still_renders():
    d = decision_of("plan_approval", None, ["approve", "<what to change>"])
    d["explanation"] = {"meaning": "It means this.", "options": [{"option": "approve", "pros": ["p"], "cons": []}]}
    html = dashboard.render_decision(d, "tok")
    assert "My view" not in html and "<h2>In short</h2>" not in html
    assert "<summary>What the step produced</summary>" in html, "the Asked line is all it holds"
    assert "<summary>Questions in full</summary>" not in html
    assert "It means this." in html
    assert html.count("<form") == 2, "one literal option plus the free text"
    same = {**d, "question": "It means this."}
    assert "<summary>What the step produced</summary>" not in dashboard.render_decision(same, "tok"), "no empty fold"

    bare = decision_of("pr_human_review", {"pr_url": PR_7})
    html = dashboard.render_decision(bare, "tok")
    assert "Ready for review" in html


def test_closed_is_its_own_filter_apart_from_failed():
    listing = hostile_listing()
    listing["counts"] = dict.fromkeys(ops.ENDED_STATES, 0) | {"failed": 2, "closed": 3}
    html = dashboard.render_history(listing, [])
    assert re.search(r'<a class="chip" href="/history\?state=closed">closed <span class="n count">3</span></a>', html)
    assert re.search(r'<a class="chip" href="/history\?state=failed">failed <span class="n count">2</span></a>', html)


def test_a_task_links_its_linear_issue_and_only_a_linear_url_becomes_a_link():
    url = "https://linear.app/acme/issue/CF-12/x"
    listing = hostile_listing()
    listing["tasks"][0] |= {"linear_issue_id": "CF-12", "linear_issue_url": url}
    detail = hostile_task()
    detail["task"] |= {"linear_issue_id": "CF-12", "linear_issue_url": url}
    for html in (dashboard.render_history(listing, []), dashboard.render_task(detail)):
        assert f'href="{url}"' in html and ">CF-12</a>" in html

    listing["tasks"][0]["linear_issue_url"] = "javascript:alert(1)"
    detail["task"]["linear_issue_url"] = "javascript:alert(1)"
    for html in (dashboard.render_history(listing, []), dashboard.render_task(detail)):
        assert 'href="javascript' not in html
        assert "CF-12" in html, "shown as text"


def pr_row(number, **changes):
    row = hostile_prs()[0] | {"pr_url": f"https://github.com/acme/actions/pull/{number}", "title": "t"}
    return row | {"why": "w"} | changes


def section_of(html, start, end):
    return html[html.index(f'id="{start}"') : html.index(f'id="{end}"')]


def test_the_board_puts_your_desk_first_then_the_line():
    html = list_pages()[0]
    order = [html.index(f'id="{s}"') for s in ("factory", "needs-you", "finished", "line", "also-running")]
    assert order == sorted(order)
    for gone in ('id="tick"', 'id="claims"', 'id="all-tasks"', 'id="prs"', 'class="tile'):
        assert gone not in html, gone
    assert "finished-and-gone" not in html, "a done task is on the board only in Finished today"
    factory, needs, _, line, side = (html[a:b] for a, b in zip(order, [*order[1:], len(html)], strict=True))
    assert "1 of 3 slots" in factory and "Factory paused" in factory
    for shown in (
        "6m", "&lt;/pre&gt;&lt;script&gt;alert(4)&lt;/script&gt;", "acme/&lt;b&gt;x", "a&amp;b", 'href="/task/t-3"',
        "Waiting for you", "Working", "Stopped", "Starting",
    ):  # fmt: skip
        assert shown in line, shown
    starting = line.index('scope="colgroup">Starting<')
    assert line.index('href="/task/t-4"') < starting < line.index('href="/task/t-5"'), "between steps works, ready starts"
    assert 'href="/decision/1"' in side and "Reading the claims" in side
    assert 'href="/decision/1"' in needs and ESCAPED_ATTR in needs, "the failed task's reason is in needs you"
    assert "Approve the plan" in needs and 'href="javascript' not in html
    assert "<form" not in html and "<button" not in html


def test_the_board_says_the_day_in_one_sentence():
    say = dashboard.say_today
    assert say(0, 0, 0, 0, False) == "Nothing needs you. Nothing is on the line."
    assert say(1, 0, 0, 0, False, on_line=1) == "<strong>1 thing needs you.</strong>"
    assert say(3, 2, 1, 4, True, on_line=6) == (
        "<strong>3 things need you.</strong> 2 tasks are working and 1 is starting. 4 finished today."
        " The factory is paused."
    )
    assert say(0, 0, 2, 0, False, on_line=2) == "Nothing needs you. 2 tasks are starting."


def test_a_waiting_lane_and_its_queue_row_say_what_for_in_a_line():
    url = "https://github.com/acme/actions/pull/{}".format
    question = "Approve PR #6 for merge? Approved means you merge it on GitHub. Describing a problem sends it back."
    older = hostile_decision() | {"id": 5, "task_id": "t-5", "name": "older", "kind": "plan_approval",
                                  "question": question, "explanation": None, "explanation_state": "failed"}  # fmt: skip
    merge = hostile_decision() | {
        "id": 6, "task_id": "t-1", "name": "percent-split", "kind": "pr_human_review", "question": question,
        "created_at": "2026-11-23T10:00:00+00:00", "step_output": {"pr_url": url(6)},
    }  # fmt: skip
    html = dashboard.render_status(hostile_status(), hostile_running(), [older, merge])
    then = section_of(html, "then", "finished")
    assert f'percent-split: <a class="pr-link" href="{url(6)}" title="{url(6)}">actions #6</a> is ready for review' in then
    assert question not in then, "one short line, not the whole question"
    line = html.split('id="line"', 1)[1]
    assert f'waits for you to merge <a class="pr-link" href="{url(6)}"' in line
    assert "held: decision" not in line
    assert dashboard.short_line(question) == "Approve PR #6 for merge? Approved means you merge it on GitHub."
    assert dashboard.short_line("x" * 200).endswith("…") and len(dashboard.short_line("x" * 200)) == 120
    plant = section_of(html, "factory", "needs-you")
    assert plant.index('class="plant-main"') < plant.index("slots") < plant.index('class="plant-more"')
    assert plant.index('class="plant-more"') < plant.index('href="/claims"') and "today (notional)" in plant


def test_a_lane_lights_the_station_its_task_is_at():
    columns = dashboard.columns_for([["explore", "plan", "develop"], ["plan", "develop", "scan", "review"]])
    assert columns == ["explore", "plan", "develop", "scan", "review"], "your own step sits after the one before it"
    task = {"id": "t-1", "state": "waiting", "reason": "decision: plan_approval", "pipeline": ["plan", "develop", "review"],
            "at_step": "plan"}  # fmt: skip
    cells = dashboard.lane_cells(task, {"plan": "finished"}, columns, False)
    assert 'aria-label="plan: approve"' in cells and "at-you" in cells
    assert cells.count('<div class="station absent">') == 1, "explore isn't in this pipeline"
    assert '<div class="station through"' in cells, "the track runs through scan, which it skips"
    running = task | {"state": "running", "running_step": "develop", "running_seconds": 240}
    cells = dashboard.lane_cells(running, {"plan": "finished"}, columns, False)
    assert 'aria-label="plan: done"' in cells and 'aria-label="develop: 4m"' in cells and "at-run" in cells
    failed = task | {"state": "failed", "at_step": "review"}
    cells = dashboard.lane_cells(failed, {"plan": "finished", "develop": "finished", "review": "failed"}, columns, False)
    assert 'aria-label="review: failed"' in cells and '<div class="station through passed">' in cells
    ready = task | {"state": "ready", "at_step": None}
    assert 'aria-label="plan: next"' in dashboard.lane_cells(ready, {}, columns, False)
    new = {"id": "t-2", "state": "new", "pipeline": None}
    assert "classifying…" in dashboard.lane_cells(new, {}, columns, False)


def test_the_factory_bar_has_one_tick_line_and_a_claims_line():
    tick = dashboard.tick_line(hostile_tick(), "tok")
    assert f"last tick {dashboard.fmt_age(4)} ago, next in 6s" in tick
    assert tick.count('<form class="inline" method="post" action="/tick">') == 1 and 'value="tok"' in tick
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in tick and "<script" not in tick
    assert "a tick is requested" not in tick
    assert "a tick is requested" in dashboard.tick_line(dict(hostile_tick(), requested=True), None)
    bare = dashboard.tick_line(None, None)
    assert "no tick yet" in bare and "<form" not in bare

    line = dashboard.claims_line(hostile_claims(), False)
    assert 'href="/claims"' in line and "2 claims, next run on the next tick" in line
    quiet = [hostile_claims()[0], hostile_claims()[1] | {"requested": False, "due": False, "next_run_in": 900}]
    assert "2 claims, next run in 10m" in dashboard.claims_line(quiet, False)
    assert "1 claim, next run in 10m" in dashboard.claims_line(quiet[:1], False)
    assert "no claims" in dashboard.claims_line([], False)
    assert "paused" in dashboard.claims_line(hostile_claims(), True)


def test_needs_you_lists_prs_that_need_a_person_once():
    url = "https://github.com/acme/actions/pull/{}".format
    a = pr_row(8, status="needs_you", needs_you=True)
    b = pr_row(9, status="in_pipeline", needs_you=False)
    c = pr_row(10, status="needs_you", needs_you=True, review_decision_id=5)
    merged = pr_row(11, status="merged", needs_you=False)
    decision = hostile_decision() | {
        "id": 5,
        "kind": "pr_human_review",
        "step_output": {"pr_url": url(10), "github_tier": "human-review"},
    }
    html = dashboard.render_status(hostile_status(), hostile_running(), [decision], [b, a, c])
    needs = section_of(html, "needs-you", "finished")
    assert needs.count(f'href="{url(8)}"') == 1
    assert needs.count(f'href="{url(10)}"') == 1, "the decision line"
    assert url(9) not in html

    page = dashboard.render_prs([a, b, c, merged])
    assert 'class="tab tab-on" href="/prs"' in page
    positions = [page.index(url(n)) for n in (8, 10, 9)]
    assert positions == sorted(positions) and url(11) not in page
    for shown in ('pr pr-needs-you"', 'pr pr-in-pipeline"', 'href="/decision/5"'):
        assert shown in page, shown


def test_the_pr_row_shows_the_recheck_with_main_and_a_failed_one_needs_you():
    url = "https://github.com/acme/actions/pull/{}".format
    comment = url(8) + "#issuecomment-5"
    failed = pr_row(
        8, status="needs_you", needs_you=True, recheck="failed", recheck_base="abcdef1",
        recheck_note="main moved (abcdef1): checks fail; don't merge this PR as is", recheck_comment_url=comment,
    )  # fmt: skip
    conflict = pr_row(
        9, status="needs_you", needs_you=True, recheck="conflict", recheck_base="1234567",
        recheck_note="merging it conflicts in src/a.py",
    )  # fmt: skip
    decided = pr_row(
        10, status="needs_you", needs_you=True, review_decision_id=5, recheck="failed",
        recheck_base="7654321", recheck_note="main moved (7654321): checks fail",
        why="main moved (7654321): checks fail; don't merge this PR as is",
    )  # fmt: skip
    plain = pr_row(11, status="needs_you", needs_you=True, review_decision_id=6, recheck="passed",
                   recheck_base="aaaaaaa", recheck_note="checks pass with main (aaaaaaa)")  # fmt: skip
    running = pr_row(12, status="in_pipeline", needs_you=False, recheck="running")
    broken = pr_row(13, status="in_pipeline", needs_you=False, recheck="broken")
    none = pr_row(14, status="in_pipeline", needs_you=False)  # a row from before rechecks

    page = dashboard.render_prs([failed, conflict, decided, plain, running, broken, none])
    assert "<th>main</th>" in page and page.index("<th>status</th>") < page.index("<th>main</th>") < page.index("<th>why</th>")
    for shown in (
        "fails with main abcdef1", 'tag-main-failed"', "conflicts with main 1234567",
        'tag-main-conflict"', "passes with main aaaaaaa", 'tag-main-passed"',
        "rechecking with main", 'tag-main-running"', "recheck couldn't run",
        'tag-main-broken"', 'tag-main-none"',
        f'<a href="{comment}">comment</a>', 'title="main moved (abcdef1): checks fail; don&#x27;t merge this PR as is"',
    ):  # fmt: skip
        assert shown in page, shown

    decision = hostile_decision() | {
        "id": 5, "kind": "pr_human_review", "step_output": {"pr_url": url(10), "github_tier": "human-review"},
    }  # fmt: skip
    other = hostile_decision() | {
        "id": 6, "kind": "pr_human_review", "step_output": {"pr_url": url(11), "github_tier": "human-review"},
    }  # fmt: skip
    html = dashboard.render_status(hostile_status(), hostile_running(), [decision, other], [failed, conflict, decided, plain, none])
    needs = section_of(html, "needs-you", "finished")
    assert needs.count(f'href="{url(8)}"') == 1 and needs.count(f'href="{url(9)}"') == 1
    assert needs.count(f'href="{url(10)}"') == 2, "the decision line, and the PR line for its failed recheck"
    assert "main moved (7654321)" in needs
    assert needs.count(f'href="{url(11)}"') == 1, "a passing recheck adds no second line"
    assert url(14) not in needs

    hostile = pr_row(
        15, status="needs_you", needs_you=True, recheck="failed", recheck_base=ATTR,
        recheck_note=ATTR, recheck_comment_url='"><script>alert(1)</script>',
    )  # fmt: skip
    page = dashboard.render_prs([hostile])
    assert "<script" not in own(page) and "<img" not in page and ESCAPED_ATTR in page
    body = page.split("</header>", 1)[1].replace('<a href="">Refresh</a>', "")  # the page's own Refresh links
    assert 'href=""' not in body and "comment</a>" not in page, "only a GitHub comment url becomes a link"


def test_task_labels_say_what_really_happens():
    label = dashboard.task_label
    develop = {"state": "running", "running_step": "develop", "running_seconds": 360}
    assert label(develop, False) == "running - develop 6m"
    assert label(develop, True).startswith("running - develop"), "a step that runs finishes while paused"
    assert label({"state": "running"}, False) == "between steps"
    assert label({"state": "running"}, True) == "held: factory paused"
    assert label({"state": "waiting", "reason": "decision: plan_approval"}, False) == "held: decision (plan_approval)"
    slot = "waits for a free slot (concurrency.total = 3)"
    assert label({"state": "ready", "reason": slot}, False) == f"held: {slot}"
    assert label({"state": "ready", "reason": None}, False) == "ready: starts on the next tick"
    assert label({"state": "new"}, False) == "new: classify starts on the next tick"
    assert label({"state": "paused"}, False) == "paused by a person"
    assert label({"state": "done"}, False) == "done"

    up_next = list_pages()[0]
    up_next = up_next[up_next.index('id="line"') :]
    assert "</span> running</span>" not in up_next
    assert "held: factory paused" in up_next, "hostile_status() is paused"
    detail = hostile_task()
    detail["task"] |= {"state": "running"}
    detail["steps"][0] |= {"step": "develop", "state": "running", "duration_s": 61.0}
    assert "running - develop 1m" in dashboard.render_task(detail)


def test_safe_to_restart_is_the_cfl_status_line():
    html = dashboard.render_status(hostile_status(), hostile_running(), restart_text=ATTR)
    factory = section_of(html, "factory", "needs-you")
    assert ESCAPED_ATTR in factory


def test_history_lists_ended_tasks_and_merged_or_closed_prs():
    merged = pr_row(11, status="merged", needs_you=False)
    open_pr = pr_row(8, status="needs_you", needs_you=True)
    assert dashboard.pr_ended(merged) and dashboard.pr_ended(pr_row(12, status="closed", needs_you=False))
    assert dashboard.pr_ended(pr_row(13, status="in_pipeline", needs_you=False, task_state="closed"))
    assert not dashboard.pr_ended(open_pr)

    html = dashboard.render_history(hostile_listing(), [merged, open_pr])
    assert "actions/pull/11" in html and "actions/pull/8" not in html
    chips = re.findall(r'class="chip[^"]*"[^>]*>(\w+) <span class="n count">', html)
    assert chips == ["all", *ops.ENDED_STATES]
    assert 'href="/history?state=done&amp;page=1"' not in html and 'href="/history?state=done"' in html
    assert 'href="/history?state=done&amp;page=3"' in html
    assert tab_on(html, "/history")


def test_every_pr_status_has_a_label_and_a_lamp_and_a_closed_pr_shows_as_closed():
    assert set(dashboard.PR_KINDS) == set(ops.PR_STATUSES)
    badge = dashboard.pr_badge("closed")
    assert 'pr pr-closed"' in badge and "lamp-off" in badge and "closed" in badge


def test_the_claims_section():
    html = dashboard.render_claims(hostile_claims(), "tok")
    claims = html[html.index('id="claims"') : html.index("</main>")]
    assert claims.count('action="/claim/run">') == 1, "the requested Slack row has none"
    assert 'name="csrf" value="tok"' in claims and 'name="key" value="linear"' in claims
    for shown in (
        "in ~10m", "every 15 min", "alert, bug", "all", "requested: on the next tick (reads back 1d 0h)", "5m ago",
        "Run now by",
    ):
        assert shown in claims, shown
    assert "<script" not in claims and "<img" not in claims and "<b>" not in claims
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in claims and ESCAPED_ATTR in claims

    slack = hostile_claims()[1] | {"requested": False}
    form = dashboard.claims_section([slack], "tok")
    assert 'name="minutes"' in form and dashboard.esc(slack["key"]) in form and "<b>" not in form
    assert 'name="minutes"' not in dashboard.claims_section([hostile_claims()[0]], "tok")
    assert "runs when the factory resumes" in dashboard.claims_section([hostile_claims()[1]], "tok", paused=True)
    assert "<form" not in dashboard.claims_section(hostile_claims()[:1])
    assert "No claims" in dashboard.claims_section([])


def test_the_tick_clock_says_when_it_ticked_and_wakes_the_loop_once_asked():
    clock = dashboard.TickClock(10)
    assert clock.view()["next_tick_in"] is None and clock.view()["last_tick_ago"] is None
    now = datetime.now(UTC)
    clock.ticked(now - timedelta(seconds=3), 0.5)
    view = clock.view(now)
    assert view["next_tick_in"] == 8 and view["last_tick_ago"] == 3 and view["last_error"] is None
    assert view["interval"] == 10 and view["requested"] is False
    clock.request()
    assert clock.view(now)["requested"] is True
    assert clock.wait() is True, "a request wakes the loop at once"
    assert clock.view(now)["requested"] is False


def test_the_theme_is_a_cookie_that_only_names_light_or_dark():
    assert dashboard.themed("<html>x", "dark") == '<html data-theme="dark">x'
    assert dashboard.themed("<html>x", "evil") == "<html>x"
    assert dashboard.themed("<html><html>", "light") == '<html data-theme="light"><html>'


def tab_on(html, href):
    return f'<a class="tab tab-on" href="{href}" aria-current="page">' in html


def test_every_page_has_the_bar_its_tab_and_the_style_guides_lamps():
    for html in all_pages():
        assert '<header class="bar">' in html and 'nav class="places"' in html
        assert 'href="/theme?set=dark"' in html
    status, task, decisions, costs, prs, history, claims, decision, explaining = all_pages()
    tabs = (
        (status, "/"), (task, "/"), (decisions, "/decisions"), (costs, "/costs"), (prs, "/prs"),
        (history, "/history"), (claims, "/claims"),
    )  # fmt: skip
    for html, href in tabs:
        assert tab_on(html, href), href
    assert tab_on(decision, "/decisions") and tab_on(explaining, "/decisions")
    assert 'class="tab tab-on"' not in dashboard.page("Not found", "<p>x</p>")

    style = dashboard.STYLE
    assert style == paths.DASHBOARD_CSS.read_text(encoding="utf-8")
    for needed in (":root", "--ink", "--you", "@media (prefers-color-scheme: dark)", ':root[data-theme="dark"]',
                   "prefers-reduced-motion"):  # fmt: skip
        assert needed in style, needed
    for state in ops.TASK_STATES:
        assert f".lamp-{dashboard.STATE_LAMPS[state]}" in style, state
    for status in ops.PR_STATUSES:
        assert f".lamp-{dashboard.PR_LAMPS[status]}" in style and status in dashboard.PR_LABELS, status
    for banned in ("url(", "@import", "@font-face", "src", "http"):
        assert banned not in style, banned
    assert set(dashboard.DECISION_LABELS) == set(dashboard.DECISION_NOTES) == set(store.QUESTIONS)
    assert set(dashboard.WAITS_FOR) == set(store.QUESTIONS)
    assert dashboard.DECISION_LABELS["pr_human_review"] == "Approve and merge the PR on GitHub"
    for html in all_pages():
        assert not re.search("[\U0001F300-\U0001FAFF\u2600-\u27BF]", own(html).replace(XSS, "")), "no emoji: lamps"

    assert 'class="btn btn-option"' in decision
    assert '<button type="submit" class="btn btn-go">Answer</button>' in decision
    assert decision.count(FORM) == 2


def test_a_task_page_shows_its_pipeline_and_what_waits_for_the_developer_first():
    detail = hostile_task()
    detail["task"] |= {"state": "running", "pipeline": ["plan", "develop", "review"]}
    detail["log_tail"] = "live line\n"
    steps = (
        (1, "classify", "finished"),
        (2, "plan", "failed"),
        (3, "plan", "finished"),
        (4, "develop", "running"),
        (5, "linear", "failed"),
    )
    detail["steps"] = [
        {"id": i, "step": step, "round": 1, "state": state, "log_tail": f"{step} log\n"} for i, step, state in steps
    ]
    html = dashboard.render_task(detail)
    strip = dashboard.pipeline_strip(detail["task"], detail["steps"])
    assert strip in html
    for station in ('aria-label="plan: done"', 'aria-label="develop: ', 'class="station last"'):
        assert station in strip, station
    assert "linear" not in strip and "classify" not in strip, "only the task's own steps are stations"
    assert html.index("Waiting for you") < html.index('id="steps"')
    assert html.index('href="/decision/1"') < html.index('id="steps"')
    assert 'id="live-log"' in html and '<pre class="log">live line' in html
    assert "<details open>" in html


def test_every_page_updates_except_error_pages_and_a_refused_form():
    assert live_of(dashboard.render_status(hostile_status(), hostile_running())) == "tick"
    assert live_of(dashboard.render_claims(hostile_claims())) == "tick"

    detail = hostile_task()
    detail["steps"][0]["state"] = "running"
    assert live_of(dashboard.render_task(detail)) == "tick", "a step runs: the log follows the ticks"
    detail["steps"][0]["state"] = "finished"
    for state in ("done", "failed", "waiting"):
        detail["task"] |= {"state": state}
        html = dashboard.render_task(detail, csrf="tok")
        assert live_of(html) == "state" and OWN in html, state

    for html in (
        dashboard.render_history(hostile_listing(), hostile_prs()),
        dashboard.render_prs(hostile_prs()),
        dashboard.render_costs(hostile_costs(), hostile_costs()),
        dashboard.render_decisions(hostile_decisions()),
        dashboard.render_decision(hostile_decision(), "tok"),
    ):
        assert live_of(html) == "state"

    refused = dashboard.render_decision(hostile_decision(), "tok", error=ATTR, typed="hi")
    assert ESCAPED_ATTR in refused
    for html in (
        dashboard.render_task(hostile_task(), "tok", error="x"),
        refused,
        dashboard.page("Not found", "<p>x</p>", live=None),
    ):
        assert "<script" not in html and "cfl-live" not in html and "http-equiv" not in html
        assert '<a class="refresh btn btn-small btn-quiet" href=""' in html, "a plain Refresh link works with scripts off"

    live = dashboard.render_status(hostile_status(), hostile_running())
    stamped = dashboard.stamped(live, 7)
    assert stamped.count('<meta name="cfl-gen" content="7">') == 1
    assert stamped.index('<meta name="cfl-gen"') < stamped.index('<meta name="cfl-live"')
    still = dashboard.page("Not found", "<p>x</p>", live=None)
    assert dashboard.stamped(still, 7) == still


def test_the_csp_allows_only_the_dashboards_two_scripts():
    csp = dashboard.SECURITY_HEADERS["Content-Security-Policy"]
    assert csp.startswith("default-src 'none'")
    directives = {d.split()[0]: d.split()[1:] for d in csp.split("; ")}

    def sha(text):
        return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"

    assert set(directives["script-src"]) == {sha(dashboard.IDIOMORPH), sha(dashboard.SCRIPT)}
    assert "connect-src 'self'" in csp
    assert "unsafe-eval" not in csp and "http" not in csp
    assert "'unsafe-inline'" not in directives["script-src"] and "'self'" not in directives["script-src"]


def test_the_vendored_idiomorph_is_the_pinned_file():
    assert hashlib.sha256(paths.IDIOMORPH.read_bytes()).hexdigest() == dashboard.IDIOMORPH_SHA256
    readme = (paths.IDIOMORPH.parent / "README.md").read_text()
    assert dashboard.IDIOMORPH_VERSION in readme and dashboard.IDIOMORPH_SHA256 in readme and "BSD" in readme
    assert "</script" not in dashboard.IDIOMORPH.lower() and "<!--" not in dashboard.IDIOMORPH
    assert "Idiomorph" in dashboard.IDIOMORPH


def test_the_script_holds_off_while_the_developer_reads_or_types():
    script = dashboard.SCRIPT
    for needed in (
        "getSelection", "activeElement", "defaultValue", "metaKey", "visibilityState", "new EventSource('/events')",
        "Idiomorph.morph", "beforeAttributeUpdated", "ignoreActiveValue", "cfl-updates",
    ):  # fmt: skip
        assert needed in script, needed
    for banned in ("setInterval", "location.reload", "eval(", "http", "</script", "src=", '"'):
        assert banned not in script, banned
    # Only a value that differs from the one rendered is input: the suggested-answer box comes pre-filled.
    assert "return f.value !== f.defaultValue;" in script
    assert "value.trim() !== ''" not in script.replace("String(sel).trim() !== ''", "")


def test_the_change_feed_wakes_streams_and_ends_them_on_close():
    feed = dashboard.ChangeFeed(None)
    assert feed.snapshot() == (0, 0)

    woken = []
    waiter = threading.Thread(target=lambda: woken.append(feed.wait((0, 0), 5)))
    waiter.start()
    time.sleep(0.1)
    started = time.monotonic()
    feed.changed("tick")
    waiter.join(timeout=2)
    assert woken == [(0, 1)] and time.monotonic() - started < 1
    feed.changed("state")
    assert feed.snapshot() == (1, 1)

    assert all(feed.enter() for _ in range(dashboard.MAX_STREAMS))
    assert not feed.enter()
    feed.leave()
    assert feed.enter()

    started = time.monotonic()
    feed.close()
    assert feed.wait(feed.snapshot(), 5) == (1, 1)
    assert time.monotonic() - started < 1


def test_the_decisions_page_is_one_card_per_decision():
    html = dashboard.render_decisions(hostile_decisions())
    assert html.count('class="front"') == 2
    assert html.count('class="btn btn-you"') == 2
    assert 'href="/decision/1"' in html and 'href="/decision/2"' in html
    assert "Answer a question" in html and "<table" not in html


def test_empty_sections_say_so_in_a_friendly_way():
    status = {"tasks_by_state": {}, "open_decisions": 0, "cost_today_usd": 0, "factory_paused": False}
    quiet = {"steps": [], "side": [], "slots_total": 3}
    html = dashboard.render_status(status, quiet)
    for text in ("Nothing is on the line.", "Nothing has finished yet today."):
        assert re.search(rf'class="empty">[^<]*{re.escape(text)}', html), text
    assert "Your plate is clear" in html and "Nothing needs you." in html
    assert "no tick yet" in html
    listing = {
        "tasks": [], "state": None, "page": 1, "per_page": 50, "total": 0,
        "counts": dict.fromkeys(ops.ENDED_STATES, 0), "among": list(ops.ENDED_STATES),
    }  # fmt: skip
    history = dashboard.render_history(listing, [])
    for text in ("No ended tasks yet.", "No merged or closed pull requests yet."):
        assert re.search(rf'class="empty">[^<]*{re.escape(text)}', history), text
    assert re.search(r'class="empty">[^<]*No claims', dashboard.render_claims([]))


def get(server, path, headers=None):
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_address[1]}{path}", headers=headers or {}
    )
    return urllib.request.urlopen(request, timeout=5)


def seed(conn):
    waiting = store.add_task(conn, "needs an answer", pipeline=["plan"])
    plan = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'plan', 'finished', '{\"plan\": \"two units\"}')"
        " RETURNING id",
        (waiting,),
    ).fetchone()[0]
    store.ask(conn, waiting, "plan_approval", plan, None)
    store.set_state(conn, waiting, "waiting", "decision: plan_approval")
    running = store.add_task(conn, "busy task", pipeline=["develop"])
    store.set_state(conn, running, "running")
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'develop', 'running')", (running,))
    conn.execute(
        "INSERT INTO steps (task_id, step, state, model, cost_usd, tokens_in, tokens_out)"
        " VALUES (%s, 'classify', 'finished', 'claude-haiku-5-5', 0.25, 100, 10)",
        (running,),
    )
    store.set_state(conn, store.add_task(conn, "long done"), "done")
    return waiting, running


@pytest.fixture
def server(conn, pg_dsn):
    started = dashboard.start(pg_dsn, port=0)
    yield started
    started.shutdown()
    started.server_close()


@pytest.mark.pg
def test_the_dashboard_serves_every_page_from_a_real_state(conn, server):
    waiting, running = seed(conn)
    assert server.server_address[0] == "127.0.0.1"

    pages = {}
    for path in ("/", "/history", "/claims", f"/task/{running}", f"/task/{waiting}", "/decisions", "/costs", "/prs"):
        response = get(server, path)
        assert response.status == 200
        assert response.headers["Content-Security-Policy"].startswith("default-src 'none'")
        pages[path] = response.read().decode()
    assert "needs an answer" in pages["/"] and "busy task" in pages["/"]
    assert "long done" in pages["/history"] and "long done" in section_of(pages["/"], "finished", "line")
    assert "long done" not in pages["/"].split('id="line"')[1], "ended work isn't on the line"
    assert "waits for you to approve the plan" in pages["/"] and "develop" in pages["/"]
    assert 'aria-label="develop: ' in pages["/"].split('id="line"')[1], "the running step's station is lit"
    assert "running - develop" in pages[f"/task/{running}"]
    assert 'title="safe to restart: no, running:' in pages["/"] and ">safe to restart: no</span>" in pages["/"], "short, the rest in its title"
    conn.execute("UPDATE steps SET state = 'finished' WHERE state = 'running'")
    assert "safe to restart: yes" in get(server, "/").read().decode()
    assert "classify" in pages[f"/task/{running}"] and "claude-haiku-5-5" in pages[f"/task/{running}"]
    question = conn.execute("SELECT question FROM decisions").fetchone()[0]
    assert dashboard.esc(question) in pages[f"/task/{waiting}"]
    assert dashboard.esc(question) in pages["/decisions"]
    assert "claude-haiku-5-5" in pages["/costs"]

    for path in ("/task/t-nope", "/nope"):
        with pytest.raises(urllib.error.HTTPError) as error:
            get(server, path)
        assert error.value.code == 404


def counts(conn):
    return [
        conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("events", "tasks", "decisions", "steps")
    ]


def post(server, path, fields, **headers):
    """A form POST as the page's own form sends it; a header given as None is left out."""
    port = server.server_address[1]
    sent = {"Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://127.0.0.1:{port}", **headers}
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", path, body=urlencode(fields), headers={k: v for k, v in sent.items() if v})
        response = connection.getresponse()
        return response, response.read().decode()
    finally:
        connection.close()


def csrf_of(server, path):
    html = get(server, path).read().decode()
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def events_stream(server, host=None):
    """Open /events as a page's EventSource does; the caller closes the connection."""
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    connection.request("GET", "/events", headers={"Host": host} if host else {})
    return connection, connection.getresponse()


def next_event(response):
    """The next (event, data) of a Server-Sent Events stream, skipping keepalive comments and `retry:` lines."""
    event = data = None
    while True:
        line = response.fp.readline().decode().rstrip("\n")
        if line == "":
            if event is not None:
                return event, data
        elif line.startswith("event:"):
            event = line.partition(":")[2].strip()
        elif line.startswith("data:"):
            data = line.partition(":")[2].strip()


@pytest.mark.pg
def test_a_write_to_the_state_is_pushed_to_an_open_page(conn, server):
    _, running = seed(conn)
    assert server.feed.listening.wait(5)
    before = counts(conn)

    connection, response = events_stream(server)
    try:
        assert response.status == 200
        assert response.headers["Content-Type"] == "text/event-stream"
        assert response.headers["Content-Security-Policy"].startswith("default-src 'none'")
        event, data = next_event(response)
        assert event == "hello" and data.isdigit()
        seen = int(data)

        conn.execute("UPDATE tasks SET title = 'renamed' WHERE id = %s", (running,))
        event, data = next_event(response)
        while event == "tick":
            event, data = next_event(response)
        assert event == "state" and int(data) > seen

        server.feed.changed("tick")
        event, data = next_event(response)
        while event == "state":
            event, data = next_event(response)
        assert event == "tick"
    finally:
        connection.close()

    body = get(server, "/").read().decode()
    assert '<meta name="cfl-gen" content=' in body and '<meta name="cfl-live" content="tick">' in body
    denied, refused = events_stream(server, host="evil.example:80")
    try:
        assert refused.status == 403
    finally:
        denied.close()
    assert counts(conn) == before, "the stream reads and writes nothing; the UPDATE changes no count"


@pytest.mark.pg
def test_the_dashboard_writes_nothing_but_an_answer_or_a_retry(conn, server, pg_dsn):
    waiting, _ = seed(conn)
    before = counts(conn)
    for _ in range(3):
        for path in ("/", f"/task/{waiting}", "/decisions", "/costs"):
            get(server, path).read()
    response, _ = post(server, "/", {"x": "1"})
    assert response.status == 404
    response, _ = post(server, f"/task/{waiting}", {"x": "1"})
    assert response.status == 404
    assert "/retry" not in get(server, f"/task/{waiting}").read().decode(), "no retry form on a task that isn't failed"
    with pytest.raises(urllib.error.HTTPError) as error:
        get(server, "/", headers={"Host": "evil.example"})
    assert error.value.code == 403
    assert counts(conn) == before

    with db.connect(pg_dsn, read_only=True) as readonly, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        readonly.execute("INSERT INTO config (key, value) VALUES ('x', '1')")


@pytest.mark.pg
def test_a_decision_is_answered_from_its_page(conn, server):
    waiting, _ = seed(conn)
    decision_id = conn.execute("SELECT id FROM decisions").fetchone()[0]
    path = f"/decision/{decision_id}"
    response = get(server, path)
    page = response.read().decode()
    assert "explaining…" in page and 'method="post"' in page
    # Under no-referrer a browser sends `Origin: null` on a form POST, which do_POST refuses.
    assert response.headers["Referrer-Policy"] == "same-origin"

    response, _ = post(server, path, {"answer": "Approve.", "csrf": csrf_of(server, path)})
    assert response.status == 303 and response.getheader("Location") == path
    assert conn.execute("SELECT answer, answered_by FROM decisions").fetchone() == ("approve", "dashboard-user")
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (waiting,)).fetchone() == ("ready",)
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'decision_answered'").fetchone() == (1,)

    page = get(server, path).read().decode()
    assert "approve" in page and "dashboard-user" in page and "<form" not in page


@pytest.mark.pg
def test_the_suggested_answer_is_sent_unchanged(conn, server):
    seed(conn)
    decision_id = conn.execute("SELECT id FROM decisions").fetchone()[0]
    explanation = {"meaning": "m", "summary": [], "recommendation": "r", "options": [], "suggested_answer": SUGGESTED}
    nothing = claude.Answer(structured={}, text="", model="claude-haiku-5-5", cost_usd=0.0, tokens_in=0, tokens_out=0)
    assert store.record_explanation(conn, decision_id, explanation, nothing)
    path = f"/decision/{decision_id}"
    assert "Send it" in get(server, path).read().decode()

    response, _ = post(server, path, {"answer": SUGGESTED, "csrf": csrf_of(server, path)})
    assert response.status == 303
    assert conn.execute("SELECT answer FROM decisions").fetchone() == (SUGGESTED,)


@pytest.mark.pg
def test_a_post_from_another_site_or_without_the_token_is_refused(conn, server):
    seed(conn)
    decision_id = conn.execute("SELECT id FROM decisions").fetchone()[0]
    path = f"/decision/{decision_id}"
    token = csrf_of(server, path)
    before = counts(conn)
    refused = [
        ({"answer": "approve", "csrf": token}, {"Origin": None}),
        ({"answer": "approve", "csrf": token}, {"Origin": "http://evil.example"}),
        ({"answer": "approve", "csrf": token}, {"Origin": "null"}),
        ({"answer": "approve", "csrf": token}, {"Host": "evil.example"}),
        ({"answer": "approve", "csrf": "not-the-token"}, {}),
        ({"answer": "approve"}, {}),
    ]
    for fields, headers in refused:
        response, _ = post(server, path, fields, **headers)
        assert response.status == 403, (fields, headers)
    assert counts(conn) == before
    assert conn.execute("SELECT answer FROM decisions").fetchone() == (None,)


def failed_task(conn):
    task_id = store.add_task(conn, "needs a retry", pipeline=["develop", "checks"])
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'checks', 'failed')", (task_id,))
    store.set_state(conn, task_id, "failed", "checks failed after 2 rounds: 400 lines changed")
    return task_id


@pytest.mark.pg
def test_a_failed_task_is_retried_from_its_page(conn, server):
    task_id = failed_task(conn)
    path = f"/task/{task_id}"
    page = get(server, path).read().decode()
    assert f'<form method="post" action="{path}/retry">' in page and "Retry the step" in page
    name = conn.execute("SELECT name FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    assert f"<code>cfl attach {name}</code> opens the failed checks step" in page and "It failed at checks" in page
    assert f'action="{path}/close"' in page and f'action="{path}/accept"' not in page, "no finished failed checks"

    token = csrf_of(server, path)
    response, _ = post(server, f"{path}/retry", {"csrf": token})
    assert response.status == 303 and response.getheader("Location") == path
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("ready",)
    by = conn.execute("SELECT data->>'by' FROM events WHERE task_id = %s AND kind = 'task_retried'", (task_id,))
    assert by.fetchone() == ("dashboard-user",)
    assert "/retry" not in get(server, path).read().decode(), "no form once it is ready"

    response, body = post(server, f"{path}/retry", {"csrf": token})
    assert response.status == 400 and dashboard.esc("can't retry a task that is ready") in body


@pytest.mark.pg
def test_a_failed_tasks_checks_are_accepted_or_it_is_closed_with_a_reason_from_the_board(conn, server):
    task_id = failed_task(conn)
    unit = conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, 'acme/calc') RETURNING id", (task_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'checks', 'finished', %s)",
        (task_id, unit, json.dumps({"passed": False, "failures": ["diff: 400 lines"]})),
    )
    path = f"/task/{task_id}"
    board = get(server, "/").read().decode()
    assert f'action="{path}/accept"' in board and f'action="{path}/close"' in board and "Fix it, retry it, or close it" in board
    assert f'action="{path}/accept"' in get(server, path).read().decode()
    token = csrf_of(server, path)
    response, body = post(server, f"{path}/accept", {"csrf": token, "answer": " "})
    assert response.status == 400 and "needs a reason" in body
    response, _ = post(server, f"{path}/accept", {"csrf": token, "answer": "the diff is a generated file"})
    assert response.status == 303
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("ready",)
    other = failed_task(conn)
    response, _ = post(server, f"/task/{other}/close", {"csrf": token, "answer": "fixed by hand in #12"})
    assert response.status == 303
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (other,)).fetchone() == ("closed",)


@pytest.mark.pg
def test_a_retry_of_a_task_that_does_not_exist_is_a_404(conn, server):
    failed_task(conn)
    token = csrf_of(server, f"/task/{failed_task(conn)}")
    response, _ = post(server, "/task/t-nope/retry", {"csrf": token})
    assert response.status == 404


@pytest.mark.pg
def test_a_retry_from_another_site_or_without_the_token_is_refused(conn, server):
    task_id = failed_task(conn)
    path = f"/task/{task_id}/retry"
    token = csrf_of(server, f"/task/{task_id}")
    before = counts(conn)
    refused = [
        ({"csrf": token}, {"Origin": None}),
        ({"csrf": token}, {"Origin": "http://evil.example"}),
        ({"csrf": token}, {"Origin": "null"}),
        ({"csrf": token}, {"Host": "evil.example"}),
        ({"csrf": "not-the-token"}, {}),
        ({}, {}),
    ]
    for fields, headers in refused:
        response, _ = post(server, path, fields, **headers)
        assert response.status == 403, (fields, headers)
    assert counts(conn) == before
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("failed",)


@pytest.mark.pg
def test_the_dashboard_refuses_what_the_mcp_refuses(conn, server):
    task_id = store.add_task(conn, "review someone's PR", pipeline=["review", "post"])
    review = conn.execute(
        "INSERT INTO steps (task_id, step, state, output) VALUES (%s, 'review', 'finished', '{}') RETURNING id",
        (task_id,),
    ).fetchone()[0]
    decision_id = store.ask(conn, task_id, "post_review", review, None)
    path = f"/decision/{decision_id}"
    response, body = post(server, path, {"answer": "yes", "csrf": csrf_of(server, path)})
    assert response.status == 400
    assert "post_review takes" in body and dashboard.esc("'yes'") in body
    assert conn.execute("SELECT answer FROM decisions").fetchone() == (None,)


@pytest.mark.pg
def test_tick_now_wakes_the_daemon_loop_and_writes_nothing(conn, server):
    seed(conn)
    token = csrf_of(server, "/")
    before = counts(conn)
    clock = server.RequestHandlerClass.clock
    response, _ = post(server, "/tick", {"csrf": token})
    assert response.status == 303 and response.getheader("Location") == "/"
    assert clock.wake.is_set()
    assert counts(conn) == before

    clock.wake.clear()
    response, _ = post(server, "/tick", {})
    assert response.status == 403
    response, _ = post(server, "/tick", {"csrf": token}, Origin="http://evil.example")
    assert response.status == 403
    assert not clock.wake.is_set()


@pytest.mark.pg
def test_run_now_records_a_request_and_wakes_the_loop(conn, server, monkeypatch):
    monkeypatch.setenv("CFL_DEVELOPER", "dana")
    inputs.set_claim(conn, "linear", "")
    inputs.set_claim(conn, "slack", "#backend")
    page = get(server, "/claims").read().decode()
    assert 'id="claims"' in page and 'action="/claim/run"' in page
    token = csrf_of(server, "/claims")
    clock = server.RequestHandlerClass.clock
    asked = "SELECT data FROM events WHERE kind = 'input_claim_run_requested' ORDER BY id"

    response, _ = post(server, "/claim/run", {"key": "linear", "csrf": token})
    assert response.status == 303 and response.getheader("Location") == "/claims"
    assert clock.wake.is_set()
    assert [row[0]["by"] for row in conn.execute(asked)] == ["dashboard-user"]
    response, _ = post(server, "/claim/run", {"key": "slack:#backend", "minutes": "1440", "csrf": token})
    assert response.status == 303
    assert [row[0]["lookback_minutes"] for row in conn.execute(asked)] == [None, 1440]

    clock.wake.clear()
    before = counts(conn)
    refused = [
        ({"key": "linear"}, 403, {}),
        ({"key": "linear", "csrf": token}, 403, {"Origin": "http://evil.example"}),
        ({"key": "slack:#nope", "csrf": token}, 400, {}),
        ({"csrf": token}, 400, {}),
        ({"key": "slack:#backend", "minutes": "abc", "csrf": token}, 400, {}),
        ({"key": "slack:#backend", "minutes": "0", "csrf": token}, 400, {}),
        ({"key": "linear", "minutes": "60", "csrf": token}, 400, {}),
    ]
    for fields, code, headers in refused:
        response, _ = post(server, "/claim/run", fields, **headers)
        assert response.status == code, fields
    assert counts(conn) == before and not clock.wake.is_set()


@pytest.mark.pg
def test_a_task_is_paused_resumed_and_stopped_from_its_page(conn, server):
    _, running = seed(conn)
    path = f"/task/{running}"
    page = get(server, path).read().decode()
    assert f'<form method="post" action="{path}/pause">' in page and f'href="{path}/stop"' in page
    assert "/resume" not in page
    token = csrf_of(server, path)

    for fields, headers in (({}, {}), ({"csrf": token}, {"Origin": "http://evil.example"})):
        response, _ = post(server, f"{path}/pause", fields, **headers)
        assert response.status == 403
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (running,)).fetchone() == ("running",)

    response, _ = post(server, f"{path}/pause", {"csrf": token})
    assert response.status == 303 and response.getheader("Location") == path
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (running,)).fetchone() == ("paused",)
    assert f'<form method="post" action="{path}/resume">' in get(server, path).read().decode()

    response, _ = post(server, f"{path}/resume", {"csrf": token})
    assert response.status == 303
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (running,)).fetchone() == ("ready",)

    confirm = get(server, f"{path}/stop").read().decode()
    assert "http-equiv" not in confirm and f'<form method="post" action="{path}/stop">' in confirm
    response, _ = post(server, f"{path}/stop", {"csrf": token})
    assert response.status == 303
    assert conn.execute("SELECT state FROM tasks WHERE id = %s", (running,)).fetchone() == ("stopped",)
    assert conn.execute("SELECT state FROM steps WHERE task_id = %s AND step = 'develop'", (running,)).fetchone() == (
        "killed",
    )

    response, body = post(server, f"{path}/pause", {"csrf": token})
    assert response.status == 400 and dashboard.esc("can't pause a task that is stopped") in body
    gone = get(server, f"{path}/stop").read().decode()
    assert "A stopped task can't be stopped." in gone and "<form" not in gone
    response, _ = post(server, "/task/t-nope/pause", {"csrf": token})
    assert response.status == 404


@pytest.mark.pg
def test_the_theme_switch_sets_a_cookie_only(conn, server):
    seed(conn)
    port = server.server_address[1]
    before = counts(conn)

    def fetch(path, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            return response, response.read().decode()
        finally:
            connection.close()

    response, _ = fetch("/theme?set=dark", Referer=f"http://127.0.0.1:{port}/costs")
    cookie = response.getheader("Set-Cookie")
    assert response.status == 303 and response.getheader("Location") == "/costs"
    assert cookie.startswith("cfl_theme=dark;") and "SameSite=Strict" in cookie and "HttpOnly" in cookie
    assert response.getheader("Content-Security-Policy").startswith("default-src 'none'")
    response, _ = fetch("/theme?set=light", Referer="http://evil.example/x")
    assert response.status == 303 and response.getheader("Location") == "/"
    response, _ = fetch("/theme?set=auto", Referer=f"http://127.0.0.1:{port}//evil.example")
    assert response.getheader("Location") == "/" and "Max-Age=0" in response.getheader("Set-Cookie")
    response, _ = fetch("/theme?set=pink")
    assert response.status == 404 and response.getheader("Set-Cookie") is None

    _, dark = fetch("/", Cookie="cfl_theme=dark")
    assert '<html data-theme="dark"' in dark
    for cookie in ('cfl_theme="><x', "cfl_theme=pink", None):
        _, bare = fetch("/", **({"Cookie": cookie} if cookie else {}))
        assert '<html lang="en">' in bare and "data-theme" not in bare.split("<style>")[0], cookie
    assert counts(conn) == before


@pytest.mark.pg
def test_every_ended_task_is_on_history_by_state_and_paged(conn, server):
    conn.execute(
        "INSERT INTO tasks (id, title, source, state, updated_at)"
        " SELECT 't-' || g, 'old task ' || g, 'text', 'done', now() - interval '3 days'"
        " FROM generate_series(1, 60) AS g"
    )
    first = get(server, "/history?state=done").read().decode()
    assert first.count('<a class="name" href="/task/') == 50 and "Older" in first and "page=2" in first
    second = get(server, "/history?state=done&page=2").read().decode()
    assert second.count('<a class="name" href="/task/') == 10 and "Newer" in second
    for path in ("/history?state=running", "/history?state=nope", "/history?page=x", "/history?page=0"):
        with pytest.raises(urllib.error.HTTPError) as error:
            get(server, path)
        assert error.value.code == 404, path


def test_with_several_projects_history_filters_by_project_and_shows_each_tasks_project():
    listing = hostile_listing() | {"projects": ["acme", "demo"], "project": "demo"}
    listing["tasks"] = [t | {"project": "demo"} for t in listing["tasks"]]
    html = dashboard.render_history(listing, [])
    assert '<strong class="chip chip-on">demo</strong>' in html
    assert 'href="/history?state=done"' in html, "every project: the state filter is kept"
    assert 'href="/history?state=done&amp;project=acme"' in html
    assert 'href="/history?state=failed&amp;project=demo"' in html, "the state chips keep the project"
    assert "<th>project</th>" in html and '<td><span class="tag">demo</span></td>' in html


def test_with_one_project_there_is_no_project_filter_or_column():
    html = dashboard.render_history(hostile_listing() | {"projects": ["acme"], "project": None}, [])
    assert "every project" not in html and "<th>project</th>" not in html


def test_a_tasks_project_is_on_its_page():
    detail = {"task": {"id": "t-1", "title": "x", "state": "done", "project": "demo<b>", "repos": []}, "units": [], "steps": [], "decisions": [], "cost_usd": 0}
    html = dashboard.render_task(detail)
    assert "Project" in html and "demo&lt;b&gt;" in html


def test_a_tasks_place_in_its_pipeline_shows_on_the_lists_and_its_page():
    task = {"id": "t-9", "title": "fix", "state": "waiting", "reason": "decision: plan_approval", "position": "2/10 plan"}
    assert "step 2/10 · plan" in dashboard.up_next([task], factory_paused=False)
    listing = {
        "tasks": [task], "state": None, "page": 1, "per_page": 50, "total": 1, "counts": {"waiting": 1}, "among": ["waiting"],
    }  # fmt: skip
    assert "step 2/10 · plan" in dashboard.all_tasks(listing)
    detail = {"task": task | {"pipeline": ["plan"]}, "units": [], "steps": [], "decisions": [], "cost_usd": 0}
    assert "step 2/10 · plan" in dashboard.render_task(detail)
    assert dashboard.fmt_position("recheck") == "recheck" and dashboard.fmt_position("") == ""


def test_a_task_page_lists_your_notes_and_takes_a_new_one():
    detail = hostile_task()
    detail["task"] |= {"stop_after": ["develop"]}
    detail["notes"] = [{"id": 1, "text": XSS, "step_id": 4, "live": True}]
    html = dashboard.render_task(detail, csrf="tok")
    assert "Stops after" in html and "live to step 4" in html and XSS not in html
    assert 'action="/task/t-1/tell"' in html and 'name="csrf" value="tok"' in html
    assert dashboard.task_action("/task/t-1/tell") == ("t-1", "tell")
    assert 'action="/task/t-1/tell"' not in dashboard.render_task(detail), "no form without the token"


def test_a_task_page_steers_it_shows_what_explore_found_and_your_questions():
    detail = hostile_task()
    detail["steps"] = [{"id": 1, "step": "plan", "state": "finished"}, {"id": 2, "step": "develop", "state": "finished"}]
    detail["explore_found"] = f"**{XSS}**"
    detail["asks"] = [{"question": XSS, "answer": ATTR, "step": "develop", "cost_usd": 0.2}]
    html = dashboard.render_task(detail, csrf="tok")
    assert XSS not in html and ATTR not in html
    assert "What explore found" in html and "Your questions" in html
    assert 'action="/task/t-1/redo"' in html and '<option value="develop">' in html
    assert '<option value="review">' not in html.split('action="/task/t-1/redo"')[1].split("</form>")[0], "never ran"
    assert 'action="/task/t-1/ask"' in html and 'action="/task/t-1/add-step"' in html
    assert dashboard.task_action("/task/t-1/add-step") == ("t-1", "add-step")
    assert "Steer it" not in dashboard.render_task(detail), "no forms without the token"


def test_a_checkpoint_shows_what_its_step_did_and_what_it_did_with_your_notes():
    shown = dashboard.produced({
        "kind": "checkpoint",
        "step_output": {"summary": XSS, "developer_notes": [{"note": 1, "followed": True, "how": "added it"}]},
    })
    assert XSS not in shown and "note 1: followed: added it" in shown
    assert "**Where**" in dashboard.produced({"kind": "checkpoint", "step_output": {"markdown": "**Where**"}})


@pytest.mark.pg
def test_the_steer_forms_redo_add_a_step_and_ask(conn, server, monkeypatch):
    task_id = store.add_task(conn, "fix it", kind="bug", pipeline=["plan", "develop"])
    store.set_state(conn, task_id, "waiting")
    conn.execute("INSERT INTO steps (task_id, step, state) VALUES (%s, 'develop', 'finished')", (task_id,))
    token = csrf_of(server, f"/task/{task_id}")
    response, _ = post(server, f"/task/{task_id}/redo", {"csrf": token, "step": "develop", "answer": "smaller"})
    assert response.status == 303
    assert conn.execute("SELECT redo FROM tasks WHERE id = %s", (task_id,)).fetchone()[0][0][0] == "develop"
    response, _ = post(server, f"/task/{task_id}/add-step", {"csrf": token, "step": "review", "after": "develop"})
    assert response.status == 303
    assert conn.execute("SELECT pipeline FROM tasks WHERE id = %s", (task_id,)).fetchone()[0] == ["plan", "develop", "review"]
    asked = []
    monkeypatch.setattr(dashboard.attach, "ask_task", lambda conn, tid, q: asked.append((tid, q)) or {})
    response, _ = post(server, f"/task/{task_id}/ask", {"csrf": token, "answer": "why?"})
    assert response.status == 303 and asked == [(task_id, "why?")]
    response, html = post(server, f"/task/{task_id}/redo", {"csrf": token, "step": "pr", "answer": ""})
    assert response.status == 400 and "isn&#x27;t one" in html
