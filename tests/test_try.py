"""`cfl try`: its menu; option 1, a private repo of your own from the bundled splitbill, onboarded as
[projects.try] and handed its bug; option 2, your task on a repo of yours. GitHub is faked here (gh); git is
real, against local bare origins."""

import subprocess

import pytest
from conftest import make_repo

from cfl import config, factory_md, projects, try_it


class FakeGh:
    """gh against a folder of bare repos: `api user`, `repo view`, `repo clone` and `repo create --push`."""

    def __init__(self, origins, owner="me", signed_in=True):
        self.origins, self.owner, self.signed_in, self.calls = origins, owner, signed_in, []

    def origin(self, full):
        return self.origins / f"{full}.git"

    def __call__(self, argv, cwd=None, **kw):
        if argv[0] != "gh":
            return subprocess.run(argv, cwd=cwd, **kw)  # noqa: PLW1510 (kw has check)
        self.calls.append(argv[1:3])
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")
        match argv[1:3]:
            case ["api", "user"]:
                return ok(f"{self.owner}\n") if self.signed_in else subprocess.CompletedProcess(argv, 1, "", "no")
            case ["repo", "view"]:
                return ok() if self.origin(argv[3]).is_dir() else subprocess.CompletedProcess(argv, 1, "", "nope")
            case ["repo", "clone"]:
                return subprocess.run(["git", "clone", "-q", str(self.origin(argv[3])), argv[4]], **kw)  # noqa: PLW1510
            case ["repo", "create"]:
                assert "--private" in argv and "--push" in argv
                origin, source = self.origin(argv[3]), argv[argv.index("--source") + 1]
                origin.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
                subprocess.run(["git", "-C", source, "remote", "add", "origin", str(origin)], check=True)
                return subprocess.run(["git", "-C", source, "push", "-q", "-u", "origin", "main"], **kw)  # noqa: PLW1510
        raise AssertionError(f"unexpected gh call: {argv}")


@pytest.fixture
def factory(conn, pg_dsn, monkeypatch):
    monkeypatch.setenv("CFL_DSN", pg_dsn)
    monkeypatch.delenv("CFL_REPOS_ROOT")
    return conn


def go(gh, lines=None, start=lambda: 0):
    lines = [] if lines is None else lines
    return try_it.run(start, out=lines.append, sh=gh, yes=True), "\n".join(lines)


@pytest.mark.pg
def test_try_makes_your_repo_onboards_it_and_hands_the_factory_its_bug(factory, tmp_path):
    gh, started = FakeGh(tmp_path / "origins"), []
    code, out = go(gh, start=lambda: started.append(1) or 0)
    assert code == 0 and started == [1]
    checkout = try_it.root() / try_it.REPO
    assert (checkout / ".gitignore").is_file() and not (checkout / "gitignore").exists()
    assert factory_md.load_published(checkout, fetch=False) is not None, "FACTORY.md is on origin/main"
    project = projects.get("try")
    assert project.allow == ("me/splitbill-try",) and project.root == try_it.root()
    assert projects.of_repo("me/splitbill-try").id == "try"
    (task_id, title, project_id), = factory.execute("SELECT id, title, project FROM tasks").fetchall()
    assert (title, project_id) == (try_it.TASK, "try")
    assert f"/task/{task_id}" in out and "made a private repo" in out and "cfl add --project try" in out


@pytest.mark.pg
def test_running_it_again_reuses_the_repo_and_adds_no_second_task(factory, tmp_path):
    gh = FakeGh(tmp_path / "origins")
    go(gh)
    gh.calls.clear()
    code, out = go(gh)
    assert code == 0 and gh.calls == [["api", "user"]]
    assert factory.execute("SELECT count(*) FROM tasks").fetchone() == (1,)
    assert "already has a task" in out


@pytest.mark.pg
def test_a_repo_already_on_github_is_cloned_not_made_again(factory, tmp_path):
    gh = FakeGh(tmp_path / "origins")
    go(gh)
    subprocess.run(["rm", "-rf", str(try_it.root())], check=True)
    gh.calls.clear()
    code, out = go(gh)
    assert code == 0 and ["repo", "create"] not in gh.calls and "cloned your existing repo" in out


def test_without_gh_signed_in_it_says_what_to_do(tmp_path):
    with pytest.raises(try_it.Refused, match="gh auth login"):
        try_it.run(lambda: 0, out=lambda _: None, sh=FakeGh(tmp_path, signed_in=False), yes=True)
    assert not config.file_path().exists(), "nothing is written"


@pytest.mark.pg
def test_a_failed_start_stops_before_adding_a_task(factory, tmp_path):
    code, _ = go(FakeGh(tmp_path / "origins"), start=lambda: 1)
    assert code == 1 and factory.execute("SELECT count(*) FROM tasks").fetchone() == (0,)


def test_the_bundled_repo_has_its_bug_and_a_valid_factory_md():
    text = (try_it.TEMPLATE / "docs/code-factory/FACTORY.md").read_text()
    assert factory_md.parse(text).checks["test"] == "uv run pytest -q"
    core = (try_it.TEMPLATE / "src/splitbill/core.py").read_text()
    assert "return [share] * people" in core, "the bug cfl try hands the factory is still there"


def answers(*typed):
    """An `ask` that types these answers in turn, and records the questions."""
    asked, queue = [], list(typed)

    def ask(question):
        asked.append(question)
        return queue.pop(0)

    return ask, asked


def test_the_menu_offers_three_ways_and_nothing_makes_nothing(tmp_path):
    gh, lines = FakeGh(tmp_path / "origins"), []
    ask, _ = answers("3")
    assert try_it.run(lambda: 0, out=lines.append, sh=gh, ask=ask) == 0
    menu = "\n".join(lines)
    assert "1. On a demo repo: a new private me/splitbill-try on GitHub" in menu and "2. On a repo of yours" in menu
    assert "Nothing was made" in menu
    assert ["repo", "create"] not in gh.calls and not try_it.root().exists() and not config.file_path().exists()


def test_a_choice_that_isnt_one_two_or_three_is_refused(tmp_path):
    with pytest.raises(try_it.Refused, match="expected 1, 2 or 3"):
        try_it.run(lambda: 0, out=lambda _: None, sh=FakeGh(tmp_path), ask=answers("4")[0])


def test_with_no_one_to_ask_and_no_flags_it_refuses(tmp_path):
    gh = FakeGh(tmp_path / "origins")
    with pytest.raises(try_it.Refused, match=r"cfl try --yes.*--repo R --task TEXT"):
        try_it.run(lambda: 0, out=lambda _: None, sh=gh)
    assert ["repo", "create"] not in gh.calls and not config.file_path().exists()


@pytest.mark.pg
def test_enter_at_the_menu_is_the_demo_repo(factory, tmp_path):
    gh = FakeGh(tmp_path / "origins")
    assert try_it.run(lambda: 0, out=lambda _: None, sh=gh, ask=answers("")[0]) == 0
    assert ["repo", "create"] in gh.calls and projects.get("try").allow == ("me/splitbill-try",)


# Option 2: a repo of yours ----------------------------------------------------------------------------


@pytest.fixture
def mine(tmp_path):
    """acme/api: a checkout with an origin and no FACTORY.md, a Python (uv) repo."""
    return make_repo(tmp_path, "api", {"pyproject.toml": "[project]\nname = 'api'\n[dependency-groups]\ndev = ['pytest']\n", "README.md": "api"})


@pytest.mark.pg
def test_your_repo_gets_a_project_a_guessed_factory_md_in_overrides_and_your_task(factory, tmp_path, mine):
    lines = []
    ask, asked = answers("2", str(mine), "add a /health endpoint", "")
    assert try_it.run(lambda: 0, out=lines.append, sh=FakeGh(tmp_path / "gh"), ask=ask) == 0
    out = "\n".join(lines)
    assert asked[-1].strip().startswith("Submit it?")
    assert "repo:       acme/api" in out and "project:    api (new: [projects.api]" in out
    assert "code-factory's template, with commands from its files (python (uv))" in out
    assert projects.get("api").allow == ("acme/api",) and projects.get("api").root == mine.parent
    override = factory_md.override_folder("api") / "FACTORY.md"
    assert factory_md.parse(override.read_text()).checks["test"] == "uv run pytest -q"
    assert not (mine / factory_md.RELATIVE).exists(), "nothing is written into the repo"
    assert factory_md.load(mine) is not None, "the factory now has a FACTORY.md for it"
    (task_id, title, project), = factory.execute("SELECT id, title, project FROM tasks").fetchall()
    assert (title, project) == ("add a /health endpoint", "api") and f"cfl status {task_id}" in out


@pytest.mark.pg
def test_saying_no_at_submit_writes_nothing(factory, tmp_path, mine):
    lines = []
    ask, _ = answers("2", str(mine), "add a /health endpoint", "n")
    assert try_it.run(lambda: 0, out=lines.append, sh=FakeGh(tmp_path / "gh"), ask=ask) == 0
    assert "Nothing was submitted" in lines[-1]
    assert not config.file_path().exists() and not factory_md.override_folder("api").exists()
    assert factory.execute("SELECT count(*) FROM tasks").fetchone() == (0,)


@pytest.mark.pg
def test_a_repo_in_your_projects_with_its_own_factory_md_changes_no_settings(factory, tmp_path):
    checkout = make_repo(tmp_path, "web", {"docs/code-factory/FACTORY.md": (try_it.TEMPLATE / "docs/code-factory/FACTORY.md").read_text()})
    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text(f'[projects.shop]\nroot = "{checkout.parent}"\nallow = ["acme/web"]\n')
    before = config.file_path().read_text()
    lines = []
    assert try_it.run(lambda: 0, out=lines.append, sh=FakeGh(tmp_path / "gh"), repo="acme/web", task="fix the footer") == 0
    out = "\n".join(lines)
    assert "project:    shop\n" in out + "\n" and "the repo's own (origin/main)" in out
    assert config.file_path().read_text() == before and not factory_md.override_folder("web").exists()
    assert factory.execute("SELECT project FROM tasks").fetchone() == ("shop",)


@pytest.mark.pg
def test_owner_name_not_here_is_cloned_into_the_try_folder(factory, tmp_path):
    gh = FakeGh(tmp_path / "origins")
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    (seed / "go.mod").write_text("module x\n")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], check=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(gh.origin("me/tool"))], check=True)
    lines = []
    assert try_it.run(lambda: 0, out=lines.append, sh=gh, repo="me/tool", task="add a --version flag") == 0
    assert (try_it.root() / "tool" / "go.mod").is_file() and "(go)" in "\n".join(lines)
    assert projects.get("tool").allow == ("me/tool",)


@pytest.mark.parametrize(
    ("repo", "why"),
    [("not a repo at all", "checkout's path, or owner/name"), (".", None)],
)
def test_a_repo_that_cant_be_used_is_refused(tmp_path, monkeypatch, repo, why):
    monkeypatch.chdir(tmp_path)  # "." is a folder that isn't a git checkout
    with pytest.raises(try_it.Refused, match=why or "isn't a git checkout"):
        try_it.run(lambda: 0, out=lambda _: None, sh=FakeGh(tmp_path), repo=repo, task="x")


def test_flags_without_a_terminal_need_both(tmp_path):
    with pytest.raises(try_it.Refused, match="go together"):
        try_it.run(lambda: 0, out=lambda _: None, sh=FakeGh(tmp_path), repo="acme/api")


@pytest.mark.pg
def test_remove_waits_for_open_tasks_then_takes_the_demo_out_and_leaves_github_to_you(factory, tmp_path):
    from cfl import store, workspace

    gh = FakeGh(tmp_path / "origins")
    go(gh)
    (task_id,) = factory.execute("SELECT id FROM tasks").fetchone()
    with pytest.raises(try_it.Refused, match=f"open tasks: .*{task_id}, new"):
        try_it.remove(out=lambda _: None, sh=gh)
    store.set_state(factory, task_id, "done", None)
    work = workspace.task_dir(task_id)
    work.mkdir(parents=True)
    settings = config.file_path()
    settings.write_text("# mine\n[concurrency]\ntotal = 2\n\n" + settings.read_text())
    lines = []
    assert try_it.remove(out=lines.append, sh=gh, ask=lambda _: "n") == 0
    assert "Nothing was removed." in lines and try_it.root().is_dir() and work.is_dir()
    lines = []
    assert try_it.remove(out=lines.append, sh=gh, ask=lambda _: "y") == 0
    assert not try_it.root().exists() and not work.exists()
    left = settings.read_text()
    assert "[projects.try]" not in left and left.startswith("# mine\n[concurrency]\ntotal = 2")
    assert "gh repo delete me/splitbill-try" in lines[-1] and gh.calls[-1] == ["api", "user"], "it never deletes the repo"
    assert factory.execute("SELECT state FROM tasks").fetchone() == ("done",), "the history stays"
    lines = []
    assert try_it.remove(out=lines.append, sh=gh) == 0 and lines[0].startswith("Nothing to remove")


def test_remove_from_the_cli_asks_and_without_a_terminal_needs_yes(monkeypatch, capsys):
    from cfl import cli

    seen = []
    monkeypatch.setattr(try_it, "remove", lambda ask=None: seen.append(ask) or 0)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["try", "--remove"]) == 1 and seen == []
    assert "--remove --yes" in capsys.readouterr().err
    assert cli.main(["try", "--remove", "--yes"]) == 0 and seen == [None]
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert cli.main(["try", "--remove"]) == 0 and seen[-1] is input
