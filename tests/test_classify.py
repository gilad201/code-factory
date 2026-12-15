"""classify: what the developer gave wins, the model fills the rest, and units follow the repos."""

import subprocess

import pytest

from cfl import classify, ops, steps, store
from cfl.claude import Answer
from cfl.pipeline import DEFAULT_PIPELINES

pytestmark = pytest.mark.pg

FACTORY = (
    "---\nversion: 1\nsetup: [x]\nchecks: {test: x, lint: x}\ntest_one: x {path}\nacceptance: x\n"
    "forbidden_paths: []\ndecision_paths: []\n---\n"
)


@pytest.fixture(autouse=True)
def published(monkeypatch):
    """FACTORY.md is read from origin/main with git; here, from the fixture's working tree."""
    from cfl import factory_md

    monkeypatch.setattr(factory_md, "load_published", lambda repo, **_: factory_md.load(repo))


@pytest.fixture
def root(tmp_path):
    for name in ("actions", "backend", "core"):
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
        subprocess.run(["git", "-C", str(tmp_path / name), "remote", "add", "origin", f"git@github.com:acme/{name}.git"], check=True)
    (tmp_path / "actions/docs/code-factory").mkdir(parents=True)
    (tmp_path / "actions/docs/code-factory/FACTORY.md").write_text(FACTORY)
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt/.git").write_text("gitdir: elsewhere")  # a worktree, not a repo
    (tmp_path / "CLAUDE.md").write_text("actions owns the action runs")
    return tmp_path


def model_says(**out):
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return Answer(out, "", "claude-haiku-5-5", 0.0004, 1200, 200)

    return ask, seen


def run(conn, task_id, ask, root):
    step = conn.execute(
        "INSERT INTO steps (task_id, step) VALUES (%s, 'classify') RETURNING id", (task_id,)
    ).fetchone()[0]
    result = classify.run(steps.Context(conn, task_id, None, step, 1, root), ask=ask, root=root)
    conn.execute("UPDATE steps SET state = 'finished' WHERE id = %s", (step,))
    return result


def test_the_model_names_kind_and_repos_and_a_simple_bug_skips_the_plan(conn, root):
    ask, seen = model_says(kind="bug", repos=["acme/actions"], needs_plan=False, reason="one resolver")
    task_id = store.add_task(conn, "the KPI resolver crashes on cost")
    result = run(conn, task_id, ask, root)
    assert result.output["pipeline"] == [s for s in DEFAULT_PIPELINES["bug"] if s != "plan"]
    assert result.cost_usd == pytest.approx(0.0004) and result.model == "claude-haiku-5-5"
    assert result.output["no_factory_md"] == []
    prompt, kw = seen[0]
    assert "acme/wt" not in prompt and "actions owns the action runs" in prompt
    assert kw["schema"]["properties"]["repos"]["items"]["enum"] == [
        "acme/actions",
        "acme/backend",
        "acme/core",
    ]
    assert conn.execute("SELECT repo FROM units WHERE task_id = %s", (task_id,)).fetchall() == [
        ("acme/actions",)
    ]
    assert conn.execute("SELECT kind, reason FROM tasks WHERE id = %s", (task_id,)).fetchone() == (
        "bug",
        "one resolver",
    )


def test_what_the_developer_gave_wins_and_needs_no_call(conn, root):
    task_id = ops.add_tasks(conn, [{"text": "https://github.com/acme/backend/pull/700"}])["added"][0][
        "id"
    ]
    result = run(conn, task_id, ask=None, root=root)
    assert result.output["kind"] == "pr-review" and result.output["pipeline"] == ["review", "post"]
    assert result.cost_usd is None


def test_a_pr_review_without_a_pr_url_fails_classify_with_why(conn, root):
    task_id = store.add_task(
        conn, "review the login flow", kind="pr-review", repos=["acme/actions"], pipeline=["review", "post"]
    )
    with pytest.raises(RuntimeError, match="needs a GitHub PR URL"):
        run(conn, task_id, ask=None, root=root)
    assert conn.execute("SELECT count(*) FROM units WHERE task_id = %s", (task_id,)).fetchone() == (0,)


def test_a_given_kind_keeps_its_skip_and_the_model_only_adds_repos(conn, root):
    ask, _ = model_says(
        kind="bug", repos=["acme/backend", "acme/actions"], needs_plan=True, reason="ui and api"
    )
    task_id = ops.add_tasks(
        conn, [{"text": "add a filter", "kind": "feature", "skip": ["learn", "ready"]}]
    )["added"][0]["id"]
    result = run(conn, task_id, ask, root)
    assert result.output["kind"] == "feature"
    assert "learn" not in result.output["pipeline"] and result.output["pipeline"][0] == "plan"
    assert result.output["no_factory_md"] == ["acme/backend"], (
        "investigate and plan only there, never a PR"
    )


def test_set_pipeline_changes_steps_and_units_between_steps(conn, root):
    ask, _ = model_says(kind="chore", repos=["acme/actions"], needs_plan=False, reason="docs")
    task_id = store.add_task(conn, "fix the README")
    run(conn, task_id, ask, root)
    changed = ops.set_pipeline(conn, task_id, repos=["acme/core"], skip=["review"])
    assert changed["pipeline"] == ["develop", "checks", "pr", "learn"]
    assert conn.execute("SELECT repo FROM units WHERE task_id = %s", (task_id,)).fetchall() == [
        ("acme/core",)
    ]
    conn.execute("INSERT INTO steps (task_id, step) VALUES (%s, 'develop')", (task_id,))
    with pytest.raises(ops.Refused, match="a step is running"):
        ops.set_pipeline(conn, task_id, kind="bug")


def test_the_prompt_describes_each_repo_in_its_own_words(root):
    (root / "backend/README.md").write_text(
        "# Acme\n<div>badge</div>\nTurborepo monorepo for the new Acme app.\n"
    )
    (root / "backend/CLAUDE.md").write_text("# CLAUDE.md\nComment rules.\n")
    assert classify._summary(root / "backend") == "Turborepo monorepo for the new Acme app. Comment rules."


def test_classify_names_the_task_unless_a_person_already_did(conn, root):
    task_id = store.add_task(conn, "the KPI resolver crashes on cost")
    assert conn.execute("SELECT name FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("kpi-resolver-crashes-cost",)
    ask, _ = model_says(kind="bug", repos=["acme/actions"], needs_plan=False, reason="r", name="KPI cost crash!")
    assert run(conn, task_id, ask, root).output["name"] == "kpi-cost-crash", "made valid, whatever the model says"
    other = store.add_task(conn, "the KPI resolver crashes on cost")
    ops.rename(conn, other, "my-name")
    ask, _ = model_says(kind="bug", repos=["acme/actions"], needs_plan=False, reason="r", name="kpi-cost-crash")
    assert run(conn, other, ask, root).output["name"] == "my-name"
