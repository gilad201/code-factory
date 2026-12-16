"""The dashboard on 127.0.0.1:7600, styled by static/dashboard.css (docs/design/style-guide.md). The main page
is the board: the factory's state (slots, the tick, safe to restart, the claims), the developer's desk (the next
thing for them, the rest behind it, what finished today) and the line (each open or failed task as a lane of its
steps, the one it is at lit). /history lists what ended, /claims lists the claims; there are also the open PRs,
a task's page (its lane, live log and steering), open decisions and costs.

Read-only except these writes, all as `dashboard-user`: a decision's answer, a failed task's retry, accept
(its failed checks) or close (each with a reason), a task's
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
TASK_ACTIONS = ("retry", "pause", "resume", "stop", "tell", "redo", "ask", "add-step", "accept", "close")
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
    ("tasks", "/", "Board"),
    ("history", "/history", "History"),
    ("prs", "/prs", "Pull requests"),
    ("claims", "/claims", "Claims"),
    ("decisions", "/decisions", "Decisions"),
    ("costs", "/costs", "Costs"),
)
THEME_LINKS = (
    '<a class="theme-light" href="/theme?set=light" title="light">Light</a>'
    '<a class="theme-dark" href="/theme?set=dark" title="dark">Dark</a>'
    '<a class="theme-auto" href="/theme?set=auto" title="follow the system">Auto</a>'
)
# Every state is shown as a lamp (docs/design/style-guide.md): run, you, fail, wait, paused, done or off.
STATE_LAMPS = {
    "new": "wait", "ready": "wait", "running": "run", "waiting": "you", "paused": "paused",
    "done": "done", "failed": "fail", "stopped": "off", "closed": "done",
}  # fmt: skip
PR_KINDS = {
    "needs_you": ("needs a person", "you"),
    "in_pipeline": ("in the pipeline", "run"),
    "draft": ("draft", "wait"),
    "stalled": ("stalled", "fail"),
    "approved": ("approved", "done"),
    "answered": ("answered", "wait"),
    "merged": ("merged", "done"),
    "closed": ("closed", "off"),
}
PR_LABELS = {status: label for status, (label, _) in PR_KINDS.items()}
PR_LAMPS = {status: lamp_kind for status, (_, lamp_kind) in PR_KINDS.items()}
# a decision's kind: the action it asks of the developer, and the short note on its lit station
DECISION_KINDS = {
    "plan_approval": ("Approve the plan", "approve"),
    "question": ("Answer a question", "question"),
    "review_dispute": ("Settle a review dispute", "dispute"),
    "pr_human_review": ("Approve and merge the PR on GitHub", "merge"),
    "post_review": ("Confirm the review to post", "confirm"),
    "claude_edits": ("Apply the .claude/ edits?", "edits"),
    "take_issue": ("Take the Linear issue or leave it", "take it?"),
    "checkpoint": ("Stopped where you asked: go on, skip or tell", "checkpoint"),
}
DECISION_LABELS = {kind: label for kind, (label, _) in DECISION_KINDS.items()}
# what a lane waiting on a decision of each kind says: "waits for you to ..." (pr_human_review names its PR)
WAITS_FOR = {
    "plan_approval": "approve the plan",
    "question": "answer its question",
    "review_dispute": "settle a review dispute",
    "pr_human_review": "review and merge the PR",
    "post_review": "confirm the review to post",
    "claude_edits": "decide on the .claude/ edits",
    "take_issue": "take the Linear issue or leave it",
    "checkpoint": "go on, skip or tell (it stopped where you asked)",
}
DECISION_NOTES = {kind: note for kind, (_, note) in DECISION_KINDS.items()}
STEP_LAMPS = {"finished": "done", "running": "run", "failed": "fail", "lost": "fail", "killed": "off", "pending": "off"}
STATIONS = ("explore", "plan", "develop", "review", "checks", "pr", "ready", "learn")  # the line's usual order
# the line's lanes, in the order the developer acts on them: (key, heading)
GROUPS = (("you", "Waiting for you"), ("run", "Working"), ("fail", "Stopped"), ("wait", "Starting"), ("paused", "Paused"))
SHOW = {"you": "Needs you", "run": "Working", "fail": "Stopped", "wait": "Starting", "paused": "Paused"}
STYLE = paths.DASHBOARD_CSS.read_text(encoding="utf-8")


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


def pr_short(url) -> str:
    """`repo #4` for a GitHub PR URL, else the text itself."""
    text = "" if url is None else str(url)
    if ops.PR_URL.fullmatch(text):
        parts = text.rstrip("/").split("/")
        return f"{parts[-3]} #{parts[-1]}"
    return text


def pr_link(url) -> str:
    text = "" if url is None else str(url)
    if ops.PR_URL.fullmatch(text):
        return f'<a class="pr-link" href="{esc(text)}" title="{esc(text)}">{esc(pr_short(text))}</a>'
    return esc(text)


def linear_link(issue_id, url) -> str:
    text = "" if url is None else str(url)
    if linear.ISSUE_URL.fullmatch(text):
        return f'<a href="{esc(text)}">{esc(issue_id or text)}</a>'
    return esc(issue_id)


def money(value) -> str:
    """A notional cost in dollars, to the cent (a fraction of a cent shows as <$0.01)."""
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        return esc(value)
    return "<$0.01" if 0 < amount < 0.005 else f"${amount:.2f}"


def lamp(kind: str, label: str | None = None) -> str:
    """A state lamp; with `label` it is announced (role img), else it is decoration beside words."""
    said = f' role="img" aria-label="{esc(label)}"' if label else ' aria-hidden="true"'
    return f'<span class="lamp lamp-{esc(kind)}"{said}></span>'


def page(
    title: str, body: str, active: str | None = None, live: str | None = "state", heading: bool = True
) -> str:
    """A page. `live` says what makes it update in place: None (never), "state" (a write to the state) or "tick"
    (also each daemon tick). Every page has a plain Refresh link, so it works with scripts off. With `heading`
    the title is the page's h1; without, the body brings its own."""
    if live is not None and live not in LIVE_MODES:
        raise ValueError(f"live is None or one of {LIVE_MODES}, not {live!r}")
    mode = f'<meta name="cfl-live" content="{live}">' if live is not None else ""
    scripts = SCRIPTS if live is not None else ""
    tabs = "".join(
        f'<a class="tab tab-on" href="{href}" aria-current="page">{label}</a>'
        if key == active
        else f'<a class="tab" href="{href}">{label}</a>'
        for key, href, label in TABS
    )
    h1 = f'<div class="head"><h1>{esc(title)}</h1></div>' if heading else ""
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset=utf-8>'
        f"{mode}"
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{esc(title)} - cfl</title><style>{STYLE}</style></head><body>"
        f'<header class="bar"><a class="brand" href="/">{lamp("done")}cfl</a>'
        f'<nav class="places" aria-label="Places">{tabs}</nav><div class="plant">'
        '<a class="refresh btn btn-small btn-quiet" href="" title="reload this page">Refresh</a>'
        f'<span class="themes">{THEME_LINKS}</span></div></header>'
        '<p id="cfl-updates" class="updates" role="status" hidden>New updates on this page. '
        '<a href="">Refresh</a></p>'
        f"<main>{h1}{body}</main>{scripts}</body></html>"
    )


def themed(page_html: str, theme: str | None) -> str:
    if theme in THEMES:
        return page_html.replace("<html", f'<html data-theme="{theme}"', 1)
    return page_html


def stamped(page_html: str, gen: int) -> str:
    """A live page with the state's write count when it was rendered, for the script to compare with /events.
    The render functions stay pure: only the handler stamps."""
    return page_html.replace(
        '<meta name="cfl-live"', f'<meta name="cfl-gen" content="{int(gen)}"><meta name="cfl-live"', 1
    )


def state_badge(state, text=None) -> str:
    """The state's lamp and word: saying `text` when given (what really happens) else the state."""
    shown = state if text is None else text
    kind = STATE_LAMPS.get(state, "off")
    return f'<span class="state state-{esc(kind)} state-{esc(state)}">{lamp(kind)}{esc(shown)}</span>'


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
    label, kind = PR_LABELS.get(status, status), PR_LAMPS.get(status, "off")
    return f'<span class="state state-{esc(kind)} pr pr-{esc(str(status).replace("_", "-"))}">{lamp(kind)}{esc(label)}</span>'


def recheck_tag(tag, base, note, comment_url=None) -> str:
    """A PR's latest recheck with its base branch (ops.recheck_status), with a link to the PR comment about it."""
    tag = tag or "none"
    kind, text = {
        "passed": ("done", f"passes with main {esc(base)}"),
        "failed": ("fail", f"fails with main {esc(base)}"),
        "conflict": ("fail", f"conflicts with main {esc(base)}"),
        "running": ("run", "rechecking with main"),
        "broken": ("you", "recheck couldn't run"),
        "none": (None, "—"),
    }.get(tag, (None, esc(tag)))
    link = ""
    if comment_url and COMMENT_URL.fullmatch(str(comment_url)):  # the same rule as pr_link: only a GitHub URL
        link = f' <a href="{esc(comment_url)}">comment</a>'
    elif comment_url:
        link = f" {esc(comment_url)}"
    shown = f"{lamp(kind)}{text}" if kind else text
    return (
        f'<span class="state state-{esc(kind or "off")} tag-main-{esc(str(tag).replace("_", "-"))}"'
        f' title="{esc(note)}">{shown}</span>{link}'
    )


def decision_label(kind) -> str:
    return esc(DECISION_LABELS.get(kind, kind))


def fmt_position(text) -> str:
    """ops.position's `2/10 plan` as `step 2/10 · plan`; a step outside the pipeline as itself."""
    count, _, step = str(text or "").partition(" ")
    return f"step {count} · {step}" if step else count


def section(sid: str, heading: str, inner: str, cls: str = "", aside: str = "", flush: bool = False) -> str:
    """A titled region (a panel): `aside` goes at the right of its heading; `flush` puts `inner` (a table, a
    list) edge to edge instead of in a padded body."""
    body = inner if flush else f'<div class="body">{inner}</div>'
    return (
        f'<section id="{esc(sid)}" class="panel {esc(cls)}" aria-labelledby="{esc(sid)}-h">'
        f'<header><h2 id="{esc(sid)}-h">{esc(heading)}</h2>{aside}</header>{body}</section>'
    )


def list_url(state: str | None, page_number: int, project: str | None = None) -> str:
    query = urlencode({
        **({"state": state} if state else {}),
        **({"project": project} if project else {}),
        **({"page": page_number} if page_number > 1 else {}),
    })
    return f"/history?{query}" if query else "/history"


def board_url(show: str | None, project: str | None) -> str:
    query = urlencode({**({"show": show} if show else {}), **({"project": project} if project else {})})
    return f"/?{query}" if query else "/"


def pr_ended(p: dict) -> bool:
    """A PR that merged or closed, or whose task is closed: History's, not the main page's."""
    return p.get("status") in ("merged", "closed") or p.get("task_state") == "closed"


def pr_section(
    prs: list[dict], sid: str = "prs", empty: str = "No open pull requests.", heading: str = "Pull requests"
) -> str:
    rows = [
        [
            pr_link(p.get("pr_url")),
            f'<span class="tag">{esc(p.get("repo"))}</span>',
            f"{task_ref(p)}",
            pr_badge(p.get("status")),
            recheck_tag(p.get("recheck"), p.get("recheck_base"), p.get("recheck_note"), p.get("recheck_comment_url")),
            f'<span class="second">{esc(p.get("why"))}</span>',
            decision_link(p["review_decision_id"], "Answer", "btn btn-small btn-you")
            if p.get("review_decision_id") is not None and p.get("review_answer") is None
            else "",
        ]
        for p in sorted(prs, key=lambda p: ops.PR_STATUSES.index(p["status"]))
    ]
    inner = table("PR|repo|task|status|main|why|action", rows, f'<p class="empty">{esc(empty)}</p>')
    return section(sid, heading, f'<div class="scroll">{inner}</div>', flush=True)


def task_ref(row: dict, key: str = "task_id") -> str:
    """A task as its name (or id) linking to its page, then its title."""
    task_id = row.get(key)
    quoted = esc(quote(str(task_id), safe=""))
    shown = row.get("name") or task_id
    title = f' <span class="second">{esc(row.get("title"))}</span>' if row.get("title") else ""
    return f'<a class="name" href="/task/{quoted}">{esc(shown)}</a>{title}'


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
    """The daemon's last and next tick, with Tick now when there is a CSRF token (it only wakes the loop)."""
    view = view or {}
    line = "no tick yet"
    if view.get("last_tick_at") is not None:
        line = f"last tick {esc(fmt_age(view.get('last_tick_ago')))} ago, next in {esc(view.get('next_tick_in'))}s"
    if view.get("requested"):
        line += ", a tick is requested"
    out = f'<span class="num">{line}</span>'
    if csrf:
        out += (
            '<form class="inline" method="post" action="/tick">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<button type="submit" class="btn btn-small">Tick now</button></form>'
        )
    if view.get("last_error"):
        out += f'<span class="state state-fail">{lamp("fail")}{esc(view["last_error"])}</span>'
    return out


def claims_line(claims: list[dict], paused: bool) -> str:
    """One line on the claims, linking to the Claims tab: when the next one runs."""
    if not claims:
        text = "no claims, every input is off"
    else:
        count = f"{len(claims)} claim{'' if len(claims) == 1 else 's'}"
        waits = [c["next_run_in"] for c in claims if c.get("next_run_in") is not None]
        if paused:
            text = f"{count}, paused: Run now requests wait for resume"
        elif not waits or any(c.get("requested") or c.get("due") for c in claims):
            text = f"{count}, next run on the next tick"
        else:
            text = f"{count}, next run in {fmt_age(min(waits))}"
    return f'<a href="/claims">{esc(text)}</a>'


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
        f'<form class="form-row" method="post" action="{CLAIM_RUN}"><input type="hidden" name="csrf" value="{esc(csrf)}">'
        f'<input type="hidden" name="key" value="{esc(claim.get("key"))}">{minutes}'
        '<button type="submit" class="btn btn-small">Run now</button></form>'
    )


def claims_section(claims: list[dict] | None, csrf: str | None = None, paused: bool = False) -> str:
    """Each cfl claim: what it takes, its timer, when it last fired and ran, and its next run. With the CSRF
    token a claim that has no request pending has a Run now button."""
    if not claims:
        empty = (
            '<p class="empty">No claims: every input is off. Register one with <code>cfl claim linear</code>, '
            "<code>cfl claim github</code> or <code>cfl claim slack '#channel'</code>.</p>"
        )
        return section("claims", "Registered claims", empty, flush=True)
    rows = []
    for c in claims:
        fired = "never"
        if c.get("last_fired_ago") is not None:
            fired = f"{esc(fmt_age(c['last_fired_ago']))} ago"
            if c.get("last_fired_by"):
                fired += f", Run now by {esc(c['last_fired_by'])}"
            if c.get("last_fired_lookback"):
                fired += f", read back {esc(fmt_age(c['last_fired_lookback'] * 60))}"
        ran = "never"
        if c.get("last_run_ago") is not None:
            ran = f"{esc(fmt_age(c['last_run_ago']))} ago: {esc(c.get('last_run'))}"
        rows.append(
            [
                f'<span class="tag">{esc(c.get("source"))}</span>',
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
    return f'<p class="hint">{note}</p>' + section("claims", "Registered claims", f'<div class="scroll">{table(headers, rows)}</div>', flush=True)


# ---- the board ----


def group_of(task: dict) -> str:
    """Which of GROUPS a task's lane is in."""
    state = task.get("state")
    if state == "failed":
        return "fail"
    if state == "paused":
        return "paused"
    if task.get("running_step") or state == "running":
        return "run"
    if state == "waiting":
        return "you"
    return "wait"


def columns_for(pipelines: list) -> list[str]:
    """The line's stations: every step of these pipelines (not classify), in STATIONS' order, with a step of
    your own (pipelines.yaml) after the step before it in its pipeline."""
    order = list(STATIONS)
    used: set[str] = set()
    for pipe in pipelines:
        before = None
        for step in pipe or ():
            if step == "classify":
                continue
            used.add(step)
            if step not in order:
                order.insert(order.index(before) + 1 if before in order else len(order), step)
            before = step
    return [s for s in order if s in used]


def lit_station(task: dict, states: dict[str, str], pipe: list[str]) -> tuple[str, str, str] | None:
    """The station a lane lights, as (step, lamp, note): where it runs, waits for you, failed, is paused, or
    starts next; None when it is done."""
    state, at = task.get("state"), task.get("at_step")
    if task.get("running_step") in pipe:
        return task["running_step"], "run", fmt_age(task.get("running_seconds"))
    upcoming = next((s for s in pipe if states.get(s) != "finished"), None)
    if state == "failed":
        step = at if at in pipe else upcoming
        return (step, "fail", "lost" if states.get(step) == "lost" else "failed") if step else None
    if state == "waiting":
        kind = str(task.get("reason") or "").removeprefix("decision: ")
        step = at if at in pipe else upcoming
        return (step, "you", DECISION_NOTES.get(kind, "waits")) if step else None
    if state == "paused":
        step = at if at in pipe and states.get(at) != "finished" else upcoming
        return (step, "paused", "paused") if step else None
    if state in ("done", "stopped", "closed"):
        return None
    return (upcoming, "wait", "next") if upcoming else None


def lane_cells(task: dict, states: dict[str, str], columns: list[str], paused: bool) -> str:
    """A lane's stations: solid track through what passed, the lit one with its note, hairline ahead."""
    pipe = [s for s in task.get("pipeline") or [] if s != "classify"]
    if not pipe:
        note = task_label(task, paused)
        if task.get("running_step"):
            note = f"{task['running_step']} running, {fmt_age(task.get('running_seconds'))}"
        elif task.get("state") == "new" and not paused:
            note = "classifying…"
        return f'<td colspan="{len(columns)}"><div class="station absent"><span class="note">{esc(note)}</span></div></td>'
    lit = lit_station(task, states, pipe)
    at = {s: i for i, s in enumerate(columns)}
    spots = sorted(at[s] for s in pipe if s in at)
    first, last = spots[0], spots[-1]

    def passed(step: str) -> bool:
        return states.get(step) == "finished" and not (lit and lit[0] == step)

    cells = []
    for i, col in enumerate(columns):
        ends = (" first" if i == first else "") + (" last" if i == last else "")
        if col not in pipe:
            if first < i < last:
                left = next(c for c in reversed(columns[:i]) if c in pipe)
                right = next(c for c in columns[i + 1 :] if c in pipe)
                solid = passed(left) and (passed(right) or (lit is not None and lit[0] == right))
                cells.append(f'<td><div class="station through{" passed" if solid else ""}"></div></td>')
            else:
                cells.append('<td><div class="station absent"></div></td>')
        elif lit and lit[0] == col:
            _, kind, note = lit
            cls = {"run": "at-run", "you": "at-you", "fail": "at-fail"}.get(kind, "")
            said = f"{col}: {note}"
            cells.append(
                f'<td><div class="station {cls}{ends}">{lamp(kind, said)}'
                f'<span class="note num">{esc(note)}</span></div></td>'
            )
        elif passed(col):
            cells.append(f'<td><div class="station passed{ends}">{lamp("done", f"{col}: done")}</div></td>')
        else:
            cells.append(f'<td><div class="station{ends}">{lamp("off")}</div></td>')
    return "".join(cells)


def decision_pr(d: dict) -> str | None:
    """The PR a pr_human_review decision is about, when it is a GitHub PR URL."""
    output = d.get("step_output") if isinstance(d.get("step_output"), dict) else {}
    pr = output.get("pr_url") if d.get("kind") == "pr_human_review" else None
    return str(pr) if pr and ops.PR_URL.fullmatch(str(pr)) else None


def waits_for(d: dict) -> str:
    """What a task waiting on decision `d` waits for, as HTML: 'waits for you to merge repo #6'."""
    if pr := decision_pr(d):
        return f"waits for you to merge {pr_link(pr)}"
    return f"waits for you to {esc(WAITS_FOR.get(d.get('kind'), 'answer a decision'))}"


def lane(
    task: dict,
    states: dict[str, str],
    columns: list[str],
    paused: bool,
    run: dict | None = None,
    several: bool = False,
    waiting: dict | None = None,
) -> str:
    """One task's row on the line: its name, title and what it is doing (for a running step its model, round,
    repo and last log line; for one that waits on you, what for), then its stations."""
    group = group_of(task)
    cls = {"you": ' class="you"', "fail": ' class="fail"'}.get(group, "")
    project = f'<span class="tag">{esc(task.get("project") or "?")}</span>' if several else ""
    why = esc(task.get("reason")) if group == "fail" and task.get("reason") else esc(task_label(task, paused))
    position = fmt_position(task.get("position"))
    if group == "you" and waiting:
        why = waits_for(waiting)
    elif position and group != "fail":
        why = f"{esc(position)}, {why}"
    tail = ""
    if run:
        said = [str(run["model"])] if run.get("model") else []
        said += [f"round {run['round']}"] if run.get("round") else []
        said += [str(run["repo"])] if run.get("repo") else []
        why = esc(", ".join(said)) or why
        if line := last_line(run.get("log_tail")):
            tail = f'<span class="live" title="the step\'s log">{esc(line)}</span>'
    quoted = esc(quote(str(task["id"]), safe=""))
    return (
        f'<tr{cls}><th scope="row"><a class="name" href="/task/{quoted}">{esc(task.get("name") or task["id"])}</a>'
        f'{project}<span class="title">{esc(task.get("title"))}</span><span class="why">{why}</span>{tail}</th>'
        f"{lane_cells(task, states, columns, paused)}</tr>"
    )


def line_table(rows_html: str, columns: list[str], with_names: bool = True) -> str:
    heads = "".join(f'<th scope="col">{esc(c)}</th>' for c in columns)
    first = '<th class="lane-head" scope="col"><span class="sr">Task</span></th>' if with_names else ""
    cols = '<colgroup><col style="width: 36%">' + f'<col span="{len(columns)}"></colgroup>' if with_names else ""
    return f'<table class="line">{cols}<thead><tr>{first}{heads}</tr></thead><tbody>{rows_html}</tbody></table>'


def short_line(text, chars: int = 120) -> str:
    """The first sentence of `text`, cut to `chars`: a queue row's one line."""
    first = str(text or "").strip().split("\n", 1)[0]
    head, dot, _ = first.partition(". ")
    first = head + "." if dot else first
    return first if len(first) <= chars else first[: chars - 1].rstrip() + "…"


def last_line(text) -> str:
    """The last line of a log tail that says something."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return lines[-1][:160] if lines else ""


def the_line(
    tasks: list[dict],
    steps: dict,
    paused: bool,
    live: dict,
    show: str | None,
    project: str | None,
    several: bool,
    waiting: dict | None = None,
) -> str:
    """Every open and failed task as a lane, grouped in the order you act on them, with filters."""
    counts = {key: sum(1 for t in tasks if group_of(t) == key) for key, _ in GROUPS}
    chips = [
        f'<strong>All <span class="n">{len(tasks)}</span></strong>'
        if show is None
        else f'<a href="{esc(board_url(None, project))}">All <span class="n">{len(tasks)}</span></a>'
    ]
    for key, _ in GROUPS:
        if not counts[key] and show != key:
            continue
        label = f'{esc(SHOW[key])} <span class="n">{counts[key]}</span>'
        chips.append(
            f"<strong>{label}</strong>" if show == key else f'<a href="{esc(board_url(key, project))}">{label}</a>'
        )
    filters = f'<nav class="filters" aria-label="Show">{"".join(chips)}</nav>'
    by_project = ""
    if several:
        names = sorted({str(t.get("project") or "?") for t in tasks} | ({project} if project else set()))
        links = [
            "<strong>every project</strong>" if project is None else f'<a href="{esc(board_url(show, None))}">every project</a>'
        ] + [
            f"<strong>{esc(p)}</strong>" if p == project else f'<a href="{esc(board_url(show, p))}">{esc(p)}</a>'
            for p in names
        ]
        by_project = f'<nav class="filters" aria-label="Project">{"".join(links)}</nav>'
    shown = [t for t in tasks if (show is None or group_of(t) == show) and (project is None or t.get("project") == project)]
    if not tasks:
        inner = (
            '<p class="empty">Nothing is on the line. Hand it work with <code>cfl add</code>, '
            "or ask your Claude session to.</p>"
        )
    elif not shown:
        inner = '<p class="empty">No task matches this filter.</p>'
    else:
        columns = columns_for([t.get("pipeline") for t in shown]) or ["plan"]
        rows = []
        for key, heading in GROUPS:
            members = [t for t in shown if group_of(t) == key]
            if not members:
                continue
            rows.append(f'<tr class="group"><th colspan="{len(columns) + 1}" scope="colgroup">{esc(heading)}</th></tr>')
            rows += [
                lane(t, steps.get(t["id"], {}), columns, paused, live.get(t["id"]), several, (waiting or {}).get(t["id"]))
                for t in members
            ]
        inner = f'<div class="scroll">{line_table("".join(rows), columns)}</div>'
    head = f"{by_project}{filters}" if tasks else ""
    return section("line", "The line", inner, aside=head, flush=True)


def desk_items(decisions: list[dict], failed: list[dict], prs, csrf: str | None, now: datetime) -> list[dict]:
    """What waits for the developer, oldest first: each open decision and failed task, then each PR that needs a
    person and has no open decision. Each has its `front` (the raised card) and `row` (a line in the queue)."""
    items = []
    for d in decisions:
        age = age_since(d.get("created_at"), now)
        what = meaning_shown(d) or str(d.get("question") or "")[:QUESTION_CHARS]
        pr = decision_pr(d)
        step = f"{d.get('step') or ''} {d.get('round') or ''}".strip()
        acts = decision_link(d.get("id"), "Answer", "btn btn-you")
        if pr:
            acts += f' <a class="btn" href="{esc(pr)}">Open {esc(pr_short(pr))}</a>'
        acts += f' <a class="btn btn-quiet" href="/task/{esc(quote(str(d.get("task_id")), safe=""))}">Open the task</a>'
        items.append({
            "age": age,
            "lamp": "you",
            "front": (
                f'<div class="kind">{lamp("you")}Next for you, waiting {esc(fmt_age(age))}</div>'
                f'<h2 id="next-h">{decision_label(d.get("kind"))}</h2>{subject(d)}'
                f'<p class="what">{esc(one_line(what))}</p>'
                f'<div class="meta"><span class="tag">{esc(d.get("task_id"))}</span>'
                f'{f"<span class=tag>{esc(step)}</span>" if step else ""}<span>decision {esc(d.get("id"))}</span></div>'
                f'<div class="acts">{acts}</div>'
            ),
            "row": (
                f'<span class="ask">{decision_link(d.get("id"), DECISION_LABELS.get(d.get("kind"), d.get("kind")))}</span>'
                f'<span class="age num">{esc(fmt_age(age))}</span>'
                f'<span class="who">{esc(d.get("name") or d.get("task_id"))}: '
                f"{f'{pr_link(pr)} is ready for review' if pr else esc(short_line(what))}</span>"
            ),
        })
    for t in failed:
        age = age_since(t.get("updated_at"), now)
        quoted = esc(quote(str(t.get("id")), safe=""))
        at = f" at {t['failed_step']}" if t.get("failed_step") else ""
        items.append({
            "age": age,
            "lamp": "fail",
            "front": (
                f'<div class="kind">{lamp("fail")}It failed{esc(at)} {esc(fmt_age(age))} ago</div>'
                f'<h2 id="next-h">Fix it, retry it, or close it</h2>{subject(t, "id")}'
                f'<p class="what">{esc(one_line(t.get("reason")))}</p>{fix_line(t)}'
                f'<div class="acts">{failed_actions(t, quoted, csrf)}<a class="btn btn-quiet" href="/task/{quoted}">'
                "Open the task</a></div>"
            ),
            "row": (
                f'<span class="ask"><a href="/task/{quoted}">Retry {esc(t.get("name") or t.get("id"))}</a></span>'
                f'<span class="age num">{esc(fmt_age(age))}</span>'
                f'<span class="who">{esc(one_line(t.get("reason")))}</span>'
            ),
        })
    for p in prs:
        asked = p.get("review_decision_id") is not None and p.get("review_answer") is None
        if not p.get("needs_you") or (asked and p.get("recheck") not in ("failed", "conflict")):
            continue  # a PR with an open decision is already listed above, unless its recheck with main failed
        url = p.get("pr_url")
        items.append({
            "age": None,
            "lamp": "you",
            "front": (
                f'<div class="kind">{lamp("you")}A pull request needs you</div>'
                f'<h2 id="next-h">Look at {esc(pr_short(url))}</h2>{subject(p)}'
                f'<p class="what">{esc(p.get("why"))}</p>'
                f'<div class="acts"><a class="btn btn-you" href="{esc(url) if ops.PR_URL.fullmatch(str(url)) else "/prs"}">'
                "Open the pull request</a></div>"
            ),
            "row": (
                f'<span class="ask">{pr_link(url)}</span><span class="age"></span>'
                f'<span class="who">{esc(p.get("title"))}: {esc(p.get("why"))}</span>'
            ),
        })
    dated = sorted((i for i in items if i["age"] is not None), key=lambda i: -i["age"])
    return dated + [i for i in items if i["age"] is None]


def fix_line(task: dict) -> str:
    """How to fix a failed task yourself: attach needs a terminal, so the command, to copy."""
    ref = task.get("name") or task.get("id")
    step = f"the failed {task['failed_step']} step" if task.get("failed_step") else "the failed step"
    return (
        f'<p class="fix">Fix it yourself: <code>cfl attach {esc(ref)}</code> opens {esc(step)} in your terminal;'
        " what you change there continues the task.</p>"
    )


def failed_actions(task: dict, quoted: str, csrf: str | None) -> str:
    """A failed task's buttons: Retry; Accept the failed checks and Close, each with its reason."""
    if not csrf:
        return ""
    token = f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
    out = (
        f'<form method="post" action="/task/{quoted}/retry">{token}'
        '<button type="submit" class="btn btn-you">Retry the step</button></form> '
    )
    if task.get("can_accept"):
        out += (
            f'<form method="post" action="/task/{quoted}/accept" class="reasoned">{token}'
            '<input type="text" name="answer" required placeholder="why the failed checks are fine" aria-label="Why accept">'
            '<button type="submit" class="btn">Accept the checks</button></form> '
        )
    out += (
        f'<form method="post" action="/task/{quoted}/close" class="reasoned">{token}'
        '<input type="text" name="answer" required placeholder="what dealt with it" aria-label="Why close">'
        '<button type="submit" class="btn btn-quiet">Close it</button></form> '
    )
    return out


def subject(row: dict, key: str = "task_id") -> str:
    """The task a desk item is about: its name (or id) as a link, in code type."""
    task_id = row.get(key)
    return (
        f'<a class="subject" href="/task/{esc(quote(str(task_id), safe=""))}">'
        f"{esc(row.get('name') or task_id)}</a>"
    )


def needs_you(items: list[dict]) -> str:
    """The desk: the first item raised in front, the rest queued under it, oldest first."""
    if not items:
        front = (
            f'<div class="front calm"><div class="kind">{lamp("run")}Nothing needs you</div>'
            '<h2 id="next-h">Your plate is clear</h2>'
            '<p class="what">New decisions, failures and pull requests to merge show up here.</p></div>'
        )
        return f'<section id="needs-you" aria-labelledby="next-h">{front}</section>'
    first, rest = items[0], items[1:]
    cls = "front fail" if first["lamp"] == "fail" else "front"
    out = f'<section id="needs-you" aria-labelledby="next-h"><div class="{cls}">{first["front"]}</div></section>'
    if rest:
        rows = "".join(f'<li>{lamp(i["lamp"], "failed" if i["lamp"] == "fail" else "needs you")}{i["row"]}</li>' for i in rest)
        aside = '<a href="/decisions">all decisions</a>'
        out += section("then", "Then", f'<ul class="queue">{rows}</ul>', aside=aside, flush=True)
    return out


def finished_today(finished: list[dict]) -> str:
    if not finished:
        inner = '<p class="empty">Nothing has finished yet today. Earlier work is on <a href="/history">History</a>.</p>'
        return section("finished", "Finished today", inner, flush=True)
    total = sum(f.get("cost_usd") or 0 for f in finished)
    rows = "".join(
        f'<li>{lamp("done", f["state"])}<span class="what">{task_ref(f, "id")}'
        f'{" " + ", ".join(pr_link(u) for u in f.get("pr_urls") or []) if f.get("pr_urls") else ""}</span>'
        f'<span class="money num">{money(f.get("cost_usd"))}</span></li>'
        for f in finished
    )
    aside = f'<span class="quiet num">{money(total)} notional</span>'
    return section("finished", "Finished today", f'<ul class="shipped">{rows}</ul>', aside=aside, flush=True)


def also_running(side: list[dict]) -> str:
    """The daemon's other children: explain, notify and the claim sync."""
    if not side:
        return ""
    rows = []
    for s in side:
        what = {"explain": "Explaining", "notify": "Notifying", "claim sync": "Reading the claims"}.get(s.get("kind"), s.get("kind"))
        about = ""
        if s.get("task_id") is not None:
            about = f'{task_ref(s)} {decision_link(s.get("decision_id"), f"decision {s.get("decision_id")}")}'
        rows.append(
            f'<li>{lamp("run")}<span>{esc(what)}</span>{about}'
            f'<span class="quiet num">{esc(s.get("model"))}, {esc(fmt_age(s.get("elapsed_seconds")))}</span></li>'
        )
    return section("also-running", "Also running", f'<ul class="side-runs">{"".join(rows)}</ul>', flush=True)


def say_today(needs: int, working: int, starting: int, finished: int, paused: bool, on_line: int = 0) -> str:
    """The board's one sentence: what is going on, in words."""
    first = {0: "Nothing needs you.", 1: "<strong>1 thing needs you.</strong>"}.get(
        needs, f"<strong>{needs} things need you.</strong>"
    )
    moving = []
    if working:
        moving.append("1 task is working" if working == 1 else f"{working} tasks are working")
    if starting:
        moving.append(("1 is starting" if starting == 1 else f"{starting} are starting") if working else
                      ("1 task is starting" if starting == 1 else f"{starting} tasks are starting"))
    second = (" and ".join(moving) + ".") if moving else ("" if on_line else "Nothing is on the line.")
    third = f" {finished} finished today." if finished else ""
    halt = " The factory is paused." if paused else ""
    return " ".join(part for part in (first, second, third.strip(), halt.strip()) if part)


def plant(status: dict, running: dict, restart_text: str, tick: dict | None, claims: list[dict], csrf: str | None) -> str:
    """The factory's own state: running or paused, slots, the tick, restart, claims, today's cost."""
    paused = bool(status.get("factory_paused"))
    steps = sum(1 for s in running["steps"] if s.get("step") != "linear")
    state = (
        f'<span class="state state-paused">{lamp("paused")}Factory paused</span>'
        if paused
        else f'<span class="state state-run">{lamp("run")}Factory running</span>'
    )
    cost = f'<a href="/costs">{money(status.get("cost_today_usd"))} today (notional)</a>'
    return (
        f'<div class="plant-panel" id="factory"><div class="plant-main">{state}'
        f'<span class="num">{steps} of {esc(running["slots_total"])} slots</span>{tick_line(tick, csrf)}</div>'
        f'<div class="plant-more"><span title="{esc(restart_text)}">{esc(restart_text.partition(" (")[0].partition(",")[0])}</span>'
        f"{claims_line(claims, paused)}{cost}</div></div>"
    )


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
    board: dict | None = None,
    show: str | None = None,
    project: str | None = None,
) -> str:
    """The board: one sentence on the day and the factory's state; your desk (the next thing for you, the rest
    behind it, what finished today); and the line, a lane for each open or failed task with the step it is at."""
    by_state = status.get("tasks_by_state") or {}
    paused = bool(status.get("factory_paused"))
    board = board or {"steps": {}, "finished": []}
    failed = failed or []
    open_tasks = [t for name in (*ops.ACTIVE, "paused") for t in by_state.get(name, [])]
    on_line = open_tasks + [t for t in failed if t["id"] not in {o["id"] for o in open_tasks}]
    live = {s.get("task_id"): s for s in running["steps"] if s.get("step") != "linear"}
    items = desk_items(decisions or [], failed, prs or [], csrf, datetime.now(UTC))
    groups = [group_of(t) for t in on_line]
    waiting: dict = {}
    for d in decisions or []:
        waiting.setdefault(d.get("task_id"), d)  # the oldest open decision of each task
    sentence = say_today(len(items), groups.count("run"), groups.count("wait"), len(board["finished"]), paused, len(on_line))
    halt = (
        f'<p class="halt">{lamp("paused")}The factory is paused: nothing new starts, running steps finish. '
        "Resume it with <code>cfl resume</code>.</p>"
        if paused
        else ""
    )
    several = len(ops.project_ids()) > 1
    body = (
        f'<div class="shift"><div class="lead"><h1>Today</h1><p class="say">{sentence}</p></div>'
        f"{plant(status, running, restart_text, tick, claims or [], csrf)}</div>{halt}"
        '<div class="board"><div class="stack">'
        f"{needs_you(items)}{finished_today(board['finished'])}</div>"
        f'<div class="stack">{the_line(on_line, board["steps"], paused, live, show, project, several, waiting)}'
        f"{also_running(running.get('side') or [])}</div></div>"
    )
    return page("Board", body, active="tasks", live="tick", heading=False)


def up_next(tasks: list[dict], factory_paused: bool, several: bool = False) -> str:
    """The open tasks that are not running a step, as lanes (the board's line, without its filters)."""
    queued = [t for t in tasks if not t.get("running_step")]
    if not queued:
        return section("up-next", "Up next", '<p class="empty">Nothing is queued.</p>', flush=True)
    columns = columns_for([t.get("pipeline") for t in queued]) or ["plan"]
    rows = "".join(lane(t, {}, columns, factory_paused, None, several) for t in queued)
    return section("up-next", "Up next", f'<div class="scroll">{line_table(rows, columns)}</div>', flush=True)


def all_tasks(listing: dict) -> str:
    state, number, per_page = listing["state"], listing["page"], listing["per_page"]
    project, several = listing.get("project"), len(listing.get("projects") or []) > 1
    if listing["total"] == 0 and state is None and project is None:
        return '<p class="empty">No ended tasks yet.</p>'
    filters = [("all", sum(listing["counts"].values()), None)]
    filters += [(name, listing["counts"].get(name, 0), name) for name in listing["among"]]
    chips = []
    for name, count, value in filters:
        label = f'{esc(name)} <span class="n count">{esc(count)}</span>'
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
            task_ref(t, "id"),
            *([f'<span class="tag">{esc(t.get("project") or "?")}</span>'] if several else []),
            state_badge(t.get("state")),
            linear_link(t.get("linear_issue_id"), t.get("linear_issue_url")),
            " ".join(f'<span class="tag">{esc(r)}</span>' for r in t.get("repos") or []),
            f'<span class="nowrap">{esc(fmt_position(t.get("position")) or "-")}</span>'
            + (f'<br><span class="quiet">{esc(t["reason"])}</span>' if t.get("reason") else ""),
            f'<span class="num nowrap">{esc(fmt_age(t.get("age_seconds")))}</span>',
            "<br>".join(pr_link(url) for url in t.get("pr_urls") or []),
        ]
        for t in listing["tasks"]
    ]
    pages = max(1, math.ceil(listing["total"] / per_page))
    nav = [f'<a class="chip" href="{esc(list_url(state, number - 1, project))}">Newer</a>'] if number > 1 else []
    nav.append(f"page {esc(number)} of {esc(pages)}")
    if number < pages:
        nav.append(f'<a class="chip" href="{esc(list_url(state, number + 1, project))}">Older</a>')
    headers = "task|project|state|linear|repos|step|age|PRs" if several else "task|state|linear|repos|step|age|PRs"
    return (
        (f'<nav class="filters" aria-label="Project">{"".join(by_project)}</nav>' if by_project else "")
        + f'<nav class="filters" aria-label="State">{"".join(chips)}</nav>'
        + f'<div class="scroll">{table(headers, rows, "<p class=empty>No task matches this filter.</p>")}</div>'
        + f'<div class="pager">{"".join(nav)}</div>'
    )


def render_history(listing: dict, prs: list[dict]) -> str:
    """What ended: done, failed, stopped and closed tasks (filterable, paged) and the merged or closed PRs."""
    ended = [p for p in prs if pr_ended(p)]
    body = (
        '<div class="regions">'
        + section("all-tasks", "Ended tasks", all_tasks(listing), flush=True)
        + pr_section(ended, "ended-prs", "No merged or closed pull requests yet.")
        + "</div>"
    )
    return page("History", body, active="history")


def render_prs(prs: list[dict]) -> str:
    shown = pr_section([p for p in prs if not pr_ended(p)], "all-prs", heading="Open, what needs you first")
    return page("Pull requests", shown, active="prs")


def render_claims(claims: list[dict] | None, csrf: str | None = None, paused: bool = False) -> str:
    return page("Claims", claims_section(claims, csrf, paused), active="claims", live="tick")


def pipeline_strip(task: dict, steps: list[dict]) -> str:
    """The task's own lane: its steps as stations, the one it is at lit."""
    latest = {s["step"]: s.get("state") for s in steps if s.get("step") not in ("linear", "recheck")}
    live = next((s for s in steps if s.get("state") == "running" and s.get("step") not in ("linear", "recheck")), None)
    at = live["step"] if live else next(
        (s["step"] for s in reversed(steps) if s.get("step") not in ("linear", "recheck")), None
    )
    shown = task | {
        "running_step": live and live.get("step"),
        "running_seconds": live and int(live.get("duration_s") or 0),
        "at_step": at,
    }
    columns = columns_for([task.get("pipeline")])
    if not columns:
        note = "classifying…" if task.get("state") in ("new", "running") else "no steps yet"
        return f'<p class="empty">{esc(note)}</p>'
    row = f"<tr>{lane_cells(shown, latest, columns, False)}</tr>"
    return f'<div class="panel pathline"><div class="scroll">{line_table(row, columns, with_names=False)}</div></div>'


def facts(rows: list[tuple[str, str]]) -> str:
    return '<dl class="facts">' + "".join(f"<dt>{esc(k)}</dt><dd>{v}</dd>" for k, v in rows if v) + "</dl>"


def render_task(
    detail: dict, csrf: str | None = None, error: str | None = None, factory_paused: bool = False
) -> str:
    """A task's page: its lane, what waits for you, steering, then its runs. With the CSRF token a failed one has
    Retry and an active or paused one Pause/Resume/Stop."""
    task = detail["task"]
    state = task.get("state")
    live = next((s for s in detail["steps"] if s.get("state") == "running" and s.get("step") != "linear"), None)
    label = task_label(
        task | {"running_step": live and live.get("step"), "running_seconds": live and int(live.get("duration_s") or 0)},
        factory_paused,
    )
    badge = state_badge(state, label)
    quoted = esc(quote(str(task.get("id")), safe=""))
    token = f'<input type="hidden" name="csrf" value="{esc(csrf)}">' if csrf else ""
    acts = ""
    if csrf and state in (*ops.ACTIVE, "paused"):
        verb, text, cls = ("pause", "Pause", "btn")
        if state not in ops.ACTIVE:
            verb, text, cls = "resume", "Resume", "btn btn-go"
        toggle = f'<form method="post" action="/task/{quoted}/{verb}">{token}<button type="submit" class="{cls}">{text}</button></form>'
        acts = f'<div class="acts actions">{toggle}<a class="btn btn-stop" href="/task/{quoted}/stop">Stop…</a></div>'
    name = f'<strong class="task-name name">{esc(task["name"])}</strong>' if task.get("name") else ""
    position = f'<span>{esc(fmt_position(task.get("position")))}</span>' if task.get("position") else ""
    head = (
        f'<div class="head"><div><h1>{esc(task.get("title"))}</h1><div class="sub">{name}'
        f'<span class="tag">{esc(task.get("id"))}</span>{badge}{position}</div></div>{acts}</div>'
    )
    parts = [head]
    if error:
        parts.append(f'<p class="alert" role="alert">{esc(error)}</p>')
    parts.append(pipeline_strip(task, detail["steps"]))

    main, side = [], []
    open_decisions = [d for d in detail["decisions"] if d.get("answer") is None]
    if open_decisions:
        cards = "".join(
            f'<div class="front"><div class="kind">{lamp("you")}Waiting for you</div>'
            f'<h2>{decision_label(d.get("kind"))}</h2><p class="what">{esc(d.get("question"))}</p>'
            f'<div class="acts">{decision_link(d.get("id"), "Answer", "btn btn-you")}</div></div>'
            for d in open_decisions
        )
        main.append(f'<section id="waiting" class="regions" aria-label="Waiting for you">{cards}</section>')
    if state == "failed":
        ran = [s for s in detail["steps"] if s.get("step") not in ("linear", "recheck")]
        checks = {s.get("unit_id"): s for s in ran if s.get("step") == "checks" and s.get("state") == "finished"}
        shown = task | {  # each unit's latest checks: failed and not accepted yet
            "failed_step": ran[-1]["step"] if ran else None,
            "can_accept": any(c.get("checks_passed") is False and not c.get("checks_accepted") for c in checks.values()),
        }
        at = f" at {shown['failed_step']}" if shown["failed_step"] else ""
        main.append(
            f'<section id="failed" aria-label="It failed"><div class="front fail"><div class="kind">{lamp("fail")}'
            f'It failed{esc(at)}</div><p class="what">{esc(task.get("reason"))}</p>{fix_line(shown)}'
            f'<div class="acts">{failed_actions(shown, quoted, csrf)}</div>'
            '<p class="quiet">Retry keeps the worktree, branch and earlier runs.</p></div></section>'
        )
    if live is not None:
        main.append(section("live-log", "Live log", f'<pre class="log">{esc(detail.get("log_tail"))}</pre>'))
    if found := explore_found(detail):
        main.append(section("explore", "What explore found", f'<pre class="md">{esc(found)}</pre>'))
    if csrf and state not in ("done", "stopped", "closed"):
        main.append(section("steer", "Steer it", steer_forms(quoted, task, detail["steps"], csrf)))
    if asks := detail.get("asks") or []:
        items = "".join(
            f"<li><strong>{esc(a.get('question'))}</strong> <span class=\"quiet\">{esc(a.get('step') or 'the code')},"
            f" {money(a.get('cost_usd'))}</span>{details('answer', a.get('answer') or '', open=i == 0)}</li>"
            for i, a in enumerate(asks)
        )
        main.append(section("asks", "Your questions", f'<ul class="plain">{items}</ul>'))
    steps = [
        [
            *cells(s, "id"),
            f'<span class="name">{esc(s.get("step"))}</span>',
            *cells(s, "round"),
            (f'<span class="state state-{esc(STEP_LAMPS.get(s.get("state"), "off"))} step step-{esc(s.get("state"))}">'
            f'{lamp(STEP_LAMPS.get(s.get("state"), "off"))}{esc(s.get("state"))}</span>'),
            *cells(s, "model", "started_at"),
            f'<span class="num">{esc(fmt_age(s.get("duration_s")))}</span>',
            *cells(s, "cost_usd", "error"),
            details("log", s["log_tail"], open=s.get("state") == "running", cls="log") if s.get("log_tail") else "",
        ]
        for s in detail["steps"]
    ]
    headers = "id|step|round|state|model|started|duration|cost (notional)|error|log"
    main.append(section("steps", "Steps", f'<div class="scroll">{table(headers, steps, "<p class=empty>No step has run.</p>")}</div>', flush=True))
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
    main.extend((section("decisions", "Decisions", f'<div class="scroll">{table("kind|question|options|answer|answered", decisions, "<p class=empty>No decision yet.</p>")}</div>', flush=True), f'<div class="panel"><div class="body">{details("Task text", task.get("body"))}</div></div>'))

    lifts = steer.describe(task.get("lifted") or {})
    side.append(section("about", "About", facts([
        ("Kind", esc(task.get("kind"))),
        ("Source", f"{esc(task.get('source'))} {pr_link(task.get('source_ref'))}"),
        ("Linear", linear_link(task.get("linear_issue_id"), task.get("linear_issue_url"))),
        ("Project", f'<span class="tag">{esc(task["project"])}</span>' if task.get("project") else ""),
        ("Repos", " ".join(f'<span class="tag">{esc(r)}</span>' for r in task.get("repos") or [])),
        ("Pipeline", esc(" → ".join(task.get("pipeline") or []))),
        ("Stops after", esc(", ".join(task["stop_after"])) if task.get("stop_after") else ""),
        ("Rules you lifted", "<br>".join(esc(x) for x in lifts)),
        ("Reason", esc(task.get("reason"))),
        ("Cost (notional)", f'<span class="num">{money(detail.get("cost_usd"))}</span>'),
    ])))
    units = [
        [f'<span class="tag">{esc(u.get("repo"))}</span>', f'<span class="name">{esc(u.get("branch"))}</span>', esc(u.get("state")), pr_link(u.get("pr_url"))]
        for u in detail["units"]
    ]
    if task.get("kind") == "pr-review":
        units.append(["", "", "reviewed", pr_link(task.get("source_ref"))])
    prs = table("repo|branch|state|PR", units, "<p class=empty>No pull request yet.</p>")
    side.append(section("prs", "Pull requests", f'<div class="scroll">{prs}</div>', flush=True))
    notes = detail.get("notes") or []
    if notes or (csrf and state not in ("done", "stopped", "closed")):
        items = "".join(
            f"<li>{esc(n.get('text'))} <span class=\"quiet\">{'live to' if n.get('live') else 'read by'} "
            f"{'step ' + esc(n.get('step_id')) if n.get('step_id') else 'no step yet'}</span></li>"
            for n in notes
        )
        form = ""
        if csrf and state not in ("done", "stopped", "closed"):
            form = (
                f'<form method="post" action="/task/{quoted}/tell">{token}'
                '<textarea name="answer" rows="3" placeholder="Tell it something: a running plan, develop or review '
                'gets it at its next tool call"></textarea><div class="form-row">'
                '<button type="submit" class="btn btn-go">Tell it</button></div></form>'
            )
        listed = f'<ul class="plain">{items}</ul>' if items else ""
        side.append(section("notes", "Your notes", listed + form))
    parts.append(f'<div class="split"><div class="regions">{"".join(main)}</div><aside class="regions">{"".join(side)}</aside></div>')
    mode = None if error else ("tick" if live is not None else "state")
    return page(str(task.get("title")), "".join(parts), active="tasks", live=mode, heading=False)


def render_stop(task: dict, csrf: str) -> str:
    quoted = esc(quote(str(task["id"]), safe=""))
    if task.get("state") not in (*ops.ACTIVE, "paused"):
        body = f'<p class="hint">A {esc(task.get("state"))} task can\'t be stopped.</p>'
    else:
        body = (
            f'<div class="front fail"><div class="kind">{lamp("fail")}Stop for good?</div>'
            f'<h2>Stop {esc(task.get("name") or task["id"])}</h2>'
            f'<p class="what">{esc(task.get("title"))}. Stopping kills its running step and removes its worktrees; '
            "its branches and PRs stay. It can't be undone (retry works only on a failed task).</p>"
            f'<div class="acts"><form method="post" action="/task/{quoted}/stop">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<button type="submit" class="btn btn-stop">Stop the task</button></form>'
            f'<a class="btn btn-go" href="/task/{quoted}">Keep it</a></div></div>'
        )
    return page(f"Stop {task['id']}?", body, active="tasks")


def render_decisions(data: dict, now: datetime | None = None) -> str:
    """Every open decision, oldest first: what it asks, what it means and the explainer's view, each linking to
    its page."""
    now = now or datetime.now(UTC)
    cards = []
    for d in data["decisions"]:
        step = f"{d.get('step') or ''} {d.get('round') or ''}".strip()
        age = fmt_age(age_since(d.get("created_at"), now))
        cards.append(
            f'<div class="front"><div class="kind">{lamp("you")}Waiting {esc(age)}, decision {esc(d.get("id"))}</div>'
            f"<h2>{decision_label(d.get('kind'))}</h2>{subject(d)}"
            f'<p class="what">{esc(d.get("question"))}</p>'
            f'<p class="second">{esc(meaning_of(d))}</p>'
            f"{view_line(d)}"
            f'<div class="meta"><span class="tag">{esc(d.get("task_id"))}</span>'
            f'{f"<span class=tag>{esc(step)}</span>" if step else ""}'
            f"<span>options: {esc(options_text(d.get('options')))}, default: {esc(d.get('default_answer'))}</span></div>"
            f"{details('step output', json.dumps(d.get('step_output'), indent=2))}"
            f'<div class="acts">{decision_link(d["id"], "Answer", "btn btn-you")}</div></div>'
        )
    body = "".join(cards) or (
        f'<div class="front calm"><div class="kind">{lamp("run")}Nothing waits</div>'
        '<p class="what">No decision is waiting. New ones show up here and on the board.</p></div>'
    )
    intro = '<p class="hint">Open a decision to answer it here, or answer it in your Claude session (the MCP\'s answer).</p>'
    return page("Open decisions", f'<div class="narrow">{intro}<div class="regions">{body}</div></div>', active="decisions")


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
        '<p class="quiet">Suggested answer: sent as written, edit it first if you like</p>'
        + form(
            f'<textarea name="answer" class="suggested">{esc(text.strip())}</textarea>'
            '<div class="form-row"><button type="submit" class="btn btn-you">Send it</button></div>'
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
    meaning = meaning_shown(d)
    if meaning:
        now = esc(one_line(meaning))
    elif d.get("explanation_state") == "explaining":
        now = "explaining… (this page updates when it is ready)"
    else:
        now = f'{esc(one_line(d.get("question")))} <span class="quiet">(no explanation: the wording call failed)</span>'
    answered = d.get("answer") is not None
    state = f"{lamp('done')}Answered" if answered else f"{lamp('you')}Waiting for you" + (f", {esc(age)}" if age else "")
    return (
        f'<div class="front story{" calm" if answered else ""}"><div class="kind">{state}</div>'
        f"<h1>{decision_label(kind)}</h1>"
        f'<p class="lead meta">{subject(d)} <span class="second">{esc(d.get("title"))}</span>'
        f'{f" <span class=tag>{esc(step)}</span>" if step else ""} <span>decision {esc(d.get("id"))}</span></p>'
        f"<p><strong>So far:</strong> {esc(one_line(happened(d)))}</p>"
        f'<p class="decide-now"><strong>{"It asked" if answered else "Decide now"}:</strong> {now}</p>'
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
        parts.append(f'<p class="alert" role="alert">{esc(error)}</p>')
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
        parts.append(f'<div class="panel decision points"><div class="body">{"".join(shown)}</div></div>')

    choose = []
    if view := view_line(d):
        choose.append(view)

    more = []
    if state == "ready" and explanation and d.get("options"):
        legend = '<p class="quiet legend">Green: for. Red: against. The green box is my suggested answer.</p>'
        more.append(fold("Options, for and against", options_table(d["options"], explanation.get("options")) + legend))
    meaning = meaning_shown(d)
    asked = ""
    if meaning and d.get("question") and not same_text(d["question"], meaning):
        asked = f'<p class="quiet">Asked: {esc(d["question"])}</p>'
    if inner := asked + produced(d):
        more.append(fold("What the step produced", inner))
    if short_questions(d) is not None and full:
        more.append(fold("Questions in full", questions_list(full)))
    if kind == "plan_approval" and isinstance(output, dict) and isinstance(output.get("markdown"), str):
        more.append(details("Full plan (markdown)", output["markdown"]))
    more.append(details("Full step output (JSON)", json.dumps(output, indent=2)))
    more_card = f'<div class="panel decision more"><div class="body">{"".join(more)}</div></div>'
    title = f"Decision {d['id']}: {d.get('title')} ({d['task_id']})"

    if d.get("answer") is not None:
        choose.append(
            f'<div class="answered"><h2>Your answer</h2><p>{esc(d["answer"])}</p>'
            f'<p class="quiet">by {esc(d.get("answered_by"))} at {esc(d.get("answered_at"))}</p></div>'
        )
        parts += [f'<div class="panel decision decide"><div class="body">{"".join(choose)}</div></div>', more_card]
        return page(title, f'<div class="regions narrow">{"".join(parts)}</div>', active="decisions", live=None if error else "state", heading=False)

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
        choose.append(f'<div class="options actions">{buttons}</div>')
    hint = esc(": " + ", ".join(placeholders)) if placeholders else ""
    typing = answer_form(
        f'<textarea name="answer">{esc(typed)}</textarea>'
        '<div class="form-row"><button type="submit" class="btn btn-go">Answer</button></div>'
    )
    choose += [f'<p class="quiet">Or write it yourself{hint}</p>', typing]
    parts += [f'<div class="panel decision decide"><div class="body">{"".join(choose)}</div></div>', more_card]
    return page(title, f'<div class="regions narrow">{"".join(parts)}</div>', active="decisions", live=None if error else "state", heading=False)


def options_table(options: list, explained) -> str:
    """Each option with what is for and against it, from the explanation, in the decision's order."""
    by_option = {str(e.get("option")): e for e in explained or [] if isinstance(e, dict)}

    def side(found, key: str, cls: str) -> str:
        items = found.get(key)
        if not isinstance(items, list) or not items:
            return '<span class="quiet">none</span>'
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
            f' <span class="quiet">{len(unit.get("files") or [])} file(s)</span>'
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
        base = ' <span class="quiet">(already on base)</span>'
        lines = "".join(
            f"<li><strong>{esc(f.get('severity'))}</strong> {where(f.get('file'), f.get('line'))}"
            f" {esc(one_line(f.get('text')))}{base if f.get('already_on_base') else ''}</li>"
            for f in found
        )
        out += f'<ul class="findings">{lines}</ul>'
    else:
        out += '<p class="quiet">no open findings</p>'
    reply = f"<p>{esc(develop_reply)}</p>" if develop_reply else '<p class="quiet">develop left no summary</p>'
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
        out = f"<p>Ready for review: {pr}. Approve and merge it on GitHub, or say what's wrong and develop fixes it on the same PR.</p>"
    if output.get("note"):
        out += f'<p class="quiet">Note: {esc(output["note"])}</p>'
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
    parts = [f'<p class="hint">{esc(ops.COST_NOTE)}</p>']
    for sid, heading, data in (("today", "Today", today), ("week", "Last 7 days", week)):
        total = data["total"]
        card = [f'<div class="scroll">{table(COST_HEADERS, [cells(total, *COST_KEYS)])}</div>']
        for label, key, columns in (
            ("By step", "by_step", ("step",)),
            ("By model", "by_model", ("model",)),
            ("By step and model", "by_step_and_model", ("step", "model")),
        ):
            rows = [cells(r, *columns, *COST_KEYS) for r in data[key]]
            headers = "|".join([*columns, COST_HEADERS])
            card += [
                f'<div class="body"><h3>{esc(label)}</h3></div>',
                f'<div class="scroll">{table(headers, rows, "<p class=empty>No model runs.</p>")}</div>',
            ]
        parts.append(section(sid, heading, "".join(card), flush=True))
    return page("Notional cost", f'<div class="regions">{"".join(parts)}</div>', active="costs")


def cells(row: dict, *keys: str) -> list[str]:
    return [esc(row.get(key)) for key in keys]


def titled(row: dict) -> str:
    """A task's short name, then its title: how a person tells tasks apart at a glance."""
    title = esc(row.get("title"))
    return f'<strong class="task-name name">{esc(row["name"])}</strong> {title}' if row.get("name") else title


def task_link(task_id) -> str:
    return f'<a class="name" href="/task/{esc(quote(str(task_id), safe=""))}">{esc(task_id)}</a>'


def decision_link(decision_id, text, cls: str | None = None) -> str:
    klass = f' class="{esc(cls)}"' if cls else ""
    return f'<a{klass} href="/decision/{esc(quote(str(decision_id), safe=""))}">{esc(text)}</a>'


def table(headers: str, rows: list[list[str]], empty: str = '<p class="empty">None.</p>') -> str:
    """Headers are fixed text split on "|"; each cell is HTML the caller has already escaped."""
    if not rows:
        return empty
    head = "".join(f"<th>{h}</th>" for h in headers.split("|"))
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<table class="grid"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'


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
    except (TypeError, ValueError):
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
    out.append(
        f'<form class="steer" method="post" action="/task/{quoted}/ask">{token}<div><h3>Ask it</h3>'
        '<textarea name="answer" rows="2" placeholder="Ask it a question: its latest saved session answers, as a'
        ' read-only copy; the task goes on"></textarea><div class="form-row">'
        '<button type="submit" class="btn">Ask (takes a minute)</button></div></div></form>'
    )
    if redoable:
        options = "".join(f'<option value="{esc(s)}">{esc(s)}</option>' for s in redoable)
        out.append(
            f'<form class="steer" method="post" action="/task/{quoted}/redo">{token}<div><h3>Redo a step</h3>'
            '<textarea name="answer" rows="2" placeholder="What to do differently (optional): explore,'
            ' plan and develop run as a new round, review and checks on the same code"></textarea>'
            f'<div class="form-row"><label class="inline">Step <select name="step">{options}</select></label>'
            '<button type="submit" class="btn">Redo</button></div></div></form>'
        )
    missing = [s for s in ADDABLE if s not in pipeline]
    if missing:
        options = "".join(f'<option value="{esc(s)}">{esc(s)}</option>' for s in missing)
        after = '<option value="">where its kind has it</option>' + "".join(
            f'<option value="{esc(s)}">after {esc(s)}</option>' for s in ("classify", *pipeline)
        )
        out.append(
            f'<form class="steer" method="post" action="/task/{quoted}/add-step">{token}<div><h3>Add a step</h3>'
            f'<div class="form-row"><label class="inline">Step <select name="step">{options}</select></label>'
            f'<select name="after" aria-label="where">{after}</select>'
            '<button type="submit" class="btn">Add step</button></div></div></form>'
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
                show = query.get("show", [None])[0]
                if show is not None and show not in SHOW:
                    raise ops.Refused(f"show must be one of {list(SHOW)}")
                project = query.get("project", [None])[0]
                if project is not None and project not in ops.project_ids():
                    raise ops.Refused(f"no project {project!r}")
                report = restart.read_report(os.getpid())
                status = ops.status(conn)
                acts = {f["id"]: f for f in ops.failed(conn)}  # the step each failed at, what can be done
                failed = [t | {k: acts.get(t["id"], {}).get(k) for k in ("failed_step", "can_accept", "actions")}
                          for t in ops.tasks(conn, "failed")["tasks"]]  # fmt: skip
                ids = [t["id"] for name in (*ops.ACTIVE, "paused") for t in status["tasks_by_state"].get(name, [])]
                return render_status(
                    status,
                    ops.running(conn, report, LIVE_LOG_LINES),
                    ops.decisions(conn)["decisions"],
                    [p for p in ops.prs(conn)["prs"] if not pr_ended(p)],
                    failed,
                    restart.status_line(conn, os.getpid()),
                    self.clock.view(),
                    ops.input_claims(conn)["claims"],
                    self.csrf,
                    board=ops.board(conn, ids + [t["id"] for t in failed]),
                    show=show,
                    project=project,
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
                return self.redirect("/")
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
                            if verb == "accept":  # the form's text is the reason, which goes into the PR
                                ops.accept_checks(conn, task_id, answer, ops.DASHBOARD_USER)
                                return self.redirect(f"/task/{quote(task_id, safe='')}")
                            if verb == "close":
                                ops.close(conn, task_id, answer, ops.DASHBOARD_USER)
                                return self.redirect(f"/task/{quote(task_id, safe='')}")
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
