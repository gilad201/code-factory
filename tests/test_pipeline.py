"""next_step: from a task's rows to what happens next. Every branch a real task can take."""

import itertools

import pytest

from cfl.pipeline import (
    LINEAR_STATUS,
    MAX_RECHECK_TRIES,
    MAX_SYNC_TRIES,
    Decide,
    Decision,
    Fail,
    Finish,
    Run,
    Settings,
    Snapshot,
    Start,
    Task,
    Unit,
    Wait,
    linear_sync,
    next_step,
    recheck,
)

BUG = ("investigate", "plan", "develop", "review", "checks", "pr", "learn")
ids = itertools.count(1)


def snap(pipeline=BUG, state="running", units=(), runs=(), decisions=()):
    return Snapshot(Task("t-1", state, tuple(pipeline)), tuple(units), tuple(runs), tuple(decisions))


def done(step, unit=None, rnd=1, **kw):
    return Run(next(ids), step, kw.pop("state", "finished"), unit, rnd, **kw)


A = Unit(1, "acme/actions")
B = Unit(2, "acme/backend", depends_on=("acme/actions",))


def through_plan():
    plan = done("plan")
    return [done("classify"), done("investigate"), plan], [
        Decision(next(ids), "plan_approval", plan.id, answer="approve")
    ]


def test_a_new_task_classifies_first():
    assert next_step(snap()) == [Start("classify")]


@pytest.mark.parametrize("state", ["paused", "stopped", "done", "failed", "closed"])
def test_a_task_that_is_not_running_does_nothing(state):
    assert next_step(snap(state=state)) == []


def test_task_steps_run_in_order_after_classify():
    assert next_step(snap(runs=[done("classify")])) == [Start("investigate")]
    assert next_step(snap(runs=[done("classify"), done("investigate")])) == [Start("plan")]


def test_a_finished_plan_asks_for_approval_and_an_open_decision_waits():
    plan = done("plan")
    runs = [done("classify"), done("investigate"), plan]
    assert next_step(snap(runs=runs)) == [Decide("plan_approval", plan.id)]
    open_one = Decision(next(ids), "plan_approval", plan.id)
    assert next_step(snap(runs=runs, decisions=[open_one])) == [Wait("a decision is open")]


def test_an_edited_plan_is_planned_again_and_a_rejected_one_fails():
    plan = done("plan")
    runs = [done("classify"), done("investigate"), plan]
    edit = Decision(next(ids), "plan_approval", plan.id, answer="split it per repo")
    assert next_step(snap(runs=runs, decisions=[edit])) == [Start("plan", None, 2)]
    reject = Decision(next(ids), "plan_approval", plan.id, answer="reject")
    assert next_step(snap(runs=runs, decisions=[reject])) == [Fail("plan rejected")]


def test_the_replan_gets_its_own_approval():
    plan = done("plan")
    edit = Decision(next(ids), "plan_approval", plan.id, answer="smaller")
    plan2 = done("plan", rnd=2)
    runs = [done("classify"), done("investigate"), plan, plan2]
    assert next_step(snap(runs=runs, decisions=[edit])) == [Decide("plan_approval", plan2.id)]


def test_units_start_together_unless_one_depends_on_the_other():
    runs, decisions = through_plan()
    other = Unit(3, "acme/core")
    assert next_step(snap(units=[A, B, other], runs=runs, decisions=decisions)) == [
        Start("develop", 1),
        Start("develop", 3),
    ]


def test_a_dependent_unit_starts_once_its_dependency_has_a_pr():
    runs, decisions = through_plan()
    runs += [done("develop", 1), done("review", 1, output={"verdict": "approve"}), done("checks", 1)]
    assert next_step(snap(units=[A, B], runs=runs, decisions=decisions)) == [Start("pr", 1)]
    runs.append(done("pr", 1))
    assert next_step(snap(units=[A, B], runs=runs, decisions=decisions)) == [Start("develop", 2)]


def test_review_asking_for_changes_runs_another_develop_round_then_a_dispute():
    runs, decisions = through_plan()
    runs += [done("develop", 1), done("review", 1, output={"verdict": "changes"})]
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [Start("develop", 1, 2)]
    runs.append(done("develop", 1, 2))
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [Start("review", 1, 2)]
    review2 = done("review", 1, 2, output={"verdict": "changes"})
    runs.append(review2)
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [
        Decide("review_dispute", review2.id, 1)
    ]


@pytest.mark.parametrize(
    ("answer", "expected"), [("ship", Start("checks", 1, 2)), ("another_round", Start("develop", 1, 3))]
)
def test_a_dispute_answer_ships_or_runs_one_more_round(answer, expected):
    runs, decisions = through_plan()
    review2 = done("review", 1, 2, output={"verdict": "changes"})
    runs += [
        done("develop", 1),
        done("review", 1, output={"verdict": "changes"}),
        done("develop", 1, 2),
        review2,
    ]
    decisions.append(Decision(next(ids), "review_dispute", review2.id, 1, answer))
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [expected]


def test_a_lost_step_reruns_once_then_fails():
    lost = done("classify", state="lost")
    assert next_step(snap(runs=[lost])) == [Start("classify", retry_of=lost.id)]
    again = done("classify", state="lost", retry_of=lost.id)
    assert next_step(snap(runs=[lost, again])) == [
        Fail("classify was lost twice (the daemon stopped while it ran)")
    ]


def test_a_failed_step_fails_the_task_with_its_error():
    assert next_step(snap(runs=[done("classify", state="failed", error="boom")])) == [
        Fail("classify failed: boom")
    ]


def retried(runs, pipeline=BUG, units=(), decisions=()):
    """The snapshot the tick sees after ops.retry: ready, with the fence at the last run so far."""
    fence = max(r.id for r in runs)
    task = Task("t-1", "ready", tuple(pipeline), retried_after=fence)
    return Snapshot(task, tuple(units), tuple(runs), tuple(decisions))


def test_a_retried_failed_step_runs_again_and_a_new_failure_fails_the_task():
    failed = done("classify", state="failed", error="boom")
    assert next_step(retried([failed])) == [Start("classify")]
    killed = done("classify", state="killed", error="stopped")
    assert next_step(retried([killed])) == [Start("classify")]
    again = done("classify", state="failed", error="boom again")
    runs = [failed, again]
    assert next_step(Snapshot(Task("t-1", "ready", BUG, retried_after=failed.id), runs=tuple(runs))) == [
        Fail("classify failed: boom again")
    ]


def test_a_retry_after_checks_failed_on_the_last_round_gives_develop_one_more_round():
    pipeline = ("develop", "review", "checks", "pr")
    lint = {"passed": False, "failures": ["lint failed"]}
    approve = {"verdict": "approve"}
    runs = [
        done("classify"),
        done("develop", 1),
        done("review", 1, output=approve),
        done("checks", 1, output=lint),
        done("develop", 1, 2),
        done("review", 1, 2, output=approve),
    ]
    last = done("checks", 1, 2, output=lint)
    runs.append(last)
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Fail("checks failed after 2 rounds: lint failed")]

    def after():
        return next_step(Snapshot(Task("t-1", "ready", pipeline, retried_after=last.id), (A,), tuple(runs)))

    assert after() == [Start("develop", 1, 3)], "not checks again on the same code"
    runs.append(done("develop", 1, 3))
    assert after() == [Start("review", 1, 3)]
    runs.append(done("review", 1, 3, output=approve))
    assert after() == [Start("checks", 1, 3)]
    runs.append(done("checks", 1, 3))
    assert after() == [Start("pr", 1, 3)]
    failing = [*runs[:-1], done("checks", 1, 3, output=lint)]
    assert next_step(Snapshot(Task("t-1", "ready", pipeline, retried_after=last.id), (A,), tuple(failing))) == [
        Fail("checks failed after 3 rounds: lint failed")
    ], "a failure after the retry fails as before, and a new retry gives one more round"


def test_retried_checks_reruns_from_before_this_fix_still_give_develop_a_round():
    """A task retried several times under the old rule has several failed checks runs in its last round."""
    pipeline = ("develop", "review", "checks", "pr")
    lint = {"passed": False, "failures": ["lint failed"]}
    runs = [done("classify"), done("develop", 1), done("review", 1, output={"verdict": "approve"})]
    runs += [done("checks", 1, output=lint), done("checks", 1, output=lint)]
    last = done("checks", 1, output=lint)
    runs.append(last)
    task = Task("t-1", "ready", pipeline, retried_after=last.id)
    assert next_step(Snapshot(task, (A,), tuple(runs), settings=Settings(cycles=1))) == [Start("develop", 1, 2)]


def test_a_retry_after_a_second_conflict_gives_develop_one_more_round():
    pipeline = ("develop", "review", "checks", "pr")
    conflict = {"conflict": True, "base": "main", "files": ["a.py"]}
    runs = [
        done("classify"),
        done("develop", 1),
        done("review", 1, output={"verdict": "approve"}),
        done("checks", 1),
        done("pr", 1, output=conflict),
        done("develop", 1, 2),
        done("review", 1, 2, output={"verdict": "approve"}),
        done("checks", 1, 2),
        done("pr", 1, 2, output=conflict),
    ]
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [
        Fail("merging origin/main still conflicts after a develop round: a.py")
    ]
    assert next_step(retried(runs, pipeline, [A])) == [Start("develop", 1, 3)]


def test_a_retry_with_no_develop_step_runs_pr_again():
    runs = [done("classify"), done("pr", 1, output={"conflict": True, "base": "main", "files": ["a.py"]})]
    assert next_step(retried(runs, ("pr",), [A])) == [Start("pr", 1)]


def test_a_retry_of_a_step_lost_twice_runs_it_again():
    lost = done("classify", state="lost")
    twice = done("classify", state="lost", retry_of=lost.id)
    assert next_step(retried([lost, twice])) == [Start("classify")], "its own single re-run, retry_of None"
    fence = Task("t-1", "ready", BUG, retried_after=twice.id)
    first = done("classify", state="lost")
    assert next_step(Snapshot(fence, runs=(lost, twice, first))) == [Start("classify", retry_of=first.id)]
    second = done("classify", state="lost", retry_of=first.id)
    assert next_step(Snapshot(fence, runs=(lost, twice, first, second))) == [
        Fail("classify was lost twice (the daemon stopped while it ran)")
    ], "lost twice again after the retry fails as before"


def test_a_retry_after_a_rejected_plan_plans_again():
    plan = done("plan")
    runs = [done("classify"), done("investigate"), plan]
    reject = Decision(next(ids), "plan_approval", plan.id, answer="reject")
    assert next_step(snap(runs=runs, decisions=[reject])) == [Fail("plan rejected")]
    assert next_step(retried(runs, decisions=[reject])) == [Start("plan", None, 2)]
    plan2 = done("plan", rnd=2)
    runs.append(plan2)
    fence = Task("t-1", "ready", BUG, retried_after=plan.id)
    assert next_step(Snapshot(fence, runs=tuple(runs), decisions=(reject,))) == [Decide("plan_approval", plan2.id)]
    again = Decision(next(ids), "plan_approval", plan2.id, answer="reject")
    assert next_step(Snapshot(fence, runs=tuple(runs), decisions=(reject, again))) == [Fail("plan rejected")]


def test_a_retry_does_not_fix_a_task_with_no_repo():
    runs, decisions = through_plan()
    assert next_step(retried(runs, decisions=decisions)) == [
        Fail("no repo to work in: classify or plan named none")
    ]


def test_a_running_unit_waits_while_another_starts():
    runs, decisions = through_plan()
    other = Unit(3, "acme/core")
    runs.append(done("develop", 1, state="running"))
    assert next_step(snap(units=[A, other], runs=runs, decisions=decisions)) == [Start("develop", 3)]


def test_no_units_when_the_pipeline_needs_them_fails():
    runs, decisions = through_plan()
    assert next_step(snap(runs=runs, decisions=decisions)) == [
        Fail("no repo to work in: classify or plan named none")
    ]


def test_after_every_unit_the_task_learns_then_finishes():
    runs, decisions = through_plan()
    runs += [
        done("develop", 1),
        done("review", 1, output={"verdict": "approve"}),
        done("checks", 1),
        done("pr", 1),
    ]
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [Start("learn")]
    runs.append(done("learn"))
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [Finish()]


READY = ("develop", "pr", "ready", "learn")


def through_ready(output, answer=None):
    ready = done("ready", 1, output=output)
    runs = [done("classify"), done("develop", 1), done("pr", 1), ready]
    decisions = []
    if answer is not None:
        decisions.append(Decision(next(ids), "pr_human_review", ready.id, 1, answer))
    return ready, runs, decisions


def test_a_pr_marked_ready_asks_a_person_and_approved_moves_on():
    ready, runs, decisions = through_ready({"marked_ready": True, "skipped": False})
    assert next_step(snap(READY, units=[A], runs=runs, decisions=decisions)) == [
        Decide("pr_human_review", ready.id, 1)
    ]
    decisions = [Decision(next(ids), "pr_human_review", ready.id, 1, "approved")]
    assert next_step(snap(READY, units=[A], runs=runs, decisions=decisions)) == [Start("learn")]


def test_whats_wrong_with_a_ready_pr_is_a_develop_round_that_pushes_to_it_and_asks_again():
    ready, runs, _ = through_ready({"marked_ready": True, "skipped": False})
    decisions = [Decision(next(ids), "pr_human_review", ready.id, 1, "has conflicts")]
    assert next_step(snap(READY, units=[A], runs=runs, decisions=decisions)) == [Start("develop", 1, 2)]
    runs.append(done("develop", 1, 2))
    assert next_step(snap(READY, units=[A], runs=runs, decisions=decisions)) == [Start("pr", 1, 2)]
    runs.append(done("pr", 1, 2))
    assert next_step(snap(READY, units=[A], runs=runs, decisions=decisions)) == [Start("ready", 1, 2)]
    again = done("ready", 1, 2, output={"marked_ready": False, "skipped": False})
    runs.append(again)
    assert next_step(snap(READY, units=[A], runs=runs, decisions=decisions)) == [Decide("pr_human_review", again.id, 1)]
    no_develop = ("pr", "ready", "learn")
    plain = [done("classify"), done("pr", 1), ready]
    assert next_step(snap(no_develop, units=[A], runs=plain, decisions=decisions)) == [Start("learn")], "nothing to redo"


def test_a_skipped_ready_asks_no_one():
    _, runs, decisions = through_ready({"skipped": True, "marked_ready": False})
    assert next_step(snap(READY, units=[A], runs=runs, decisions=decisions)) == [Start("learn")]


def test_a_person_is_needed_unless_skipped_and_always_for_operator_edits():
    from cfl.pipeline import needs_person

    assert needs_person({"marked_ready": True}) is True
    assert needs_person({"skipped": True}) is False
    assert needs_person({"skipped": True, "operator_edits": [{"path": "a", "change": "b"}]}) is True


def test_a_pr_review_asks_before_posting_and_drop_skips_the_post():
    pipeline = ("review", "post")
    review = done("review", 1, output={"verdict": "changes"})
    runs = [done("classify"), review]
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Decide("post_review", review.id, 1)]
    post = Decision(next(ids), "post_review", review.id, 1, "post")
    assert next_step(snap(pipeline, units=[A], runs=runs, decisions=[post])) == [Start("post")]
    drop = Decision(next(ids), "post_review", review.id, 1, "drop")
    assert next_step(snap(pipeline, units=[A], runs=runs, decisions=[drop])) == [Finish()]


def test_failed_checks_send_the_unit_back_to_develop_then_fail_the_task():
    pipeline = ("develop", "review", "checks", "pr")
    runs = [done("classify"), done("develop", 1), done("review", 1, output={"verdict": "approve"})]
    runs.append(done("checks", 1, output={"passed": False, "failures": ["lint failed"]}))
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Start("develop", 1, 2)]
    runs += [done("develop", 1, 2), done("review", 1, 2, output={"verdict": "approve"})]
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Start("checks", 1, 2)]
    runs.append(done("checks", 1, 2, output={"passed": False, "failures": ["lint failed"]}))
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [
        Fail("checks failed after 2 rounds: lint failed")
    ]


def test_a_conflict_at_pr_sends_the_unit_back_to_develop_once_then_fails():
    pipeline = ("develop", "review", "checks", "pr")
    conflict = {"conflict": True, "base": "main", "files": ["a.py"]}
    runs = [
        done("classify"),
        done("develop", 1),
        done("review", 1, output={"verdict": "approve"}),
        done("checks", 1),
        done("pr", 1, output=conflict),
    ]
    one_round = Settings(cycles=1)

    def next_for(runs):
        return next_step(Snapshot(Task("t-1", "running", pipeline), (A,), tuple(runs), settings=one_round))

    assert next_for(runs) == [Start("develop", 1, 2)], "one more round, whatever limits.cycles says"
    runs += [done("develop", 1, 2), done("review", 1, 2, output={"verdict": "approve"})]
    assert next_for(runs) == [Start("checks", 1, 2)]
    runs.append(done("checks", 1, 2))
    assert next_for(runs) == [Start("pr", 1, 2)]
    runs.append(done("pr", 1, 2, output={**conflict, "files": ["a.py", "b.py"]}))
    assert next_for(runs) == [Fail("merging origin/main still conflicts after a develop round: a.py, b.py")]


def test_a_conflict_at_pr_with_no_develop_step_fails():
    runs = [done("classify"), done("pr", 1, output={"conflict": True, "base": "main", "files": ["a.py"]})]
    assert next_step(snap(("pr",), units=[A], runs=runs)) == [
        Fail("merging origin/main conflicts in a.py and the pipeline has no develop step")
    ]


def test_a_pr_recorded_at_round_1_after_a_two_round_loop_is_still_done():
    """Rows written before pr ran per round: develop/review/checks at round 2, pr at round 1."""
    pipeline = ("develop", "review", "checks", "pr", "ready")
    runs = [
        done("classify"),
        done("develop", 1),
        done("review", 1, output={"verdict": "changes"}),
        done("develop", 1, 2),
        done("review", 1, 2, output={"verdict": "approve"}),
        done("checks", 1, 2),
        done("pr", 1, output={"url": "https://github.com/acme/actions/pull/1"}),
    ]
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Start("ready", 1)]


def retry_rows(with_agent):
    """t-09cfcf's shape: round 1 through pr (and ready), then a checks failure, a retry, round 3."""
    pr_url = {"url": "https://github.com/acme/actions/pull/508"}
    approve = {"verdict": "approve"}
    runs = [
        done("classify"),
        done("plan"),
        done("develop", 1),
        done("review", 1, output=approve),
        done("checks", 1),
        done("pr", 1, output=pr_url),
    ]
    decisions = [Decision(next(ids), "plan_approval", runs[1].id, answer="approve")]
    if with_agent:
        ready = done("ready", 1, output={"marked_ready": True})
        runs.append(ready)
        decisions.append(Decision(next(ids), "pr_human_review", ready.id, 1, "approved"))
    runs += [done("develop", 1, 2), done("review", 1, 2, output=approve)]
    failed = done("checks", 1, 2, output={"passed": False, "failures": ["lint failed"]})
    runs += [failed, done("develop", 1, 3), done("review", 1, 3, output=approve), done("checks", 1, 3)]
    return runs, decisions, failed


def test_a_develop_round_after_the_latest_pr_runs_pr_again():
    old = ("plan", "develop", "review", "checks", "pr", "learn")  # a task from before ready
    runs, decisions, failed = retry_rows(with_agent=False)
    task = Task("t-1", "ready", old, retried_after=failed.id)

    def after():
        return next_step(Snapshot(task, (A,), tuple(runs), tuple(decisions)))

    assert after() == [Start("pr", 1, 3)]
    runs.append(done("pr", 1, 3, output={"url": "https://github.com/acme/actions/pull/508"}))
    assert after() == [Start("learn")]


def test_after_a_new_pr_ready_runs_again_for_it():
    pipeline = ("plan", "develop", "review", "checks", "pr", "ready", "learn")
    runs, decisions, failed = retry_rows(with_agent=True)
    task = Task("t-1", "ready", pipeline, retried_after=failed.id)

    def after():
        return next_step(Snapshot(task, (A,), tuple(runs), tuple(decisions)))

    assert after() == [Start("pr", 1, 3)]
    runs.append(done("pr", 1, 3, output={"url": "https://github.com/acme/actions/pull/508"}))
    assert after() == [Start("ready", 1, 3)]
    ready = done("ready", 1, 3, output={"marked_ready": True})
    runs.append(ready)
    assert after() == [Decide("pr_human_review", ready.id, 1)]
    decisions.append(Decision(next(ids), "pr_human_review", ready.id, 1, "approved"))
    assert after() == [Start("learn")]


def test_a_pr_that_conflicted_is_not_a_reached_pr():
    runs, decisions = through_plan()
    runs += [done("develop", 1), done("review", 1, output={"verdict": "approve"}), done("checks", 1)]
    runs.append(done("pr", 1, output={"conflict": True, "base": "main", "files": ["a.py"]}))
    assert next_step(snap(units=[A, B], runs=runs, decisions=decisions)) == [Start("develop", 1, 2)], (
        "the dependent unit keeps waiting"
    )


def test_develop_that_only_asks_waits_for_the_answer_then_runs_again():
    pipeline = ("develop", "checks")
    asked = done("develop", 1, output={"changed": False, "questions": [{"question": "q"}]})
    runs = [done("classify"), asked]
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Decide("question", asked.id, 1)]
    answered = Decision(next(ids), "question", asked.id, 1, "add, not subtract")
    assert next_step(snap(pipeline, units=[A], runs=runs, decisions=[answered])) == [Start("develop", 1)]
    runs.append(done("develop", 1, output={"changed": True, "questions": []}))
    assert next_step(snap(pipeline, units=[A], runs=runs, decisions=[answered])) == [Start("checks", 1)]


def test_develop_that_changes_nothing_again_after_an_answer_goes_on_to_review():
    pipeline = ("develop", "review", "checks")
    asked = done("develop", 1, output={"changed": False, "questions": [{"question": "q1"}]})
    answered = Decision(next(ids), "question", asked.id, 1, "it is done already")
    again = done("develop", 1, output={"changed": False, "questions": [{"question": "q2"}]})
    runs = [done("classify"), asked, again]
    assert next_step(snap(pipeline, units=[A], runs=runs, decisions=[answered])) == [Start("review", 1)]


def test_the_develop_question_loop_in_round_two_ends_after_one_answer():
    runs, decisions = through_plan()
    runs += [done("develop", 1), done("review", 1, output={"verdict": "changes"})]
    r2a = done("develop", 1, 2, output={"changed": False, "questions": [{"question": "q1"}]})
    runs.append(r2a)
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [Decide("question", r2a.id, 1)], (
        "the first run of the round still asks"
    )
    decisions.append(Decision(next(ids), "question", r2a.id, 1, "it is done already"))
    runs.append(done("develop", 1, 2, output={"changed": False, "questions": [{"question": "q2"}]}))
    assert next_step(snap(units=[A], runs=runs, decisions=decisions)) == [Start("review", 1, 2)]


def test_develop_that_changes_nothing_in_its_first_run_of_a_round_still_goes_on_as_today():
    pipeline = ("develop", "checks")
    develop = done("develop", 1, output={"changed": False, "questions": []})
    runs = [done("classify"), develop]
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Start("checks", 1)]
    runs.append(done("checks", 1, output={"passed": False, "failures": ["develop changed nothing"]}))
    last = Snapshot(Task("t-1", "running", pipeline), (A,), tuple(runs), settings=Settings(cycles=1))
    assert next_step(last) == [Fail("checks failed after 1 rounds: develop changed nothing")]


def test_develop_that_left_claude_edits_asks_then_applies_or_goes_on():
    pipeline = ("develop", "review", "checks")
    first = done("develop", 1, output={"changed": True, "questions": [], "claude_pending": [{"path": ".claude/x.md"}]})
    runs = [done("classify"), first]
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Decide("claude_edits", first.id, 1)]

    apply = Decision(next(ids), "claude_edits", first.id, 1, "apply")
    assert next_step(snap(pipeline, units=[A], runs=runs, decisions=[apply])) == [Start("develop", 1)]
    runs.append(done("develop", 1, output={"changed": True, "questions": [], "claude_edits": [".claude/x.md"]}))
    assert next_step(snap(pipeline, units=[A], runs=runs, decisions=[apply])) == [Start("review", 1)], (
        "the apply run has no claude_pending: it asks nothing again"
    )

    ignore = Decision(next(ids), "claude_edits", first.id, 1, "ignore")
    assert next_step(snap(pipeline, units=[A], runs=runs[:2], decisions=[ignore])) == [Start("review", 1)]


def test_a_merged_unit_is_over_and_its_open_decision_does_not_hold_the_task():
    pipeline = ("develop", "pr", "ready", "learn")
    merged = Unit(1, "acme/actions", merged=True)
    ready = done("ready", 1, output={"marked_ready": True})
    runs = [done("classify"), done("develop", 1), done("pr", 1), ready]
    open_review = Decision(next(ids), "pr_human_review", ready.id, 1)

    assert next_step(snap(pipeline, units=[merged], runs=runs, decisions=[open_review])) == [Start("learn")]
    runs.append(done("learn"))
    assert next_step(snap(pipeline, units=[merged], runs=runs, decisions=[open_review])) == [Finish()]

    polling = [*runs[:3], done("ready", 1, state="running")]
    (wait,) = next_step(snap(pipeline, units=[merged], runs=polling))
    assert isinstance(wait, Wait), "a step still running on the merged unit is waited for first"

    unmerged = [Unit(1, "acme/actions")]
    assert next_step(snap(pipeline, units=unmerged, runs=runs[:4], decisions=[open_review])) == [
        Wait("a decision is open")
    ]


def test_a_closed_unit_is_over_and_its_open_decision_does_not_hold_the_task():
    pipeline = ("develop", "pr", "ready", "learn")
    closed = Unit(1, "acme/actions", closed=True)
    ready = done("ready", 1, output={"marked_ready": True})
    runs = [done("classify"), done("develop", 1), done("pr", 1), ready]
    open_review = Decision(next(ids), "pr_human_review", ready.id, 1)

    assert next_step(snap(pipeline, units=[closed], runs=runs, decisions=[open_review])) == [Start("learn")]
    runs.append(done("learn"))
    assert next_step(snap(pipeline, units=[closed], runs=runs, decisions=[open_review])) == [Finish()]

    polling = [*runs[:3], done("ready", 1, state="running")]
    (wait,) = next_step(snap(pipeline, units=[closed], runs=polling))
    assert isinstance(wait, Wait), "a step still running on the closed unit is waited for first"


def synced(state="running", runs=(), linear=True, sync=True):
    return Snapshot(
        Task("t-1", state, BUG, linear), runs=tuple(runs), settings=Settings(linear_sync=sync)
    )


def test_linear_sync_opens_the_issue_then_runs_once_per_ended_step_or_status_change():
    classify = done("classify")
    assert linear_sync(synced(runs=[classify])) == Start("linear")
    first = done("linear", output={"commented": [classify.id], "status": LINEAR_STATUS["running"]})
    assert linear_sync(synced(runs=[classify, first])) is None
    investigate = done("investigate")
    assert linear_sync(synced(runs=[classify, first, investigate])) == Start("linear")
    second = done("linear", output={"commented": [investigate.id], "status": LINEAR_STATUS["running"]})
    runs = [classify, first, investigate, second]
    assert linear_sync(synced(runs=runs)) is None
    assert linear_sync(synced("done", runs)) == Start("linear"), "the last status is synced too"


def test_linear_sync_closes_a_closed_tasks_issue_once():
    classify = done("classify")
    first = done("linear", output={"commented": [classify.id], "status": LINEAR_STATUS["failed"]})
    assert LINEAR_STATUS["closed"] == "completed"
    assert linear_sync(synced("failed", [classify, first])) is None
    assert linear_sync(synced("closed", [classify, first])) == Start("linear")
    moved = done("linear", output={"commented": [], "status": LINEAR_STATUS["closed"]})
    assert linear_sync(synced("closed", [classify, first, moved])) == Start("linear"), "no close comment yet"
    closing = done("linear", output={"commented": [], "status": "completed", "closed": True})
    assert linear_sync(synced("closed", [classify, first, closing])) is None


def test_linear_sync_is_off_globally_or_per_task():
    classify = [done("classify")]
    assert linear_sync(synced(runs=classify, linear=False)) is None
    assert linear_sync(synced(runs=classify, sync=False)) is None


def test_linear_sync_waits_until_classify_has_ended_for_good():
    """Classify reads a Linear ticket the first time it runs; a sync before that would mark the task as
    read (its issue is set), and a classify that is run again would never read the ticket."""
    assert linear_sync(synced()) is None, "classify has not started"
    assert linear_sync(synced(runs=[done("classify", state="running")])) is None
    lost = done("classify", state="lost")
    assert linear_sync(synced(runs=[lost])) is None, "the tick runs a lost classify again"
    again = done("classify", state="lost", retry_of=lost.id)
    assert linear_sync(synced(runs=[lost, again])) == Start("linear"), "lost twice: the task fails"
    assert linear_sync(synced(runs=[done("classify", state="failed")])) == Start("linear")
    assert linear_sync(synced(runs=[done("classify")])) == Start("linear")


def test_a_failed_sync_retries_three_times_then_waits_for_another_step():
    classify = done("classify")
    runs = [classify]
    for tried in range(MAX_SYNC_TRIES):
        assert linear_sync(synced(runs=runs)) == Start("linear"), f"try {tried + 1}"
        runs.append(done("linear", state="failed", error="Linear is down"))
    assert linear_sync(synced(runs=runs)) is None, "a broken sync never loops"
    runs.append(done("develop", 1))
    assert linear_sync(synced(runs=runs)) == Start("linear")


def test_a_running_linear_sync_neither_starts_another_nor_holds_the_pipeline():
    sync = done("linear", state="running")
    assert linear_sync(synced(runs=[done("classify"), sync])) is None
    assert next_step(snap(runs=[sync])) == [Start("classify")]
    assert next_step(snap(runs=[done("classify"), sync])) == [Start("investigate")]


def checked(pr_output=None, later=(), state="done", unit=A):
    """A task whose unit passed its checks and opened its PR (merged base `a`), then the `later` runs, each
    (step, done()'s keywords), made in order so their ids follow the pr run's."""
    pr_output = {"base_sha": "a", "merged_base": None} if pr_output is None else pr_output
    runs = [done("checks", unit.id, output={"passed": True}), done("pr", unit.id, output=pr_output)]
    runs += [done(step, **({"unit": unit.id} | kw)) for step, kw in later]
    return snap(state=state, units=[unit], runs=runs)


def seen(base_sha):
    return ("recheck", {"output": {"base_sha": base_sha, "passed": True}})


def broke(state="failed"):
    return ("recheck", {"state": state, "error": "gh is down"})


def test_recheck_is_due_only_for_a_checked_open_pr_when_main_moved():
    s = checked()
    assert recheck(s, 1, "a") is None and recheck(s, 1, "b") == Start("recheck", 1, 1)

    s = checked(later=[seen("b")])
    assert recheck(s, 1, "b") is None and recheck(s, 1, "c") == Start("recheck", 1, 1)

    for state in ("done", "waiting", "failed"):
        assert recheck(checked(state=state), 1, "b") == Start("recheck", 1, 1), state
    for state in ("paused", "stopped", "closed", "new", "ready", "running"):
        assert recheck(checked(state=state), 1, "b") is None, state

    assert recheck(checked(later=[("develop", {"state": "running"})]), 1, "b") is None
    assert recheck(checked(later=[("recheck", {"state": "running"})]), 1, "b") is None
    sync = ("linear", {"unit": None, "state": "running"})
    assert recheck(checked(later=[sync]), 1, "b") == Start("recheck", 1, 1), "a Linear sync holds nothing"
    assert recheck(checked(unit=Unit(1, "acme/actions", merged=True)), 1, "b") is None
    assert recheck(checked(unit=Unit(1, "acme/actions", closed=True)), 1, "b") is None
    assert recheck(checked(), 7, "b") is None, "no such unit"

    failed_checks = snap(state="done", units=[A], runs=[done("checks", 1, output={"passed": False}), done("pr", 1)])
    assert recheck(failed_checks, 1, "b") is None
    no_checks = snap(state="done", units=[A], runs=[done("pr", 1, output={"base_sha": "a"})])
    assert recheck(no_checks, 1, "b") is None
    no_pr = snap(state="done", units=[A], runs=[done("checks", 1, output={"passed": True})])
    assert recheck(no_pr, 1, "b") is None
    conflicted = checked({"conflict": True, "base": "main", "files": ["x"]})
    assert recheck(conflicted, 1, "b") is None, "a pr that conflicted opened nothing"
    pushing = [done("checks", 1, output={"passed": True}), done("pr", 1, state="running")]
    assert recheck(snap(state="done", units=[A], runs=pushing), 1, "b") is None


def test_a_pr_that_merged_a_newer_base_after_its_checks_or_has_no_base_sha_is_due():
    merged = {"base_sha": "a", "merged_base": "deadbeef"}
    assert recheck(checked(merged), 1, "a") == Start("recheck", 1, 1), "its merge was never checked"
    assert recheck(checked({"url": "u"}), 1, "a") == Start("recheck", 1, 1), "an old pr row has no base_sha"
    assert recheck(checked(merged, [seen("a")]), 1, "a") is None, "a recheck of that base settles it"


def test_a_broken_recheck_retries_three_times_then_waits_for_the_next_base_or_pr():
    later = []
    for tried in range(MAX_RECHECK_TRIES):
        assert recheck(checked(later=later), 1, "b") == Start("recheck", 1, 1), f"try {tried + 1}"
        later.append(broke(("failed", "lost", "killed")[tried]))
    assert recheck(checked(later=later), 1, "b") is None, "a broken recheck never loops"

    assert recheck(checked(later=[seen("b"), *later]), 1, "c") is None, "tries are counted after the last good one"
    assert recheck(checked(later=[seen("b"), *later[:2]]), 1, "c") == Start("recheck", 1, 1)


def test_a_pr_run_newer_than_the_rechecks_resets_the_reference():
    newer = ("pr", {"output": {"base_sha": "c", "merged_base": None}})
    s = checked(later=[seen("b"), newer])
    assert recheck(s, 1, "b") == Start("recheck", 1, 1), "the old recheck says nothing about the new push"
    assert recheck(s, 1, "c") is None
    broken = [broke() for _ in range(MAX_RECHECK_TRIES)]
    assert recheck(checked(later=[*broken, newer]), 1, "c") is None
    assert recheck(checked(later=[*broken, newer]), 1, "d") == Start("recheck", 1, 1), "the new pr's tries start over"
    assert recheck(checked(later=[newer, *broken]), 1, "c") is None, "three broken after it"


def test_a_recheck_holds_its_unit_but_never_the_pipeline():
    pipeline = ("develop", "pr", "learn")
    runs = [done("classify"), done("develop", 1), done("pr", 1), done("recheck", 1, state="running")]
    (wait,) = next_step(snap(pipeline, units=[A], runs=runs))
    assert isinstance(wait, Wait), "the unit waits while its recheck runs"
    runs[-1] = done("recheck", 1, output={"base_sha": "b", "passed": False})
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Start("learn")], "a finished one is ignored"


def test_accepted_failed_checks_go_on_to_pr_and_never_recheck():
    pipeline = ("develop", "review", "checks", "pr")
    failed = {"passed": False, "failures": ["forbidden paths changed: pnpm-lock.yaml"]}
    runs = [done("classify"), done("develop", 1), done("review", 1, output={"verdict": "approve"})]
    last = done("checks", 1, output=failed)
    runs.append(last)
    one = Settings(cycles=1)
    assert next_step(Snapshot(Task("t-1", "running", pipeline), (A,), tuple(runs), settings=one)) == [
        Fail("checks failed after 1 rounds: forbidden paths changed: pnpm-lock.yaml")
    ]
    accepted = done("checks", 1, output={**failed, "accepted": {"by": "dev", "reason": "the upgrade needs it"}})
    task = Task("t-1", "ready", pipeline, retried_after=accepted.id)
    assert next_step(Snapshot(task, (A,), (*runs[:-1], accepted), settings=one)) == [Start("pr", 1)]
    with_pr = (*runs[:-1], accepted, done("pr", 1, output={"url": "u", "base_sha": "b"}))
    assert recheck(Snapshot(task, (A,), with_pr, settings=one), 1, "newer") is None, "an accepted run is not rechecked"


def test_a_held_step_asks_a_checkpoint_before_its_gate_and_any_answer_goes_on():
    plan = done("plan")
    held = Snapshot(Task("t-1", "running", ("plan", "develop"), stop_after=("plan",)), (A,), (done("classify"), plan))
    assert next_step(held) == [Decide("checkpoint", plan.id, None)]
    answered = Snapshot(held.task, held.units, held.runs, (Decision(1, "checkpoint", plan.id, answer="continue"),))
    assert next_step(answered) == [Decide("plan_approval", plan.id, None)], "then the plan's own gate"


def redo(runs, marks, decisions=(), pipeline=("plan", "develop", "review", "checks", "pr", "ready", "learn")):
    task = Task("t-1", "running", pipeline, redo=tuple(marks))
    return next_step(Snapshot(task, (A,), tuple(runs), tuple(decisions)))


def test_a_redone_develop_is_a_new_round_and_the_rest_follows_from_it():
    plan = done("plan")
    approved = Decision(next(ids), "plan_approval", plan.id, answer="approve")
    runs = [done("classify"), plan] + [done(s, A.id) for s in ("develop", "review", "checks", "pr", "ready")]
    after = runs[-1].id
    assert redo(runs, [("develop", after)], [approved]) == [Start("develop", A.id, 2)]
    runs.append(done("develop", A.id, 2))
    assert redo(runs, [("develop", after)], [approved]) == [Start("review", A.id, 2)], "done: the mark is spent"
    runs += [done("review", A.id, 2), done("checks", A.id, 2)]
    assert redo(runs, [("develop", after)], [approved]) == [Start("pr", A.id, 2)]


def test_a_redone_plan_is_approved_again_then_develop_gets_a_round():
    plan = done("plan")
    approved = Decision(next(ids), "plan_approval", plan.id, answer="approve")
    runs = [done("classify"), plan, done("develop", A.id)]
    marks = [("plan", runs[-1].id), ("develop", runs[-1].id)]
    assert redo(runs, marks, [approved]) == [Start("plan", None, 2)]
    again = done("plan", rnd=2)
    runs.append(again)
    assert redo(runs, marks, [approved]) == [Decide("plan_approval", again.id)]
    yes = Decision(next(ids), "plan_approval", again.id, answer="approve")
    assert redo(runs, marks, [approved, yes]) == [Start("develop", A.id, 2)]


def test_a_redone_review_runs_in_its_round_and_ready_asks_again():
    plan = done("plan")
    approved = Decision(next(ids), "plan_approval", plan.id, answer="approve")
    runs = [done("classify"), plan] + [done(s, A.id) for s in ("develop", "review", "checks", "pr", "ready")]
    marks = [("review", runs[-1].id), ("ready", runs[-1].id)]
    assert redo(runs, marks, [approved]) == [Start("review", A.id, 1)]
    runs.append(done("review", A.id, output={"verdict": "approve"}))
    assert redo(runs, marks, [approved]) == [Start("ready", A.id, 1)]


def test_a_gate_turned_on_after_its_step_was_passed_asks_nothing():
    """The plan ran with plan_approval off and develop followed; turning the gate on later (as a project's
    gates can be) doesn't stop the task to approve a plan whose work is done."""
    pipeline = ("plan", "develop", "review", "checks", "pr", "ready", "learn")
    plan = done("plan")
    runs = [done("classify"), plan, done("develop", 1), done("review", 1, output={"verdict": "approve"}),
            done("checks", 1), done("pr", 1), done("ready", 1, output={"pr_url": "u"})]  # fmt: skip
    assert next_step(snap(pipeline, units=[A], runs=runs)) == [Decide("pr_human_review", runs[-1].id, 1)]
    just_planned = snap(pipeline, units=[A], runs=[done("classify"), done("plan")])
    (asked,) = next_step(just_planned)
    assert asked.kind == "plan_approval", "a plan nothing followed yet still waits for approval"
