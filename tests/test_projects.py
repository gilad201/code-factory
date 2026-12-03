"""Several projects in one factory: [projects.<id>] tables beside the old [project]/[repos] pair. Each repo
belongs to one project, a task to its repos' project, and classify, plan and the guide are scoped to it."""

import subprocess

import pytest

from cfl import classify, config, doctor, onboard, ops, paths, projects, steps, store
from cfl.claude import Answer


def checkouts(root, *names, owner="acme"):
    for name in names:
        subprocess.run(["git", "init", "-q", str(root / name)], check=True)
        subprocess.run(["git", "-C", str(root / name), "remote", "add", "origin", f"git@github.com:{owner}/{name}.git"], check=True)
    return root


def settings(text: str) -> None:
    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text(text)


@pytest.fixture
def two(tmp_path, monkeypatch):
    """The old pair (Acme: api and web) and a [projects.demo] table (me/splitbill), each with its own guide."""
    monkeypatch.delenv("CFL_REPOS_ROOT")
    acme = checkouts(tmp_path / "acme", "api", "web")
    demo = checkouts(tmp_path / "demo", "splitbill", owner="me")
    (acme / "CLAUDE.md").write_text("api owns billing")
    (demo / "CLAUDE.md").write_text("splitbill is a CLI")
    settings(
        f'[project]\nname = "Acme"\nabout = "billing"\n[repos]\nroot = "{acme}"\nallow = []\n\n'
        f'[projects.demo]\nname = "factory-demo"\nabout = "a CLI to try the factory on"\nroot = "{demo}"\nallow = ["me/splitbill"]\n'
    )
    return tmp_path


def test_a_file_from_before_projects_is_one_project():
    settings('[project]\nname = "Acme Corp"\n[repos]\nroot = "/tmp"\n')
    (only,) = projects.all_projects().values()
    assert (only.id, only.name) == ("acme-corp", "Acme Corp")


def test_projects_tables_alone_have_no_phantom_default(tmp_path, monkeypatch):
    monkeypatch.delenv("CFL_REPOS_ROOT")
    settings(f'[projects.demo]\nroot = "{checkouts(tmp_path, "splitbill", owner="me")}"\n')
    assert list(projects.all_projects()) == ["demo"]
    assert list(paths.known_repos()) == ["me/splitbill"]


def test_each_repo_belongs_to_its_project_and_known_repos_is_the_union(two):
    assert set(paths.known_repos()) == {"acme/api", "acme/web", "me/splitbill"}
    assert set(projects.known_repos("demo")) == {"me/splitbill"}
    assert projects.of_repo("me/splitbill").id == "demo" and projects.of_repo("acme/web").id == "acme"
    assert projects.of_repo("other/x") is None
    assert paths.project_guide("me/splitbill").read_text() == "splitbill is a CLI"
    assert paths.project_guide("acme/api").read_text() == "api owns billing"
    assert projects.allows("me/splitbill") and projects.allows("acme/api") and not projects.allows("other/x")
    assert projects.watched() == ["acme/api", "acme/web", "me/splitbill"]


@pytest.mark.parametrize(
    ("table", "why"),
    [
        ('[projects.Demo]\nroot = "/tmp"\n', "short lowercase word"),
        ("[projects.demo]\nname = \"x\"\n", "needs the folder"),
        ('[projects.demo]\nroot = "/tmp"\nallow = ["splitbill"]\n', "owner/name"),
        ('[projects.demo]\nroot = "/tmp"\nrepos = []\n', "expected the keys"),
        ('[projects.demo]\nroot = "/tmp"\nallow = "me/x"\n', "expected list"),
    ],
)
def test_a_bad_project_table_is_refused(table, why):
    settings(table)
    with pytest.raises(config.Invalid, match=why):
        config.load_file()


def test_projects_are_file_only():
    with pytest.raises(config.Invalid, match=r"config\.toml only"):
        config.set_runtime(None, "projects.demo.root", "/tmp")


def test_a_repo_in_two_projects_is_a_problem_doctor_names(two):
    demo = two / "demo"
    settings(config.file_path().read_text() + f'\n[projects.again]\nroot = "{demo}"\n')
    assert projects.validate() == ["me/splitbill is in both again and demo"]
    check = {c.name: c for c in doctor.machine(lambda c: subprocess.CompletedProcess(c, 0, "v", ""), two, repos={})}["projects"]
    assert not check.ok and "in both" in check.detail


def test_doctor_lists_the_projects(two):
    check = {c.name: c for c in doctor.machine(lambda c: subprocess.CompletedProcess(c, 0, "v", ""), two, repos={})}["projects"]
    assert check.ok and "acme (2 repos" in check.detail and "demo (1 repos" in check.detail


# A task and its project ---------------------------------------------------------------------------------


def model_says(**out):
    seen = []

    def ask(prompt, **kw):
        seen.append((prompt, kw))
        return Answer(out, "", "claude-haiku-5-5", 0.0004, 1200, 200)

    return ask, seen


def classify_it(conn, task_id, ask):
    step = conn.execute("INSERT INTO steps (task_id, step) VALUES (%s, 'classify') RETURNING id", (task_id,)).fetchone()[0]
    return classify.run(steps.Context(conn, task_id, None, step, 1, None), ask=ask)


def test_a_task_given_a_project_is_classified_among_its_repos_only(conn, two):
    ask, seen = model_says(kind="bug", repos=["me/splitbill"], needs_plan=False, reason="r")
    task_id = ops.add_tasks(conn, [{"text": "the split loses a cent", "project": "demo"}])["added"][0]["id"]
    classify_it(conn, task_id, ask)
    prompt, kw = seen[0]
    assert kw["schema"]["properties"]["repos"]["items"]["enum"] == ["me/splitbill"]
    assert "factory-demo — a CLI to try the factory on" in prompt and "splitbill is a CLI" in prompt
    assert "acme/api" not in prompt and "api owns billing" not in prompt


def test_without_a_project_classify_sees_every_project_and_the_repos_it_picks_decide(conn, two):
    ask, seen = model_says(kind="feature", repos=["acme/web"], needs_plan=True, reason="r")
    task_id = store.add_task(conn, "add a dark mode")
    classify_it(conn, task_id, ask)
    prompt, _ = seen[0]
    assert "- acme: Acme — billing" in prompt and "- demo: factory-demo" in prompt
    assert "acme/web (project acme)" in prompt and "me/splitbill (project demo)" in prompt
    assert conn.execute("SELECT project FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("acme",)


def test_an_unknown_project_is_refused(conn, two):
    with pytest.raises(ops.Refused, match="no project 'nope'"):
        ops.add_tasks(conn, [{"text": "x", "project": "nope"}])


def test_a_github_issue_task_gets_its_repos_project(conn, two):
    task_id = store.add_github_task(conn, "me/splitbill#3", "x", "x", repo="me/splitbill", kind="bug", claim="cf-me")
    assert conn.execute("SELECT project FROM tasks WHERE id = %s", (task_id,)).fetchone() == ("demo",)
    assert projects.of_task(conn, task_id).id == "demo"


# cfl onboard --project ----------------------------------------------------------------------------------


def test_onboard_project_writes_its_table_and_keeps_the_rest(tmp_path, monkeypatch):
    monkeypatch.delenv("CFL_REPOS_ROOT")
    acme = checkouts(tmp_path / "acme", "api")
    demo = checkouts(tmp_path / "demo", "splitbill", owner="me")
    settings(f'[project]\nname = "Acme"\n[repos]\nroot = "{acme}"\nallow = ["acme/api"]\n\n[gates]\nplan_approval = true\n')
    lines = []
    assert onboard.run(str(demo), "factory-demo", "a demo", ["me/splitbill"], False, False, out=lines.append, project="demo") == 0
    text = config.file_path().read_text()
    assert '[project]\nname = "Acme"' in text and "[gates]" in text, "the other tables stay"
    assert '[projects.demo]\nname = "factory-demo"' in text and 'allow = ["me/splitbill"]' in text
    assert set(projects.all_projects()) == {"acme", "demo"}
    assert lines[-2].endswith(f"wrote [projects.demo] to {config.file_path()}")
    with pytest.raises(onboard.Refused, match="short lowercase word"):
        onboard.run(str(demo), "x", "x", None, False, True, out=lines.append, project="Demo!")



def test_the_task_list_filters_by_project_and_counts_within_it(conn, two):
    for title, project in (("a", "acme"), ("b", "demo"), ("c", "demo")):
        store.add_task(conn, title, project=project, state="done")
    every = ops.tasks(conn, among=("done",))
    demo = ops.tasks(conn, among=("done",), project="demo")
    assert every["total"] == 3 and every["projects"] == ["acme", "demo"]
    assert demo["total"] == 2 and demo["counts"] == {"done": 2} and {t["project"] for t in demo["tasks"]} == {"demo"}


# A project's own settings -------------------------------------------------------------------------------

DEMO_SETTINGS = '\n[projects.demo.models]\ndevelop = "codex:gpt-6-luna"\n[projects.demo.effort]\nreview = "max"\n[projects.demo.gates]\nplan_approval = false\n[projects.demo.limits]\ncycles = 4\n[projects.demo.limits.run_cost_usd]\ndevelop = 2.5\n'


def test_a_projects_own_settings_win_for_its_tasks_only(conn, two):
    settings(config.file_path().read_text() + DEMO_SETTINGS)
    demo = store.add_task(conn, "x", project="demo")
    acme = store.add_task(conn, "y", project="acme")
    assert config.model_for(conn, demo, "develop") == "codex:gpt-6-luna"
    assert config.model_for(conn, acme, "develop") == "sonnet"
    assert config.for_task("effort.review", conn, demo) == "max" and config.for_task("effort.review", conn, acme) == "high"
    assert config.for_task("limits.run_cost_usd.develop", conn, demo) == pytest.approx(2.5)
    assert config.for_task("limits.run_cost_usd.develop", conn, acme) is None
    assert store.settings(conn, demo).gates_off == {"plan_approval"} and store.settings(conn, demo).cycles == 4
    assert store.settings(conn, acme).gates_off == frozenset() and store.settings(conn, acme).cycles == 2


def test_the_task_wins_over_its_project_and_the_project_over_runtime_settings(conn, two):
    settings(config.file_path().read_text() + DEMO_SETTINGS)
    config.set_runtime(conn, "models.develop", "opus")
    demo = store.add_task(conn, "x", project="demo", models='{"develop": "haiku"}')
    assert config.model_for(conn, demo, "develop") == "haiku"
    conn.execute("UPDATE tasks SET models = '{}' WHERE id = %s", (demo,))
    assert config.model_for(conn, demo, "develop") == "codex:gpt-6-luna"
    assert config.model_for(conn, store.add_task(conn, "y", project="acme"), "develop") == "opus"


@pytest.mark.parametrize(
    ("table", "why"),
    [
        ("[projects.demo.models]\ndevelop = \"gemini:pro\"\n", "projects.demo.models.develop: unknown agent backend"),
        ("[projects.demo.models]\nlinear = \"codex:gpt-6-luna\"\n", "claude.ai connectors"),
        ("[projects.demo.effort]\nplan = \"huge\"\n", "projects.demo.effort.plan"),
        ("[projects.demo.gates]\nplan_approval = \"no\"\n", "expected bool"),
        ("[projects.demo.gates]\nmerge = true\n", "unknown setting"),
        ("[projects.demo.limits]\ncycles = 0\n", "above 0"),
    ],
)
def test_a_projects_settings_are_checked_like_the_global_ones(table, why):
    settings(f'[projects.demo]\nroot = "/tmp"\n{table}')
    with pytest.raises(config.Invalid, match=why):
        config.load_file()
