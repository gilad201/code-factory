"""What a task does next, from its rows alone. Pure: no clock, no database, no processes.

A pipeline is classify, then the task's steps in order. Steps before the first per-repo step run once
for the task (plan); the per-repo steps run for each unit (develop ... ready), in the
units' depends_on order; steps after them run once more for the task (learn, post).

A person can redo a step (`cfl redo`, Task.redo): it runs once more where the pipeline reaches it, plan and
develop as their next round (a redone plan is approved again, then develop gets a new round), review and
checks in their round, and what follows comes from the usual loops (a new develop round runs review, checks
and pr again; a review asking for changes, or failed checks, gets another develop round).

A person can hold a task after some steps (`cfl hold`, Task.stop_after): each finished run of one asks a
`checkpoint` before anything else about it, and any answer goes on (ops.answer applies a skip or keeps an
instruction for the next steps).

Gates ask a person: after `plan` (plan_approval), after `ready` (pr_human_review: the PR is ready for a
person to review and merge, or the plan left edits to decision paths for the operator and the PR stays a
draft; an answer other than approved is what's wrong, and the unit gets a new develop round with it, which
pushes to the same PR and asks again), before `post` (post_review), and after the develop/review loop's last round (review_dispute). A
develop run that changes nothing and asks is answered once
per round: a run that again changes nothing after that goes on, it does not ask again. A develop run that left
`.claude/` changes asks `claude_edits`: `apply` runs develop once more in the round to write them (no model),
`ignore` goes on. A task with an open decision waits. A ready step that was skipped asks nothing.

A `pr` run merges the base branch into the unit's branch first. When that conflicts it finishes with
`conflict` in its output and opens no PR: the unit goes back to develop for one more round (whatever
limits.cycles says), which resolves the conflict; a second conflict fails the task. A person never
resolves it by hand.

A develop or checks run newer than the unit's latest pr run (after a retry or a conflict) makes pr due
again in that round. It merges the base and pushes to the same PR, and ready then runs again for it, if
the task's pipeline has it.

A unit whose PR GitHub merged (`Unit.merged`, recorded by the daemon) is over. Its open decisions no longer
hold the task, which goes on to its after-steps and finishes. A failed task is not moved by the pipeline: the
daemon closes it (daemon.sync_merges). A unit whose PR was closed without merging (`Unit.closed`) is over
the same way.

A person can retry a failed task. The retry fences the runs so far (`Task.retried_after`, the id of the
last one): a failure inside the fence runs its step again, where a new one fails the task as before. A
checks failure or a merge conflict on the last round is the exception: develop gets one more round to fix
it (then review, checks and pr), since the same code would only fail the same way. A person can instead
accept the failed checks (`cfl accept`, with a reason): the unit goes on to pr as if they passed, the PR
says which checks failed and why they were accepted, and no recheck runs on it.

`linear_sync` is the task's Linear issue, beside the pipeline: when to open it, and when to comment
and move its status. It never holds the pipeline and takes no slot.

`recheck` is a PR's second look, beside the pipeline: when origin/<base> has moved since the PR's checks
ran, the base is merged into the PR's head and the checks run again. It never holds the pipeline: its
unit_id makes `_unit` wait while it runs, as with any unit step, and the rest of `next_step` ignores it,
because it isn't in UNIT_STEPS, ROUND_STEPS or REWORK_STEPS and no pipeline lists it.
"""

from dataclasses import dataclass, field

CLASSIFY = "classify"
LINEAR = "linear"
ENDED = frozenset({"finished", "failed", "lost", "killed"})
MAX_SYNC_TRIES = 3  # a broken sync retries this often, then waits for another step to end
RECHECK = "recheck"
RECHECK_STATES = frozenset({"done", "waiting", "failed"})  # a task in another state doesn't move its PRs
MAX_RECHECK_TRIES = 3  # a broken recheck retries this often, then stops until a newer pr step (any base)
# a task state -> the Linear workflow-state type its issue is moved to
LINEAR_STATUS = {
    "new": "unstarted",
    "ready": "started",
    "running": "started",
    "waiting": "started",
    "paused": "started",
    "failed": "started",
    "done": "completed",
    "stopped": "canceled",
    "closed": "completed",
}
UNIT_STEPS = frozenset({"develop", "review", "checks", "pr", "ready"})
# develop, review, checks and pr run again in each develop round that reaches them
ROUND_STEPS = frozenset({"develop", "review", "checks", "pr"})
# a run of these newer than the unit's latest pr means the branch has commits the PR doesn't
REWORK_STEPS = frozenset({"develop", "checks"})
MAX_ROUNDS = 2  # the default for limits.cycles
AFTER_GATES = {"plan": "plan_approval", "ready": "pr_human_review"}
BEFORE_GATES = {"post": "post_review"}
EXPLORE = "explore"  # optional, before plan (cfl add --explore): a checkpoint always follows it
REDO_STEPS = ("explore", "plan", "develop", "review", "checks")  # what cfl redo runs again
NEW_ROUND = frozenset({"explore", "plan", "develop"})  # a redo of these is their next round; review and checks rerun theirs
CHECKPOINT = "checkpoint"  # cfl hold's stop after a step: before that step's own gate, if it has one


@dataclass(frozen=True)
class Task:
    id: str
    state: str
    pipeline: tuple[str, ...]
    linear: bool = False  # the task's own switch for Linear sync
    retried_after: int = 0  # the id of the last step run when a person retried the task; 0: never
    stop_after: tuple[str, ...] = ()  # cfl hold: a checkpoint decision after each run of these steps
    redo: tuple[tuple[str, int], ...] = ()  # cfl redo: (step, the last run's id then): due until a newer run of it


@dataclass(frozen=True)
class Unit:
    id: int
    repo: str
    depends_on: tuple[str, ...] = ()
    merged: bool = False  # the unit's PR merged on GitHub (daemon.sync_merges): its steps are over
    closed: bool = False  # the unit's PR was closed on GitHub without merging (daemon.sync_merges): its steps are over too


@dataclass(frozen=True)
class Run:
    id: int
    step: str
    state: str  # running | finished | failed | lost | killed
    unit_id: int | None = None
    round: int = 1
    retry_of: int | None = None
    output: dict = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class Decision:
    id: int
    kind: str
    step_id: int | None
    unit_id: int | None = None
    answer: str | None = None


@dataclass(frozen=True)
class Settings:
    """What config.toml decides for the pipeline (config.py): rounds per unit, and gates turned off."""

    cycles: int = MAX_ROUNDS
    gates_off: frozenset[str] = frozenset()
    linear_sync: bool = False
    unit_steps: frozenset[str] = frozenset()  # your own steps (pipelines.yaml): per repo, rerun each round
    rework_steps: frozenset[str] = frozenset()  # yours with on_fail: develop, which loop like checks


@dataclass(frozen=True)
class Snapshot:
    task: Task
    units: tuple[Unit, ...] = ()
    runs: tuple[Run, ...] = ()
    decisions: tuple[Decision, ...] = ()
    settings: Settings = Settings()


DEFAULT_PIPELINES = {
    "bug": ("plan", "develop", "review", "checks", "pr", "ready", "learn"),
    "alert": ("plan", "develop", "review", "checks", "pr", "ready", "learn"),
    "feature": ("plan", "develop", "review", "checks", "pr", "ready", "learn"),
    "pr-review": ("review", "post"),
    "chore": ("develop", "review", "checks", "pr", "learn"),
}


def pipeline_for(
    kind: str, skip: tuple[str, ...] = (), only: tuple[str, ...] = (), by_kind: dict | None = None
) -> tuple[str, ...]:
    """The kind's steps (`by_kind`, from pipelines.yaml, else the defaults), minus `skip`, or just `only`."""
    steps = (by_kind or DEFAULT_PIPELINES)[kind]
    if only:
        return tuple(s for s in steps if s in only)
    return tuple(s for s in steps if s not in skip)


# What next_step returns -------------------------------------------------------------------------


@dataclass(frozen=True)
class Start:
    step: str
    unit_id: int | None = None
    round: int = 1
    retry_of: int | None = None


@dataclass(frozen=True)
class Decide:
    kind: str
    step_id: int
    unit_id: int | None = None


@dataclass(frozen=True)
class Wait:
    reason: str


@dataclass(frozen=True)
class Finish:
    pass


@dataclass(frozen=True)
class Fail:
    reason: str


Action = Start | Decide | Wait | Finish | Fail


def next_step(snap: Snapshot) -> list[Action]:
    """Everything that can happen now: one Start per unit that can move, or one Wait/Decide/Finish/Fail."""
    if snap.task.state in {"paused", "stopped", "done", "failed", "closed"}:
        return []
    over = {u.id for u in snap.units if u.merged or u.closed}
    if any(d.answer is None and d.unit_id not in over for d in snap.decisions):
        return [Wait("a decision is open")]
    if any(r.state == "running" and r.unit_id is None and r.step != LINEAR for r in snap.runs):
        return [Wait("a step is running")]

    before, per_unit, after = _segments(snap.task.pipeline, snap.settings.unit_steps)
    for step in (CLASSIFY, *before):
        if (action := _task_step(snap, step)) is not None:
            return [action]

    if per_unit:
        if not snap.units:
            return [Fail("no repo to work in: classify or plan named none")]
        actions = [a for unit in snap.units if (a := _unit(snap, unit, per_unit)) is not None]
        if any(isinstance(a, Fail) for a in actions):
            return [next(a for a in actions if isinstance(a, Fail))]
        if actions:
            return [a for a in actions if isinstance(a, (Start, Decide))] or [Wait(_reason(actions))]

    for step in after:
        if (action := _task_step(snap, step)) is not None:
            return [action]
    return [Finish()]


def linear_sync(snap: Snapshot) -> Start | None:
    """The Linear issue's next sync, beside the pipeline: the first (it opens the issue), then one for each
    step that ended since, and one when the task's state maps to another Linear status. Terminal tasks
    are synced too, for their last status. A closed task's issue is moved to completed, with one comment
    that says who closed it and why (its sync's output has closed: true). It waits for classify to end for good: classify reads a
    ticket the first time it runs, and a sync that stored the issue before then would make a classify
    that runs again skip the read."""
    if not (snap.task.linear and snap.settings.linear_sync):
        return None
    classify = _last(snap, CLASSIFY, None, None)
    if classify is None or classify.state == "running" or (classify.state == "lost" and classify.retry_of is None):
        return None
    syncs = sorted((r for r in snap.runs if r.step == LINEAR), key=lambda r: r.id)
    if any(r.state == "running" for r in syncs):
        return None
    finished = [r for r in syncs if r.state == "finished"]
    posted = {i for r in finished for i in r.output.get("commented", [])}
    unposted = [r for r in snap.runs if r.step != LINEAR and r.state in ENDED and r.id not in posted]
    trailing = 0
    for r in reversed(syncs):
        if r.state == "finished":
            break
        trailing += 1
    if trailing:
        newer = any(r.id > syncs[-1].id for r in unposted)
        return Start(LINEAR) if trailing < MAX_SYNC_TRIES or newer else None  # a broken sync never loops
    if (
        not syncs
        or unposted
        or finished[-1].output.get("status") != LINEAR_STATUS[snap.task.state]
        or (snap.task.state == "closed" and not any(r.output.get("closed") for r in finished))
    ):
        return Start(LINEAR)
    return None


def recheck(snap: Snapshot, unit_id: int, base_sha: str) -> Start | None:
    """Whether the unit's open PR is due a recheck against `base_sha`, origin/<base>'s tip now. It is when
    the PR's checks passed and no recheck (nor the pr step's own merge) has seen this base since. A broken
    recheck is tried MAX_RECHECK_TRIES times in a row, whatever the base; after that the unit is not rechecked
    again, even when the base moves, until a newer pr step runs (that step resets the count). Until then the
    PR row says the recheck couldn't run, with the error."""
    unit = next((u for u in snap.units if u.id == unit_id), None)
    if snap.task.state not in RECHECK_STATES or unit is None or unit.merged or unit.closed:
        return None
    if any(r.state == "running" and r.step != LINEAR for r in snap.runs):
        return None
    pr = _last(snap, "pr", unit_id, None)
    if pr is None or pr.state != "finished" or pr.output.get("conflict"):
        return None
    checks = _last(snap, "checks", unit_id, None)
    if checks is None or checks.state != "finished" or not checks.output.get("passed"):
        return None
    rechecks = sorted(
        (r for r in snap.runs if r.step == RECHECK and r.unit_id == unit_id and r.id > pr.id), key=lambda r: r.id
    )
    if not rechecks:
        # a pr step that merged a newer base after the checks left that merge unchecked; an old row has no base_sha
        seen = pr.output.get("base_sha") if pr.output.get("merged_base") is None else None
        return Start(RECHECK, unit_id, pr.round) if seen != base_sha else None
    if rechecks[-1].state == "finished":
        return Start(RECHECK, unit_id, pr.round) if rechecks[-1].output.get("base_sha") != base_sha else None
    trailing = 0
    for r in reversed(rechecks):
        if r.state == "finished":
            break
        trailing += 1
    return Start(RECHECK, unit_id, pr.round) if trailing < MAX_RECHECK_TRIES else None


def _segments(pipeline: tuple[str, ...], yours: frozenset[str] = frozenset()) -> tuple[list[str], list[str], list[str]]:
    steps = [s for s in pipeline if s != CLASSIFY]
    unit_at = [i for i, s in enumerate(steps) if s in UNIT_STEPS or s in yours]
    if not unit_at:
        return steps, [], []
    return steps[: unit_at[0]], steps[unit_at[0] : unit_at[-1] + 1], steps[unit_at[-1] + 1 :]


def _task_step(snap: Snapshot, step: str) -> Action | None:
    """None when the step is done (and its gate passed); otherwise what to do about it."""
    if step in BEFORE_GATES:
        review = _last_any(snap, "review")
        if review is not None:
            decision = _decision(snap, BEFORE_GATES[step], review.id)
            if decision is None and BEFORE_GATES[step] in snap.settings.gates_off:
                return _settle(snap, step, None, _round(snap, step, None))
            if decision is None:
                return Decide(BEFORE_GATES[step], review.id, review.unit_id)
            if decision.answer == "drop":
                return None
    return _settle(snap, step, None, _round(snap, step, None))


def _unit(snap: Snapshot, unit: Unit, steps: list[str]) -> Action | None:
    """None when the unit has run all its steps; otherwise its next action."""
    if unit.depends_on and not all(_reached_pr(snap, dep) for dep in unit.depends_on):
        return Wait(f"{unit.repo} waits for {', '.join(unit.depends_on)}")
    if any(r.state == "running" and r.unit_id == unit.id for r in snap.runs):
        return Wait(f"{unit.repo} is running a step")
    if unit.merged or unit.closed:
        return None
    loop = "develop" in steps
    rnd = _round(snap, "develop", unit.id) if loop else 1
    pr_round = _pr_round(snap, unit, rnd)
    for step in steps:
        if step == "pr":
            step_round = pr_round
        elif step == "ready":
            step_round = _after_pr_round(snap, unit, step, pr_round)
        else:
            step_round = rnd if step in ROUND_STEPS or step in snap.settings.unit_steps else _round(snap, step, unit.id)
        if (action := _settle(snap, step, unit.id, step_round)) is not None:
            return action
        if step == "develop" and (action := _develop_questions(snap, unit, rnd)) is not None:
            return action
        if step == "develop" and (action := _claude_edits(snap, unit, rnd)) is not None:
            return action
        if loop and step == "review" and (action := _review_loop(snap, unit, rnd)) is not None:
            return action
        if loop and step == "checks" and (action := _checks_loop(snap, unit, rnd)) is not None:
            return action
        if step in snap.settings.rework_steps and (action := _your_step_loop(snap, unit, step, rnd, loop)) is not None:
            return action
        if step == "pr" and (action := _pr_loop(snap, unit, step_round, loop)) is not None:
            return action
    return None


def _pr_round(snap: Snapshot, unit: Unit, rnd: int) -> int:
    """The round the unit's pr belongs to: where its latest pr run is, unless that run conflicted or a
    develop/checks run came after it (a retry, a conflict round). Then pr is due again in the
    current develop round: it merges origin/<base> and pushes to the same PR. Rows from before pr ran per
    round have it at round 1 after a two-round loop; with nothing newer, it is still done."""
    latest = _last(snap, "pr", unit.id, None)
    if latest is None or latest.output.get("conflict"):
        return rnd
    if any(r.unit_id == unit.id and r.step in REWORK_STEPS and r.id > latest.id for r in snap.runs):
        return rnd
    return latest.round


def _after_pr_round(snap: Snapshot, unit: Unit, step: str, pr_round: int) -> int:
    """The round ready runs in: the round of the PR it follows. A run after the latest pr run
    belongs to that PR, so it keeps its own round; otherwise a fresh run starts at the pr's round."""
    run = _last(snap, step, unit.id, None)
    pr = _last(snap, "pr", unit.id, None)
    if run is not None and (pr is None or run.id > pr.id):
        return run.round
    return pr_round


def _develop_questions(snap: Snapshot, unit: Unit, rnd: int) -> Action | None:
    """Develop changed nothing and asked: a person answers, then develop runs again in the same round.
    A run that again changes nothing after that answer goes on to the next step: asking again would loop."""
    run = _last(snap, "develop", unit.id, rnd)
    if run is None or run.output.get("changed", True) or not run.output.get("questions"):
        return None
    if _answered_this_round(snap, unit, rnd, run):
        return None
    asked = _decision(snap, "question", run.id)
    if asked is None:
        return Decide("question", run.id, unit.id)
    return Start("develop", unit.id, rnd)


def _claude_edits(snap: Snapshot, unit: Unit, rnd: int) -> Action | None:
    """Develop's last run left `.claude/` changes: a person says apply or ignore. Apply runs develop once
    more in the round (no model); that run has none left, so it asks nothing again. Ignore goes on."""
    run = _last(snap, "develop", unit.id, rnd)
    if run is None or not run.output.get("claude_pending"):
        return None
    decision = _decision(snap, "claude_edits", run.id)
    if decision is None:
        return Decide("claude_edits", run.id, unit.id)
    if decision.answer == "apply":
        return Start("develop", unit.id, rnd)
    return None


def _answered_this_round(snap: Snapshot, unit: Unit, rnd: int, run: Run) -> bool:
    """Whether an earlier develop run of this unit in this round had its question answered."""
    for r in snap.runs:
        if r.step == "develop" and r.unit_id == unit.id and r.round == rnd and r.id < run.id:
            asked = _decision(snap, "question", r.id)
            if asked is not None and asked.answer is not None:
                return True
    return False


def accepted(output: dict) -> bool:
    """Checks that failed and a person accepted anyway (`cfl accept`): the unit goes on as if they passed."""
    return bool(output.get("accepted"))


def _checks_loop(snap: Snapshot, unit: Unit, rnd: int) -> Action | None:
    run = _last(snap, "checks", unit.id, rnd)
    if run is None or run.output.get("passed", True) or accepted(run.output):
        return None
    if rnd < snap.settings.cycles or _retried(snap, run.id):
        # a retry after the last round gives develop one more round with the failures in its brief: running
        # checks again on the same code would only fail the same way
        return Start("develop", unit.id, rnd + 1)
    return Fail(f"checks failed after {rnd} rounds: {'; '.join(run.output.get('failures', []))}")


def _your_step_loop(snap: Snapshot, unit: Unit, step: str, rnd: int, loop: bool) -> Action | None:
    """Your step with `on_fail: develop` failed: develop gets another round with its output, as with failed
    checks, up to limits.cycles (a retry after the last round gives one more); then the task fails."""
    run = _last(snap, step, unit.id, rnd)
    if run is None or run.output.get("passed", True):
        return None
    what = run.output.get("summary") or f"exit {run.output.get('exit_code')}: {run.output.get('command')}"
    if not loop:
        return Fail(f"{step} failed and the pipeline has no develop step to fix it: {what}")
    if rnd < snap.settings.cycles or _retried(snap, run.id):
        return Start("develop", unit.id, rnd + 1)
    return Fail(f"{step} failed after {rnd} rounds: {what}")


def _pr_loop(snap: Snapshot, unit: Unit, rnd: int, loop: bool) -> Action | None:
    """The pr step couldn't merge the base: develop resolves it in one more round, once."""
    run = _last(snap, "pr", unit.id, rnd)
    if run is None or not run.output.get("conflict"):
        return None
    base, files = run.output.get("base", "the base"), ", ".join(run.output.get("files", []))
    if not loop:
        if _retried(snap, run.id):
            return Start("pr", unit.id, rnd)
        return Fail(f"merging origin/{base} conflicts in {files} and the pipeline has no develop step")
    before = _last(snap, "pr", unit.id, rnd - 1)
    if before is not None and before.output.get("conflict") and not _retried(snap, run.id):
        return Fail(f"merging origin/{base} still conflicts after a develop round: {files}")
    return Start("develop", unit.id, rnd + 1)


def _settle(snap: Snapshot, step: str, unit_id: int | None, rnd: int) -> Action | None:
    if _redo_due(snap, step, unit_id):
        return Start(step, unit_id, rnd + 1 if step in NEW_ROUND else rnd)
    run = _last(snap, step, unit_id, rnd)
    if run is None:
        return Start(step, unit_id, rnd)
    if run.state == "running":
        return Wait(f"{step} is running")
    if run.state == "lost":
        if run.retry_of is None:
            return Start(step, unit_id, rnd, retry_of=run.id)
        if _retried(snap, run.id):
            return Start(step, unit_id, rnd)
        return Fail(f"{step} was lost twice (the daemon stopped while it ran)")
    if run.state in {"failed", "killed"}:
        if _retried(snap, run.id):
            return Start(step, unit_id, rnd)
        return Fail(f"{step} {run.state}: {run.error or 'no error recorded'}")
    if (step in snap.task.stop_after or step == EXPLORE) and _decision(snap, CHECKPOINT, run.id) is None:
        return Decide(CHECKPOINT, run.id, run.unit_id)  # any answer goes on: ops.answer applies a skip or a note
    if step in AFTER_GATES:
        return _after_gate(snap, step, run)
    return None


def _after_gate(snap: Snapshot, step: str, run: Run) -> Action | None:
    if AFTER_GATES[step] in snap.settings.gates_off:
        return None
    if step == "ready" and not needs_person(run.output):
        return None
    decision = _decision(snap, AFTER_GATES[step], run.id)
    if decision is None and _went_on(snap, run):
        return None  # the gate was off when it ran, and the task went on: turning it on later doesn't ask now
    if decision is None:
        return Decide(AFTER_GATES[step], run.id, run.unit_id)
    if step == "plan":
        if decision.answer == "approve":
            return None
        if decision.answer == "reject":
            if _retried(snap, run.id):
                return Start("plan", run.unit_id, run.round + 1)  # a retry: a new plan, with its own approval
            return Fail("plan rejected")
        return Start("plan", run.unit_id, run.round + 1)  # an edit: re-plan with it
    # pr_human_review: approved moves on (the person merges on GitHub). Anything else is what's wrong: the unit
    # gets a new develop round with it (ops.answer gives develop the words as a note), then review, checks and
    # pr push to the same PR, ready runs again and asks again. Without a develop step it moves on.
    if decision.answer is None or decision.answer == "approved" or "develop" not in snap.task.pipeline:
        return None
    if any(r.step == "develop" and r.unit_id == run.unit_id and r.round > run.round for r in snap.runs):
        return None  # the rework round started; its own ready asks again
    return Start("develop", run.unit_id, _round(snap, "develop", run.unit_id) + 1)


def needs_person(output: dict) -> bool:
    """Whether the ready step's output asks for a person: pending operator edits always do (even skipped:
    the operator makes them on the PR); otherwise a PR marked ready does: a person reviews and merges it."""
    if output.get("operator_edits"):
        return True
    return not output.get("skipped")


def _review_loop(snap: Snapshot, unit: Unit, rnd: int) -> Action | None:
    review = _last(snap, "review", unit.id, rnd)
    if review is None or review.output.get("verdict") != "changes":
        return None
    if rnd < snap.settings.cycles:
        return Start("develop", unit.id, rnd + 1)
    dispute = _decision(snap, "review_dispute", review.id)
    if dispute is None:
        return Decide("review_dispute", review.id, unit.id)
    if dispute.answer == "another_round":
        return Start("develop", unit.id, rnd + 1)
    return None  # "ship": go on with what the last round made


def _went_on(snap: Snapshot, run: Run) -> bool:
    """A step after this one in the pipeline ran after this run (in its unit, or for the whole task), so the
    task went past it."""
    pipeline = snap.task.pipeline
    later = set(pipeline[pipeline.index(run.step) + 1 :]) if run.step in pipeline else set()
    return any(
        r.id > run.id and r.step in later and (run.unit_id is None or r.unit_id in (run.unit_id, None))
        for r in snap.runs
    )


def _retried(snap: Snapshot, run_id: int) -> bool:
    """The run is inside the fence a person's retry set: its failure runs the step again."""
    return run_id <= snap.task.retried_after


def _reached_pr(snap: Snapshot, repo: str) -> bool:
    dep = next((u for u in snap.units if u.repo == repo), None)
    return dep is not None and any(
        r.unit_id == dep.id and r.step == "pr" and r.state == "finished" and not r.output.get("conflict")
        for r in snap.runs
    )


def _redo_due(snap: Snapshot, step: str, unit_id: int | None) -> bool:
    """A redo the developer asked for that no run of the step (in this unit) has made since."""
    return any(
        s == step and not any(r.step == step and r.unit_id == unit_id and r.id > after for r in snap.runs)
        for s, after in snap.task.redo
    )


def _round(snap: Snapshot, step: str, unit_id: int | None) -> int:
    rounds = [r.round for r in snap.runs if r.step == step and r.unit_id == unit_id]
    if step == "develop":
        rounds += [r.round for r in snap.runs if r.step in ROUND_STEPS and r.unit_id == unit_id]
    return max(rounds, default=1)


def _last(snap: Snapshot, step: str, unit_id: int | None, rnd: int | None) -> Run | None:
    runs = [
        r for r in snap.runs if r.step == step and r.unit_id == unit_id and (rnd is None or r.round == rnd)
    ]
    return max(runs, key=lambda r: r.id, default=None)


def _last_any(snap: Snapshot, step: str) -> Run | None:
    return max((r for r in snap.runs if r.step == step), key=lambda r: r.id, default=None)


def _decision(snap: Snapshot, kind: str, step_id: int) -> Decision | None:
    return next((d for d in snap.decisions if d.kind == kind and d.step_id == step_id), None)


def _reason(actions: list[Action]) -> str:
    return "; ".join(a.reason for a in actions if isinstance(a, Wait)) or "waiting"
