"""learn: each developer's own docs/code-factory/NAME.DEV.md, written from what their Claude knows or from
what they told the factory on tasks, goes out as a draft docs PR, and every developer's file reaches the
plan, develop and review runs."""

import json
import re

import pytest
from conftest import git, make_repo
from test_develop_checks import FACTORY, repo  # noqa: F401  (a fixture)
from test_pr import FakeGh

from cfl import instructions, learn, ops, steps
from cfl.claude import Answer

PR = "https://github.com/acme/calc/pull/{}"


def proposer(facts, skipped=()):
    """A fake learn model: returns these facts, and keeps what it was asked."""
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        out = {"facts": list(facts), "skipped": list(skipped)}
        return Answer(out, "", "claude-sonnet-5-5", 0.2, 900, 40)

    return ask, seen


def quoted(prompt, tag):
    """What a prompt quotes inside <tag>, as data."""
    return json.loads(re.search(rf"<{tag}>\n(.*?)\n</{tag}>", prompt, re.DOTALL).group(1))


def test_every_developers_learned_file_reaches_the_run(tmp_path):
    folder = tmp_path / "api/docs/code-factory"
    folder.mkdir(parents=True)
    (tmp_path / "api/CLAUDE.md").write_text("root guide")
    (folder / "api.shir.md").write_text("- tokens expire after an hour")
    (folder / "api.sagy.md").write_text("- never edit migrations by hand")
    (folder / "api.md").write_text("the index of every developer's file")

    text, sources = instructions.resolve("plan", {"acme/api": tmp_path / "api"})

    assert "tokens expire after an hour" in text and "never edit migrations by hand" in text
    assert "## What shir learned in acme/api (docs/code-factory/api.shir.md)" in text
    assert "acme/api:docs/code-factory/api.shir.md" in sources
    assert "acme/api:docs/code-factory/api.sagy.md" in sources
    assert "the index of every developer's file" not in text
    assert "acme/api:docs/code-factory/api.md" not in sources


def test_knowledge_reads_the_developers_memory_and_untracked_root_claude_md(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    checkout = make_repo(tmp_path, "calc", {"README.md": "calc\n"})
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(checkout.resolve()))
    memory = tmp_path / "claude/projects" / slug / "memory"
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("- the nightly job is idempotent")
    (checkout / "CLAUDE.md").write_text("never run the migration by hand" + "x" * 30000)
    (checkout / "CLAUDE.local.md").write_text("calc uses uv")

    found = {s["source"]: s["text"] for s in learn.knowledge_sources(checkout)}

    assert found["memory/MEMORY.md"] == "- the nightly job is idempotent"
    assert (
        found["CLAUDE.md"].startswith("never run the migration by hand") and len(found["CLAUDE.md"]) == 20000
    )
    assert found["CLAUDE.local.md"] == "calc uses uv"

    other = make_repo(tmp_path, "tracked", {"CLAUDE.md": "shared guide\n"})
    assert [s["source"] for s in learn.knowledge_sources(other)] == [], (
        "a tracked CLAUDE.md is the repo's, not personal"
    )


def test_the_developer_is_the_setting_or_the_local_part_of_the_git_email(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\temail = Dana.Lee+cf@acme.dev\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    assert learn.developer(None) == "dana-lee-cf"

    gitconfig.write_text("[user]\n\temail = 10619123+DanaDev@users.noreply.github.com\n")
    assert learn.developer(None) == "danadev", "a GitHub noreply address gives the login, not the id"

    gitconfig.write_text("")
    with pytest.raises(learn.Refused, match=r"learn\.developer"):
        learn.developer(None)


def test_a_repo_is_named_by_owner_and_name_by_name_or_by_its_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    checkout = make_repo(tmp_path, "calc", {"README.md": "calc\n"})
    for text in ("acme/calc", "calc", str(checkout)):
        assert learn.repo_arg(text) == "acme/calc"
    with pytest.raises(learn.Refused, match="unknown"):
        learn.repo_arg("acme/nope")


def test_personal_facts_are_dropped_and_the_index_lists_every_developer(tmp_path):
    ask, _ = proposer([
        {"text": "Mail dev@acme.dev when the nightly job fails", "section": "Ops", "from": ["CLAUDE.md"]},
        {"text": "Notes are in /Users/x/notes/calc.md", "section": "Ops", "from": ["CLAUDE.md"]},
        {"text": "The nightly job is idempotent:  rerun it", "section": "Ops", "from": ["CLAUDE.md"]},
    ])
    facts, skipped = learn.propose(None, "acme/calc", "knowledge", [{"id": "CLAUDE.md", "text": "x"}], {}, ask)
    assert [f["text"] for f in facts] == ["The nightly job is idempotent: rerun it"]
    assert [s["why"] for s in skipped] == ["personal", "personal"]

    folder = tmp_path / "docs/code-factory"
    folder.mkdir(parents=True)
    (folder / "calc.shir.md").write_text("# shir\n\n## Ops\n\n- shir's fact\n")

    learn.write_files(tmp_path, "calc", "dana", facts)
    mine = (folder / "calc.dana.md").read_text()
    assert "dana" in mine and "cfl learn" in mine and "(calc.md)" in mine
    assert "## Ops\n\n- The nightly job is idempotent: rerun it\n" in mine
    assert (folder / "calc.shir.md").read_text() == "# shir\n\n## Ops\n\n- shir's fact\n"
    links = [line for line in (folder / "calc.md").read_text().splitlines() if line.startswith("- [")]
    assert links == ["- [calc.dana.md](calc.dana.md)", "- [calc.shir.md](calc.shir.md)"]

    again = [{**facts[0], "text": "THE nightly job is  idempotent: rerun it"}]
    assert learn.write_files(tmp_path, "calc", "dana", again) == []
    assert (folder / "calc.dana.md").read_text() == mine, "the same fact is not written twice"


@pytest.mark.pg
def test_knowledge_opens_one_draft_docs_pr_and_runs_once(conn, repo):  # noqa: F811
    ops.set_config(conn, "learn.developer", "dana")
    memory = learn.memory_dir(repo / "repos/calc")
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("- SECRET NOTE: the nightly job is idempotent")
    ask, seen = proposer([
        {"text": "The nightly job is idempotent", "section": "Gotchas", "from": ["memory/MEMORY.md"]}
    ])
    fake = FakeGh()

    done = learn.knowledge(conn, "acme/calc", ask=ask, gh=fake, log=lambda _: None)

    assert done.pr_url == "https://github.com/acme/calc/pull/12"
    origin = repo / "origins/acme/calc.git"
    (branch,) = git(
        origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/factory/learn-dana-*"
    ).split()
    files = git(origin, "ls-tree", "-r", "--name-only", branch).split()
    assert "docs/code-factory/calc.dana.md" in files and "docs/code-factory/calc.md" in files
    create = next(c for c in fake.calls if c[:2] == ["pr", "create"])
    assert "--draft" in create and create[create.index("--head") + 1] == branch
    assert create[create.index("--title") + 1] == "docs(code-factory): what dana's Claude knows about calc"
    body = create[create.index("--body") + 1]
    assert "memory/MEMORY.md" in body and "SECRET NOTE" not in body
    prompt, kw = seen[0]
    assert kw["minimal"] and kw["model"] == "sonnet" and kw["effort"] == "medium"
    assert "SECRET NOTE" in json.dumps(quoted(prompt, "items"))
    (data,) = conn.execute("SELECT data FROM events WHERE kind = 'learn_knowledge'").fetchone()
    assert data["repo"] == "acme/calc" and data["developer"] == "dana" and data["facts"] == 1
    assert data["pr_url"] == done.pr_url

    with pytest.raises(learn.Refused, match="already"):
        learn.knowledge(conn, "acme/calc", ask=ask, gh=fake, log=lambda _: None)
    assert sum(c[:2] == ["pr", "create"] for c in fake.calls) == 1 and len(seen) == 1


@pytest.mark.pg
def test_a_knowledge_dry_run_prints_facts_and_writes_nothing(conn, repo):  # noqa: F811
    ops.set_config(conn, "learn.developer", "dana")
    memory = learn.memory_dir(repo / "repos/calc")
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("- the nightly job is idempotent")
    ask, _ = proposer([
        {"text": "The nightly job is idempotent", "section": "Gotchas", "from": ["memory/MEMORY.md"]}
    ])
    fake, shown = FakeGh(), []

    learn.knowledge(conn, "acme/calc", dry_run=True, ask=ask, gh=fake, log=shown.append)

    assert any("The nightly job is idempotent" in line for line in shown) and fake.calls == []
    assert git(repo / "origins/acme/calc.git", "for-each-ref", "refs/heads/factory/").strip() == ""
    assert conn.execute("SELECT count(*) FROM events WHERE kind = 'learn_knowledge'").fetchone() == (0,)


# What people told the factory on tasks ---------------------------------------------------------------


@pytest.fixture
def rules_repo(tmp_path, monkeypatch):
    """calc, onboarded."""
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    make_repo(tmp_path, "calc", {"docs/code-factory/FACTORY.md": FACTORY})
    return tmp_path


def a_task(conn, task_id, state, pr=None):
    """A task in this state with a unit in calc (and that PR); the unit's id."""
    conn.execute(
        "INSERT INTO tasks (id, title, source, state, repos) VALUES (%s, 'x', 'text', %s, '{acme/calc}')",
        (task_id, state),
    )
    return conn.execute(
        "INSERT INTO units (task_id, repo, pr_url) VALUES (%s, 'acme/calc', %s) RETURNING id",
        (task_id, PR.format(pr) if pr else None),
    ).fetchone()[0]


def decided(conn, task_id, kind, answer, *, unit=None, question="q", would_have=None, output=None):
    """An answered decision, with the step it was asked on; its id."""
    step = conn.execute(
        "INSERT INTO steps (task_id, unit_id, step, state, output) VALUES (%s, %s, 'x', 'finished', %s) RETURNING id",
        (task_id, unit, json.dumps(output or {})),
    ).fetchone()[0]
    return conn.execute(
        "INSERT INTO decisions (task_id, unit_id, step_id, kind, question, answer, answered_by, answered_at,"
        " would_have) VALUES (%s, %s, %s, %s, %s, %s, 'dev', now(), %s) RETURNING id",
        (task_id, unit, step, kind, question, answer, json.dumps(would_have) if would_have else None),
    ).fetchone()[0]


def creates(fake):
    return [c for c in fake.calls if c[:2] == ["pr", "create"]]


def lessons(conn):
    return conn.execute("SELECT task_id, decision_ids, state, pr_url FROM lessons ORDER BY task_id").fetchall()


@pytest.mark.pg
def test_tasks_learns_from_human_inputs_only_and_records_lessons(conn, rules_repo):
    ops.set_config(conn, "learn.developer", "dana")
    a_task(conn, "t-done", "done", pr=5)
    failed = a_task(conn, "t-failed", "failed")
    a_task(conn, "t-stopped", "stopped", pr=6)
    a_task(conn, "t-closed", "closed")
    a_task(conn, "t-run", "running")
    edit = decided(conn, "t-done", "plan_approval", "also reject negative amounts")
    decided(conn, "t-done", "plan_approval", "approve")
    decided(conn, "t-done", "post_review", "post")
    decided(conn, "t-done", "pr_human_review", "needs a person: it moves money")
    question = decided(conn, "t-failed", "question", "yes, cents", question="Round to cents?")
    findings = [{"severity": "should-fix", "file": "src/calc.py", "line": 3, "text": "rounds twice"}]
    dispute = decided(conn, "t-failed", "review_dispute", "ship", unit=failed, output={"findings": findings})
    helper = decided(conn, "t-closed", "question", "use the shared helper", question="Which helper?")
    decided(conn, "t-run", "plan_approval", "use decimals")
    ask, seen = proposer(
        [
            {"text": "Amounts below zero are rejected", "section": "Rules", "from": [f"d{edit}"]},
            {
                "text": "Round to cents once, at the end",
                "section": "Gotchas",
                "from": [f"d{question}", f"d{dispute}", f"d{helper}"],
            },
        ],
    )
    fake = FakeGh()

    reports = learn.tasks(conn, ask=ask, gh=fake, log=lambda _: None)

    (prompt, kw), = seen
    items = quoted(prompt, "items")
    assert sorted(i["id"] for i in items) == sorted(f"d{i}" for i in (edit, question, dispute, helper))
    by_id = {i["id"]: i for i in items}
    assert by_id[f"d{dispute}"]["findings"]
    assert "moves money" not in prompt and "use decimals" not in prompt
    assert kw["minimal"] and kw["model"] == "sonnet"
    url = PR.format(12)
    assert reports == [
        {"repo": "acme/calc", "pr_url": url, "facts": 2, "skipped_reason": None}
    ]
    origin = rules_repo / "origins/acme/calc.git"
    (branch,) = git(
        origin, "for-each-ref", "--format=%(refname:short)", "refs/heads/factory/learn-dana-*"
    ).split()
    mine = git(origin, "show", f"{branch}:docs/code-factory/calc.dana.md")
    assert "## Rules\n\n- Amounts below zero are rejected\n" in mine and "- Round to cents once" in mine
    assert "(calc.dana.md)" in git(origin, "show", f"{branch}:docs/code-factory/calc.md")
    (create,) = creates(fake)
    assert "--draft" in create and create[create.index("--head") + 1] == branch
    assert create[create.index("--title") + 1] == "docs(code-factory): what dana's tasks taught the factory about calc"
    body = create[create.index("--body") + 1]
    assert "t-done" in body and f"d{edit}" in body and "t-run" not in body
    assert lessons(conn) == [
        ("t-closed", [helper], "pr_open", url),
        ("t-done", [edit], "pr_open", url),
        ("t-failed", [question, dispute], "pr_open", url),
    ]

    assert learn.tasks(conn, ask=ask, gh=fake, log=lambda _: None) == []
    assert len(seen) == 1 and len(creates(fake)) == 1, "no input is learned twice"


@pytest.mark.pg
def test_the_learn_step_records_nothing_when_no_person_stepped_in(conn, rules_repo):
    unit = a_task(conn, "t-1", "running", pr=5)
    decided(conn, "t-1", "plan_approval", "approve")
    decided(conn, "t-1", "pr_human_review", "approved", unit=unit)
    step = conn.execute("INSERT INTO steps (task_id, step) VALUES ('t-1', 'learn') RETURNING id").fetchone()[0]
    ctx = steps.Context(conn, "t-1", None, step, 1, None)

    result = steps.HANDLERS["learn"](ctx)

    assert result.output == {"nothing": True, "repos": []}
    ask, seen = proposer([])
    fake = FakeGh()
    assert learn.run(ctx, ask=ask, gh=fake, log=lambda _: None).output["nothing"] is True
    assert seen == [] and fake.calls == [] and lessons(conn) == []


@pytest.mark.pg
def test_the_learn_step_learns_its_own_task_in_its_own_branch(conn, rules_repo):
    a_task(conn, "t-1", "running")
    edit = decided(conn, "t-1", "plan_approval", "also reject negative amounts")
    step = conn.execute("INSERT INTO steps (task_id, step) VALUES ('t-1', 'learn') RETURNING id").fetchone()[0]
    ctx = steps.Context(conn, "t-1", None, step, 1, None)
    ask, _ = proposer([{"text": "Amounts below zero are rejected", "section": "Rules", "from": [f"d{edit}"]}])
    ops.set_config(conn, "learn.developer", "dana")

    result = learn.run(ctx, ask=ask, gh=FakeGh(), log=lambda _: None)

    (report,) = result.output["repos"]
    assert report["pr_url"] == PR.format(12) and result.output["skipped"] == []
    assert result.model == "claude-sonnet-5-5" and result.cost_usd == pytest.approx(0.2) and result.tokens_in == 900
    refs = git(rules_repo / "origins/acme/calc.git", "for-each-ref", "--format=%(refname:short)", "refs/heads/factory/")
    assert refs.split() == ["factory/learn-t-1"]
    assert lessons(conn) == [("t-1", [edit], "pr_open", PR.format(12))]


@pytest.mark.pg
def test_a_repo_that_cant_take_a_docs_pr_is_skipped_with_the_reason(conn, rules_repo):
    ops.set_config(conn, "learn.developer", "dana")
    ops.set_config(conn, "repos.allow", ["acme/other"])
    a_task(conn, "t-1", "done")
    edit = decided(conn, "t-1", "plan_approval", "also reject negative amounts")
    ask, seen = proposer([{"text": "Amounts below zero are rejected", "section": "Rules", "from": [f"d{edit}"]}])
    fake = FakeGh()

    (report,) = learn.tasks(conn, ask=ask, gh=fake, log=lambda _: None)

    assert report["repo"] == "acme/calc" and "repos.allow" in report["skipped_reason"]
    assert report["pr_url"] is None and seen == [] and creates(fake) == []
    assert lessons(conn) == [], "a skipped repo is retried by a later run"

    ops.set_config(conn, "repos.allow", ["acme/calc"])
    (later,) = learn.tasks(conn, ask=ask, gh=fake, log=lambda _: None)
    assert later["pr_url"] == PR.format(12) and later["skipped_reason"] is None
    assert lessons(conn) == [("t-1", [edit], "pr_open", PR.format(12))]


def two_repo_task(conn, rules_repo):
    """t-1 with a unit in calc and one in shop, and a plan edit (a task-level decision, so for both); its id."""
    make_repo(rules_repo, "shop", {"docs/code-factory/FACTORY.md": FACTORY})
    ops.set_config(conn, "learn.developer", "dana")
    conn.execute(
        "INSERT INTO tasks (id, title, source, state, repos) VALUES ('t-1', 'x', 'text', 'done', '{acme/calc,acme/shop}')"
    )
    for name in ("calc", "shop"):
        conn.execute("INSERT INTO units (task_id, repo) VALUES ('t-1', %s)", (f"acme/{name}",))
    return decided(conn, "t-1", "plan_approval", "also reject negative amounts")


def lesson_repos(conn):
    return conn.execute("SELECT repo, decision_ids, state FROM lessons ORDER BY repo").fetchall()


@pytest.mark.pg
def test_a_skipped_repo_still_learns_an_input_another_repo_already_learned(conn, rules_repo):
    edit = two_repo_task(conn, rules_repo)
    ops.set_config(conn, "repos.allow", ["acme/calc"])
    ask, seen = proposer([{"text": "Amounts below zero are rejected", "section": "Rules", "from": [f"d{edit}"]}])
    fake = FakeGh()

    first = learn.tasks(conn, ask=ask, gh=fake, log=lambda _: None)

    assert [(r["repo"], bool(r["pr_url"]), "repos.allow" in (r["skipped_reason"] or "")) for r in first] == [
        ("acme/calc", True, False),
        ("acme/shop", False, True),
    ]
    assert lesson_repos(conn) == [("acme/calc", [edit], "pr_open")], "only calc's row: shop retries"

    ops.set_config(conn, "repos.allow", ["acme/calc", "acme/shop"])
    (later,) = learn.tasks(conn, ask=ask, gh=fake, log=lambda _: None)

    assert later["repo"] == "acme/shop" and later["pr_url"] and later["skipped_reason"] is None
    assert len(seen) == 2 and len(creates(fake)) == 2
    assert lesson_repos(conn) == [("acme/calc", [edit], "pr_open"), ("acme/shop", [edit], "pr_open")]
    assert learn.tasks(conn, ask=ask, gh=fake, log=lambda _: None) == [], "now every repo has learned it"


@pytest.mark.pg
def test_learning_one_repo_with_repo_leaves_the_others_inputs_for_later(conn, rules_repo):
    edit = two_repo_task(conn, rules_repo)
    ask, seen = proposer([{"text": "Amounts below zero are rejected", "section": "Rules", "from": [f"d{edit}"]}])
    fake = FakeGh()

    (only,) = learn.tasks(conn, repo="acme/calc", ask=ask, gh=fake, log=lambda _: None)

    assert only["repo"] == "acme/calc" and only["pr_url"]
    (later,) = learn.tasks(conn, repo="acme/shop", ask=ask, gh=fake, log=lambda _: None)
    assert later["repo"] == "acme/shop" and later["pr_url"] and len(seen) == 2
    assert lesson_repos(conn) == [("acme/calc", [edit], "pr_open"), ("acme/shop", [edit], "pr_open")]


@pytest.mark.pg
def test_a_tasks_dry_run_prints_facts_and_writes_nothing(conn, rules_repo):
    ops.set_config(conn, "learn.developer", "dana")
    a_task(conn, "t-1", "done")
    edit = decided(conn, "t-1", "plan_approval", "also reject negative amounts")
    ask, _ = proposer([{"text": "Amounts below zero are rejected", "section": "Rules", "from": [f"d{edit}"]}])
    fake, shown = FakeGh(), []

    learn.tasks(conn, dry_run=True, ask=ask, gh=fake, log=shown.append)

    assert any("Amounts below zero are rejected" in line for line in shown) and creates(fake) == []
    assert git(rules_repo / "origins/acme/calc.git", "for-each-ref", "refs/heads/factory/").strip() == ""
    assert lessons(conn) == []


