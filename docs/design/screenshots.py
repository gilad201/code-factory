"""Render the dashboard's board from made-up demo tasks and screenshot it with headless Chrome, for the README.

    uv run python docs/design/screenshots.py

Nothing here reads your factory: the tasks, decisions and PRs below are invented (acme/shop, acme/docs-site),
and the pages are rendered by the same functions the dashboard serves. It writes docs/board.png (light),
docs/board-dark.png (dark) and docs/social-preview.png (GitHub's social preview, 1280x640, from the dark one). Set CHROME to Chrome's binary if it isn't in the usual place.
"""

import base64
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cfl import dashboard, ops

DOCS = Path(__file__).resolve().parent.parent
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
NOW = datetime.now(UTC)
PIPE = ["classify", "plan", "develop", "review", "checks", "pr", "ready", "learn"]


def ago(minutes: float) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat()


def done(*steps: str) -> dict:
    return dict.fromkeys(steps, "finished")


TASKS = [
    {"id": "t-a1f3", "name": "rate-limit-login", "title": "Rate-limit failed logins per IP and per account",
     "project": "shop", "state": "waiting", "reason": "decision: plan_approval", "pipeline": PIPE, "at_step": "plan"},
    {"id": "t-b207", "name": "csv-export", "title": "Export orders as CSV from the admin page",
     "project": "shop", "state": "waiting", "reason": "decision: pr_human_review", "pipeline": PIPE, "at_step": "ready"},
    {"id": "t-c9e1", "name": "dark-mode", "title": "Add a dark theme that follows the system setting",
     "project": "docs-site", "state": "running", "running_step": "develop", "running_seconds": 420, "pipeline": PIPE},
    {"id": "t-d4a8", "name": "search-on-publish", "title": "Rebuild the search index on publish, not nightly",
     "project": "docs-site", "state": "running", "running_step": "review", "running_seconds": 95,
     "pipeline": ["classify", "explore", *PIPE[1:]]},
    {"id": "t-e5b0", "name": "flaky-checkout-test", "title": "Fix the flaky checkout test on CI", "project": "shop",
     "state": "failed", "reason": "checks failed twice: test_checkout_total timed out after 30s", "pipeline": PIPE,
     "at_step": "checks", "updated_at": ago(6)},
    {"id": "t-f611", "name": "retry-webhooks", "title": "Retry failed webhooks with backoff", "project": "shop",
     "state": "ready", "reason": "waits for a free slot (concurrency.total = 3)", "pipeline": PIPE},
]  # fmt: skip
STEPS = {
    "t-a1f3": {"plan": "finished"},
    "t-b207": done("plan", "develop", "review", "checks", "pr"),
    "t-c9e1": done("plan"),
    "t-d4a8": done("explore", "plan", "develop"),
    "t-e5b0": done("plan", "develop", "review") | {"checks": "failed"},
}
DECISIONS = [
    {"id": 41, "task_id": "t-a1f3", "name": "rate-limit-login", "kind": "plan_approval", "step": "plan", "round": 1,
     "created_at": ago(12), "question": "Approve the plan?", "explanation_state": "ready",
     "explanation": {"meaning": "The plan counts failed logins in Redis per IP and per account, and locks an account"
                     " for 15 minutes after 10 failures. It touches the auth middleware, a decision path."}},
    {"id": 42, "task_id": "t-b207", "name": "csv-export", "kind": "pr_human_review", "step": "ready", "round": 1,
     "created_at": ago(4), "question": "Approve PR #412 in acme/shop for merge? Approved means you merge it on GitHub.",
     "step_output": {"pr_url": "https://github.com/acme/shop/pull/412"}},
]  # fmt: skip
RUNNING = {
    "steps": [
        {"task_id": "t-c9e1", "step": "develop", "round": 1, "repo": "acme/docs-site", "model": "opus",
         "elapsed_seconds": 420, "log_tail": "Edit src/theme/tokens.css\nRun npm test -- theme"},
        {"task_id": "t-d4a8", "step": "review", "round": 2, "repo": "acme/docs-site", "model": "sonnet",
         "elapsed_seconds": 95, "log_tail": "Read the diff: 6 files, +212 -48"},
    ],
    "side": [],
    "slots_total": 3,
}  # fmt: skip
FINISHED = [
    {"id": "t-9a02", "name": "currency-rounding", "title": "Round totals in the cart the way the invoice does",
     "state": "done", "pr_urls": ["https://github.com/acme/shop/pull/409"], "cost_usd": 1.84},
    {"id": "t-8c17", "name": "broken-links", "title": "Fix the broken links in the API guide",
     "state": "done", "pr_urls": ["https://github.com/acme/docs-site/pull/57"], "cost_usd": 0.41},
]  # fmt: skip


def board_html() -> str:
    by_state: dict[str, list] = {}
    for t in TASKS:
        by_state.setdefault(t["state"], []).append(t)
    status = {"tasks_by_state": by_state, "open_decisions": len(DECISIONS), "cost_today_usd": 4.62, "factory_paused": False}
    tick = {"last_tick_at": ago(0.1), "last_tick_ago": 4, "next_tick_in": 6, "requested": False, "interval": 10}
    ops.project_ids = lambda: ["shop", "docs-site"]  # two projects, so lanes carry their project and the filter shows
    return dashboard.render_status(
        status, RUNNING, DECISIONS, [], by_state["failed"],
        "safe to restart: no, running: develop on dark-mode; review on search-on-publish (cfl restart waits for them)",
        tick, [{"next_run_in": 540}], csrf="demo", board={"steps": STEPS, "finished": FINISHED},
    )  # fmt: skip


def social_html(board_png: Path) -> str:
    """The repo's social preview: the name, what it is and the andon lamps on the left, the dark board behind."""
    shot = base64.b64encode(board_png.read_bytes()).decode()
    lamps = "".join(
        f'<i style="background:{c};{shape}"></i>'
        for c, shape in (("#3dd68c", "border-radius:50%"), ("#ffc23d", "transform:rotate(45deg) scale(.8)"),
                         ("#ff6b5e", ""), ("#e3e9e4", "border-radius:50%"))
    )  # fmt: skip
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
body {{ margin: 0; width: 1280px; height: 640px; overflow: hidden; background: #111614; color: #e3e9e4;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif; position: relative; }}
.shot {{ position: absolute; left: 600px; top: 72px; width: 1300px; border: 1px solid #2c3531; border-radius: 12px;
  box-shadow: 0 30px 80px rgba(0, 0, 0, .55); }}
.text {{ position: absolute; left: 72px; top: 0; bottom: 0; width: 470px; display: flex; flex-direction: column;
  justify-content: center; gap: 22px; }}
.lamps {{ display: flex; gap: 14px; }} .lamps i {{ display: block; width: 18px; height: 18px; }}
h1 {{ margin: 0; font-size: 68px; line-height: 1; letter-spacing: -0.02em; font-weight: 700; }}
p {{ margin: 0; font-size: 26px; line-height: 1.35; color: #a8b3ad; }}
code {{ font: 20px ui-monospace, "SF Mono", Menlo, monospace; color: #e3e9e4; }}
.fade {{ position: absolute; left: 560px; top: 0; width: 120px; height: 640px;
  background: linear-gradient(90deg, #111614, rgba(17, 22, 20, 0)); }}
</style></head><body><img class="shot" src="data:image/png;base64,{shot}" alt=""><div class="fade"></div>
<div class="text"><div class="lamps">{lamps}</div><h1>code-factory</h1>
<p>Plans, codes, reviews and opens draft PRs on your machine. Stops wherever you should decide.</p>
<code>pip install factory-floor</code></div></body></html>"""


def shoot(html: str, out: Path, width: int = 1440, height: int = 880, scale: int = 2) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "page.html"
        page.write_text(html)
        subprocess.run(
            [CHROME, "--headless", "--disable-gpu", "--hide-scrollbars", f"--force-device-scale-factor={scale}",
             f"--window-size={width},{height}", f"--screenshot={out}", page.as_uri()],
            check=True, capture_output=True,
        )  # fmt: skip
    print(out)


def main() -> int:
    html = board_html()
    shoot(dashboard.themed(html, "light"), DOCS / "board.png")
    shoot(dashboard.themed(html, "dark"), DOCS / "board-dark.png")
    shoot(social_html(DOCS / "board-dark.png"), DOCS / "social-preview.png", 1280, 640, scale=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
