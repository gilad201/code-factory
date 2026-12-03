"""pipelines.yaml: your own pipelines per kind and your own command steps. The file is checked whole, the
engine runs your steps per repo between develop and pr (again each round), and a step's command runs in
the unit's worktree on develop's commit."""

import itertools
import subprocess

import pytest
from test_develop_checks import FIXED, TEST, coder, repo, unit_ctx  # noqa: F401  (repo is a fixture)

from cfl import config, doctor, ops, pipelines, steps
from cfl.pipeline import DEFAULT_PIPELINES, Run, Settings, Snapshot, Start, Task, Unit, Wait, next_step

GOOD = """
pipelines:
  feature: [plan, develop, review, checks, security, pr, ready, learn]
  chore: [develop, checks, pr]
steps:
  security:
    run: grep -rn TODO {changed:*.py} && exit 1 || exit 0
    timeout: 60
    on_fail: fail
    repos: [acme/calc]
"""


def write(text: str) -> None:
    pipelines.path().parent.mkdir(parents=True, exist_ok=True)
    pipelines.path().write_text(text)


def test_no_file_means_the_built_in_pipelines():
    mine = pipelines.load()
    assert mine.by_kind == DEFAULT_PIPELINES and mine.steps == {} and mine.path is None


def test_a_good_file_changes_only_the_kinds_it_lists():
    write(GOOD)
    mine = pipelines.load()
    assert mine.by_kind["feature"][4] == "security" and mine.by_kind["chore"] == ("develop", "checks", "pr")
    assert mine.by_kind["bug"] == DEFAULT_PIPELINES["bug"]
    step = mine.steps["security"]
    assert (step.timeout, step.on_fail, step.repos) == (60, "fail", ("acme/calc",))
    assert pipelines.for_kind("feature", skip=("learn",))[-1] == "ready"
    assert "security" in pipelines.step_names()


def bad(pipeline: str, steps_yaml: str = "") -> str:
    return f"pipelines:\n  feature: {pipeline}\n" + (f"steps:\n{steps_yaml}" if steps_yaml else "")


SEC = "  sec:\n    run: make audit\n"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("pipelines:\n  docs: [develop, pr]\n", "not a task kind"),
        (bad("[develop, deploy, pr]"), "unknown steps"),
        (bad("[develop, pr, develop]"), "listed twice"),
        (bad("[develop, learn, pr]"), "one block"),
        (bad("[sec, develop, pr]", SEC), "develop must come before sec"),
        (bad("[develop, pr, sec]", SEC), "sec must come before pr"),
        (bad("[develop, checks, ready]"), "ready needs pr"),
        (bad("[develop, pr, plan]"), "plan must come before"),
        (bad("[checks, sec]", SEC), "sec needs develop"),
        (bad("[develop, pr]", "  checks:\n    run: x\n"), "built-in step"),
        (bad("[develop, pr]", "  Bad Name:\n    run: x\n"), "short lowercase word"),
        (bad("[develop, pr]", "  sec:\n    run: x\n    when: always\n"), "expected keys"),
        (bad("[develop, pr]", "  sec:\n    run: ''\n"), "the command to run"),
        (bad("[develop, pr]", "  sec:\n    run: x\n    timeout: 0\n"), "whole seconds"),
        (bad("[develop, pr]", "  sec:\n    run: x\n    on_fail: ignore\n"), "on_fail"),
        (bad("[develop, pr]", "  sec:\n    run: x\n    repos: [calc]\n"), "owner/name"),
        ("pipelines: [develop", "pipelines.yaml"),
        ("- develop\n", "expected a mapping"),
    ],
)
def test_a_bad_file_is_refused_whole_and_says_where(text, why):
    write(text)
    with pytest.raises(pipelines.Invalid, match=why):
        pipelines.load()


def test_an_invalid_file_is_a_config_error_everywhere_config_errors_are_reported():
    assert issubclass(pipelines.Invalid, config.Invalid)


# The engine: pure, from rows --------------------------------------------------------------------------

ids = itertools.count(1)
U = Unit(1, "acme/calc")
PIPE = ("develop", "checks", "security", "pr")
YOURS = Settings(unit_steps=frozenset({"security"}))


def run(step, rnd=1, **kw):
    return Run(next(ids), step, kw.pop("state", "finished"), 1, rnd, **kw)


def nxt(runs, settings=YOURS):
    return next_step(Snapshot(Task("t-1", "running", PIPE), (U,), tuple(runs), settings=settings))


def test_your_step_runs_per_repo_after_checks_and_before_pr():
    runs = [Run(next(ids), "classify", "finished"), run("develop", output={"changed": True}), run("checks", output={"passed": True})]
    assert nxt(runs) == [Start("security", 1, 1)]
    assert nxt([*runs, run("security", output={"passed": True})]) == [Start("pr", 1, 1)]
    assert nxt([*runs, run("security", state="running")]) == [Wait("acme/calc is running a step")]


def test_your_step_runs_again_in_each_develop_round():
    classify = Run(next(ids), "classify", "finished")
    first = [run("develop", output={"changed": True}), run("checks", output={"passed": True}), run("security", output={"passed": True})]
    second = [run("develop", 2, output={"changed": True}), run("checks", 2, output={"passed": True})]
    assert nxt([classify, *first, *second]) == [Start("security", 1, 2)]


def test_a_failed_step_of_yours_fails_the_task_like_any_step():
    runs = [Run(next(ids), "classify", "finished"), run("develop", output={"changed": True}), run("checks", output={"passed": True})]
    (action,) = nxt([*runs, run("security", state="failed", error="security failed (exit 1)")])
    assert type(action).__name__ == "Fail" and "security" in action.reason


def test_the_handler_is_built_in_or_yours():
    assert steps.handler("checks") is steps.HANDLERS["checks"]
    assert steps.handler("security") is None
    write(GOOD)
    assert callable(steps.handler("security"))


# The command, for real, in a unit's worktree --------------------------------------------------------


def developed(conn):
    ctx = unit_ctx(conn)
    from cfl import develop

    ask, _ = coder({"src/calc.py": FIXED + "# TODO: tidy\n", "tests/test_calc.py": TEST})
    develop.run(ctx, ask=ask, log=lambda _: None)
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'security', 1) RETURNING id", (ctx.task_id, ctx.unit_id)
    ).fetchone()[0]
    return steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, 1, ctx.cwd)


def test_the_command_sees_develops_changed_files_and_a_failure_fails_the_step(conn, repo):  # noqa: F811
    write(GOOD)  # fails when a changed .py file has a TODO
    ctx = developed(conn)
    with pytest.raises(RuntimeError, match=r"(?s)security failed \(exit 1\).*TODO: tidy"):
        steps.handler("security")(ctx)


def test_on_fail_continue_finishes_with_passed_false(conn, repo):  # noqa: F811
    write(GOOD.replace("on_fail: fail", "on_fail: continue"))
    out = steps.handler("security")(developed(conn)).output
    assert out["passed"] is False and out["exit_code"] == 1 and "TODO: tidy" in out["tail"]
    assert "src/calc.py" in out["command"], "{changed:*.py} became the diff's files"


def test_a_repo_not_in_the_steps_repos_skips_it(conn, repo):  # noqa: F811
    write(GOOD.replace("repos: [acme/calc]", "repos: [acme/other]"))
    out = steps.handler("security")(developed(conn)).output
    assert out["passed"] and "acme/calc isn't in its repos" in out["skipped"]


def test_a_task_may_skip_your_step_and_gets_your_pipeline(conn):
    write(GOOD)
    reply = ops.add_tasks(conn, [{"text": "add a thing", "kind": "feature", "skip": ["security"]}])
    pipeline = conn.execute("SELECT pipeline FROM tasks WHERE id = %s", (reply["added"][0]["id"],)).fetchone()[0]
    assert pipeline == ["plan", "develop", "review", "checks", "pr", "ready", "learn"]
    with pytest.raises(ops.Refused, match="unknown step"):
        ops.add_tasks(conn, [{"text": "x", "kind": "feature", "skip": ["deploy"]}])


def test_doctor_names_a_broken_file(tmp_path):
    def ok(cmd):
        return subprocess.CompletedProcess(cmd, 0, "v1", "")

    assert "pipelines" not in {c.name for c in doctor.machine(ok, tmp_path, repos={})}
    write(GOOD)
    check = {c.name: c for c in doctor.machine(ok, tmp_path, repos={})}["pipelines"]
    assert check.ok and "feature" in check.detail and "security" in check.detail
    write(bad("[develop, deploy]"))
    assert not {c.name: c for c in doctor.machine(ok, tmp_path, repos={})}["pipelines"].ok
