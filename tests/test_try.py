"""`cfl try`: a private repo of your own from the bundled splitbill, onboarded as [projects.try], the factory
started and handed its bug. GitHub is faked here (gh); git is real, against a local bare origin."""

import subprocess

import pytest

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
    return try_it.run(start, out=lines.append, sh=gh, confirm=lambda _: True), "\n".join(lines)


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
        try_it.run(lambda: 0, out=lambda _: None, sh=FakeGh(tmp_path, signed_in=False))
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


def test_no_makes_nothing_and_writes_nothing(tmp_path):
    gh, asked = FakeGh(tmp_path / "origins"), []
    with pytest.raises(try_it.Refused, match="nothing was made"):
        try_it.run(lambda: 0, out=lambda _: None, sh=gh, confirm=lambda q: asked.append(q) or False)
    assert asked and "private repo me/splitbill-try" in asked[0]
    assert ["repo", "create"] not in gh.calls and not try_it.root().exists() and not config.file_path().exists()


def test_with_no_one_to_ask_it_refuses_rather_than_make_a_repo(tmp_path):
    gh = FakeGh(tmp_path / "origins")
    with pytest.raises(try_it.Refused, match="cfl try --yes"):
        try_it.run(lambda: 0, out=lambda _: None, sh=gh, confirm=None)
    assert ["repo", "create"] not in gh.calls and not config.file_path().exists()


@pytest.mark.pg
def test_a_repo_that_exists_needs_no_question(factory, tmp_path):
    gh = FakeGh(tmp_path / "origins")
    go(gh)
    def never(_):
        raise AssertionError("asked about a repo that exists")
    assert try_it.run(lambda: 0, out=lambda _: None, sh=gh, confirm=never) == 0
    subprocess.run(["rm", "-rf", str(try_it.root())], check=True)
    assert try_it.run(lambda: 0, out=lambda _: None, sh=gh, confirm=never) == 0, "on GitHub only: cloned, no question"
