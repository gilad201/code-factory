"""plan: read-only over every repo it may touch, units follow it, and an edit re-plans with the edit."""


import pytest
from conftest import git, make_repo

from cfl import instructions, plan, steps, store
from cfl.claude import Answer

pytestmark = pytest.mark.pg

FACTORY = """---
version: 1
setup: ["true"]
checks: {test: "true", lint: "true"}
test_one: "true {path}"
acceptance: x
forbidden_paths: []
decision_paths: [".claude/skills/**", ".claude/hooks/**", "sql/**"]
blocked_skills: [run-prod]
context_repos: [acme/sdk]
shared_paths: [gen/**]
---
"""


@pytest.fixture
def repos(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    make_repo(
        tmp_path,
        "api",
        {"docs/code-factory/FACTORY.md": FACTORY, ".claude/skills/run-prod/SKILL.md": "x", "a.py": ""},
    )
    make_repo(tmp_path, "web", {"README.md": "no factory here"})
    make_repo(tmp_path, "sdk", {"README.md": "sdk"})
    return tmp_path


def unit(repo, depends_on=()):
    return {
        "repo": repo,
        "goal": f"change {repo}",
        "files": [{"path": "a.py", "change": "map cost"}],
        "acceptance": [{"test": "tests/test_a.py::test_cost", "fails_today_because": "KeyError"}],
        "same_elsewhere": "none found in tools/",
        "do_not_touch": ["migrations"],
        "depends_on": list(depends_on),
        "why_order": "uses the new field" if depends_on else "",
        "touches_decision_paths": [],
    }


def model_plans(*units, questions=()):
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        out = {"summary": "map cost, then show it", "units": list(units), "questions": list(questions)}
        return Answer(out, "", "claude-opus-5-5", 1.2, 90000, 4000)

    return ask, seen


def run_plan(conn, task_id, ask, rnd=1):
    step = conn.execute(
        "INSERT INTO steps (task_id, step, round) VALUES (%s, 'plan', %s) RETURNING id", (task_id, rnd)
    ).fetchone()[0]
    result = plan.run(steps.Context(conn, task_id, None, step, rnd, None), ask=ask, log=lambda _: None)
    conn.execute(
        "UPDATE steps SET state = 'finished', output = %s WHERE id = %s",
        (__import__("json").dumps(result.output), step),
    )
    return step, result


def test_the_plan_reads_every_repo_read_only_and_the_units_follow_it(conn, repos):
    task_id = store.add_task(
        conn, "show cost", kind="feature", repos=["acme/api"], pipeline=["plan", "develop"]
    )
    conn.execute("INSERT INTO units (task_id, repo) VALUES (%s, 'acme/api')", (task_id,))
    ask, seen = model_plans(unit("acme/api"), unit("acme/web", depends_on=["acme/api"]))
    _, result = run_plan(conn, task_id, ask)

    prompt, kw = seen[0]
    assert kw["tools"] == ("Read", "Grep", "Glob") and kw["permission_mode"] == "plan" and not kw["minimal"]
    assert kw["cwd"] == repos / "home/work" / task_id / "read"
    assert sorted(p.name for p in kw["cwd"].iterdir()) == ["api", "sdk"], "the repo and its context_repos"
    assert not (kw["cwd"] / "api/.claude/skills/run-prod").exists()
    assert "You write the plan" in kw["append_system"]
    assert '"title": "show cost"' in prompt

    units = conn.execute(
        "SELECT repo, depends_on FROM units WHERE task_id = %s ORDER BY repo", (task_id,)
    ).fetchall()
    assert units == [("acme/api", []), ("acme/web", ["acme/api"])]
    assert result.output["no_factory_md"] == ["acme/web"]
    assert "### acme/web (after acme/api)" in result.output["markdown"]
    assert result.cost_usd == pytest.approx(1.2)


def test_the_plan_says_which_commit_it_read_and_reads_the_current_one(conn, repos):
    task_id = store.add_task(conn, "show cost", kind="feature", repos=["acme/api"], pipeline=["plan"])
    ask, seen = model_plans(unit("acme/api"))
    _, result = run_plan(conn, task_id, ask)
    first = git(repos / "origins/acme/api.git", "rev-parse", "main").strip()
    assert first in seen[0][0]
    assert result.output["read_at"]["acme/api"]["commit"] == first
    assert "Read at:" in result.output["markdown"] and first[:12] in result.output["markdown"]

    seed = repos / "seed/api"
    (seed / "a.py").write_text("y = 2\n")
    git(seed, "commit", "-qam", "api moves")
    git(seed, "push", "-q", "origin", "main")
    second = git(seed, "rev-parse", "HEAD").strip()
    ask, seen = model_plans(unit("acme/api"))
    run_plan(conn, task_id, ask)
    assert second in seen[0][0]
    assert (repos / "home/work" / task_id / "read/api/a.py").read_text() == "y = 2\n"


def test_the_plan_claims_its_units_files_without_shared_docs(conn, repos):
    task_id = store.add_task(conn, "show cost", kind="feature", repos=["acme/api"], pipeline=["plan"])
    api = unit("acme/api")
    api["files"] = [
        {"path": path, "change": "x"} for path in ("a.py", "README.md", "docs/TODO.md", "gen/x.py")
    ]
    ask, _ = model_plans(api)
    _, result = run_plan(conn, task_id, ask)
    assert result.output["claims"] == {"acme/api": ["a.py"]}


def test_the_plans_edits_to_decision_paths_develop_cannot_write_are_listed_for_the_operator(conn, repos):
    task_id = store.add_task(conn, "say so", kind="feature", repos=["acme/api"], pipeline=["plan"])
    api = unit("acme/api")
    hook = {"path": ".claude/hooks/check.sh", "change": "name the new tool"}
    skill = {"path": ".claude/skills/use/SKILL.md", "change": "say so"}
    api["files"] = [
        {"path": "a.py", "change": "map cost"},
        hook,
        skill,
        {"path": "sql/x.sql", "change": "add a column"},
    ]
    ask, _ = model_plans(api)
    _, result = run_plan(conn, task_id, ask)

    assert result.output["units"][0]["operator_edits"] == [hook]
    markdown = result.output["markdown"]
    assert "for the operator" in markdown and "`.claude/hooks/check.sh`: name the new tool" in markdown
    assert "- `.claude/skills/use/SKILL.md`: say so" in markdown.splitlines(), "a skill goes through develop's stage"
    assert "- `sql/x.sql`: add a column" in markdown.splitlines(), "develop can write it: it stays a file line"
    assert not any(line.startswith("  - `a.py`") for line in markdown.splitlines())


def test_an_edit_replans_with_the_previous_plan_and_the_developers_words(conn, repos):
    task_id = store.add_task(
        conn, "show cost", kind="feature", repos=["acme/api"], pipeline=["plan", "develop"]
    )
    ask, _ = model_plans(unit("acme/api"))
    step, _ = run_plan(conn, task_id, ask)
    store.ask(conn, task_id, "plan_approval", step, None)
    conn.execute("UPDATE decisions SET answer = 'also cover the sibling tools', answered_at = now()")
    ask2, seen = model_plans(unit("acme/api"))
    run_plan(conn, task_id, ask2, rnd=2)
    prompt = seen[0][0]
    assert "<previous_plan>" in prompt and "map cost, then show it" in prompt
    assert "also cover the sibling tools" in prompt and "markdown" not in prompt


def test_a_repos_own_plan_md_wins_alone_and_is_labelled_beside_others(tmp_path):
    (tmp_path / "api/docs/code-factory").mkdir(parents=True)
    (tmp_path / "api/docs/code-factory/plan.md").write_text("Plan api like this.")
    (tmp_path / "web").mkdir()
    text, sources = instructions.resolve("plan", {"acme/api": tmp_path / "api"})
    assert text == "Plan api like this." and sources == ["acme/api:docs/code-factory/plan.md"]
    text, sources = instructions.resolve(
        "plan", {"acme/api": tmp_path / "api", "acme/web": tmp_path / "web"}
    )
    assert text.startswith("You write the plan") and "## Instructions from acme/api" in text
    assert sources == ["code-factory:prompts/plan.md", "acme/api:docs/code-factory/plan.md"]


def test_a_repo_without_a_root_claude_md_gets_its_shared_guide(tmp_path):
    (tmp_path / "core/docs/code-factory").mkdir(parents=True)
    (tmp_path / "core/docs/code-factory/CLAUDE.md").write_text("CORE GUIDE")
    (tmp_path / "web").mkdir()
    (tmp_path / "web/CLAUDE.md").write_text("root guide, loaded by Claude Code itself")
    (tmp_path / "web/docs/code-factory").mkdir(parents=True)
    (tmp_path / "web/docs/code-factory/CLAUDE.md").write_text("WEB SHARED")
    text, sources = instructions.resolve(
        "plan", {"acme/core": tmp_path / "core", "acme/web": tmp_path / "web"}
    )
    assert "CORE GUIDE" in text and "acme/core:docs/code-factory/CLAUDE.md" in sources
    assert "WEB SHARED" not in text, "the root CLAUDE.md wins: Claude Code loads it"
    assert instructions.repo_guide(tmp_path / "nothing") is None


def test_a_local_override_reaches_the_prompt_and_its_guide_wins_over_the_shared_one(tmp_path):
    from cfl import paths

    (tmp_path / "core/docs/code-factory").mkdir(parents=True)
    (tmp_path / "core/docs/code-factory/CLAUDE.md").write_text("SHARED GUIDE")
    folder = paths.home() / "overrides/core"
    folder.mkdir(parents=True)
    (folder / "FACTORY.md").write_text("---\nversion: 1\n---\nOVERRIDE RULES")
    (folder / "CLAUDE.md").write_text("OVERRIDE GUIDE")
    repos = {"acme/core": tmp_path / "core"}

    text, sources = instructions.resolve("plan", repos)
    assert "OVERRIDE RULES" in text and "OVERRIDE GUIDE" in text and "SHARED GUIDE" not in text
    assert f"local:{folder}/FACTORY.md" in sources and f"local:{folder}/CLAUDE.md" in sources
    assert "acme/core:docs/code-factory/CLAUDE.md" not in sources

    (tmp_path / "core/CLAUDE.md").write_text("root guide, loaded by Claude Code itself")
    text, _ = instructions.resolve("plan", repos)
    assert "OVERRIDE RULES" in text and "OVERRIDE GUIDE" not in text

    folder.rename(folder.with_name("core.off"))
    text, _ = instructions.resolve("plan", repos)
    assert "OVERRIDE RULES" not in text and "OVERRIDE GUIDE" not in text
    (tmp_path / "core/CLAUDE.md").unlink()
    text, _ = instructions.resolve("plan", repos)
    assert "SHARED GUIDE" in text
