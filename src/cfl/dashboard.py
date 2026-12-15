"""The dashboard on 127.0.0.1:7600. The main page shows what runs (safe to restart, the tick, the claims), what
needs the developer and what is up next. /history lists what ended, /claims lists the claims; there are also the
open PRs, a task's pipeline and live log, open decisions and costs.

Read-only except these writes, all as `dashboard-user`: a decision's answer, a failed task's retry, a task's
pause/resume/stop and a claim's run request (the ops functions) and a tick request, which only wakes the
daemon's loop (TickClock).
Each POST is refused unless the Host and Origin are this server's and the form carries this process's CSRF
token. The theme switch only sets a browser cookie. Nothing external: one inline stylesheet and two inline
scripts (its own and the vendored idiomorph, static/), each allowed by its sha256. Pages update by push: the
state's triggers NOTIFY cfl_changed, ChangeFeed LISTENs, and /events (Server-Sent Events) tells open pages; the
script refetches the page and morphs only what changed, or shows a Refresh banner while the developer selects,
finds or types. Every page has a plain Refresh link, so it works with scripts off.
"""

import base64
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import threading
from datetime import UTC, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

import psycopg

from cfl import attach, config, db, linear, ops, paths, restart, steer
from cfl.pipeline import REDO_STEPS

KEEPALIVE_SECONDS = 15
RETRY_MS = 3000
MAX_STREAMS = 16
LISTEN_RETRY_SECONDS = 5
LIVE_MODES = ("state", "tick")
LIVE_LOG_LINES = 5
CLAIM_RUN = "/claim/run"
TASK_ID = re.compile(r"[\w-]{1,64}")
DECISION_ID = re.compile(r"\d{1,18}")
ADDABLE = ("explore", "plan", "develop", "review", "checks", "pr", "ready", "learn")  # the add-step form's
TASK_ACTIONS = ("retry", "pause", "resume", "stop", "tell", "redo", "ask", "add-step")
MAX_FORM_BYTES = 65536
STEP_LOG_LINES = 20
QUESTION_CHARS = 200
LINE_CHARS = 240  # a finding on a decision page is one line
COMMENT_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+#issuecomment-\d+")
THEMES = ("light", "dark")
THEME_COOKIE = "cfl_theme"
IDIOMORPH_VERSION = "0.7.3"
IDIOMORPH_SHA256 = "8a7733fadfa0d3dae533fd80483c640885221c93458c1711c940797508f46662"
IDIOMORPH = paths.IDIOMORPH.read_text(encoding="utf-8")
SCRIPT = """
(() => {
  'use strict';
  const mode = document.querySelector('meta[name=cfl-live]');
  const banner = document.getElementById('cfl-updates');
  if (!mode || !banner || !window.EventSource) return;
  const here = location.pathname + location.search;
  const genOf = (doc) => Number((doc.querySelector('meta[name=cfl-gen]') || {}).content || 0);
  let seen = genOf(document);
  let finding = false, timer = 0, fetching = false, again = false, opened = false, source = null;
  document.addEventListener('keydown', (e) => {
    const key = (e.key || '').toLowerCase();
    finding = ((e.metaKey || e.ctrlKey) && (key === 'f' || key === 'g')) || e.key === 'F3';
  }, true);
  document.addEventListener('mousedown', () => { finding = false; }, true);
  const typed = (f) => {
    if (f.tagName === 'SELECT') return Array.from(f.options).some((o) => o.selected !== o.defaultSelected);
    if (f.type === 'checkbox' || f.type === 'radio') return f.checked !== f.defaultChecked;
    return f.value !== f.defaultValue;
  };
  const busy = () => {
    if (finding) return true;
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed && String(sel).trim() !== '') return true;
    const el = document.activeElement;
    if (el && el.matches('input, textarea, select, [contenteditable]')) return true;
    return Array.from(document.querySelectorAll('input:not([type=hidden]), textarea, select')).some(typed);
  };
  const hold = () => { banner.hidden = false; };
  const keep = (name, node) => !(name === 'open' && node.tagName === 'DETAILS');
  const soon = () => { if (!timer) timer = setTimeout(update, 250); };
  const update = async () => {
    timer = 0;
    if (fetching) { again = true; return; }
    if (busy() || !window.Idiomorph) return hold();
    fetching = true;
    try {
      const r = await fetch(here, { cache: 'no-store' });
      if (!r.ok) return;
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      const next = doc.querySelector('main');
      const nextMode = doc.querySelector('meta[name=cfl-live]');
      if (!next || !nextMode || busy()) return hold();
      window.Idiomorph.morph(document.querySelector('main'), next.outerHTML, {
        morphStyle: 'outerHTML', ignoreActiveValue: true, callbacks: { beforeAttributeUpdated: keep },
      });
      mode.content = nextMode.content;
      seen = genOf(doc);
      document.title = doc.title;
      banner.hidden = true;
    } catch (e) {
      /* the daemon may be restarting: the stream reconnects and asks again */
    } finally {
      fetching = false;
      if (again) { again = false; soon(); }
    }
  };
  const connect = () => {
    source = new EventSource('/events');
    source.addEventListener('hello', (e) => {
      if (opened) seen = -1;
      if (opened || Number(e.data) > seen) soon();
      opened = true;
    });
    source.addEventListener('state', (e) => { if (Number(e.data) > seen) soon(); });
    source.addEventListener('tick', () => { if (mode.content === 'tick') soon(); });
  };
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      if (source) source.close();
      source = null;
    } else if (!source) connect();
  });
  if (document.visibilityState !== 'hidden') connect();
})();
"""


def csp_hash(script: str) -> str:
    """The CSP source that allows exactly this inline script."""
    return "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"


# emitted verbatim and never escaped: the CSP hashes cover these bytes
SCRIPTS = f"<script>{IDIOMORPH}</script><script>{SCRIPT}</script>"
SECURITY_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src "
        + csp_hash(IDIOMORPH)
        + " "
        + csp_hash(SCRIPT)
        + "; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",  # no-referrer makes a browser send `Origin: null` on the answer form
}
COST_KEYS = ("runs", "cost_usd", "avg_cost_usd", "tokens_in", "tokens_out")
COST_HEADERS = "runs|cost (notional)|avg|tokens in|tokens out"
TABS = (
    ("tasks", "/", "⚙️", "Now"),
    ("history", "/history", "🗂️", "History"),
    ("prs", "/prs", "🔀", "PRs"),
    ("claims", "/claims", "📥", "Claims"),
    ("decisions", "/decisions", "🙋", "Decisions"),
    ("costs", "/costs", "💰", "Costs"),
)
SIDE_ICONS = {"explain": "🗣️", "notify": "🔔", "claim sync": "📥"}
THEME_LINKS = (
    '<a class="theme-light" href="/theme?set=light" title="light">☀️</a>'
    '<a class="theme-dark" href="/theme?set=dark" title="dark">🌙</a>'
    '<a class="theme-auto" href="/theme?set=auto" title="follow the system">🖥️</a>'
)
STATE_ICONS = {
    "new": "🆕", "ready": "🟢", "running": "🏃", "waiting": "⏳", "paused": "⏸️",
    "done": "✅", "failed": "❌", "stopped": "🛑", "closed": "🔒",
}  # fmt: skip
PR_KINDS = {
    "needs_you": ("needs a person", "👋"),
    "in_pipeline": ("in the pipeline", "🏗️"),
    "draft": ("draft", "📝"),
    "stalled": ("stalled", "🧊"),
    "approved": ("approved", "👍"),
    "answered": ("answered", "💬"),
    "merged": ("merged", "🎉"),
    "closed": ("closed", "🚫"),
}
PR_LABELS = {status: label for status, (label, _) in PR_KINDS.items()}
PR_ICONS = {status: emoji for status, (_, emoji) in PR_KINDS.items()}
DECISION_KINDS = {
    "plan_approval": ("Approve the plan", "🗺️"),
    "question": ("Answer a question", "❓"),
    "review_dispute": ("Settle a review dispute", "⚖️"),
    "pr_human_review": ("Approve and merge the PR on GitHub", "👀"),
    "post_review": ("Confirm the review to post", "📣"),
    "claude_edits": ("Apply the .claude/ edits?", "🛠️"),
    "take_issue": ("Take the Linear issue or leave it", "🙋"),
    "checkpoint": ("Stopped where you asked: go on, skip or tell", "🚦"),
}
DECISION_LABELS = {kind: label for kind, (label, _) in DECISION_KINDS.items()}
DECISION_ICONS = {kind: emoji for kind, (_, emoji) in DECISION_KINDS.items()}
STEP_MARKS = {"finished": "✅", "running": "🏃", "failed": "❌", "lost": "👻", "killed": "🛑", "pending": "⚪"}
STYLE = """
:root {
  --bg: #f5f7fb; --card: #fff; --text: #1f2937; --muted: #6b7280; --border: #e5e7eb;
  --accent: #6366f1; --accent-2: #ec4899;
  --ok: #16a34a; --ok-bg: #dcfce7; --run: #2563eb; --run-bg: #dbeafe;
  --warn: #d97706; --warn-bg: #fef3c7; --bad: #dc2626; --bad-bg: #fee2e2;
  --idle: #64748b; --idle-bg: #f1f5f9; --violet: #7c3aed; --violet-bg: #ede9fe;
  --shadow: 0 1px 3px rgba(15, 23, 42, 0.08), 0 6px 16px rgba(15, 23, 42, 0.06);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0f172a; --card: #1e293b; --text: #e5e7eb; --muted: #94a3b8; --border: #334155; --violet-bg: #4c1d95;
    --ok-bg: #14532d; --run-bg: #1e3a8a; --warn-bg: #78350f; --bad-bg: #7f1d1d; --idle-bg: #334155;
  }
}
:root[data-theme="dark"] {
  --bg: #0f172a; --card: #1e293b; --text: #e5e7eb; --muted: #94a3b8; --border: #334155; --violet-bg: #4c1d95;
  --ok-bg: #14532d; --run-bg: #1e3a8a; --warn-bg: #78350f; --bad-bg: #7f1d1d; --idle-bg: #334155;
}
* { box-sizing: border-box; } body { margin: 0; background: var(--bg); color: var(--text); font: 14px/1.5 system-ui, sans-serif; }
main { max-width: 96rem; margin: 0 auto; padding: 1rem 1.5rem 3rem; }
h1 { font-size: 1.5rem; margin: 0.4rem 0 1rem; } h2 { font-size: 1.1rem; margin: 0 0 0.6rem; }
h3 { font-size: 1rem; margin: 0.6rem 0 0.3rem; } a { color: var(--accent); }
.topbar { position: sticky; top: 0; z-index: 10; display: flex; align-items: center; gap: 1rem; padding: 0.6rem 1.5rem; background: linear-gradient(90deg, var(--accent), var(--accent-2)); color: #fff; box-shadow: var(--shadow); }
.brand { font-weight: 700; font-size: 1.15rem; } .themes { display: flex; gap: 0.3rem; }
nav.tabs { display: flex; flex: 1; flex-wrap: wrap; gap: 0.4rem; }
nav.tabs a.tab { color: #fff; text-decoration: none; padding: 0.2rem 0.85rem; border-radius: 999px; background: rgba(255, 255, 255, 0.16); }
nav.tabs a.tab:hover { background: rgba(255, 255, 255, 0.32); } .themes a { text-decoration: none; padding: 0.05rem 0.5rem; border-radius: 999px; background: rgba(255, 255, 255, 0.2); }
nav.tabs a.tab-on, .tab-on { background: #fff; color: var(--accent); font-weight: 600; }
:root:not([data-theme]) .theme-auto, :root[data-theme="light"] .theme-light, :root[data-theme="dark"] .theme-dark { background: #fff; color: var(--accent); }
section, .card { background: var(--card); border: 1px solid var(--border); border-radius: 0.8rem; padding: 0.8rem 1rem; margin: 0 0 1rem; box-shadow: var(--shadow); }
.attention { border-left: 6px solid var(--warn); } .attention li { margin: 0.35rem 0; }
table { border-collapse: collapse; width: 100%; margin: 0.4rem 0 0.8rem; } th, td { border-bottom: 1px solid var(--border); padding: 0.35rem 0.6rem; text-align: left; vertical-align: top; }
th { color: var(--muted); font-size: 0.78rem; text-transform: uppercase; } tr:hover td { background: var(--idle-bg); }
.state, .pr, .step, .tag { display: inline-block; padding: 0.05rem 0.6rem; border-radius: 999px; font-size: 0.85rem; white-space: nowrap; background: var(--idle-bg); color: var(--idle); }
.state-new, .state-stopped, .state-closed, .pr-draft, .pr-closed, .step-killed, .tag-main-none { background: var(--idle-bg); color: var(--idle); }
.state-ready, .state-running, .pr-in-pipeline, .step-running, .tag-main-running { background: var(--run-bg); color: var(--run); }
.state-waiting, .pr-needs-you, .step-lost, .tag-main-broken { background: var(--warn-bg); color: var(--warn); }
.state-paused, .pr-answered { background: var(--violet-bg); color: var(--violet); }
.state-done, .pr-approved, .pr-merged, .step-finished, .tag-main-passed { background: var(--ok-bg); color: var(--ok); }
.state-failed, .pr-stalled, .step-failed, .tag-main-failed, .tag-main-conflict { background: var(--bad-bg); color: var(--bad); }
.steps, .chips, .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; margin: 0.4rem 0 0.8rem; }
.steps .step:not(:last-child)::after { content: '→'; margin-left: 0.6rem; color: var(--muted); }
.step-running { animation: pulse 1.4s ease-in-out infinite; } @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.55; } }
.step-pending { background: transparent; color: var(--muted); border: 1px dashed var(--border); }
a.chip, .chip { display: inline-block; padding: 0.1rem 0.75rem; border-radius: 999px; background: var(--idle-bg); border: 1px solid var(--border); color: var(--text); text-decoration: none; }
a.chip:hover { border-color: var(--accent); } .count { opacity: 0.7; font-size: 0.85em; } .chip-on { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn { display: inline-block; font: inherit; cursor: pointer; padding: 0.25rem 0.9rem; border-radius: 0.5rem; border: 1px solid var(--border); background: var(--card); color: var(--text); text-decoration: none; }
.btn:hover { filter: brightness(1.08); } .btn-danger { background: var(--bad); border-color: var(--bad); color: #fff; }
.btn-primary { background: linear-gradient(90deg, var(--accent), var(--accent-2)); border-color: transparent; color: #fff; }
.btn-option { background: var(--run-bg); border-color: var(--run); color: var(--run); } .btn-warn { background: var(--warn-bg); border-color: var(--warn); color: var(--warn); }
.banner, .note { border-radius: 0.5rem; padding: 0.5rem 1rem; margin: 0 0 1rem; }
.btn:focus-visible, a.chip:focus-visible, nav.tabs a:focus-visible, .themes a:focus-visible, textarea:focus-visible { outline: 3px solid var(--accent-2); outline-offset: 2px; }
pre { background: var(--idle-bg); color: var(--text); padding: 0.5rem; overflow-x: auto; max-width: 100%; }
pre.log { background: #0b1020; color: #a7f3d0; max-height: 28rem; overflow: auto; }
textarea { display: block; width: 100%; max-width: 40rem; height: 8rem; margin: 0.5rem 0; background: var(--card); color: var(--text); border: 1px solid var(--border); border-radius: 0.5rem; padding: 0.4rem; }
form { margin: 0.5rem 0; } .actions form { margin: 0; } form.inline { display: inline; margin: 0; }
.banner { background: var(--warn-bg); border: 1px solid var(--warn); } .note { background: var(--run-bg); border: 1px solid var(--run); }
.muted, .empty { color: var(--muted); } .empty { font-size: 1.05rem; padding: 0.4rem 0; } details summary { cursor: pointer; color: var(--accent); }
.lead { font-size: 1.1rem; margin: 0.2rem 0; }
ol.numbered li, ul.findings li, ul.options li { margin: 0.3rem 0; }
.arrow { color: var(--muted); margin: 0 0.3rem; }
.view { border-left: 4px solid var(--ok); background: var(--ok-bg); padding: 0.4rem 0.8rem; border-radius: 0.4rem; }
textarea.suggested { border-left: 4px solid var(--ok); }
blockquote { margin: 0.4rem 0; padding: 0.3rem 0.8rem; border-left: 4px solid var(--border); color: var(--muted); }
.pro { color: var(--ok); } .con { color: var(--bad); }
.story p { margin: 0.3rem 0; }
.story .lead { font-size: 1.05rem; }
details.fold { margin: 0.6rem 0; }
details.fold > summary { font-weight: 600; }
.decision h2 { margin-top: 0.2rem; }
.legend { font-size: 0.85rem; }
.decision p, .decision li { max-width: 60rem; }
.updates { position: sticky; top: 3.4rem; z-index: 9; max-width: 96rem; margin: 0.6rem auto 0; } [hidden] { display: none !important; }
"""


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def fmt_age(seconds) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {seconds % 3600 // 60}m"
    return f"{seconds // 86400}d {seconds % 86400 // 3600}h"


def pr_link(url) -> str:
    text = "" if url is None else str(url)
    if ops.PR_URL.fullmatch(text):
        return f'<a href="{esc(text)}">{esc(text)}</a>'
    return esc(text)


def linear_link(issue_id, url) -> str:
    text = "" if url is None else str(url)
    if linear.ISSUE_URL.fullmatch(text):
        return f'<a href="{esc(text)}">{esc(issue_id or text)}</a>'
    return esc(issue_id)


def icon(emoji) -> str:
    return f'<span aria-hidden="true">{esc(emoji)}</span>'


def page(title: str, body: str, active: str | None = None, live: str | None = "state") -> str:
    """A page. `live` says what makes it update in place: None (never), "state" (a write to the state) or "tick"
    (also each daemon tick). Every page has a plain Refresh link, so it works with scripts off."""
    if live is not None and live not in LIVE_MODES:
        raise ValueError(f"live is None or one of {LIVE_MODES}, not {live!r}")
    mode = f'<meta name="cfl-live" content="{live}">' if live is not None else ""
    scripts = SCRIPTS if live is not None else ""
    tabs = "".join(
        f'<a class="tab tab-on" href="{href}" aria-current="page">{icon(emoji)} {label}</a>'
        if key == active
        else f'<a class="tab" href="{href}">{icon(emoji)} {label}</a>'
        for key, href, emoji, label in TABS
    )
    return (
        "<!doctype html>\n<html><head><meta charset=utf-8>"
        f"{mode}"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{esc(title)} - cfl</title><style>{STYLE}</style></head><body>"
        '<header class="topbar"><span class="brand"><span aria-hidden="true">🏭</span> cfl</span>'
        f'<nav class="tabs">{tabs}</nav><span class="themes">'
        f'<a class="refresh" href="" title="reload this page">↻ Refresh</a>{THEME_LINKS}</span></header>'
        '<p id="cfl-updates" class="note updates" role="status" hidden>New updates on this page. '
        '<a href="">Refresh</a></p>'
        f"<main><h1>{esc(title)}</h1>{body}</main>{scripts}</body></html>"
    )


def themed(page_html: str, theme: str | None) -> str:
    if theme in THEMES:
        return page_html.replace("<html>", f'<html data-theme="{theme}">', 1)
    return page_html


def stamped(page_html: str, gen: int) -> str:
    """A live page with the state's write count when it was rendered, for the script to compare with /events.
    The render functions stay pure: only the handler stamps."""
    return page_html.replace(
        '<meta name="cfl-live"', f'<meta name="cfl-gen" content="{int(gen)}"><meta name="cfl-live"', 1
    )


def state_badge(state, text=None) -> str:
    """The state's badge: coloured by the state, saying `text` when given (what really happens) else the state."""
    shown = state if text is None else text
    return f'<span class="state state-{esc(state)}">{icon(STATE_ICONS.get(state, ""))} {esc(shown)}</span>'


def task_label(task: dict, factory_paused: bool) -> str:
    """What a task is really doing, in words: never a bare "running". The first rule that matches wins."""
    state, reason = task.get("state"), task.get("reason")
    if task.get("running_step"):
        return f"running - {task['running_step']} {fmt_age(task.get('running_seconds'))}".strip()
    if state in ops.ACTIVE and factory_paused:
        return "held: factory paused"
    if state == "running":
        return "between steps"
    if state == "waiting":
        if str(reason or "").startswith("decision: "):
            return f"held: decision ({str(reason).removeprefix('decision: ')})"
        return f"held: {reason or 'a decision is open'}"
    if state == "ready":
        if str(reason or "").startswith("waits"):  # a slot or a file another task holds (daemon.tick, claims.reason)
            return f"held: {reason}"
        return "ready: starts on the next tick"
    if state == "new":
        return "new: classify starts on the next tick"
    if state == "paused":
        return "paused by a person"
    return str(state)


def pr_badge(status) -> str:
    label = PR_LABELS.get(status, status)
    return f'<span class="pr pr-{esc(str(status).replace("_", "-"))}">{icon(PR_ICONS.get(status, ""))} {esc(label)}</span>'


def recheck_tag(tag, base, note, comment_url=None) -> str:
    """A PR's latest recheck with its base branch (ops.recheck_status), with a link to the PR comment about it."""
    tag = tag or "none"
    text = {
        "passed": f"✅ passes with main {esc(base)}",
        "failed": f"❌ fails with main {esc(base)}",
        "conflict": f"⚔️ conflicts with main {esc(base)}",
        "running": "🔄 rechecking with main",
        "broken": "⚠️ recheck couldn't run",
        "none": "—",
    }.get(tag, esc(tag))
    link = ""
    if comment_url and COMMENT_URL.fullmatch(str(comment_url)):  # the same rule as pr_link: only a GitHub URL
        link = f' <a href="{esc(comment_url)}">comment</a>'
    elif comment_url:
        link = f" {esc(comment_url)}"
    return f'<span class="tag tag-main-{esc(str(tag).replace("_", "-"))}" title="{esc(note)}">{text}</span>{link}'


def decision_label(kind) -> str:
    return esc(DECISION_LABELS.get(kind, kind))


def decision_icon(kind) -> str:
    return icon(DECISION_ICONS.get(kind, "❔"))


def fmt_position(text) -> str:
    """ops.position's `2/10 plan` as `step 2/10 · plan`; a step outside the pipeline as itself."""
    count, _, step = str(text or "").partition(" ")
    return f"step {count} · {step}" if step else count


def pipeline_strip(task: dict, steps: list[dict]) -> str:
    latest = {s["step"]: s.get("state") for s in steps if s.get("step") != "linear"}
    names = dict.fromkeys([*(["classify"] if "classify" in latest else []), *(task.get("pipeline") or [])])
    states = {name: latest.get(name) or "pending" for name in names}
    pills = "".join(
        f'<span class="step step-{esc(s)}">{esc(name)} <span aria-hidden="true">{STEP_MARKS.get(s, "")}</span></span>'
        for name, s in states.items()
    )
    at = f'<p class="muted">{esc(fmt_position(task.get("position")))}</p>' if task.get("position") else ""
    return f'{at}<div class="steps">{pills}</div>'


def section(sid: str, emoji: str, heading: str, inner: str, cls: str = "") -> str:
    klass = f' class="{esc(cls)}"' if cls else ""
    return f'<section id="{esc(sid)}"{klass}><h2>{icon(emoji)} {esc(heading)}</h2>{inner}</section>'


def list_url(state: str | None, page_number: int, project: str | None = None) -> str:
    query = urlencode({
        **({"state": state} if state else {}),
        **({"project": project} if project else {}),
        **({"page": page_number} if page_number > 1 else {}),
    })
    return f"/history?{query}" if query else "/history"


def needs_you(decisions: list[dict], failed: list[dict], prs=()) -> str:
    """What waits for the developer: each open decision, each PR that needs a person and each failed task. No
    forms: it links to them."""
    now, items = datetime.now(UTC), []
    for d in decisions:
        line = (
            f'{decision_icon(d.get("kind"))} <strong>{decision_label(d.get("kind"))}</strong>'
            f' <span class="muted">{esc(fmt_age(age_since(d.get("created_at"), now)))}</span>'
            f' {task_link(d.get("task_id"))} {titled(d)}<br>{esc(str(d.get("question") or "")[:QUESTION_CHARS])}'
        )
        output = d.get("step_output")
        if d.get("kind") == "pr_human_review" and isinstance(output, dict):
            line += f"<br>{pr_link(output.get('pr_url'))}"
        items.append(f"<li>{line} {decision_link(d.get('id'), 'Answer →', 'btn btn-primary')}</li>")
    for p in prs:
        asked = p.get("review_decision_id") is not None and p.get("review_answer") is None
        if not p.get("needs_you") or (asked and p.get("recheck") not in ("failed", "conflict")):
            continue  # a PR with an open decision is already listed above, unless its recheck with main failed
        items.append(
            f"<li>{pr_badge(p.get('status'))} {pr_link(p.get('pr_url'))} {task_link(p.get('task_id'))}"
            f' {esc(p.get("title"))} <span class="muted">{esc(p.get("why"))}</span></li>'
        )
    for t in failed:
        quoted = esc(quote(str(t.get("id")), safe=""))
        items.append(
            f"<li>{state_badge('failed')} {task_link(t.get('id'))} {titled(t)}"
            f' <span class="muted">{esc(t.get("reason"))}</span>'
            f' <a class="btn btn-warn" href="/task/{quoted}">Open to retry</a></li>'
        )
    inner = f"<ul>{''.join(items)}</ul>" if items else '<p class="empty">🎉 Nothing needs you right now.</p>'
    return section("needs-you", "🙋", "Needs you", inner, "attention")


def pr_ended(p: dict) -> bool:
    """A PR that merged or closed, or whose task is closed: History's, not the main page's."""
    return p.get("status") in ("merged", "closed") or p.get("task_state") == "closed"


def pr_section(prs: list[dict], sid: str = "prs", empty: str = "🌤️ No open pull requests.") -> str:
    rows = [
        [
            pr_link(p.get("pr_url")),
            esc(p.get("repo")),
            f"{task_link(p.get('task_id'))} {esc(p.get('title'))}",
            pr_badge(p.get("status")),
            recheck_tag(p.get("recheck"), p.get("recheck_base"), p.get("recheck_note"), p.get("recheck_comment_url")),
            esc(p.get("why")),
            decision_link(p["review_decision_id"], "Answer →", "btn btn-primary")
            if p.get("review_decision_id") is not None and p.get("review_answer") is None
            else "",
        ]
        for p in sorted(prs, key=lambda p: ops.PR_STATUSES.index(p["status"]))
    ]
    inner = table("PR|repo|task|status|main|why|action", rows, f'<p class="empty">{esc(empty)}</p>')
    return section(sid, "🔀", "Pull requests", inner)


class TickClock:
    """When the daemon's loop last ticked, shared with the handler threads. A request only sets `wake`: the
    loop runs the tick itself, so one tick runs at a time and nothing starts twice."""

    def __init__(self, interval: int = 10):
        self.interval = interval
        self.last_started: datetime | None = None
        self.last_seconds: float | None = None
        self.last_error: str | None = None
        self.wake = threading.Event()
        self._lock = threading.Lock()

    def ticked(self, started: datetime, seconds: float, error: str | None = None) -> None:
        with self._lock:
            self.last_started, self.last_seconds, self.last_error = started, seconds, error

    def request(self) -> None:
        self.wake.set()

    def wait(self) -> bool:
        """Sleep until the next tick is due or one is requested; True when it was requested."""
        woke = self.wake.wait(self.interval)
        self.wake.clear()
        return woke

    def view(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(UTC)
        with self._lock:
            started, seconds, error = self.last_started, self.last_seconds, self.last_error
        ago = next_in = None
        if started is not None:
            ago = int((now - started).total_seconds())
            next_in = max(0, round(self.interval - (now - (started + timedelta(seconds=seconds or 0))).total_seconds()))
        return {
            "last_tick_at": started and started.isoformat(),
            "last_tick_ago": ago,
            "last_tick_seconds": None if seconds is None else round(seconds, 2),
            "next_tick_in": next_in,
            "requested": self.wake.is_set(),
            "last_error": error,
            "interval": self.interval,
        }


class ChangeFeed:
    """What changed, for open pages. `state` counts the state's writes (schema.sql's NOTIFY cfl_changed, LISTENed on
    its own connection); `tick` counts the daemon loop's ticks. It reads and writes nothing in the state's tables."""

    def __init__(self, dsn: str | None):
        self.dsn = dsn
        self.state = 0
        self.tick = 0
        self.streams = 0
        self.closed = threading.Event()
        self.listening = threading.Event()
        self._cond = threading.Condition()

    def changed(self, kind: str) -> None:
        """Count one change, `kind` being 'state' or 'tick', and wake every open stream."""
        with self._cond:
            if kind == "state":
                self.state += 1
            else:
                self.tick += 1
            self._cond.notify_all()

    def snapshot(self) -> tuple[int, int]:
        with self._cond:
            return self.state, self.tick

    def wait(self, seen: tuple[int, int], timeout: float) -> tuple[int, int]:
        """Sleep until the counts differ from `seen`, the feed closes or `timeout` passes; then the counts."""
        with self._cond:
            self._cond.wait_for(lambda: self.closed.is_set() or (self.state, self.tick) != seen, timeout)
            return self.state, self.tick

    def enter(self) -> bool:
        """Count an open stream; False, and not counted, when MAX_STREAMS are open."""
        with self._cond:
            if self.streams >= MAX_STREAMS:
                return False
            self.streams += 1
            return True

    def leave(self) -> None:
        with self._cond:
            self.streams -= 1

    def close(self) -> None:
        self.closed.set()
        with self._cond:
            self._cond.notify_all()

    def start(self) -> None:
        threading.Thread(target=self._listen, daemon=True, name="cfl-changes").start()

    def _listen(self) -> None:
        first = True
        while not self.closed.is_set():
            try:
                conn, schema = db.listen(self.dsn)
                with conn:
                    self.listening.set()
                    if not first:
                        self.changed("state")  # something may have changed while not listening
                    first = False
                    while not self.closed.is_set():
                        for note in conn.notifies(timeout=1.0):
                            if note.payload.partition(".")[0] == schema:
                                self.changed("state")
            except psycopg.Error:
                self.listening.clear()
                self.closed.wait(LISTEN_RETRY_SECONDS)


class Server(ThreadingHTTPServer):
    feed: ChangeFeed

    def server_close(self) -> None:
        """Also ends every open /events stream and the listener."""
        self.feed.close()
        super().server_close()


def tick_line(view: dict | None, csrf: str | None = None) -> str:
    """The daemon's last and next tick on one line, with Tick now when there is a CSRF token (it only wakes the loop)."""
    view = view or {}
    line = "no tick yet"
    if view.get("last_tick_at") is not None:
        line = f"last tick {esc(fmt_age(view.get('last_tick_ago')))} ago · next in {esc(view.get('next_tick_in'))}s"
    if view.get("requested"):
        line += " · a tick is requested"
    if csrf:
        line += (
            ' · <form class="inline" method="post" action="/tick">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<button type="submit" class="btn btn-primary">⚡ Tick now</button></form>'
        )
    error = f'<p class="banner">{esc(view["last_error"])}</p>' if view.get("last_error") else ""
    return f"<p>{line}</p>{error}"


def claims_line(claims: list[dict], paused: bool) -> str:
    """One line on the claims, linking to the Claims tab: when the next one runs."""
    if not claims:
        text = "no claims · every input is off"
    else:
        count = f"{len(claims)} claim{'' if len(claims) == 1 else 's'}"
        waits = [c["next_run_in"] for c in claims if c.get("next_run_in") is not None]
        if paused:
            text = f"{count} · paused: Run now requests wait for resume"
        elif not waits or any(c.get("requested") or c.get("due") for c in claims):
            text = f"{count} · next run on the next tick"
        else:
            text = f"{count} · next run in {fmt_age(min(waits))}"
    return f'<p><a href="/claims">{esc(text)}</a></p>'


def claim_next_run(claim: dict, paused: bool) -> str:
    """When the claim runs next, in words: a pending request first, then the factory's pause, then its timer."""
    if claim.get("requested"):
        text = "requested: runs when the factory resumes" if paused else "requested: on the next tick"
        if claim.get("requested_lookback"):
            text += f" (reads back {fmt_age(claim['requested_lookback'] * 60)})"
        return text
    if paused:
        return "paused"
    if claim.get("due"):
        return "due: on the next tick"
    return f"in ~{fmt_age(claim.get('next_run_in'))}"


def claim_run_form(claim: dict, csrf: str) -> str:
    minutes = ""
    if claim.get("source") == "slack":
        minutes = (
            f'<input type="number" name="minutes" min="1" max="{config.LOOKBACK_MAX}" step="1"'
            ' placeholder="read back, minutes" aria-label="read back this many minutes (optional)">'
        )
    return (
        f'<form method="post" action="{CLAIM_RUN}"><input type="hidden" name="csrf" value="{esc(csrf)}">'
        f'<input type="hidden" name="key" value="{esc(claim.get("key"))}">{minutes}'
        '<button type="submit" class="btn btn-primary">▶️ Run now</button></form>'
    )


def claims_section(claims: list[dict] | None, csrf: str | None = None, paused: bool = False) -> str:
    """Each cfl claim: what it takes, its timer, when it last fired and ran, and its next run. With the CSRF
    token a claim that has no request pending has a Run now button."""
    if not claims:
        empty = (
            '<p class="empty">📭 No claims: every input is off. Register one with cfl claim linear, '
            "cfl claim github or cfl claim slack '#channel'.</p>"
        )
        return section("claims", "📥", "Claims", empty)
    rows = []
    for c in claims:
        fired = "never"
        if c.get("last_fired_ago") is not None:
            fired = f"{esc(fmt_age(c['last_fired_ago']))} ago"
            if c.get("last_fired_by"):
                fired += f" · Run now by {esc(c['last_fired_by'])}"
            if c.get("last_fired_lookback"):
                fired += f" · read back {esc(fmt_age(c['last_fired_lookback'] * 60))}"
        ran = "never"
        if c.get("last_run_ago") is not None:
            ran = f"{esc(fmt_age(c['last_run_ago']))} ago · {esc(c.get('last_run'))}"
        rows.append(
            [
                esc(c.get("source")),
                esc(", ".join(c.get("labels") or []) if c.get("source") in ("linear", "github") else c.get("selector")),
                esc(", ".join(c.get("kinds") or []) or "all"),
                f"every {esc(c.get('minutes'))} min",
                esc(c.get("claimant")),
                fired,
                ran,
                esc(claim_next_run(c, paused)),
                claim_run_form(c, csrf) if csrf and not c.get("requested") else "",
            ]
        )
    headers = "source|labels / channel|kinds|timer|as|last fired|last run|next run|action"
    note = (
        "Run now starts the claim on the daemon's next tick (within a minute if a claim sync just ran). It is safe: "
        "an issue or message already taken is never opened twice. A Slack run can read further back with minutes "
        "(e.g. 1440 for a day), never less than where the last read stopped."
    )
    return section("claims", "📥", "Claims", f'{table(headers, rows)}<p class="muted">{note}</p>')


def factory_bar(
    status: dict, running: dict, restart_text: str, tick: dict | None, claims: list[dict], csrf: str | None
) -> str:
    """The factory at a glance: running or paused, steps against slots, safe to restart, the tick, the claims."""
    paused = bool(status.get("factory_paused"))
    steps = sum(1 for s in running["steps"] if s.get("step") != "linear")
    first = (
        '<p class="banner">Factory: paused - nothing new starts; running steps finish</p>'
        if paused
        else "<p>Factory: running</p>"
    )
    cost = f'<a href="/costs">cost today ${esc(status.get("cost_today_usd") or 0)} (notional)</a>'
    inner = (
        f"{first}<p>{steps} step{'' if steps == 1 else 's'} running now ({steps} of {esc(running['slots_total'])} slots)</p>"
        f"<p>{esc(restart_text)}</p>{tick_line(tick, csrf)}{claims_line(claims, paused)}<p>{cost}</p>"
    )
    return section("factory", "🏭", "Factory", inner)


def running_now(running: dict) -> str:
    """One row per live process: each running step, then explain, notify and the claim sync, with its log tail."""
    rows = []
    for s in running["steps"]:
        quoted = esc(quote(str(s.get("task_id")), safe=""))
        rows.append([
            "Linear sync" if s.get("step") == "linear" else "step",
            f"{task_link(s.get('task_id'))} {titled(s)}",
            (
                f'{esc(fmt_position(s.get("position")) or s.get("step"))} · round {esc(s.get("round"))}'
                f'<br><span class="muted">{esc(s.get("repo"))}</span>'
            ),
            esc(s.get("model")),
            esc(fmt_age(s.get("elapsed_seconds"))),
            f'<pre class="log">{esc(s.get("log_tail"))}</pre><a href="/task/{quoted}#live-log">full log →</a>',
        ])
    for s in running["side"]:
        task = "-"
        if s.get("task_id") is not None:
            task = (
                f"{task_link(s['task_id'])} {esc(s.get('title'))} "
                f"{decision_link(s.get('decision_id'), f'decision {s.get('decision_id')}')}"
            )
        rows.append([
            f"{icon(SIDE_ICONS.get(s.get('kind'), ''))} {esc(s.get('kind'))}",
            task,
            "-",
            esc(s.get("model")),
            esc(fmt_age(s.get("elapsed_seconds"))),
            f'<pre class="log">{esc(s.get("log_tail"))}</pre>',
        ])
    empty = '<p class="empty">😴 Nothing is running.</p>'
    return section("running-now", "🏃", "Running now", table("what|task|step|model|elapsed|log", rows, empty))


def up_next(tasks: list[dict], factory_paused: bool, several: bool = False) -> str:
    """The tasks that are queued or waiting, each with what it waits for (and its project, with several)."""
    order = ("running", "ready", "waiting", "new", "paused")
    queued = sorted((t for t in tasks if not t.get("running_step")), key=lambda t: order.index(t.get("state")))
    rows = [
        [
            task_link(t["id"]),
            titled(t),
            *([esc(t.get("project") or "?")] if several else []),
            state_badge(t.get("state"), task_label(t, factory_paused)),
            esc(fmt_position(t.get("position")) or "-"),
            esc(", ".join(t.get("repos") or [])),
            esc(fmt_age(t.get("age_seconds"))),
            "<br>".join(pr_link(url) for url in t.get("pr_urls") or []),
        ]
        for t in queued
    ]
    empty = '<p class="empty">😴 Nothing is queued.</p>'
    headers = "id|title|project|status|step|repos|age|PRs" if several else "id|title|status|step|repos|age|PRs"
    return section("up-next", "⏭️", "Up next", table(headers, rows, empty))


def render_status(
    status: dict,
    running: dict,
    decisions: list[dict] | None = None,
    prs: list[dict] | None = None,
    failed: list[dict] | None = None,
    restart_text: str = "",
    tick: dict | None = None,
    claims: list[dict] | None = None,
    csrf: str | None = None,
) -> str:
    """The main page: the factory, what runs now, what needs the developer, what is up next. Nothing that ended."""
    by_state = status.get("tasks_by_state") or {}
    paused = bool(status.get("factory_paused"))
    queued = [t for name in (*ops.ACTIVE, "paused") for t in by_state.get(name, [])]
    parts = [
        factory_bar(status, running, restart_text, tick, claims or [], csrf),
        running_now(running),
        needs_you(decisions or [], failed or [], prs or []),
        up_next(queued, paused, len(ops.project_ids()) > 1),
    ]
    return page("Now", "".join(parts), active="tasks", live="tick")


def all_tasks(listing: dict) -> str:
    state, number, per_page = listing["state"], listing["page"], listing["per_page"]
    project, several = listing.get("project"), len(listing.get("projects") or []) > 1
    if listing["total"] == 0 and state is None and project is None:
        return '<p class="empty">🗂️ No ended tasks yet.</p>'
    filters = [("all", sum(listing["counts"].values()), None)]
    filters += [(name, listing["counts"].get(name, 0), name) for name in listing["among"]]
    chips = []
    for name, count, value in filters:
        label = f'{esc(name)} <span class="count">{esc(count)}</span>'
        if value == state:
            chips.append(f'<strong class="chip chip-on">{label}</strong>')
        else:
            chips.append(f'<a class="chip" href="{esc(list_url(value, 1, project))}">{label}</a>')
    by_project = []
    if several:
        for value in (None, *listing["projects"]):
            label = esc(value or "every project")
            if value == project:
                by_project.append(f'<strong class="chip chip-on">{label}</strong>')
            else:
                by_project.append(f'<a class="chip" href="{esc(list_url(state, 1, value))}">{label}</a>')
    rows = [
        [
            task_link(t["id"]),
            titled(t),
            *([esc(t.get("project") or "?")] if several else []),
            state_badge(t.get("state")),
            linear_link(t.get("linear_issue_id"), t.get("linear_issue_url")),
            esc(", ".join(t.get("repos") or [])),
            esc(fmt_position(t.get("position")) or "-")
            + (f'<br><span class="muted">{esc(t["reason"])}</span>' if t.get("reason") else ""),
            esc(fmt_age(t.get("age_seconds"))),
            "<br>".join(pr_link(url) for url in t.get("pr_urls") or []),
        ]
        for t in listing["tasks"]
    ]
    pages = max(1, math.ceil(listing["total"] / per_page))
    nav = [f'<a class="chip" href="{esc(list_url(state, number - 1, project))}">← newer</a>'] if number > 1 else []
    nav.append(f"page {esc(number)} of {esc(pages)}")
    if number < pages:
        nav.append(f'<a class="chip" href="{esc(list_url(state, number + 1, project))}">older →</a>')
    headers = "id|title|project|state|linear|repos|step|age|PRs" if several else "id|title|state|linear|repos|step|age|PRs"
    return (
        (f'<div class="chips">{"".join(by_project)}</div>' if by_project else "")
        + f'<div class="chips">{"".join(chips)}</div>'
        + table(headers, rows)
        + f'<div class="chips">{"".join(nav)}</div>'
    )


def render_history(listing: dict, prs: list[dict]) -> str:
    """What ended: done, failed, stopped and closed tasks (filterable, paged) and the merged or closed PRs."""
    ended = [p for p in prs if pr_ended(p)]
    body = section("all-tasks", "🗂️", "Ended tasks", all_tasks(listing)) + pr_section(
        ended, "ended-prs", "🌤️ No merged or closed pull requests yet."
    )
    return page("History", body, active="history")


def render_prs(prs: list[dict]) -> str:
    return page("Pull requests", pr_section([p for p in prs if not pr_ended(p)], "all-prs"), active="prs")


def render_claims(claims: list[dict] | None, csrf: str | None = None, paused: bool = False) -> str:
    return page("Claims", claims_section(claims, csrf, paused), active="claims", live="tick")


def render_task(
    detail: dict, csrf: str | None = None, error: str | None = None, factory_paused: bool = False
) -> str:
    """A task's page. With the CSRF token a failed one has Retry and an active or paused one Pause/Resume/Stop."""
    task = detail["task"]
    state = task.get("state")
    live = next((s for s in detail["steps"] if s.get("state") == "running" and s.get("step") != "linear"), None)
    label = task_label(
        task | {"running_step": live and live.get("step"), "running_seconds": live and int(live.get("duration_s") or 0)},
        factory_paused,
    )
    badge = state_badge(state, label)
    header = [
        *([("Name", f'<strong class="task-name">{esc(task["name"])}</strong>')] if task.get("name") else []),
        ("State", badge),
        ("Reason", esc(task.get("reason"))),
        ("Kind", esc(task.get("kind"))),
        ("Source", f"{esc(task.get('source'))} {pr_link(task.get('source_ref'))}"),
        ("Linear", linear_link(task.get("linear_issue_id"), task.get("linear_issue_url"))),
        *([("Project", esc(task["project"]))] if task.get("project") else []),
        ("Repos", esc(", ".join(task.get("repos") or []))),
        ("Pipeline", esc(" → ".join(task.get("pipeline") or []))),
        *([("Stops after", esc(", ".join(task["stop_after"])))] if task.get("stop_after") else []),
        *([("Rules you lifted", "<br>".join(esc(x) for x in lifts))] if (lifts := steer.describe(task.get("lifted") or {})) else []),
        ("Cost (notional)", f"${esc(detail.get('cost_usd'))}"),
    ]
    quoted = esc(quote(str(task.get("id")), safe=""))
    parts = []
    if error:
        parts.append(f'<p class="banner">{esc(error)}</p>')
    parts += [
        f'<p><span class="muted">{esc(task.get("id"))}</span> {badge}</p>',
        f'<div class="card">{pipeline_strip(task, detail["steps"])}</div>',
    ]
    if csrf and state in (*ops.ACTIVE, "paused"):
        token = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
        verb, text, cls = ("pause", "⏸️ Pause", "btn-option")
        if state not in ops.ACTIVE:
            verb, text, cls = "resume", "▶️ Resume", "btn-primary"
        button = f'<button type="submit" class="btn {cls}">{text}</button>'
        toggle = f'<form method="post" action="/task/{quoted}/{verb}">{token}{button}</form>'
        stop = f'<a class="btn btn-danger" href="/task/{quoted}/stop">🛑 Stop…</a>'
        parts.append(f'<div class="actions">{toggle}{stop}</div>')
    notes = detail.get("notes") or []
    if notes or (csrf and state not in ("done", "stopped", "closed")):
        items = "".join(
            f"<li>{esc(n.get('text'))} <span class=\"muted\">{'live to' if n.get('live') else 'read by'} "
            f"{'step ' + esc(n.get('step_id')) if n.get('step_id') else 'no step yet'}</span></li>"
            for n in notes
        )
        form = ""
        if csrf and state not in ("done", "stopped", "closed"):
            form = (
                f'<form method="post" action="/task/{quoted}/tell"><input type="hidden" name="csrf" value="{esc(csrf)}">'
                '<textarea name="answer" rows="2" placeholder="Tell it something: a running plan, develop or review '
                'gets it at its next tool call"></textarea><button type="submit" class="btn btn-primary">💬 Tell</button></form>'
            )
        parts.append(section("notes", "💬", "Your notes", (f"<ul>{items}</ul>" if items else "") + form))
    if found := explore_found(detail):
        parts.append(section("explore", "🔭", "What explore found", f'<pre class="md">{esc(found)}</pre>'))
    if csrf and state not in ("done", "stopped", "closed"):
        parts.append(section("steer", "🎛️", "Steer it", steer_forms(quoted, task, detail["steps"], csrf)))
    if asks := detail.get("asks") or []:
        items = "".join(
            f"<li><strong>{esc(a.get('question'))}</strong> <span class=\"muted\">{esc(a.get('step') or 'the code')},"
            f" ${esc(a.get('cost_usd'))}</span>{details('answer', a.get('answer') or '', open=i == 0)}</li>"
            for i, a in enumerate(asks)
        )
        parts.append(section("asks", "❓", "Your questions", f"<ul>{items}</ul>"))
    open_decisions = [d for d in detail["decisions"] if d.get("answer") is None]
    if open_decisions:
        items = "".join(
            f"<li>{decision_icon(d.get('kind'))} <strong>{decision_label(d.get('kind'))}</strong>"
            f" {esc(d.get('question'))} {decision_link(d.get('id'), 'Answer →', 'btn btn-primary')}</li>"
            for d in open_decisions
        )
        parts.append(section("waiting", "🙋", "Waiting for you", f"<ul>{items}</ul>", "attention"))
    if state == "failed":
        inner = f"<p>{esc(task.get('reason'))}</p>"
        if csrf:
            inner += (
                f'<form method="post" action="/task/{quoted}/retry">'
                f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
                '<button type="submit" class="btn btn-warn">Retry from the failed step</button></form>'
                '<p class="muted">It keeps the worktree, branch and earlier runs.</p>'
            )
        parts.append(section("failed", "❌", "It failed", inner, "attention"))
    parts.append('<div class="card"><ul>' + "".join(f"<li>{label}: {value}</li>" for label, value in header) + "</ul></div>")
    units = [[*cells(u, "repo", "branch", "state"), pr_link(u.get("pr_url"))] for u in detail["units"]]
    if task.get("kind") == "pr-review":
        units.append(["", "", "reviewed", pr_link(task.get("source_ref"))])
    parts.append(section("prs", "🔀", "Pull requests", table("repo|branch|state|PR", units)))
    if any(s.get("state") == "running" and s.get("step") != "linear" for s in detail["steps"]):
        parts.append(
            section("live-log", "📜", "Live log", f'<pre class="log">{esc(detail.get("log_tail"))}</pre>')
        )
    steps = [
        [
            *cells(s, "id", "step", "round"),
            f'<span class="step step-{esc(s.get("state"))}">{esc(s.get("state"))}</span>',
            *cells(s, "model", "started_at"),
            esc(fmt_age(s.get("duration_s"))),
            *cells(s, "cost_usd", "error"),
            details("log", s["log_tail"], open=s.get("state") == "running", cls="log") if s.get("log_tail") else "",
        ]
        for s in detail["steps"]
    ]
    headers = "id|step|round|state|model|started|duration|cost (notional)|error|log"
    parts.append(section("steps", "🧩", "Steps", table(headers, steps,'<p class="muted">no step has run</p>')))
    decisions = [
        [
            decision_link(d["id"], d.get("kind")),
            *cells(d, "question"),
            esc(options_text(d.get("options"))),
            esc("open" if d.get("answer") is None else d["answer"]),
            *cells(d, "answered_at"),
        ]
        for d in detail["decisions"]
    ]
    parts.append(section("decisions", "🗳️", "Decisions", table("kind|question|options|answer|answered", decisions)))
    parts.append(details("Task text", task.get("body")))
    mode = None if error else ("tick" if live is not None else "state")
    return page(str(task.get("title")), "".join(parts), active="tasks", live=mode)


def render_stop(task: dict, csrf: str) -> str:
    quoted = esc(quote(str(task["id"]), safe=""))
    if task.get("state") not in (*ops.ACTIVE, "paused"):
        body = f'<p class="muted">A {esc(task.get("state"))} task can\'t be stopped.</p>'
    else:
        body = (
            f'<p class="banner">🛑 Stop {task_link(task["id"])} {esc(task.get("title"))} for good? It kills its '
            "running step and removes its worktrees; its branches and PRs stay. It can't be undone "
            "(retry works only on a failed task).</p>"
            f'<form method="post" action="/task/{quoted}/stop">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<button type="submit" class="btn btn-danger">Stop the task</button></form>'
        )
    body += f'<p><a class="chip" href="/task/{quoted}">← Back, keep it</a></p>'
    return page(f"Stop {task['id']}?", body, active="tasks")


def render_decisions(data: dict, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    cards = []
    for d in data["decisions"]:
        step = f"{d.get('step') or ''} {d.get('round') or ''}".strip()
        cards.append(
            f'<div class="card"><h3>{decision_icon(d.get("kind"))} {decision_label(d.get("kind"))}'
            f" for {esc(d.get('title'))}"
            f' <span class="muted">#{esc(d.get("id"))} · {esc(fmt_age(age_since(d.get("created_at"), now)))}</span></h3>'
            f'<p>{task_link(d["task_id"])} <span class="muted">{esc(step)}</span></p>'
            f"<p>{esc(d.get('question'))}</p>"
            f'<p class="muted">{esc(meaning_of(d))}</p>'
            f"{view_line(d)}"
            f'<p class="muted">Options: {esc(options_text(d.get("options")))}'
            f" · default: {esc(d.get('default_answer'))}</p>"
            f"{details('step output', json.dumps(d.get('step_output'), indent=2))}"
            f"<p>{decision_link(d['id'], 'Answer →', 'btn btn-primary')}</p></div>"
        )
    body = "".join(cards) or '<p class="empty">🎉 No decision is waiting.</p>'
    intro = "<p>Click a decision to answer it here, or answer it in your Claude session (the MCP's answer).</p>"
    return page("Open decisions", f"{intro}{body}", active="decisions")


def meaning_of(decision: dict) -> str:
    if decision.get("explanation_state") == "explaining":
        return "explaining…"
    return str((decision.get("explanation") or {}).get("meaning") or "")


def view_line(decision: dict) -> str:
    """The explainer's one-line recommendation, or '' when it gave none."""
    recommendation = (decision.get("explanation") or {}).get("recommendation")
    if recommendation and isinstance(recommendation, str):
        return f'<p class="view"><strong>My view:</strong> {esc(recommendation)}</p>'
    return ""


def suggested_box(decision: dict, form) -> str:
    """The explainer's exact suggested answer in an editable box with a 'Send it' button, or '' when it gave none."""
    text = (decision.get("explanation") or {}).get("suggested_answer")
    if not isinstance(text, str) or not text.strip():
        return ""
    return (
        '<p class="muted">Suggested answer: sent as written, edit it first if you like</p>'
        + form(
            f'<textarea name="answer" class="suggested">{esc(text.strip())}</textarea>'
            '<p><button type="submit" class="btn btn-primary">Send it</button></p>'
        )
    )


def explanation_of(decision: dict) -> dict:
    """The explanation when it is ready, else {}."""
    explanation = decision.get("explanation")
    return explanation if decision.get("explanation_state") == "ready" and isinstance(explanation, dict) else {}


def meaning_shown(decision: dict) -> str:
    """The explainer's meaning when it is ready and not empty, else ''."""
    meaning = explanation_of(decision).get("meaning")
    return meaning if isinstance(meaning, str) else ""


def happened(d: dict) -> str:
    """What happened, in one sentence: the explainer's first point, else the step's own summary."""
    summary = explanation_of(d).get("summary")
    output = d.get("step_output") if isinstance(d.get("step_output"), dict) else {}
    candidates = [summary[0] if isinstance(summary, list) and summary else None]
    candidates += [output.get("summary"), output.get("claude_summary")]
    for text in candidates:
        if isinstance(text, str) and text.strip():
            return text
    return f"The {d['step']} step finished round {d.get('round')}." if d.get("step") else "The step finished."


def keyed(point: str) -> str:
    """'key words: the rest' with the key words in bold."""
    head, sep, rest = point.partition(": ")
    if sep and 1 <= len(head) <= 40:
        return f"<strong>{esc(head)}</strong>: {esc(rest)}"
    return esc(point)


def story(d: dict) -> str:
    """The first thing read: what this is, what happened, what is decided now, in three lines."""
    kind = d.get("kind")
    step = f"{d.get('step') or ''} {d.get('round') or ''}".strip()
    age = fmt_age(age_since(d.get("created_at"), datetime.now(UTC)))
    facts = " · ".join(fact for fact in (esc(step), f"{esc(age)} old" if age else "") if fact)
    meaning = meaning_shown(d)
    if meaning:
        now = esc(one_line(meaning))
    elif d.get("explanation_state") == "explaining":
        now = "explaining… (this page updates when it is ready)"
    else:
        now = f'{esc(one_line(d.get("question")))} <span class="muted">(no explanation: the wording call failed)</span>'
    return (
        '<div class="card story">'
        f'<p class="lead">{decision_icon(kind)} <strong>{decision_label(kind)}</strong>'
        f' · task {task_link(d["task_id"])} <span class="muted">· {facts}</span></p>'
        f"<p><strong>So far:</strong> {esc(one_line(happened(d)))}</p>"
        f"<p><strong>Decide now:</strong> {now}</p>"
        "</div>"
    )


def points(d: dict) -> list[str]:
    """The explainer's points after the first (that one is the story's), without repeats of the meaning, the
    story's line or an earlier point."""
    summary = explanation_of(d).get("summary")
    if not isinstance(summary, list):
        return []
    kept: list[str] = []
    for point in summary[1:]:
        text = str(point)
        if not text.strip() or any(same_text(text, seen) for seen in (meaning_shown(d), happened(d), *kept)):
            continue
        kept.append(text)
    return kept


def short_questions(d: dict) -> list | None:
    """The explainer's short form of the step's questions, or None when it has none for them."""
    short = explanation_of(d).get("questions")
    output = d.get("step_output")
    asked = output.get("questions") if isinstance(output, dict) else None
    if not isinstance(short, list) or not all(isinstance(q, dict) for q in short):
        return None
    return short if len(short) == len([q for q in asked or [] if isinstance(q, dict)]) else None


def asked_pairs(d: dict) -> list[tuple]:
    """The (question, suggested answer) pairs the step asked, in full."""
    output = d.get("step_output")
    asked = output.get("questions") if isinstance(output, dict) else None
    return [(q.get("question"), q.get("suggested_answer")) for q in asked or [] if isinstance(q, dict)]


def render_decision(d: dict, csrf: str, error: str | None = None, typed: str = "") -> str:
    """One decision, in the order the operator reads it: one heading, the story in three lines (what this is,
    what happened, what is decided now), a short list of what changes with the questions one line each, then
    My view with the suggested answer (an editable box with a Send it button, while open and only when the
    explainer gave one) and the options as buttons (while open) with the forms that answer it. Folded and
    closed at the end: the options as a For/Against table, what the step produced, the questions in full, the
    raw plan and the raw output.

    It updates in place only while no text is selected and no field has focus or input; a refused answer's page
    (error) never updates.
    """
    action = f"/decision/{esc(quote(str(d['id']), safe=''))}"
    kind, state, explanation = d.get("kind"), d.get("explanation_state"), d.get("explanation") or {}
    output = d.get("step_output")
    parts = []
    if error:
        parts.append(f'<p class="banner">{esc(error)}</p>')
    parts.append(story(d))

    shown = []
    if listed := points(d):
        heading = "What changes" if kind in ("plan_approval", "claude_edits") else "Key points"
        items = "".join(f"<li>{keyed(point)}</li>" for point in listed)
        shown.append(f'<h2>{heading}</h2><ol class="numbered">{items}</ol>')
    if full := asked_pairs(d):
        short = short_questions(d)
        pairs = [(q.get("ask"), q.get("answer")) for q in short] if short is not None else full
        shown.append(fold(f"Questions ({len(pairs)})", questions_list(pairs), open=True))
    if shown:
        parts.append(f'<div class="card decision points">{"".join(shown)}</div>')

    choose = []
    if view := view_line(d):
        choose.append(view)

    more = []
    if state == "ready" and explanation and d.get("options"):
        legend = '<p class="muted legend">Green: for. Red: against. The green box is my suggested answer.</p>'
        more.append(fold("Options, for and against", options_table(d["options"], explanation.get("options")) + legend))
    meaning = meaning_shown(d)
    asked = ""
    if meaning and d.get("question") and not same_text(d["question"], meaning):
        asked = f'<p class="muted">Asked: {esc(d["question"])}</p>'
    if inner := asked + produced(d):
        more.append(fold("What the step produced", inner))
    if short_questions(d) is not None and full:
        more.append(fold("Questions in full", questions_list(full)))
    if kind == "plan_approval" and isinstance(output, dict) and isinstance(output.get("markdown"), str):
        more.append(details("Full plan (markdown)", output["markdown"]))
    more.append(details("Full step output (JSON)", json.dumps(output, indent=2)))
    more_card = f'<div class="card decision more">{"".join(more)}</div>'
    title = f"Decision {d['id']}: {d.get('title')} ({d['task_id']})"

    if d.get("answer") is not None:
        choose.append(
            f"<h2>Answered</h2><p>{esc(d['answer'])}</p>"
            f'<p class="muted">by {esc(d.get("answered_by"))} at {esc(d.get("answered_at"))}</p>'
        )
        parts += [f'<div class="card decision decide">{"".join(choose)}</div>', more_card]
        return page(title, "".join(parts), active="decisions", live=None if error else "state")

    def answer_form(field: str) -> str:
        return (
            f'<form method="post" action="{action}">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">{field}</form>'
        )

    if suggestion := suggested_box(d, answer_form):
        choose.append(suggestion)
    options = d.get("options") or []
    # a placeholder like "<what to change>" or "edit: <the review>" is typed in the text box, not sent as is
    literal = [o for o in options if isinstance(o, str) and "<" not in o]
    placeholders = [str(o) for o in options if o not in literal]
    choose.append("<h2>Your answer</h2>")
    if literal:
        buttons = "".join(
            answer_form(
                f'<input type="hidden" name="answer" value="{esc(option)}">'
                f'<button type="submit" class="btn btn-option">{esc(option)}</button>'
            )
            for option in literal
        )
        choose.append(f'<div class="actions">{buttons}</div>')
    hint = esc(": " + ", ".join(placeholders)) if placeholders else ""
    typing = answer_form(
        f'<textarea name="answer">{esc(typed)}</textarea>'
        '<p><button type="submit" class="btn btn-primary">Answer</button></p>'
    )
    choose += [f'<p class="muted">Or write it yourself{hint}</p>', typing]
    parts += [f'<div class="card decision decide">{"".join(choose)}</div>', more_card]
    return page(title, "".join(parts), active="decisions", live=None if error else "state")


def options_table(options: list, explained) -> str:
    """Each option with what is for and against it, from the explanation, in the decision's order."""
    by_option = {str(e.get("option")): e for e in explained or [] if isinstance(e, dict)}

    def side(found, key: str, cls: str) -> str:
        items = found.get(key)
        if not isinstance(items, list) or not items:
            return '<span class="muted">none</span>'
        return f'<span class="{cls}">{"<br>".join(esc(item) for item in items)}</span>'

    rows = []
    for option in options:
        found = by_option.get(str(option), {})
        rows.append([f"<strong>{esc(option)}</strong>", side(found, "pros", "pro"), side(found, "cons", "con")])
    return table("Option|For|Against", rows, "")


def one_line(text) -> str:
    text = "" if text is None else str(text)
    return text[:LINE_CHARS] + "…" if len(text) > LINE_CHARS else text


def where(path, line) -> str:
    return esc(path) + (f":{esc(line)}" if line else "")


def comment_link(url) -> str:
    """Only a GitHub comment URL becomes a link (same rule as pr_link)."""
    text = "" if url is None else str(url)
    if COMMENT_URL.fullmatch(text):
        return f'<a href="{esc(text)}">GitHub\'s reasons</a>'
    return esc(text)


def questions_list(items: list) -> str:
    """(ask, answer) pairs, numbered, each answer after an arrow; '' when there are none."""
    if not items:
        return ""
    lines = "".join(
        f'<li>{esc(ask)} <span class="arrow" aria-hidden="true">→</span> <strong>{esc(answer)}</strong></li>'
        for ask, answer in items
    )
    return f'<ol class="numbered qa">{lines}</ol>'


def produced(d: dict) -> str:
    """A short, kind-specific view of what the step produced; '' when there is nothing to show."""
    output, kind = d.get("step_output"), d.get("kind")
    if not isinstance(output, dict):
        return ""
    if kind == "plan_approval":
        return produced_plan(output)
    if kind == "review_dispute":
        return produced_dispute(output, d.get("develop_reply"))
    if kind == "pr_human_review":
        return produced_human_review(output)
    if kind == "claude_edits":
        return produced_claude_edits(output)
    if kind == "question" and output.get("summary"):
        return f"<p>{esc(output['summary'])}</p>"
    if kind == "checkpoint":
        return produced_checkpoint(output)
    return ""


def produced_checkpoint(output: dict) -> str:
    """What the step the task stopped after did: explore's findings, a plan, or a summary; and the notes."""
    if isinstance(output.get("markdown"), str):
        out = f'<pre class="md">{esc(output["markdown"])}</pre>'
    else:
        out = f"<p>{esc(output['summary'])}</p>" if output.get("summary") else ""
    notes = [n for n in output.get("developer_notes") or [] if isinstance(n, dict)]
    if notes:
        lines = "".join(
            f"<li>note {esc(n.get('note'))}: {'followed' if n.get('followed') else 'not followed'}: {esc(n.get('how'))}</li>"
            for n in notes
        )
        out += f"<p>What it did with your notes:</p><ul>{lines}</ul>"
    return out


def produced_plan(output: dict) -> str:
    items = []
    for unit in output.get("units") or []:
        if not isinstance(unit, dict):
            continue
        after = f" (after {esc(', '.join(str(r) for r in unit['depends_on']))})" if unit.get("depends_on") else ""
        line = (
            f"<strong>{esc(unit.get('repo'))}</strong>{after}: {esc(unit.get('goal'))}"
            f' <span class="muted">{len(unit.get("files") or [])} file(s)</span>'
        )
        if unit.get("touches_decision_paths"):
            line += f" · needs a person: {esc(', '.join(str(p) for p in unit['touches_decision_paths']))}"
        if unit.get("operator_edits"):
            line += f" · operator edits: {len(unit['operator_edits'])}"
        items.append(f"<li>{line}</li>")
    return f'<ol class="numbered">{"".join(items)}</ol>' if items else ""


def produced_dispute(output: dict, develop_reply) -> str:
    out = f"<blockquote>{esc(output['summary'])}</blockquote>" if output.get("summary") else ""
    if found := [f for f in output.get("findings") or [] if isinstance(f, dict)]:
        base = ' <span class="muted">(already on base)</span>'
        lines = "".join(
            f"<li><strong>{esc(f.get('severity'))}</strong> {where(f.get('file'), f.get('line'))}"
            f" {esc(one_line(f.get('text')))}{base if f.get('already_on_base') else ''}</li>"
            for f in found
        )
        out += f'<ul class="findings">{lines}</ul>'
    else:
        out += '<p class="muted">no open findings</p>'
    reply = f"<p>{esc(develop_reply)}</p>" if develop_reply else '<p class="muted">develop left no summary</p>'
    return f"{out}<h3>Develop's reply</h3>{reply}"


def produced_human_review(output: dict) -> str:
    pr = pr_link(output.get("pr_url"))
    if edits := [e for e in output.get("operator_edits") or [] if isinstance(e, dict)]:
        lines = "".join(f"<li><strong>{esc(e.get('path'))}</strong>: {esc(e.get('change'))}</li>" for e in edits)
        out = (
            f"<p>The PR stays a draft: {len(edits)} edit(s) to decision paths for you on {pr}</p>"
            f'<ol class="numbered">{lines}</ol>'
        )
    else:
        out = f"<p>Ready for review: {pr}. Approve and merge it on GitHub, or say what's wrong.</p>"
    if output.get("note"):
        out += f'<p class="muted">Note: {esc(output["note"])}</p>'
    return out


def produced_claude_edits(output: dict) -> str:
    out = f"<p>{esc(output['claude_summary'])}</p>" if output.get("claude_summary") else ""
    out += "<h2>Diff</h2>" + "".join(
        f"<h3>{esc(item.get('path'))}</h3><pre>{esc(item.get('diff'))}</pre>"
        for item in output.get("claude_pending") or []
    )
    if refused := [r for r in output.get("claude_refused") or [] if isinstance(r, dict)]:
        lines = "".join(f"<li>{esc(r.get('path'))}: {esc(r.get('why'))}</li>" for r in refused)
        out += f"<ul>{lines}</ul>"
    return out


def render_costs(today: dict, week: dict) -> str:
    parts = [f'<div class="note">{esc(ops.COST_NOTE)}</div>']
    for heading, data in (("Today", today), ("Last 7 days", week)):
        total = data["total"]
        card = [
            f"<h2>{esc(heading)}</h2>",
            table(COST_HEADERS, [cells(total, *COST_KEYS)]),
        ]
        for label, key, columns in (
            ("By step", "by_step", ("step",)),
            ("By model", "by_model", ("model",)),
            ("By step and model", "by_step_and_model", ("step", "model")),
        ):
            rows = [cells(r, *columns, *COST_KEYS) for r in data[key]]
            headers = "|".join([*columns, COST_HEADERS])
            card += [f"<h3>{esc(label)}</h3>", table(headers, rows, '<p class="muted">no model runs</p>')]
        parts.append(f'<div class="card">{"".join(card)}</div>')
    return page("Notional cost", "".join(parts), active="costs")


def cells(row: dict, *keys: str) -> list[str]:
    return [esc(row.get(key)) for key in keys]


def titled(row: dict) -> str:
    """A task's short name, then its title: how a person tells tasks apart at a glance."""
    title = esc(row.get("title"))
    return f'<strong class="task-name">{esc(row["name"])}</strong> {title}' if row.get("name") else title


def task_link(task_id) -> str:
    return f'<a href="/task/{esc(quote(str(task_id), safe=""))}">{esc(task_id)}</a>'


def decision_link(decision_id, text, cls: str | None = None) -> str:
    klass = f' class="{esc(cls)}"' if cls else ""
    return f'<a{klass} href="/decision/{esc(quote(str(decision_id), safe=""))}">{esc(text)}</a>'


def table(headers: str, rows: list[list[str]], empty: str = '<p class="muted">none</p>') -> str:
    """Headers are fixed text split on "|"; each cell is HTML the caller has already escaped."""
    if not rows:
        return empty
    head = "".join(f"<th>{h}</th>" for h in headers.split("|"))
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def details(summary: str, text: str, open: bool = False, cls: str = "") -> str:
    klass = f' class="{esc(cls)}"' if cls else ""
    return f"<details{' open' if open else ''}><summary>{esc(summary)}</summary><pre{klass}>{esc(text)}</pre></details>"


def fold(label: str, inner_html: str, open: bool = False) -> str:
    """A labelled fold; the inner HTML is already escaped. Closed unless `open`."""
    return f'<details class="fold"{" open" if open else ""}><summary>{esc(label)}</summary>{inner_html}</details>'


def same_text(a, b) -> bool:
    """The same words, ignoring case, spaces and a final full stop; empty text is never the same."""
    first, second = (str(x).strip().rstrip(".").casefold() for x in (a, b))
    return bool(first) and first == second


def options_text(options) -> str:
    return ", ".join(str(o) for o in options) if isinstance(options, list) else str(options or "")


def age_since(iso, now: datetime) -> int | None:
    try:
        return int((now - datetime.fromisoformat(iso)).total_seconds())
    except TypeError, ValueError:
        return None


def explore_found(detail: dict) -> str:
    """The latest finished explore's findings (markdown), '' when the task didn't explore."""
    found = detail.get("explore_found")
    return found if isinstance(found, str) else ""


def steer_forms(quoted: str, task: dict, steps: list[dict], csrf: str) -> str:
    """Redo a step with a note, ask the task a question, add a step: the dashboard's cfl redo, ask, add-step."""
    token = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
    pipeline = list(task.get("pipeline") or [])
    ran = {s.get("step") for s in steps}
    redoable = [s for s in REDO_STEPS if s in pipeline and s in ran]
    out = []
    if redoable:
        options = "".join(f'<option value="{esc(s)}">{esc(s)}</option>' for s in redoable)
        out.append(
            f'<form method="post" action="/task/{quoted}/redo">{token}<label>🔁 Redo <select name="step">{options}'
            '</select></label><textarea name="answer" rows="2" placeholder="What to do differently (optional): explore,'
            ' plan and develop run as a new round, review and checks on the same code"></textarea>'
            '<button type="submit" class="btn btn-option">Redo</button></form>'
        )
    out.append(
        f'<form method="post" action="/task/{quoted}/ask">{token}<textarea name="answer" rows="2" placeholder="Ask'
        ' it a question: its latest saved session answers, as a read-only copy; the task goes on"></textarea>'
        '<button type="submit" class="btn btn-option">❓ Ask (takes a minute)</button></form>'
    )
    missing = [s for s in ADDABLE if s not in pipeline]
    if missing:
        options = "".join(f'<option value="{esc(s)}">{esc(s)}</option>' for s in missing)
        after = '<option value="">where its kind has it</option>' + "".join(
            f'<option value="{esc(s)}">after {esc(s)}</option>' for s in ("classify", *pipeline)
        )
        out.append(
            f'<form method="post" action="/task/{quoted}/add-step">{token}<label>➕ Add <select name="step">{options}'
            f'</select></label> <select name="after">{after}</select>'
            ' <button type="submit" class="btn btn-option">Add step</button></form>'
        )
    return "".join(out)


def task_action(path: str) -> tuple[str, str] | None:
    """The task id and verb of a `/task/<id>/<verb>` path (retry, pause, resume, stop), or None."""
    if path.startswith("/task/"):
        for verb in TASK_ACTIONS:
            if path.endswith(f"/{verb}"):
                task_id = unquote(path.removeprefix("/task/").removesuffix(f"/{verb}"))
                if TASK_ID.fullmatch(task_id):
                    return task_id, verb
    return None


def make_handler(dsn: str | None, csrf: str, clock: TickClock | None = None, feed: ChangeFeed | None = None):
    class Handler(BaseHTTPRequestHandler):
        def _host_ok(self) -> str | None:
            """The Host header when it names this server (a rebinding site's own name is refused)."""
            port = self.server.server_address[1]
            host = self.headers.get("Host")
            return host if host in (f"127.0.0.1:{port}", f"localhost:{port}") else None

        def _theme(self) -> str | None:
            """The theme in the browser's cookie when it is one of ours, else None (follow the system)."""
            try:
                morsel = SimpleCookie(self.headers.get("Cookie", "")).get(THEME_COOKIE)
            except CookieError:
                return None
            return morsel.value if morsel is not None and morsel.value in THEMES else None

        def do_GET(self):
            if self._host_ok() is None:
                shown = page("Forbidden", "<p>This dashboard answers on 127.0.0.1 only.</p>", live=None)
                return self.send(403, shown)
            url = urlsplit(self.path)
            if url.path == "/events":
                return self.stream()
            if url.path == "/theme":
                return self.switch_theme(parse_qs(url.query).get("set", [None])[0])
            gen = self.feed.snapshot()[0]  # before the reads: a write after it makes the page's count stale
            try:
                with db.connect(dsn, read_only=True) as conn:
                    body = self.route(conn, url.path, parse_qs(url.query))
            except ops.Refused as refused:
                return self.send(404, page("Not found", f"<p>{esc(refused)}</p>", live=None))
            except psycopg.Error as error:
                return self.send(
                    503, page("Unavailable", f"<p>state unreachable (cfl up?)</p><p>{esc(error)}</p>", live=None)
                )
            if body is None:
                return self.send(404, page("Not found", "<p>No such page.</p>", live=None))
            self.send(200, stamped(body, gen))

        def stream(self) -> None:
            """Server-Sent Events for an open page: `hello` with the state's count on connect, then `state` when the
            state changed and `tick` after each daemon tick, and a comment every KEEPALIVE_SECONDS; it reads and
            writes nothing in the state."""
            if not self.feed.enter():
                return self.send(
                    503, page("Unavailable", "<p>Too many open dashboard pages: close some.</p>", live=None)
                )
            try:
                self._headers(200, "text/event-stream")
                self.end_headers()
                self.close_connection = True
                seen = self.feed.snapshot()
                self._write(f"retry: {RETRY_MS}\nevent: hello\ndata: {seen[0]}\n\n")
                while not self.feed.closed.is_set():
                    now = self.feed.wait(seen, KEEPALIVE_SECONDS)
                    if self.feed.closed.is_set():
                        break
                    out = ""
                    if now[0] != seen[0]:
                        out += f"event: state\ndata: {now[0]}\n\n"
                    if now[1] != seen[1]:
                        out += f"event: tick\ndata: {now[1]}\n\n"
                    self._write(out or ": keepalive\n\n")
                    seen = now
            except OSError:  # the browser closed the page
                return
            finally:
                self.feed.leave()

        def _write(self, text: str) -> None:
            self.wfile.write(text.encode())
            self.wfile.flush()

        def switch_theme(self, choice: str | None) -> None:
            """Set the theme cookie and go back to the page the switch was on; nothing else changes."""
            if choice not in (*THEMES, "auto"):
                return self.send(404, page("Not found", "<p>No such page.</p>", live=None))
            value, age = ("", 0) if choice == "auto" else (choice, 31536000)
            cookie = f"{THEME_COOKIE}={value}; Path=/; Max-Age={age}; SameSite=Strict; HttpOnly"
            self.redirect(self._back(), cookie)

        def _back(self) -> str:
            """The path of this server's own Referer, else the home page: never a redirect to another site."""
            try:
                referer = urlsplit(self.headers.get("Referer", ""))
            except ValueError:
                return "/"
            back = referer.path + (f"?{referer.query}" if referer.query else "")
            own = referer.netloc == self.headers.get("Host") and referer.path.startswith("/")
            if own and not referer.path.startswith("//") and back.isascii() and back.isprintable() and "\\" not in back:
                return back
            return "/"

        def route(self, conn, path: str, query: dict[str, list[str]]) -> str | None:
            if path == "/":
                report = restart.read_report(os.getpid())
                return render_status(
                    ops.status(conn),
                    ops.running(conn, report, LIVE_LOG_LINES),
                    ops.decisions(conn)["decisions"],
                    [p for p in ops.prs(conn)["prs"] if not pr_ended(p)],
                    ops.tasks(conn, "failed")["tasks"],
                    restart.status_line(conn, os.getpid()),
                    self.clock.view(),
                    ops.input_claims(conn)["claims"],
                    self.csrf,
                )
            if path == "/history":
                try:
                    number = int(query.get("page", ["1"])[0])
                except ValueError:
                    raise ops.Refused("page must be a number") from None
                state = query.get("state", [None])[0]
                project = query.get("project", [None])[0]
                if project is not None and project not in ops.project_ids():
                    raise ops.Refused(f"no project {project!r}")
                return render_history(
                    ops.tasks(conn, state, number, among=ops.ENDED_STATES, project=project),
                    ops.prs(conn, days=None)["prs"],
                )
            if path == "/claims":
                data = ops.input_claims(conn)
                return render_claims(data["claims"], self.csrf, data["factory_paused"])
            if path == "/prs":
                return render_prs(ops.prs(conn, days=None)["prs"])
            if path == "/decisions":
                return render_decisions(ops.decisions(conn))
            if path == "/costs":
                return render_costs(ops.costs(conn, "today"), ops.costs(conn, "7d"))
            if (action := task_action(path)) and action[1] == "stop":
                return render_stop(ops.task(conn, action[0])["task"], self.csrf)
            if path.startswith("/task/") and TASK_ID.fullmatch(
                task_id := unquote(path.removeprefix("/task/"))
            ):
                detail = ops.task(conn, task_id, step_log_lines=STEP_LOG_LINES)
                return render_task(detail, self.csrf, factory_paused=bool(config.get("paused", conn)))
            if path.startswith("/decision/") and DECISION_ID.fullmatch(decision_id := path.removeprefix("/decision/")):
                return render_decision(ops.decision(conn, int(decision_id)), self.csrf)
            return None

        def do_POST(self):
            """The dashboard's writes: a decision's answer (/decision/<id>), a task's retry, pause, resume or
            stop (/task/<id>/<verb>), a claim's run request (/claim/run) and a tick request (/tick). Every
            check comes before anything is read or written."""
            host = self._host_ok()
            if host is None or self.headers.get("Origin") != f"http://{host}":
                return self.refuse(403, "Forbidden", "This dashboard takes forms from its own pages only.")
            path = urlsplit(self.path).path
            action = task_action(path)
            if (
                path not in ("/tick", CLAIM_RUN)
                and action is None
                and not (path.startswith("/decision/") and DECISION_ID.fullmatch(path.removeprefix("/decision/")))
            ):
                return self.refuse(404, "Not found", "No such page.")
            if not self.headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
                return self.refuse(415, "Unsupported", "Send the page's form.")
            length = self.headers.get("Content-Length", "")
            if not (length.isascii() and length.isdigit()):
                return self.refuse(400, "Bad request", "Content-Length is required.")
            if int(length) > MAX_FORM_BYTES:
                return self.refuse(413, "Too large", "That form is too large.")
            try:
                fields = parse_qs(self.rfile.read(int(length)).decode("utf-8", "replace"), max_num_fields=4)
            except ValueError:
                return self.refuse(400, "Bad request", "That form has too many fields.")
            token = fields.get("csrf", [])
            if len(token) != 1 or not hmac.compare_digest(token[0].encode(), self.csrf.encode()):
                return self.refuse(403, "Forbidden", "The form's token is missing or wrong: reload the page.")
            if path == "/tick":  # only wakes the daemon's loop: the tick itself runs there, one at a time
                self.clock.request()
                return self.redirect("/#factory")
            if path == CLAIM_RUN:  # a request only: the daemon's claim sync runs the claim, never this process
                key, minutes = fields.get("key", []), fields.get("minutes", [])  # a blank box is dropped: None
                if len(key) != 1 or len(minutes) > 1 or (
                    minutes and not (minutes[0].isascii() and minutes[0].isdigit() and len(minutes[0]) <= 6)
                ):
                    return self.refuse(400, "Bad request", "A claim's key, and optionally whole minutes, are required.")
                try:
                    with db.connect(dsn) as conn:
                        ops.run_claim_now(conn, key[0], int(minutes[0]) if minutes else None, ops.DASHBOARD_USER)
                except ops.Refused as refused:
                    return self.refuse(400, "Not run", str(refused))
                except psycopg.Error as error:
                    return self.refuse(503, "Unavailable", f"state unreachable (cfl up?) {error}")
                self.clock.request()
                return self.redirect("/claims")
            given = fields.get("answer", [])
            answer = given[0] if len(given) == 1 else ""
            try:
                with db.connect(dsn) as conn:
                    try:
                        if action is not None:
                            task_id, verb = action  # verb is one of TASK_ACTIONS, each an ops function
                            if verb == "tell":  # the form's text is the developer's note
                                ops.tell(conn, task_id, answer, ops.DASHBOARD_USER)
                                return self.redirect(f"/task/{quote(task_id, safe='')}#notes")
                            step = (fields.get("step") or [""])[0]
                            if verb == "redo":
                                ops.redo(conn, task_id, step, answer.strip() or None, ops.DASHBOARD_USER)
                                return self.redirect(f"/task/{quote(task_id, safe='')}")
                            if verb == "add-step":
                                after = (fields.get("after") or [""])[0] or None
                                ops.add_step(conn, task_id, step, after, ops.DASHBOARD_USER)
                                return self.redirect(f"/task/{quote(task_id, safe='')}")
                            if verb == "ask":  # a short Claude run: this request waits for it (threaded server)
                                try:
                                    attach.ask_task(conn, task_id, answer)
                                except ops.Refused:
                                    raise
                                except Exception as error:  # noqa: BLE001 - shown on the page, like a refusal
                                    raise ops.Refused(f"the question couldn't be asked: {error}") from None
                                return self.redirect(f"/task/{quote(task_id, safe='')}#asks")
                            who = {"who": ops.DASHBOARD_USER} if verb == "retry" else {}
                            getattr(ops, verb)(conn, task_id, **who)
                            return self.redirect(f"/task/{quote(task_id, safe='')}")
                        decision_id = int(path.removeprefix("/decision/"))
                        ops.answer(conn, decision_id, answer, who=ops.DASHBOARD_USER)
                        return self.redirect(f"/decision/{decision_id}")
                    except ops.Refused as refused:
                        if action is not None:
                            detail = ops.task(conn, action[0], step_log_lines=STEP_LOG_LINES)
                            paused = bool(config.get("paused", conn))
                            return self.send(400, render_task(detail, self.csrf, str(refused), paused))
                        shown = render_decision(ops.decision(conn, decision_id), self.csrf, str(refused), answer)
                        return self.send(400, shown)
            except ops.Refused as missing:  # ops.task or ops.decision found no such task or decision
                return self.refuse(404, "Not found", str(missing))
            except psycopg.Error as error:
                return self.refuse(503, "Unavailable", f"state unreachable (cfl up?) {error}")

        def refuse(self, code: int, title: str, text: str) -> None:
            self.send(code, page(title, f"<p>{esc(text)}</p>", live=None))

        def _headers(self, code: int, content_type: str | None = None) -> None:
            self.send_response(code)
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, content_type if name == "Content-Type" and content_type else value)

        def send(self, code: int, body: str) -> None:
            data = themed(body, self._theme()).encode()
            self._headers(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def redirect(self, location: str, cookie: str | None = None) -> None:
            self._headers(303)
            self.send_header("Location", location)
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_) -> None:
            """A request per page update would fill daemon.log."""

    Handler.csrf = csrf
    Handler.clock = clock or TickClock()
    Handler.feed = feed or ChangeFeed(dsn)
    return Handler


def start(
    dsn: str | None = None, port: int | None = None, clock: TickClock | None = None, feed: ChangeFeed | None = None
) -> Server:
    """Serve in a daemon thread; the caller calls shutdown() and server_close() (which also ends the feed)."""
    csrf = secrets.token_urlsafe(32)  # per process: a page from before a restart can't answer
    feed = feed or ChangeFeed(dsn)
    server = Server(
        (paths.DASHBOARD_HOST, paths.dashboard_port() if port is None else port),
        make_handler(dsn, csrf, clock, feed),
    )
    server.feed = feed
    feed.start()
    threading.Thread(target=server.serve_forever, daemon=True, name="cfl-dashboard").start()
    return server
