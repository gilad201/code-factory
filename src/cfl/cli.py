"""cfl: code-factory local mode."""

import argparse
import importlib.metadata
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from cfl import (
    attach,
    claude,
    config,
    daemon,
    db,
    doctor,
    explain,
    inputs,
    learn,
    mcp_server,
    notify,
    onboard,
    ops,
    overrides,
    paths,
    pg,
    projects,
    restart,
    runner,
    skills,
    steer,
    store,
    try_it,
    workspace,
)
from cfl.pipeline import REDO_STEPS


def shown_reason(reason: str | None) -> str:
    """A task's reason for a person: 'decision: pr_human_review' reads 'waits for you: review and merge the PR'."""
    from cfl.dashboard import WAITS_FOR

    reason = reason or ""
    if reason.startswith("decision: "):
        kind = reason.removeprefix("decision: ")
        return f"waits for you: {WAITS_FOR.get(kind, kind.replace('_', ' '))}"
    return reason


def run_skills(args: argparse.Namespace) -> int:
    print(f"cfl: Claude skills in {skills.folder()}")
    skills.install()
    print("Your Claude loads them in its next session.")
    if not skills.mcp_connected():
        print("Connect it to cfl too: claude mcp add --scope user cfl -- cfl mcp")
    return 0


def pidfile() -> Path:
    return paths.home() / "daemon.pid"


def up(_: argparse.Namespace) -> int:
    try:
        choice = pg.start()
    except pg.Failed as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    with db.connect() as conn:
        db.apply_schema(conn)
        store.name_unnamed(conn)
        db.event(conn, "cfl_up", postgres=choice.provider)
    print(f"cfl: state ready at {paths.dsn()} (Postgres: {choice.provider}, {choice.why})")
    if _daemon_pid() is None:
        with (paths.home() / "daemon.log").open("ab") as log:
            child = subprocess.Popen(
                [sys.executable, "-m", "cfl.cli", "daemon"],
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        pidfile().write_text(str(child.pid))
    print(f"cfl: daemon running (pid {_daemon_pid()}, log {paths.home() / 'daemon.log'})")
    print(f"cfl: dashboard on http://{paths.DASHBOARD_HOST}:{paths.dashboard_port()} (read-only except answering decisions; retrying, accepting, closing, pausing, resuming, stopping or steering tasks (redo, ask, add a step); running a claim now; and Tick now)")
    return 0


def run_try(args: argparse.Namespace) -> int:
    try:
        ask = input if sys.stdin.isatty() else None
        if args.remove:
            if ask is None and not args.yes:
                raise try_it.Refused("no terminal to ask in: `cfl try --remove --yes` removes without asking")
            return try_it.remove(ask=None if args.yes else ask)
        return try_it.run(lambda: up(args), ask=ask, yes=args.yes, repo=args.repo, task=args.task)
    except (EOFError, KeyboardInterrupt):
        print("\ncfl: cancelled; nothing was submitted", file=sys.stderr)
        return 1
    except (try_it.Refused, onboard.Refused, config.Invalid) as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1


def down(_: argparse.Namespace) -> int:
    if (pid := _daemon_pid()) is not None:
        os.kill(pid, signal.SIGTERM)
        pidfile().unlink(missing_ok=True)
        print(f"cfl: daemon stopped (pid {pid}); running steps are marked lost on the next start")
    return pg.stop()


def run_restart(args: argparse.Namespace) -> int:
    if args.timeout < 1:
        args.restart_parser.error("--timeout takes at least 1 minute")
    # lambdas: cli.down and cli.up are looked up when called
    return restart.run(args.timeout * 60, daemon_pid=_daemon_pid, down=lambda: down(args), up=lambda: up(args))


def run_doctor(args: argparse.Namespace) -> int:
    checks = [*doctor.machine(), doctor.state()]
    if args.repo:
        checks += doctor.repo(Path(args.repo).resolve())
    for check in checks:
        mark = "ok  " if check.ok else ("FAIL" if check.required else "warn")
        print(f"{mark}  {check.name:<12} {check.detail}")
    return 0 if all(c.ok or not c.required for c in checks) else 1


def run_override(args: argparse.Namespace) -> int:
    """`cfl override [on|off|status] [REPO]`: your own FACTORY.md for a repo, on, off, or listed with its paths."""
    if args.action in ("on", "off") and not args.repo:
        args.override_parser.error("on and off take a repo")
    try:
        if args.action in ("on", "off"):
            name = overrides.name_of(args.repo)
            change = overrides.turn_on if args.action == "on" else overrides.turn_off
            print(f"{name}: {change(name)}")
            return 0
        root, rows = overrides.status()
        if args.repo:
            rows = [row for row in rows if row["name"] == overrides.name_of(args.repo)]
    except (overrides.Refused, config.Invalid) as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    print(f"overrides.dir: {root}")
    for row in rows:
        line = f"{row['name']:<20} {'on' if row['on'] else 'off':<4} {row['path']}"
        if row["source"] == "config":
            line += f" (overrides.repos.{row['name']})"
        if row["guide"]:
            line += " + CLAUDE.md"
        if row["error"]:
            line += f" (invalid: {row['error']})"
        print(line)
    if not rows:
        print(
            f"no overrides (write {root}/<repo>/FACTORY.md, or set overrides.repos.<repo> in config.toml,"
            " then cfl override on <repo>)"
        )
    return 0


def add(args: argparse.Namespace) -> int:
    with db.connect() as conn:
        fields = {"pipeline": args.pipeline.split(",") if args.pipeline else []}
        if args.project:
            try:
                fields["project"] = projects.get(args.project).id
            except config.Invalid as error:
                print(f"cfl: {error}", file=sys.stderr)
                return 1
        if args.stop_after:
            fields["stop_after"] = [s.strip() for s in args.stop_after.split(",") if s.strip()]
            try:
                for step in fields["stop_after"]:
                    ops.known_step(step)
            except ops.Refused as error:
                print(f"cfl: {error}", file=sys.stderr)
                return 1
        if args.explore:
            fields["explore"] = True
            if fields["pipeline"] and "explore" not in fields["pipeline"]:
                fields["pipeline"].insert(0, "explore")
        task_id = store.add_task(conn, args.title, **fields)
        name = conn.execute("SELECT name FROM tasks WHERE id = %s", (task_id,)).fetchone()[0]
    print(f"{task_id}  {name}" if name else task_id)
    return 0


def _states(text: str) -> list[str]:
    try:
        return ops.expand_states([text])
    except ops.Refused as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def show_task(task_id: str) -> int:
    """`cfl status ID`: one task's state, steps, PRs and open decisions."""
    with db.connect() as conn:
        try:
            info = ops.task(conn, task_id, log_lines=0)
        except ops.Refused as error:
            print(f"cfl: {error}", file=sys.stderr)
            return 1
    task = info["task"]
    print(f"{task['id']}  {task.get('name') or '-'}  {task['state']}  {task['title']}")
    if task.get("reason"):
        print(f"  reason: {shown_reason(task['reason'])}")
    print(f"  project: {task.get('project') or '-'}   repos: {', '.join(task.get('repos') or []) or '-'}"
          f"   cost: ${info['cost_usd']:.2f} (at API prices)")
    if "/" in (task.get("position") or ""):  # a step outside the pipeline (recheck) has no place in it
        at = task["position"].split()[-1]
        steps = ["classify", *(s for s in task.get("pipeline") or () if s != "classify")]
        line = " → ".join(f"[{s}]" if s == at else s for s in steps) + ("" if task.get("pipeline") else " → ?")
        print(f"  step {task['position']}:  {line}")
    for run in info["steps"]:
        took = f"{run['duration_s']:.0f}s" if run.get("duration_s") is not None else ""
        error = f"  {run['error'][:80]}" if run.get("error") else ""
        print(f"  {run['step']:<10} {run['state']:<9} {run.get('model') or '':<20} {took:>6}{error}")
    for unit in info["units"]:
        if unit.get("pr_url"):
            print(f"  PR: {unit['pr_url']}  ({unit['state']})")
    for decision in info["decisions"]:
        if decision.get("answer") is None and task["state"] not in ops.ENDED_STATES:
            print(f"  waiting for you: {decision['question']}")
    print(f"  dashboard: http://{paths.DASHBOARD_HOST}:{paths.dashboard_port()}/task/{task['id']}")
    return 0


def status(args: argparse.Namespace) -> int:
    if args.task_id:
        return show_task(args.task_id)
    states = list(dict.fromkeys(s for group in args.state for s in group)) if args.state else None
    wanted = None
    if args.project:
        try:
            wanted = projects.get(args.project).id
        except config.Invalid as error:
            print(f"cfl: {error}", file=sys.stderr)
            return 1
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT t.id, t.name, t.state, coalesce(t.reason, ''), t.title, t.project, t.repos, t.pipeline, {ops.AT_STEP}"
            " FROM tasks t WHERE (%(states)s::text[] IS NULL OR t.state = ANY(%(states)s))"
            " AND (%(project)s::text IS NULL OR t.project = %(project)s OR t.project IS NULL)"
            " ORDER BY t.created_at DESC LIMIT %(limit)s",
            {"states": states, "project": wanted, "limit": ops.STATUS_LIMIT},
        ).fetchall()
        try:
            every = projects.all_projects()
        except config.Invalid:
            every = {}
        tasks = []
        for task_id, name, state, reason, title, project, repos, pipeline, at_step in rows:
            if not project and repos and (len(every) > 1 or wanted):  # a task from before projects: its repo's project
                project = getattr(projects.of_repo(repos[0], every), "id", None)
            if wanted and project != wanted:
                continue
            tasks.append({
                "id": task_id, "name": name, "state": state, "reason": reason, "title": title, "project": project,
                "at": ops.position(pipeline, at_step),
            })  # fmt: skip
        pid = _daemon_pid()
        line = restart.status_line(conn, pid)
    if args.json:
        daemon = {"running": pid is not None, "pid": pid, "safe_to_restart": line.startswith("safe to restart: yes")}
        print(json.dumps({"tasks": tasks, "daemon": daemon | {"line": line}}, indent=2))
        return 0
    wide = max((len(t["name"] or "-") for t in tasks), default=1)
    for t in tasks:
        where = f"[{t['project'] or '-'}] " if len(every) > 1 else ""
        print(
            f"{t['id']}  {t['name'] or '-':<{wide}}  {t['state']:<8} {t['at']:<14} {where}{t['title'][:50]}  {shown_reason(t['reason'])[:60]}"
        )
    if not tasks and (states or wanted):
        print("no tasks " + " and ".join(
            ([f"that are {', '.join(states)}"] if states else []) + ([f"in project {wanted}"] if wanted else [])
        ))  # fmt: skip
    print(line)
    return 0


def close(args: argparse.Namespace) -> int:
    try:
        with db.connect() as conn:
            ops.close(conn, args.task_id, args.reason, ops.CLI_USER)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    print(f"{args.task_id} closed")
    return 0


def accept(args: argparse.Namespace) -> int:
    try:
        with db.connect() as conn:
            reply = ops.accept_checks(conn, args.task_id, args.reason, ops.CLI_USER)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    for run in reply["accepted_checks"]:
        print(f"accepted checks run {run['step_id']}: {'; '.join(run['failures'])}")
    print(f"{args.task_id} ready: {reply['note']}")
    return 0


def steer_op(args: argparse.Namespace) -> int:
    """`cfl tell | skip | unskip | hold | unhold TASK ...`: the ops function in args.op."""
    try:
        with db.connect() as conn:
            lifts = {"allow": args.allow, "limits": args.limit} if args.op is ops.tell else {}
            reply = args.op(conn, args.task_id, args.what, ops.CLI_USER, **lifts)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    if "delivery" in reply:
        print(f"note {reply['note']} for {args.task_id}: {reply['delivery']}")
        for line in steer.describe(reply.get("lifted") or {}):
            print(f"  lifted for this task: {line}")
    elif "stop_after" in reply:
        held = ", ".join(reply["stop_after"])
        print(f"{args.task_id} stops after: {held}" if held else f"{args.task_id} stops after no step")
    else:
        print(f"{args.task_id} runs: {' → '.join(reply['pipeline']) or '(classify picks the steps)'}")
    return 0


def show_decisions(args: argparse.Namespace) -> int:
    """`cfl decisions [ID [TEXT]]`: what waits for you; with an id, that one in full (what its step did, a plan's
    text, the suggestion); with text too, the answer (as `cfl answer`)."""
    if args.text:
        if not args.decision_id:
            print("cfl: give the decision's number before the answer: cfl decisions N TEXT", file=sys.stderr)
            return 1
        return answer_decision(argparse.Namespace(decision_id=args.decision_id, text=" ".join(args.text)))
    failed = []
    with db.connect() as conn:
        try:
            if args.decision_id:
                rows = [ops.decision(conn, args.decision_id)]
            else:
                waiting = ops.decisions(conn)
                rows, failed = waiting["decisions"], waiting["failed"]
        except ops.Refused as error:
            print(f"cfl: {error}", file=sys.stderr)
            return 1
    if not rows and not failed:
        print("nothing waits for you")
    for t in failed:
        at = f" at {t['failed_step']}" if t.get("failed_step") else ""
        print(f"{t.get('name') or t['id']}  failed{at}: {(t.get('reason') or '')[:200]}")
        acts = t["actions"]
        print(f"    fix it: {acts['fix']}   ·   retry: {acts['retry']}"
              + (f"   ·   accept: {acts['accept']}" if "accept" in acts else "") + f"   ·   close: {acts['close']}")
    for d in rows:
        print(f"{d['id']}  {d.get('name') or d['task_id']}  {d['kind']}: {d['question']}")
        options = [str(o) for o in d.get("options") or []]
        if options:
            print(f"    answers: {' | '.join(options)}")
        suggested = (d.get("explanation") or {}).get("suggested_answer")
        if suggested:
            print(f"    suggested: {suggested}")
        if args.decision_id:
            if d.get("answer") is not None:
                print(f"    answered: {d['answer']} (by {d.get('answered_by')})")
            output = d.get("step_output") or {}
            if output.get("markdown"):
                print("\n" + output["markdown"] + "\n")
            elif output.get("summary"):
                print(f"\n    {d.get('step')} did: {output['summary']}")
                for note in output.get("developer_notes") or []:
                    print(f"    your note {note['note']}: {'followed' if note['followed'] else 'not followed'}: {note['how']}")
                print()
        print(f"    cfl answer {d['id']} TEXT   ·   http://{paths.DASHBOARD_HOST}:{paths.dashboard_port()}/decision/{d['id']}")
    return 0


def answer_decision(args: argparse.Namespace) -> int:
    try:
        with db.connect() as conn:
            reply = ops.answer(conn, args.decision_id, args.text, ops.CLI_USER)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    print(f"decision {args.decision_id} answered" + ("; the task goes on" if reply.get("continues") else ""))
    return 0


def run_attach(args: argparse.Namespace) -> int:
    if not sys.stdin.isatty():
        print("cfl: attach opens an interactive Claude session: run it in a terminal", file=sys.stderr)
        return 1
    try:
        return attach.run(args.task_id, args.step, explore=args.explore)
    except (attach.Refused, ops.Refused) as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\ncfl: attach ended", file=sys.stderr)
        return 1


def ask_task(args: argparse.Namespace) -> int:
    question = " ".join(args.question)
    try:
        with db.connect() as conn:
            reply = attach.ask_task(conn, args.task_id, question, args.step)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    where = f"its {reply['session']} session (a copy)" if reply["session"] else "a fresh read-only run"
    print(reply["answer"])
    print(f"\n(asked {where}, ${reply['cost_usd']:.2f}; nothing is passed on: `cfl tell {args.task_id} ...` what should be)")
    return 0


def redo_step(args: argparse.Namespace) -> int:
    try:
        with db.connect() as conn:
            reply = ops.redo(conn, args.task_id, args.step, args.note, ops.CLI_USER)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    paused = " (the task is paused: cfl resume starts it)" if reply["state"] == "paused" else ""
    print(f"{args.task_id}: {args.step} again: {reply['next']}{paused}")
    return 0


def add_step(args: argparse.Namespace) -> int:
    try:
        with db.connect() as conn:
            reply = ops.add_step(conn, args.task_id, args.step, args.after, ops.CLI_USER)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    print(f"{args.task_id} runs: {' → '.join(reply['pipeline'])}")
    return 0


def rename(args: argparse.Namespace) -> int:
    try:
        with db.connect() as conn:
            reply = ops.rename(conn, args.task_id, args.name)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    print(f"{reply['id']}  {reply['name']}")
    return 0


def task_op(args: argparse.Namespace) -> int:
    """`cfl retry | pause | resume | stop TASK`: the ops function in args.op, as close does."""
    try:
        with db.connect() as conn:
            reply = args.op(conn, args.task_id)
    except ops.Refused as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    print(f"{args.task_id} {reply['state']}")
    for key in ("note", "pipeline_note"):
        if key in reply:
            print(reply[key])
    return 0


def run_claim(args: argparse.Namespace) -> int:
    """`cfl claim`: list the claims, register one, stop one, run one now, or dry-run one; --due is the daemon's form."""
    parser = args.claim_parser
    others = (
        args.selector or args.timer is not None or args.kinds or args.overwrite or args.stop or args.dry_run
        or args.now or args.lookback is not None
    )
    if args.due:
        if args.source or others:
            parser.error("--due is the daemon's form and takes nothing else")
        for name, report in inputs.run_due().items():
            parts = [report[part] for part in ("slack", "linear") if part in report] or [report]  # Slack, then Linear
            print(f"{name}: {'; '.join(ops.claim_summary(part) for part in parts)}")
        return 0  # a failing claim is an event, not an exit code
    if args.source is None:
        if others:
            parser.error(
                "a selector, --timer, --kinds, --overwrite, --stop, --dry-run, --now and --lookback need a source: "
                "linear, github or slack"
            )
        return _list_claims()
    if args.source == "slack" and not args.selector:
        parser.error("slack needs a channel: cfl claim slack '#channel-name'")
    if args.now and (args.stop or args.dry_run or args.overwrite or args.timer is not None or args.kinds is not None):
        parser.error("--now takes only a source, its channel and --lookback")
    if args.lookback is not None and not (args.now or args.dry_run):
        parser.error("--lookback goes with --now or --dry-run")
    if args.lookback is not None and args.source != "slack":
        parser.error("--lookback is for slack only")
    if args.now and args.source != "slack" and args.selector:
        parser.error(f"{args.source} --now takes no labels: the claim's own are used")
    if args.stop and args.dry_run or (args.stop or args.dry_run) and (args.overwrite or args.timer is not None):
        parser.error("--stop and --dry-run take neither each other, --overwrite nor --timer")
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()] if args.kinds is not None else None
    name = inputs.key(args.source, args.selector)
    try:
        with db.connect() as conn:
            if args.now:
                selector = inputs.normalize("slack", args.selector, None)[0] if args.source == "slack" else None
                name = inputs.key(args.source, selector)
                reply = ops.run_claim_now(conn, name, args.lookback, ops.CLI_USER)
                back = f", reading back {args.lookback} min" if args.lookback else ""
                print(f"{name}: run requested{back}; the daemon starts it on its next tick")
                if reply["factory_paused"]:
                    print("the factory is paused: it runs when you resume")
                if _daemon_pid() is None:
                    print("the daemon isn't running: cfl up")
                return 0
            if args.stop:
                inputs.stop_claim(conn, args.source, args.selector)
                print(f"stopped the {name} claim")
                return 0
            if args.dry_run:
                report = inputs.run_once(conn, args.source, args.selector, kinds, lookback_minutes=args.lookback)
                _print_dry_run(report)
                return 0
            claim = inputs.set_claim(
                conn, args.source, args.selector, minutes=args.timer, kinds=kinds, overwrite=args.overwrite
            )
    except inputs.Exists as error:
        old = error.claim
        print(
            f"cfl: a {args.source} claim already exists for {old['selector'] or 'your tag'}: every {old['minutes']} min"
            f"{_kinds(old)}, as {old['claimant']}. Pass --overwrite to replace it (one timer per source).",
            file=sys.stderr,
        )
        return 1
    except (inputs.NoClaim, inputs.Misconfigured, claude.ClaudeFailed, ops.Refused) as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    print(f"{claim['key']}: every {claim['minutes']} min as {claim['claimant']} (from {claim['origin']}){_kinds(claim)}")
    if claim["replaced"]:
        print(f"replaced: every {claim['replaced']['minutes']} min{_kinds(claim['replaced'])}")
    if _daemon_pid() is None:
        print("the daemon isn't running: cfl up")
    return 0


def _kinds(claim: dict) -> str:
    return f", kinds {','.join(claim['kinds'])}" if claim.get("kinds") else ""


def _list_claims() -> int:
    with db.connect() as conn:
        try:
            print("you are {} (from {})".format(*inputs.developer_tag(conn)))
        except inputs.Misconfigured as error:
            print(error)
        claims = store.input_claims(conn)
        for claim in claims:
            key, m = claim["key"], claim["minutes"]
            run = store.last_input_run(conn, key)
            last = f"{run['at']:%Y-%m-%d %H:%M} {ops.claim_summary(run['data'])}" if run else "never"
            fired = store.last_fired(conn, key, m)
            fired_text = "never"
            if fired:
                by = fired["data"].get("requested_by")
                fired_text = f"{fired['at']:%Y-%m-%d %H:%M}" + (f" (run now by {by})" if by else "")
            head = " ".join(part for part in (claim["source"], claim["selector"]) if part)
            line = f"{head} every {m} min as {claim['claimant']}{_kinds(claim)} — last fired {fired_text} · last run {last}"
            print(line + (" · run requested" if store.run_requests(conn, key) else ""))
    if not claims:
        print("no claims: every input is off (cfl claim linear | cfl claim github | cfl claim slack #channel)")
    return 0


def _print_dry_run(report: dict) -> None:
    report = report.get("slack", report)
    print(f"found {report['found']}, already known {report['known']}")
    for row in report.get("would_claim", []):
        print(f"would claim {row['ref']} ({row['state_type']}): {row['title']}")
    for row in report.get("would_link", []):
        print(f"would link {row['ref']} as {row['kind']}: {row['title']}")
    for row in report.get("ignored", []):
        print(f"would ignore {row['ref']}: {row['reason']}")


def run_onboard(args: argparse.Namespace) -> int:
    try:
        return onboard.run(
            args.root,
            args.name,
            args.about,
            args.repo or None,
            args.scaffold,
            args.dry_run,
            ask=None if args.yes else onboard.interactive_ask(),
            guide=args.guide,
            project=args.project,
        )
    except (onboard.Refused, config.Invalid) as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1


def show_config(args: argparse.Namespace) -> int:
    path = config.file_path()
    if args.init:
        if path.exists():
            print(f"cfl: {path} exists; not overwritten")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(config.template())
        print(f"cfl: wrote {path} (every setting commented out at its default)")
        return 0
    try:
        with db.connect() as conn:
            settings = config.effective(conn)
    except Exception:  # noqa: BLE001  (no state running: show the file and the defaults)
        settings = config.effective()
    for key, item in settings.items():
        print(f"{key:<32} {json.dumps(item['value']):<24} {item['from']}")
    return 0


def run_learn(args: argparse.Namespace) -> int:
    try:
        repo = learn.repo_arg(args.repo) if args.repo else None
        with db.connect() as conn:
            if args.what == "tasks":
                reports = learn.tasks(conn, repo=repo, dry_run=args.dry_run)
            else:
                done = learn.knowledge(conn, repo, again=args.again, dry_run=args.dry_run)
    except (learn.Refused, workspace.WorkspaceFailed, claude.ClaudeFailed) as error:
        print(f"cfl: {error}", file=sys.stderr)
        return 1
    if args.what == "tasks":
        for report in reports:
            print(f"{report['repo']}: {_tasks_line(report, args.dry_run)}")
        if not reports:
            print("nothing to learn")
        return 0  # a skipped repo is retried by a later run: not a failure
    print("dry run: nothing written" if done.dry_run else done.pr_url or "nothing to learn")
    return 0


def _tasks_line(report: dict, dry_run: bool) -> str:
    if report["skipped_reason"]:
        return f"skipped: {report['skipped_reason']}"
    parts = [report["pr_url"]] if report["pr_url"] else []
    return "; ".join(parts) or ("dry run: nothing written" if dry_run else "nothing to learn")


def _daemon_pid() -> int | None:
    try:
        pid = int(pidfile().read_text())
        os.kill(pid, 0)
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        return None
    return pid


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cfl", description=__doc__)
    parser.add_argument("--version", action="version", version=f"cfl {importlib.metadata.version('factory-floor')}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("up", help="start the state, apply the schema, start the daemon").set_defaults(func=up)
    p = sub.add_parser(
        "try",
        help="see it work in ten minutes: on a demo repo it makes for you (<you>/splitbill-try, a real bug), "
        "or on a repo of yours with a task you describe; it asks which",
    )
    p.add_argument("--yes", action="store_true", help="the demo repo, without asking")
    p.add_argument("--repo", help="a repo of yours instead (a checkout's path, or owner/name), with --task")
    p.add_argument("--task", help="what the factory should do in --repo: a bug to fix or a feature to add")
    p.add_argument(
        "--remove",
        action="store_true",
        help="take the demo back out: its clone, its tasks' worktrees and [projects.try] (asks first; --yes doesn't)."
        " The GitHub repo stays: it prints the command to delete it",
    )
    p.set_defaults(func=run_try)
    sub.add_parser(
        "down", help="stop the daemon and the state (the data stays); mid-step, prefer cfl restart"
    ).set_defaults(func=down)
    p = sub.add_parser(
        "restart",
        help="pause the factory, wait until no step, explain, notify or claim sync runs, then down and up, "
        "then unpause",
    )
    p.add_argument(
        "--timeout",
        type=int,
        metavar="MINUTES",
        default=60,
        help="give up (and unpause, restarting nothing) after this many minutes",
    )
    p.set_defaults(func=run_restart, restart_parser=p)
    sub.add_parser(
        "skills", help="link the Claude skills that ship with cfl (use-code-factory, pr-review, onboard-repo) into ~/.claude/skills"
    ).set_defaults(func=run_skills)
    p = sub.add_parser("doctor", help="check this machine, and a repo with --repo")
    p.add_argument("--repo", help="a repo checkout: validate its FACTORY.md and run its `requires`")
    p.set_defaults(func=run_doctor)
    p = sub.add_parser(
        "override",
        help="your own FACTORY.md for a repo (overrides.dir, default ~/.code-factory/overrides, or "
        "overrides.repos.<repo>), local mode only: on, off, or show them with their paths",
    )
    p.add_argument("action", nargs="?", choices=("on", "off", "status"), default="status")
    p.add_argument("repo", nargs="?", help="owner/name, name, or a checkout's path")
    p.set_defaults(func=run_override, override_parser=p)
    p = sub.add_parser("add", help="add a task from text (the MCP's add_tasks is the real way)")
    p.add_argument("title")
    p.add_argument("--pipeline", help="comma-separated steps after classify; classify sets it otherwise")
    p.add_argument(
        "--explore",
        action="store_true",
        help="explore first: a read-only run that finds where and how, then stops so you can talk it through",
    )
    p.add_argument("--project", help="the project it is for (an id from cfl doctor); classify picks one otherwise")
    p.add_argument("--stop-after", help="comma-separated steps to stop after for a checkpoint (as cfl hold)")
    p.set_defaults(func=add)
    p = sub.add_parser("status", help="the latest 20 tasks (--state to see only some states), or one task with its ID")
    p.add_argument("task_id", nargs="?", help="one task (its id or name): its steps, PRs and what it waits for")
    groups = ops.state_groups()
    p.add_argument(
        "--state",
        "-s",
        action="append",
        type=_states,
        metavar="STATE[,STATE...]",
        help=f"only tasks in these states: {', '.join(ops.TASK_STATES)}, or "
        + " / ".join(f"{name} ({', '.join(states)})" for name, states in groups.items())
        + "; comma-separated or repeated",
    )
    p.add_argument("--project", "-p", metavar="ID", help="only this project's tasks")
    p.add_argument("--json", action="store_true", help="the tasks and the daemon's state as JSON, for scripts")
    p.set_defaults(func=status)
    p = sub.add_parser(
        "close", help="close a failed or paused task a person has dealt with; it keeps the failure in its events"
    )
    p.add_argument("task_id")
    p.add_argument("--reason", required=True, help="what dealt with it, e.g. merged in another PR")
    p.set_defaults(func=close)
    p = sub.add_parser(
        "accept", help="accept a failed task's failed checks anyway: it opens its PR, which lists them and your reason"
    )
    p.add_argument("task_id")
    p.add_argument("--reason", required=True, help="why the failures are fine, e.g. the lockfile is part of the upgrade")
    p.set_defaults(func=accept)
    p = sub.add_parser(
        "tell",
        help="give a task your note: a running plan, develop or review gets it at its next tool call, else the "
        "next one reads it (inside FACTORY.md's rules)",
    )
    p.add_argument("task_id")
    p.add_argument("what", metavar="TEXT", help="what to do, change or keep in mind")
    p.add_argument(
        "--allow",
        action="append",
        metavar="PATH",
        help="lift one FACTORY.md forbidden or decision path for this task, named exactly as FACTORY.md has it "
        "(repeatable); the PR lists it",
    )
    p.add_argument(
        "--limit",
        action="append",
        metavar="KEY=VALUE",
        help="raise a FACTORY.md limit for this task: max_files=40, max_changed_lines=1200, new_dependencies=true",
    )
    p.set_defaults(func=steer_op, op=ops.tell)
    for name, op, text in (
        ("skip", ops.skip, "take steps out of a task's pipeline (skipping review or checks keeps its PR a draft)"),
        ("unskip", ops.unskip, "put skipped steps back where the task's kind has them"),
        ("hold", ops.hold, "stop the task after each run of these steps, to check it, then continue, skip or tell"),
        ("unhold", ops.unhold, "stop holding the task after these steps (none named: after any)"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("task_id")
        p.add_argument("what", metavar="STEP", nargs="*" if name == "unhold" else "+")
        p.set_defaults(func=steer_op, op=op)
    p = sub.add_parser("decisions", help="what waits for your answer; with an id, that decision in full (a plan's text)")
    p.add_argument("decision_id", type=int, nargs="?")
    p.add_argument("text", nargs="*", metavar="TEXT", help="answer it now, as cfl answer N TEXT")
    p.set_defaults(func=show_decisions)
    p = sub.add_parser("answer", help="answer a decision: approve, an option, or your own words (cfl decisions lists them)")
    p.add_argument("decision_id", type=int)
    p.add_argument("text", metavar="TEXT")
    p.set_defaults(func=answer_decision)
    p = sub.add_parser(
        "attach",
        help="take over a task's session in your terminal (a copy; plan, review and your agent steps read-only): a "
        "failed task opens the step that failed, to fix it; --explore starts your own; on exit your changes go to "
        "review and checks, and what you decided becomes notes",
    )
    p.add_argument("task_id")
    p.add_argument(
        "step",
        nargs="?",
        help="whose session: explore, plan, develop, review or an agent step of yours; by default the failed step"
        " of a failed task, else the latest of explore, plan and develop",
    )
    p.add_argument("--explore", action="store_true", help="a read-only session of your own in the task's folder")
    p.set_defaults(func=run_attach)
    p = sub.add_parser(
        "ask", help="ask a task a question: its latest saved session answers, as a read-only copy; the task goes on"
    )
    p.add_argument("task_id")
    p.add_argument("question", nargs="+")
    p.add_argument("--step", choices=attach.SESSION_STEPS, help="whose session: the latest of any by default")
    p.set_defaults(func=ask_task)
    p = sub.add_parser(
        "redo",
        help="run a step again with an optional note: plan or develop as a new round, review or checks on the "
        "same code; the rest follows and the PR updates",
    )
    p.add_argument("task_id")
    p.add_argument("step", choices=REDO_STEPS)
    p.add_argument("--note", help="what to do differently (a cfl tell note)")
    p.set_defaults(func=redo_step)
    p = sub.add_parser("add-step", help="add a step to a task: after --after STEP, else where its kind has it")
    p.add_argument("task_id")
    p.add_argument("step")
    p.add_argument("--after", metavar="STEP", help="the step it follows (classify: first)")
    p.set_defaults(func=add_step)
    p = sub.add_parser("rename", help="give a task your own short name (classify then keeps it); names work as ids")
    p.add_argument("task_id")
    p.add_argument("name", help="1-5 lowercase words joined by hyphens, like split-rounding")
    p.set_defaults(func=rename)
    for name, op, text in (
        (
            "retry",
            lambda conn, task_id: ops.retry(conn, task_id, ops.CLI_USER),
            (
                "run a failed task again from the step that failed (failed checks: one more develop round);"
                " its worktree, branch and earlier runs stay"
            ),
        ),
        ("pause", ops.pause, "pause a task: a running step finishes, nothing new starts"),
        ("resume", ops.resume, "resume a paused task"),
        ("stop", ops.stop, "stop a task for good: kills its running step and removes its worktrees; branches stay"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("task_id")
        p.set_defaults(func=task_op, op=op)
    p = sub.add_parser(
        "claim",
        help="hand work to your factory on a timer: Linear issues with your cf-* labels, and Slack messages that "
        "ask for work (as Linear issues), each claimed on Linear first",
        description="Registers a timer per input (one Linear claim, one Slack claim per channel); the daemon runs "
        "each when due. Your tag is cf-<handle>, the handle from CFL_DEVELOPER, learn.developer in config.toml, "
        "your GitHub login, else your git email. With no arguments it lists your tag and the claims.",
    )
    p.add_argument("source", nargs="?", choices=inputs.SOURCES, help="what to claim from")
    p.add_argument(
        "selector", nargs="?",
        help="linear: extra cf-* labels; github: issue labels (comma-separated; your cf-<you> label is always one); slack: a #channel or id",
    )
    p.add_argument("--timer", type=int, metavar="MINUTES", help="minutes between runs (default: inputs.timer_minutes)")
    p.add_argument("--kinds", help="slack only: comma-separated alert, bug, task (default: all three)")
    p.add_argument("--overwrite", action="store_true", help="replace this source's existing claim")
    p.add_argument("--stop", action="store_true", help="remove the claim")
    p.add_argument("--dry-run", action="store_true", help="one read-only run: print what it would claim or link")
    p.add_argument(
        "--now",
        action="store_true",
        help="run this claim on the daemon's next tick, before its timer (safe: nothing is opened twice)",
    )
    p.add_argument(
        "--lookback",
        type=int,
        metavar="MINUTES",
        help="slack only, with --now or --dry-run: read at least this far back (up to 10080), "
        "e.g. 1440 after a day paused",
    )
    p.add_argument("--due", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=run_claim, claim_parser=p)
    p = sub.add_parser(
        "onboard",
        help="choose the project's repos: where they are and which ones the factory may work on",
        description="Writes [project] and [repos] in config.toml. Asks in a terminal for what the flags don't give.",
    )
    p.add_argument("--root", help="the folder that holds the project's checkouts side by side")
    p.add_argument("--repo", action="append", help="a repo the factory may work on (owner/name, name or path); repeat it")
    p.add_argument("--name", help="the project's name")
    p.add_argument("--about", help="one line on what the project is (helps route tasks to repos)")
    p.add_argument("--guide", help="the project-level CLAUDE.md, when it isn't ROOT/CLAUDE.md (e.g. a file in one repo)")
    p.add_argument("--project", help="onboard another project as [projects.ID] (a short lowercase id); without it, [project] and [repos]")
    p.add_argument("--scaffold", action="store_true", help="write a starting FACTORY.md into allowed repos without one")
    p.add_argument("--yes", action="store_true", help="ask nothing: flags, current settings, else every checkout")
    p.add_argument("--dry-run", action="store_true", help="print what it would write; write nothing")
    p.set_defaults(func=run_onboard)
    p = sub.add_parser("config", help="every setting and where it came from")
    p.add_argument("--init", action="store_true", help="write a commented config.toml to start from")
    p.set_defaults(func=show_config)
    p = sub.add_parser(
        "learn",
        help="update a repo's docs/code-factory/ from what you and your tasks know (a docs PR)",
        description="Writes your own docs/code-factory/<repo>.<you>.md and opens a draft docs PR. "
        "`knowledge` runs first and once per repo: it reads what your Claude knows about the repo. "
        "`tasks` reads what you told the factory on your finished tasks. "
        "Every change is a docs PR a person reviews.",
    )
    what = p.add_subparsers(dest="what", required=True)
    k = what.add_parser(
        "knowledge", help="from your Claude's memory for the repo, and your CLAUDE.md (once per repo)"
    )
    k.add_argument("--again", action="store_true", help="run it again for a repo it already ran for")
    k.add_argument("repo", help="owner/name, name, or a checkout's path")
    k.add_argument("--dry-run", action="store_true", help="print the facts it would write; write nothing")
    t = what.add_parser(
        "tasks",
        help="from your finished tasks' answers, plan edits and review disputes",
    )
    t.add_argument("--repo", help="only this repo: owner/name, name, or a checkout's path")
    t.add_argument("--dry-run", action="store_true", help="print the facts it would write; write nothing")
    p.set_defaults(func=run_learn)
    sub.add_parser("daemon", help="run the daemon in the foreground").set_defaults(
        func=lambda _: daemon.serve()
    )
    sub.add_parser(
        "mcp", help="serve the MCP on stdio (claude mcp add --scope user cfl -- cfl mcp)"
    ).set_defaults(func=lambda _: mcp_server.serve())
    p = sub.add_parser("run-step", help=argparse.SUPPRESS)
    p.add_argument("step_id", type=int)
    p.set_defaults(func=lambda a: runner.run_step(a.step_id))
    p = sub.add_parser("explain", help=argparse.SUPPRESS)
    p.add_argument("decision_id", type=int)
    p.set_defaults(func=lambda a: explain.run(a.decision_id))
    p = sub.add_parser("notify", help=argparse.SUPPRESS)
    p.add_argument("decision_id", type=int)
    p.set_defaults(func=lambda a: notify.run(a.decision_id))
    args = parser.parse_args(argv)
    if getattr(args, "task_id", None):  # every command that takes a task takes its id or its short name
        try:
            with db.connect() as conn:
                args.task_id = ops.task_id(conn, args.task_id)
        except ops.Refused as error:
            print(f"cfl: {error}", file=sys.stderr)
            return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
