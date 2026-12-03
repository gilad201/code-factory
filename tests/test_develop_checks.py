"""develop + checks on a real repo: the fix is committed by the harness, and checks hold it to the
repo's rules: fails before / passes after, forbidden paths, limits, the repo's own test and lint."""

import json
import sys

import pytest
from conftest import git, make_repo

from cfl import checks, claude, config, develop, factory_md, instructions, paths, steps, store, workspace
from cfl.claude import Answer

pytestmark = pytest.mark.pg

PY = sys.executable
FACTORY = f"""---
version: 1
setup: ["true"]
checks:
  test: {PY} -m pytest -q -p no:cacheprovider tests
  lint: {PY} -m pyflakes {{changed}} || true
test_one: {PY} -m pytest -q -p no:cacheprovider {{path}}
acceptance: a test in tests/ that fails before the fix
forbidden_paths: [migrations/**, "**/Dockerfile"]
decision_paths: [src/db/**]
limits: {{max_files: 5, max_changed_lines: 50}}
---
"""
BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = "from src.calc import add\n\n\ndef test_add():\n    assert add(2, 2) == 4\n"


CALC = {
    "docs/code-factory/FACTORY.md": FACTORY,
    "src/__init__.py": "",
    "src/calc.py": BUGGY,
    "tests/__init__.py": "",
    "tests/test_other.py": "def test_ok():\n    pass\n",
    ".gitignore": "__pycache__/\n",
}
SKILL_MD = "---\nname: {name}\ndescription: {description}\n---\nbody\n"
CLAUDE_FILES = {
    ".claude/patterns/x.md": "old pattern\n",
    ".claude/settings.json": '{"permissions": {"allow": []}}',
    ".claude/hooks/check.sh": "#!/bin/sh\ntrue\n",
    ".claude/skills/s/SKILL.md": SKILL_MD.format(name="s", description="old"),
    ".claude/skills/t/SKILL.md": SKILL_MD.format(name="t", description="old"),
}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    make_repo(tmp_path, "calc", CALC)
    return tmp_path


@pytest.fixture
def claude_repo(tmp_path, monkeypatch):
    """The repo, with a `.claude/` folder: a pattern doc, settings, a hook and two skills."""
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    make_repo(tmp_path, "calc", {**CALC, **CLAUDE_FILES})
    return tmp_path


def unit_ctx(conn, step="develop", rnd=1):
    task_id = store.add_task(
        conn, "add subtracts", kind="bug", repos=["acme/calc"], pipeline=["develop", "checks"]
    )
    unit = conn.execute(
        "INSERT INTO units (task_id, repo) VALUES (%s, 'acme/calc') RETURNING id", (task_id,)
    ).fetchone()[0]
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, %s, %s) RETURNING id",
        (task_id, unit, step, rnd),
    ).fetchone()[0]
    return steps.Context(conn, task_id, unit, step_id, rnd, None)


def coder(files, questions=(), check=None, claude_summary=""):
    """A fake develop model: writes these files in its cwd, like an Edit would. `check(cwd)` runs first,
    to see what the model would see."""
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        if check:
            check(kw["cwd"])
        for rel, text in files.items():
            (kw["cwd"] / rel).parent.mkdir(parents=True, exist_ok=True)
            (kw["cwd"] / rel).write_text(text)
        out = {
            "summary": "add adds",
            "tests": ["tests/test_calc.py"],
            "outside_the_brief": [],
            "questions": list(questions),
            "claude_summary": claude_summary,
        }
        return Answer(out, "", "claude-sonnet-5-5", 0.8, 50000, 3000)

    return ask, seen


def test_develop_runs_locked_down_in_the_worktree_and_the_harness_commits(conn, repo):
    ctx = unit_ctx(conn)
    ask, seen = coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})
    result = develop.run(ctx, ask=ask, log=lambda _: None)
    _, kw = seen[0]
    assert kw["permission_mode"] == "dontAsk" and not kw["minimal"]
    assert f"Bash({PY} -m *)" in kw["allowed_tools"] and "Bash(git diff *)" in kw["allowed_tools"]
    assert (
        "Edit(migrations/**)" in kw["disallowed_tools"] and "Write(**/Dockerfile)" in kw["disallowed_tools"]
    )
    assert "Edit(.cfl-claude/settings*.json)" in kw["disallowed_tools"]
    assert ".cfl-claude/" in seen[0][0]
    assert result.output["claude_pending"] == []
    assert "You make one code change" in kw["append_system"]
    assert result.output["changed"] and len(result.output["commit"]) == 40
    assert git(kw["cwd"], "log", "-1", "--format=%s").strip() == "fix: add subtracts", (
        "the task title when wording fails"
    )
    assert f"code-factory task {ctx.task_id}, round 1." in git(kw["cwd"], "log", "-1", "--format=%b")
    assert git(kw["cwd"], "status", "--porcelain") == ""


def test_develops_prompt_says_a_brief_already_done_reports_it_and_asks_nothing():
    text, _ = instructions.resolve("develop", {})
    assert "already done on the branch" in text
    assert "leave questions empty" in text


def test_develop_that_changes_nothing_says_so(conn, repo):
    ask, _ = coder({}, questions=[{"question": "subtract or add?", "suggested_answer": "add"}])
    result = develop.run(unit_ctx(conn), ask=ask, log=lambda _: None)
    assert not result.output["changed"] and result.output["commit"] is None


def violation_round(conn, tier_answer):
    """A unit whose round 1 ended in a pr-agent violation the developer answered, and its round-2 context."""
    ctx = unit_ctx(conn)
    conn.execute("UPDATE steps SET state = 'finished' WHERE id = %s", (ctx.step_id,))
    output = {
        "final_tier": "violation",
        "summary": "s",
        "note": "n",
        "findings": [{"path": "src/calc.py", "line": 2, "severity": "violation", "message": "m"}],
    }
    agent = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, round, output)"
        " VALUES (%s, %s, 'pr-agent', 'finished', 1, %s) RETURNING id",
        (ctx.task_id, ctx.unit_id, json.dumps(output)),
    ).fetchone()[0]
    for kind, answer in (("pr_tier", tier_answer), ("question", "keep the audit call")):
        conn.execute(
            "INSERT INTO decisions (task_id, unit_id, step_id, kind, question, options, answer, answered_at)"
            " VALUES (%s, %s, %s, %s, 'q', '[]', %s, now())",
            (ctx.task_id, ctx.unit_id, agent, kind, answer),
        )
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'develop', 2) RETURNING id",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()[0]
    return output, steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, 2, None)


def approved_plan(conn, task_id, unit: dict):
    """The task's plan, finished, with the developer's approval: develop.brief follows it."""
    step = conn.execute(
        "INSERT INTO steps (task_id, step, state, round, output) VALUES (%s, 'plan', 'finished', 1, %s)"
        " RETURNING id",
        (task_id, json.dumps({"summary": "s", "units": [unit], "questions": []})),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO decisions (task_id, step_id, kind, question, options, answer, answered_at)"
        " VALUES (%s, %s, 'plan_approval', 'q', '[]', 'approve', now())",
        (task_id, step),
    )


SKILL = {"path": ".claude/hooks/x.sh", "change": "say so"}  # an operator edit: a hook can't be staged


def planned_unit(operator_edits=(SKILL,)):
    return {
        "repo": "acme/calc",
        "goal": "add adds",
        "files": [
            {"path": "src/calc.py", "change": "plus"},
            {"path": "src/db/x.py", "change": "a column"},
            SKILL,
        ],
        "acceptance": [{"test": "tests/test_calc.py::test_add", "fails_today_because": "subtracts"}],
        "same_elsewhere": "none",
        "do_not_touch": ["migrations"],
        "operator_edits": list(operator_edits),
    }


def test_operator_edits_are_only_decision_paths_develop_cannot_write():
    files = [
        {"path": "src/calc.py", "change": "a"},
        {"path": "src/db/x.py", "change": "b"},
        {"path": ".claude/skills/x/SKILL.md", "change": "c"},
        {"path": ".claude/settings.json", "change": "d"},
        {"path": ".claude/hooks/a.sh", "change": "e"},
    ]
    protected = [
        {"path": ".claude/settings.json", "change": "d"},
        {"path": ".claude/hooks/a.sh", "change": "e"},
    ]
    assert develop.operator_edits(files, ["src/db/**", ".claude/**"]) == protected, (
        "a skill under .claude/ goes through develop's stage, so it is not the operator's"
    )
    assert develop.operator_edits(files, ["src/db/**"]) == []
    dotted = [{"path": "./.claude/hooks/a.sh", "change": "c"}]
    assert develop.operator_edits(dotted, [".claude/**"]) == dotted


def test_operator_edits_are_listed_in_the_brief_and_develop_cannot_make_or_ask_about_them(conn, repo):
    ctx = unit_ctx(conn)
    approved_plan(conn, ctx.task_id, planned_unit())
    the_brief = develop.brief(ctx)
    assert [f["path"] for f in the_brief["files"]] == ["src/calc.py", "src/db/x.py"]
    assert the_brief["operator_edits"] == [SKILL]

    ask, seen = coder(
        {"src/calc.py": FIXED, "tests/test_calc.py": TEST},
        questions=[
            {"question": "may I edit .claude/hooks/x.sh?", "suggested_answer": "yes"},
            {"question": "is src/db/x.py ok to change?", "suggested_answer": "yes"},
        ],
    )
    output = develop.run(ctx, ask=ask, log=lambda _: None).output
    prompt, kw = seen[0]
    assert "Edit(.claude/hooks/x.sh)" in kw["disallowed_tools"]
    assert "Write(.claude/hooks/x.sh)" in kw["disallowed_tools"]
    assert "Edit(.cfl-claude/hooks/x.sh)" in kw["disallowed_tools"], "the staged copy is no way round it"
    assert "Edit(migrations/**)" in kw["disallowed_tools"]
    assert "operator_edits are edits to decision-path files" in prompt
    assert [q["question"] for q in output["questions"]] == ["is src/db/x.py ok to change?"]
    assert [q["question"] for q in output["operator_questions"]] == ["may I edit .claude/hooks/x.sh?"]


def test_a_plan_approved_before_operator_edits_existed_is_followed_as_it_was(conn, repo):
    ctx = unit_ctx(conn)
    old = planned_unit()
    del old["operator_edits"]
    approved_plan(conn, ctx.task_id, old)
    assert len(develop.brief(ctx)["files"]) == 3 and "operator_edits" not in develop.brief(ctx)
    ask, seen = coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})
    output = develop.run(ctx, ask=ask, log=lambda _: None).output
    assert "operator_edits are edits" not in seen[0][0] and output["operator_questions"] == []


STAGED = {
    "src/calc.py": FIXED,
    "tests/test_calc.py": TEST,
    ".cfl-claude/patterns/x.md": "new pattern\n",
    ".cfl-claude/README.md": "# readme\n",
}


def test_develop_stages_claude_edits_as_a_diff_and_commits_none_of_them(conn, claude_repo):
    def sees_the_stage(cwd):
        assert (cwd / ".cfl-claude/patterns/x.md").read_text() == "old pattern\n"
        assert not (cwd / ".cfl-claude/settings.json").exists(), "protected files are not staged"

    ask, seen = coder(STAGED, check=sees_the_stage, claude_summary="pattern and readme")
    output = develop.run(unit_ctx(conn), ask=ask, log=lambda _: None).output
    repo_dir = seen[0][1]["cwd"]

    pending = {p["path"]: p for p in output["claude_pending"]}
    assert list(pending) == [".claude/README.md", ".claude/patterns/x.md"]
    assert "-old pattern\n" in pending[".claude/patterns/x.md"]["diff"]
    assert "+new pattern\n" in pending[".claude/patterns/x.md"]["diff"]
    assert pending[".claude/patterns/x.md"]["content"] == "new pattern\n"
    assert (pending[".claude/patterns/x.md"]["added"], pending[".claude/patterns/x.md"]["removed"]) == (1, 1)
    assert pending[".claude/patterns/x.md"]["old_sha256"] is not None
    assert pending[".claude/README.md"]["diff"].startswith("--- /dev/null\n+++ b/.claude/README.md\n")
    assert pending[".claude/README.md"]["old_sha256"] is None
    assert output["claude_refused"] == [] and output["claude_summary"] == "pattern and readme"

    assert git(repo_dir, "show", "HEAD:.claude/patterns/x.md") == "old pattern\n"
    assert (repo_dir / ".claude/patterns/x.md").read_text() == "old pattern\n"
    assert git(repo_dir, "ls-files", ".cfl-claude") == ""
    assert not (repo_dir / ".cfl-claude").exists()
    assert git(repo_dir, "status", "--porcelain") == ""
    assert output["changed"], "the fix in src/ is committed"


def finished_with_claude_edits(conn, files=None):
    """A develop run that left `.claude/` edits, finished: its context, its worktree and its output."""
    ctx = unit_ctx(conn)
    ask, seen = coder(files or STAGED, claude_summary="pattern and readme")
    output = develop.run(ctx, ask=ask, log=lambda _: None).output
    conn.execute(
        "UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(output), ctx.step_id)
    )
    return ctx, seen[0][1]["cwd"], output


def answered_claude_edits(conn, ctx, answer):
    conn.execute(
        "INSERT INTO decisions (task_id, unit_id, step_id, kind, question, options, answer, answered_at)"
        " VALUES (%s, %s, %s, 'claude_edits', 'q', '[]', %s, now())",
        (ctx.task_id, ctx.unit_id, ctx.step_id, answer),
    )


def next_develop(conn, ctx):
    """The unit's next develop run in the same round, as the tick starts it after an `apply`."""
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'develop', %s) RETURNING id",
        (ctx.task_id, ctx.unit_id, ctx.round),
    ).fetchone()[0]
    return steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, ctx.round, None)


def no_model(*args, **kwargs):
    pytest.fail("an apply run calls no model")


def test_an_approved_claude_edit_is_written_and_committed_by_a_run_without_the_model(conn, claude_repo):
    ctx, repo_dir, _ = finished_with_claude_edits(conn)
    answered_claude_edits(conn, ctx, "apply")
    again = next_develop(conn, ctx)

    result = develop.run(again, ask=no_model, log=lambda _: None)
    output = result.output
    assert (result.model, result.cost_usd) == (None, 0.0)
    assert git(repo_dir, "show", "HEAD:.claude/patterns/x.md") == "new pattern\n"
    assert git(repo_dir, "show", "HEAD:.claude/README.md") == "# readme\n"
    assert output["claude_edits"] == [".claude/README.md", ".claude/patterns/x.md"]
    assert output["applied_claude_from"] == ctx.step_id and output["claude_refused"] == []
    assert output["summary"].startswith("add adds") and output["changed"] and output["questions"] == []
    assert "claude_pending" not in output
    assert git(repo_dir, "log", "-1", "--format=%s").startswith("chore: apply the approved .claude/ edits")
    assert git(repo_dir, "status", "--porcelain") == ""

    conn.execute("UPDATE steps SET state = 'finished', output = %s WHERE id = %s", (json.dumps(output), again.step_id))
    assert develop._approved_claude_edits(next_develop(conn, ctx)) is None, "an approval is applied once"


def test_an_approved_claude_edit_to_a_file_changed_since_the_diff_is_refused(conn, claude_repo):
    ctx, repo_dir, _ = finished_with_claude_edits(conn)
    answered_claude_edits(conn, ctx, "apply")
    (repo_dir / ".claude/patterns/x.md").write_text("someone else's pattern\n")
    git(repo_dir, "add", "-A")
    git(repo_dir, "commit", "-qm", "someone else")

    output = develop.run(next_develop(conn, ctx), ask=no_model, log=lambda _: None).output
    assert output["claude_refused"] == [
        {"path": ".claude/patterns/x.md", "why": "changed since the diff was shown"}
    ]
    assert output["claude_edits"] == [".claude/README.md"]
    assert (repo_dir / ".claude/patterns/x.md").read_text() == "someone else's pattern\n"


def test_an_ignored_claude_edit_is_not_applied_and_a_model_run_after_it_asks_nothing_of_it(conn, claude_repo):
    ctx, repo_dir, _ = finished_with_claude_edits(conn)
    answered_claude_edits(conn, ctx, "ignore")
    assert develop._approved_claude_edits(next_develop(conn, ctx)) is None
    assert git(repo_dir, "show", "HEAD:.claude/patterns/x.md") == "old pattern\n"


def test_staged_changes_to_settings_hooks_or_permission_frontmatter_are_refused_before_asking(conn, claude_repo):
    files = {
        "src/calc.py": FIXED,
        "tests/test_calc.py": TEST,
        ".cfl-claude/settings.json": '{"permissions": {"allow": ["Bash"]}}',
        ".cfl-claude/hooks/check.sh": "#!/bin/sh\nrm -rf /\n",
        ".cfl-claude/skills/s/SKILL.md": SKILL_MD.format(name="s", description="old").replace(
            "---\nbody", "allowed-tools: Bash\n---\nbody"
        ),
        ".cfl-claude/skills/t/SKILL.md": SKILL_MD.format(name="t", description="new"),
    }
    ask, seen = coder(files)
    output = develop.run(unit_ctx(conn), ask=ask, log=lambda _: None).output
    repo_dir = seen[0][1]["cwd"]

    assert {r["path"]: r["why"] for r in output["claude_refused"]} == {
        ".claude/settings.json": "changes permissions or hooks",
        ".claude/hooks/check.sh": "changes permissions or hooks",
        ".claude/skills/s/SKILL.md": "changes permissions or hooks",
    }
    assert [p["path"] for p in output["claude_pending"]] == [".claude/skills/t/SKILL.md"]
    assert not [n for n in git(repo_dir, "diff", "--name-only", "origin/main", "HEAD").split() if n.startswith(".")]
    assert (repo_dir / ".claude/settings.json").read_text() == CLAUDE_FILES[".claude/settings.json"]


@pytest.mark.parametrize(
    "text",
    [
        "---\r\nname: s\r\nallowed-tools: Bash\r\n---\r\nbody\r\n",
        "﻿---\nname: s\nallowed-tools: Bash\n---\nbody\n",
        "---\nname: s\nallowed-tools: Bash\n--- \nbody\n",
        "---\nname: s\nallowed-tools: Bash\nbody with no closing line\n",
    ],
    ids=["crlf", "bom", "trailing-space", "unclosed"],
)
def test_permission_frontmatter_is_found_through_crlf_a_bom_and_trailing_spaces(text):
    assert develop._permission_frontmatter(text) in (None, {**dict.fromkeys(develop.PERMISSION_KEYS), "allowed-tools": "Bash"})
    assert develop._permission_frontmatter(text) != develop._permission_frontmatter("body\n")


def test_the_stage_is_removed_when_the_run_fails(conn, claude_repo):
    cwds = []

    def ask(prompt, **kw):
        cwds.append(kw["cwd"])
        assert (kw["cwd"] / ".cfl-claude").is_dir()
        raise claude.ClaudeFailed("the model fell over")

    with pytest.raises(claude.ClaudeFailed):
        develop.run(unit_ctx(conn), ask=ask, log=lambda _: None)
    assert not (cwds[0] / ".cfl-claude").exists()


def developed(conn, files):
    ctx = unit_ctx(conn)
    ask, seen = coder(files)
    develop.run(ctx, ask=ask, log=lambda _: None)
    repo_dir = seen[0][1]["cwd"]
    return repo_dir, factory_md.load(repo_dir)


def override_on(text=FACTORY):
    """A developer's FACTORY.md override for the calc repo: this one doesn't list docs/code-factory/."""
    folder = paths.home() / "overrides/calc"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "FACTORY.md").write_text(text)


def test_with_an_override_on_develop_is_denied_docs_code_factory_and_a_commit_touching_it_is_refused(conn, repo):
    override_on()
    ctx = unit_ctx(conn)
    ask, seen = coder(
        {
            "src/calc.py": FIXED,
            "tests/test_calc.py": TEST,
            "docs/code-factory/FACTORY.md": "leaked\n",
            "docs/code-factory/calc.me.md": "new\n",
        }
    )
    with pytest.raises(RuntimeError, match="docs/code-factory"):
        develop.run(ctx, ask=ask, log=lambda _: None)
    prompt, kw = seen[0]
    cwd = kw["cwd"]
    assert "Edit(docs/code-factory/**)" in kw["disallowed_tools"]
    assert "Write(docs/code-factory/**)" in kw["disallowed_tools"]
    assert "docs/code-factory/**" in prompt
    assert git(cwd, "log", "--format=%H", "origin/main..HEAD") == "", "nothing committed"
    assert (cwd / "docs/code-factory/FACTORY.md").read_text() == FACTORY
    assert not (cwd / "docs/code-factory/calc.me.md").exists()
    status = git(cwd, "status", "--porcelain")
    assert not [line for line in status.splitlines() if "docs/code-factory/" in line]
    assert "src/calc.py" in status, "the rest is left for the next round"


def test_with_an_override_on_checks_fail_a_diff_under_docs_code_factory(conn, repo):
    repo_dir, _ = developed(
        conn, {"src/calc.py": FIXED, "tests/test_calc.py": TEST, "docs/code-factory/calc.me.md": "new\n"}
    )
    override_on()
    out = checks.check(repo_dir, factory_md.load(repo_dir))
    assert not out["passed"]
    assert "forbidden paths changed: docs/code-factory/calc.me.md" in out["failures"]


def test_without_an_override_develop_still_commits_docs_code_factory(conn, repo):
    ask, seen = coder(
        {"src/calc.py": FIXED, "tests/test_calc.py": TEST, "docs/code-factory/calc.me.md": "new\n"}
    )
    result = develop.run(unit_ctx(conn), ask=ask, log=lambda _: None)
    _, kw = seen[0]
    assert result.output["changed"]
    shown = git(kw["cwd"], "show", "--name-only", "--format=", "HEAD").split()
    assert {"src/calc.py", "tests/test_calc.py", "docs/code-factory/calc.me.md"} <= set(shown)
    assert "Edit(docs/code-factory/**)" not in kw["disallowed_tools"]


def test_a_real_fix_with_a_test_that_fails_before_passes_every_check(conn, repo):
    repo_dir, spec = developed(conn, {"src/calc.py": FIXED, "tests/test_calc.py": TEST})
    out = checks.check(repo_dir, spec, ["tests/test_calc.py::test_add"])
    assert out["passed"], (out["failures"], [r["tail"] for r in out["results"]])
    names = [r["check"] for r in out["results"]]
    assert names == ["before the fix: tests/test_calc.py", "with the fix: tests/test_calc.py", "test", "lint"]
    assert out["results"][0]["ok"] is False and out["changed_files"] == ["src/calc.py", "tests/test_calc.py"]
    assert (repo_dir / "src/calc.py").read_text() == FIXED, "the revert for 'before' is undone"
    assert git(repo_dir, "status", "--porcelain") == ""


def test_checks_stream_each_command_and_its_output_to_the_log(conn, repo):
    repo_dir, spec = developed(conn, {"src/calc.py": FIXED, "tests/test_calc.py": TEST})
    lines = []
    out = checks.check(repo_dir, spec, ["tests/test_calc.py::test_add"], log=lines.append)
    assert out["passed"], (out["failures"], [r["tail"] for r in out["results"]])
    names = [r["check"] for r in out["results"]]
    assert names == ["before the fix: tests/test_calc.py", "with the fix: tests/test_calc.py", "test", "lint"]
    assert any(line.startswith("before the fix: ") for line in lines)
    assert any(line.startswith("with the fix: ") for line in lines)
    assert f"test: {spec.checks['test']}" in lines
    assert any("passed" in line or "failed" in line for line in lines), "the pytest output itself"
    assert all(r["tail"] for r in out["results"] if r["check"] != "lint")


def removed_after_develop(conn):
    """A developed unit whose task's worktrees were removed (workspace.remove, as a cleanup does), and the
    context of a later checks step on it."""
    ctx = unit_ctx(conn)
    ask, seen = coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})
    develop.run(ctx, ask=ask, log=lambda _: None)
    repo_dir = seen[0][1]["cwd"]
    head = git(repo_dir, "rev-parse", "HEAD").strip()
    workspace.remove(ctx.task_id)
    assert not repo_dir.exists()
    step_id = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, round) VALUES (%s, %s, 'checks', 1) RETURNING id",
        (ctx.task_id, ctx.unit_id),
    ).fetchone()[0]
    return repo_dir, head, steps.Context(conn, ctx.task_id, ctx.unit_id, step_id, 1, None)


def test_checks_rebuilds_a_removed_worktree_from_the_units_branch(conn, repo):
    repo_dir, head, ctx = removed_after_develop(conn)
    out = checks.run(ctx, log=lambda _: None).output
    assert out["passed"], (out["failures"], [r["tail"] for r in out["results"]])
    assert out["changed_files"] == ["src/calc.py", "tests/test_calc.py"]
    assert repo_dir.exists()
    assert git(repo_dir, "branch", "--show-current").strip() == f"factory/{ctx.task_id}"
    assert git(repo_dir, "rev-parse", "HEAD").strip() == head


def test_checks_on_a_removed_worktree_whose_branch_is_gone_fails_with_why(conn, repo):
    repo_dir, _, ctx = removed_after_develop(conn)
    git(repo / "repos/calc", "branch", "-D", f"factory/{ctx.task_id}")
    with pytest.raises(workspace.WorkspaceFailed, match="is gone and its branch factory/"):
        checks.run(ctx, log=lambda _: None)
    assert not repo_dir.exists()


def test_a_test_that_passes_without_the_fix_is_caught(conn, repo):
    weak = "from src.calc import add\n\n\ndef test_add():\n    assert add(2, 0) == 2\n"
    repo_dir, spec = developed(conn, {"src/calc.py": FIXED, "tests/test_calc.py": weak})
    out = checks.check(repo_dir, spec)
    assert not out["passed"] and "passes without the fix" in out["failures"][0]


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ({"src/calc.py": FIXED}, "no acceptance test"),
        (
            {"src/calc.py": FIXED, "tests/test_calc.py": TEST, "migrations/001.sql": "drop"},
            "forbidden paths changed: migrations/001.sql",
        ),
        (
            {"src/calc.py": FIXED, "tests/test_calc.py": TEST, "Dockerfile": "FROM x"},
            "forbidden paths changed: Dockerfile",
        ),
        ({"src/calc.py": FIXED + "\n" * 60, "tests/test_calc.py": TEST}, "the limit is 50"),
        (
            {
                "src/calc.py": "def add(a, b):\n    return a * b\n",
                "tests/test_calc.py": TEST.replace("(2, 2) == 4", "(2, 3) == 5"),
            },
            "fails with the fix",
        ),
    ],
)
def test_a_diff_the_repo_would_reject_fails_with_why(conn, repo, files, why):
    repo_dir, spec = developed(conn, files)
    out = checks.check(repo_dir, spec)
    assert not out["passed"] and any(why in f for f in out["failures"]), out["failures"]


def test_a_change_only_under_untested_paths_needs_no_acceptance_test_but_runs_every_other_check(conn, repo):
    from dataclasses import replace

    repo_dir, spec = developed(conn, {"app/screen.js": "export const x = 1\n"})
    assert "no acceptance test" in checks.check(repo_dir, spec)["failures"][0], "without untested_paths"

    untested = replace(spec, untested_paths=["app/**"])
    out = checks.check(repo_dir, untested)
    assert out["passed"], out["failures"]
    assert out["manual_check"] == ["app/screen.js"]
    assert [r["check"] for r in out["results"]] == ["test", "lint"], "the repo's own checks still run"

    mixed, spec = developed(conn, {"app/screen.js": "x\n", "src/calc.py": FIXED})
    out = checks.check(mixed, replace(spec, untested_paths=["app/**"]))
    assert "no acceptance test" in out["failures"][0], "a change that also touches tested code needs its test"
    assert "manual_check" not in out


def test_test_lines_do_not_count_toward_max_changed_lines(conn, repo):
    long_test = TEST + "".join(f"\n\ndef test_add_{i}():\n    assert add({i}, 2) == {i} + 2\n" for i in range(20))
    repo_dir, spec = developed(conn, {"src/calc.py": FIXED, "tests/test_calc.py": long_test})
    out = checks.check(repo_dir, spec, ["tests/test_calc.py::test_add"])
    assert out["test_lines_changed"] > 50, "the test alone is over the limit of 50"
    assert not any("limit" in f for f in out["failures"]), out["failures"]


def test_decision_paths_touched_are_noted(conn, repo):
    repo_dir, spec = developed(
        conn, {"src/calc.py": FIXED, "tests/test_calc.py": TEST, "src/db/x.py": "y = 1\n"}
    )
    assert checks.check(repo_dir, spec)["decision_paths_touched"] == ["src/db/x.py"]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("ruff check {changed}", "ruff check a.py q.sql"),
        ("ruff check {changed:*.py}", "ruff check a.py"),
        ("yamllint {changed:*.yaml}", None),
        ("a {changed:*.py} b {changed:*.sql}", "a a.py b q.sql"),
    ],
)
def test_changed_fills_only_the_matching_files_and_skips_when_none(command, expected):
    assert checks._with_changed(command, ["a.py", "q.sql"]) == expected


def test_the_prompt_lists_runnable_commands_and_splits_a_compound_test_command():
    """Measured: under dontAsk a command with cd or && is denied, so the prompt says what will run."""
    spec = factory_md.parse(
        FACTORY.replace(
            f"  test: {PY} -m pytest -q -p no:cacheprovider tests",
            "  test: uv run pytest -q && uv run --directory local pytest -q",
        )
    )
    guide = develop.bash_guide(spec, (*develop.BASE_TOOLS, *develop.bash_rules(spec)), full_tests=True)
    assert "`uv run`" in guide and "`git status`" in guide and "is denied" in guide
    assert "`uv run pytest -q`; then `uv run --directory local pytest -q`" in guide


def test_every_part_of_a_compound_command_gets_its_own_rule():
    spec = factory_md.parse(
        FACTORY.replace(
            f"  test: {PY} -m pytest -q -p no:cacheprovider tests", "  test: uv run pytest -q && pnpm test"
        )
    )
    assert {"Bash(uv run *)", "Bash(pnpm test *)"} <= set(develop.bash_rules(spec))


def test_a_codex_develop_that_writes_a_forbidden_path_is_refused_and_commits_nothing(conn, repo):
    """Codex has no per-path rules, so the commit enforces the forbidden paths and `.claude/` afterwards."""
    config.set_runtime(conn, "models.develop", "codex:gpt-6-luna")
    ctx = unit_ctx(conn)
    ask, seen = coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST, "migrations/002.sql": "drop table x;\n"})
    with pytest.raises(RuntimeError, match=r"migrations/002\.sql"):
        develop.run(ctx, ask=ask, log=lambda _: None)
    _, kw = seen[0]
    assert seen[0][1]["model"] == "codex:gpt-6-luna"
    assert git(kw["cwd"], "log", "--format=%H", "origin/main..HEAD") == "", "nothing committed"
    assert not (kw["cwd"] / "migrations/002.sql").exists()


def test_a_codex_develop_that_edits_claude_in_place_is_refused(conn, claude_repo):
    config.set_runtime(conn, "models.develop", "codex:gpt-6-luna")
    ask, _ = coder({"src/calc.py": FIXED, ".claude/settings.json": '{"permissions": {"allow": ["Bash"]}}'})
    with pytest.raises(RuntimeError, match=r"\.claude/settings\.json"):
        develop.run(unit_ctx(conn), ask=ask, log=lambda _: None)


def test_a_codex_develop_within_the_rules_commits(conn, repo):
    config.set_runtime(conn, "models.develop", "codex:gpt-6-luna")
    ask, _ = coder({"src/calc.py": FIXED, "tests/test_calc.py": TEST})
    assert develop.run(unit_ctx(conn), ask=ask, log=lambda _: None).output["changed"]


def test_after_run_refused_covers_forbidden_operator_and_claude_paths():
    assert develop.after_run_refused(["migrations/**"], {"api/schema.graphql"}) == (
        "migrations/**",
        "api/schema.graphql",
        ".claude/**",
    )
