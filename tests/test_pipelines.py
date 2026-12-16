"""pipelines.yaml: your own pipelines per kind and your own command steps. The file is checked whole, the
engine runs your steps per repo between develop and pr (again each round), and a step's command runs in
the unit's worktree on develop's commit."""

import itertools
import json
import subprocess

import pytest
from test_develop_checks import FIXED, TEST, coder, repo, unit_ctx  # noqa: F401  (repo is a fixture)

from cfl import agent_step, claude, codex, config, doctor, ops, pipelines, pr, review, steps
from cfl.pipeline import DEFAULT_PIPELINES, Fail, Run, Settings, Snapshot, Start, Task, Unit, Wait, next_step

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
        (bad("[develop, pr]", "  sec:\n    run: x\n    prompt: p.md\n"), "not both or neither"),
        (bad("[develop, pr]", "  sec:\n    timeout: 5\n"), "not both or neither"),
        (bad("[develop, pr]", "  sec:\n    prompt: nowhere.md\n"), "no file at"),
        (bad("[develop, pr]", "  sec:\n    run: x\n    model: opus\n"), "only a `prompt` step"),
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


REWORK = Settings(unit_steps=frozenset({"security"}), rework_steps=frozenset({"security"}))
FOUND = {"passed": False, "exit_code": 1, "command": "semgrep x.py"}


def test_on_fail_develop_sends_a_failure_back_to_develop_then_fails_after_the_last_round():
    classify = Run(next(ids), "classify", "finished")
    first = [run("develop", output={"changed": True}), run("checks", output={"passed": True}), run("security", output=FOUND)]
    assert nxt([classify, *first], REWORK) == [Start("develop", 1, 2)]
    assert nxt([classify, *first]) == [Start("pr", 1, 1)], "with on_fail: continue it goes on"
    second = [run("develop", 2, output={"changed": True}), run("checks", 2, output={"passed": True})]
    assert nxt([classify, *first, *second], REWORK) == [Start("security", 1, 2)]
    last = run("security", 2, output=FOUND)
    assert nxt([classify, *first, *second, last], REWORK) == [Fail("security failed after 2 rounds: exit 1: semgrep x.py")]
    fixed = run("security", 2, output={"passed": True})
    assert nxt([classify, *first, *second, fixed], REWORK) == [Start("pr", 1, 2)]
    runs = (classify, *first, *second, last)
    retried = Snapshot(Task("t-1", "ready", PIPE, retried_after=last.id), (U,), runs, settings=REWORK)
    assert next_step(retried) == [Start("develop", 1, 3)], "a retry gives develop one more round"
    agent = run("security", output={"passed": False, "summary": "an unescaped query"})
    no_develop = Snapshot(Task("t-1", "running", ("security", "pr")), (U,), (classify, agent), settings=REWORK)
    assert next_step(no_develop) == [Fail("security failed and the pipeline has no develop step to fix it: an unescaped query")]


def test_the_handler_is_built_in_or_yours():
    assert steps.handler("checks") is steps.HANDLERS["checks"]
    assert steps.handler("security") is None
    write(GOOD)
    assert callable(steps.handler("security"))


AGENT = GOOD.replace("security, pr", "security, a11y, pr") + """  a11y:
    prompt: prompts/a11y.md
    model: codex:gpt-6-luna
    on_fail: fail
"""


def with_prompt(text="Check the change for accessibility problems.") -> None:
    (pipelines.path().parent / "prompts").mkdir(parents=True, exist_ok=True)
    (pipelines.path().parent / "prompts/a11y.md").write_text(text)


def test_an_agent_step_has_a_prompt_file_and_a_known_backend():
    with_prompt()
    write(AGENT)
    step = pipelines.load().steps["a11y"]
    assert step.agent and step.prompt == pipelines.path().parent / "prompts/a11y.md" and step.model == "codex:gpt-6-luna"
    assert not pipelines.load().steps["security"].agent
    assert "a11y" in pipelines.load().by_kind["feature"] and callable(steps.handler("a11y"))
    write(AGENT.replace("codex:gpt-6-luna", "gemini:pro"))
    with pytest.raises(pipelines.Invalid, match="unknown agent backend 'gemini'"):
        pipelines.load()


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


def asking(found, seen):
    def ask(prompt, **kwargs):
        seen.append((prompt, kwargs))
        return claude.Answer({"summary": "looked", "findings": found}, "", "gpt-6-luna", 0.2, 900, 80)

    return ask


PROBLEM = {"severity": "should-fix", "file": "src/calc.py", "line": 3, "text": "no label on the input"}
NIT = {"severity": "nit", "file": "src/calc.py", "line": 4, "text": "wording"}


def test_an_agent_step_runs_your_prompt_read_only_and_a_nit_passes(conn, repo):  # noqa: F811
    with_prompt()
    write(AGENT)
    ctx, seen = developed(conn), []
    result = agent_step.run(ctx, "a11y", ask=asking([NIT], seen), log=lambda _: None)
    prompt, kw = seen[0]
    assert kw["model"] == "codex:gpt-6-luna" and "Check the change for accessibility problems." in kw["append_system"]
    assert kw["tools"] == ("Read", "Grep", "Glob", "Bash") and kw["allowed_tools"] == review.ALLOWED
    assert kw["permission_mode"] == "dontAsk" and "Change nothing" in prompt and "git diff" in prompt
    assert codex.sandbox(kw["tools"], kw["permission_mode"], kw["minimal"]) == "read-only"
    assert (kw["cwd"] / "src/calc.py").is_file(), "in the unit's worktree"
    assert result.output["passed"] is True and result.output["findings"] == [NIT] and result.cost_usd == pytest.approx(0.2)


def test_an_agent_steps_problem_fails_it_unless_on_fail_continue_and_the_pr_lists_it(conn, repo):  # noqa: F811
    with_prompt()
    write(AGENT)
    ctx = developed(conn)
    with pytest.raises(RuntimeError, match=r"(?s)a11y found 1 problem.*should-fix: src/calc.py:3: no label"):
        agent_step.run(ctx, "a11y", ask=asking([PROBLEM, NIT], []), log=lambda _: None)
    write(AGENT[: AGENT.rindex("on_fail: fail")] + "on_fail: continue\n")
    out = agent_step.run(ctx, "a11y", ask=asking([PROBLEM], []), log=lambda _: None).output
    assert out["passed"] is False and out["on_fail"] == "continue"
    conn.execute("UPDATE tasks SET pipeline = %s WHERE id = %s", (["develop", "a11y", "pr"], ctx.task_id))
    conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'a11y', 'finished', %s)",
        (ctx.task_id, ctx.unit_id, json.dumps(out)),
    )
    assert pr._your_steps(ctx) == [
        "### Your steps",
        "- ⚠️ a11y found 1 problem(s) and `on_fail: continue` let it through: looked",
        "  - should-fix: src/calc.py:3: no label on the input",
        "",
    ]
    write(AGENT.replace("    model: codex:gpt-6-luna\n", ""))
    seen = []
    agent_step.run(ctx, "a11y", ask=asking([], seen), log=lambda _: None)
    assert seen[0][1]["model"] == config.model_for(conn, ctx.task_id, "review"), "the task's review model"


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


def test_on_fail_develop_finishes_and_develops_next_round_is_told_what_it_found(conn, repo):  # noqa: F811
    from cfl import develop

    write(GOOD.replace("on_fail: fail", "on_fail: develop"))
    assert pipelines.load().rework_steps == {"security"}
    ctx = developed(conn)
    out = steps.handler("security")(ctx).output
    assert out["passed"] is False and out["on_fail"] == "develop"
    conn.execute("UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(out), ctx.step_id))
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'develop', 2) RETURNING id", (ctx.task_id, ctx.unit_id)
    ).fetchone()[0]
    ask, seen = coder({"src/calc.py": FIXED})
    develop.run(steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, 2, ctx.cwd), ask=ask, log=lambda _: None)
    prompt = seen[0][0]
    assert '"failed_steps"' in prompt and '"step": "security"' in prompt and "TODO: tidy" in prompt
