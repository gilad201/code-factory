"""onboard: the project's root, its allowed repos, its name, about and guide, and a starting FACTORY.md."""

import subprocess
import tomllib

import pytest

from cfl import config, factory_md, onboard, paths


def checkout(root, name, owner="acme", files=()):
    repo = root / name
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", f"git@github.com:{owner}/{name}.git"], check=True)
    for rel in files:
        (repo / rel).write_text("{}")
    return repo


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "code"
    root.mkdir()
    checkout(root, "api", files=["uv.lock", "pyproject.toml", "tests"])
    checkout(root, "web", files=["package.json", "pnpm-lock.yaml"])
    checkout(root, "unrelated", owner="someone-else")
    return root


def quiet(_):
    pass


def written():
    return tomllib.loads(config.file_path().read_text())


def test_onboard_writes_the_project_and_only_the_named_repos_become_known(root):
    assert onboard.run(str(root), "Acme", "billing", ["api", "acme/web"], False, False, out=quiet) == 0
    data = written()
    assert data["project"] == {"name": "Acme", "about": "billing"}
    assert data["repos"]["allow"] == ["acme/api", "acme/web"]
    assert set(paths.known_repos(root)) == {"acme/api", "acme/web"}, "the unrelated checkout is invisible"
    assert set(paths.all_checkouts(root)) == {"acme/api", "acme/web", "someone-else/unrelated"}


def test_onboard_keeps_every_other_setting_and_replaces_its_own_tables(root):
    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text('paused = false\n\n[models]\nplan = "sonnet"\n\n[repos]\nroot = "/old"\nallow = ["x/y"]\n')
    onboard.run(str(root), "Acme", "", ["api"], False, False, out=quiet)
    data = written()
    assert data["models"] == {"plan": "sonnet"} and data["paused"] is False
    assert data["repos"]["allow"] == ["acme/api"] and data["repos"]["root"] != "/old"


def test_with_no_repo_named_and_nobody_to_ask_every_checkout_is_allowed(root):
    onboard.run(str(root), "Acme", "", None, False, False, out=quiet)
    assert written()["repos"]["allow"] == ["acme/api", "acme/web", "someone-else/unrelated"]


def test_running_again_without_repos_keeps_the_allowed_ones(root):
    onboard.run(str(root), "Acme", "", ["api"], False, False, out=quiet)
    onboard.run(str(root), "Acme", "", None, False, False, out=quiet)
    assert written()["repos"]["allow"] == ["acme/api"], "not every checkout under the root"
    answers = iter(["", "", "", ""])  # root, repos, name, about: every default
    onboard.run(None, None, None, None, False, False, ask=lambda _: next(answers), out=quiet)
    assert written()["repos"]["allow"] == ["acme/api"]


def test_factory_md_state_is_what_origin_main_has(root, tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    api = root / "api"
    for args in (["remote", "set-url", "origin", str(origin)], ["checkout", "-q", "-b", "main"]):
        subprocess.run(["git", "-C", str(api), *args], check=True)
    (api / "docs/code-factory").mkdir(parents=True)
    (api / "docs/code-factory/FACTORY.md").write_text(onboard.scaffold(api))
    assert "not on origin/main yet" in onboard.factory_md_state(api)
    for args in (["add", "."], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"], ["push", "-q", "origin", "main"]):
        subprocess.run(["git", "-C", str(api), *args], check=True)
    assert onboard.factory_md_state(api) == "FACTORY.md ok (origin/main)"
    assert onboard.factory_md_state(root / "web") == "no FACTORY.md: plan only, never a PR"


def test_an_interactive_pick_by_number(root):
    answers = iter(["", "2", "Acme", "billing"])  # root (current), repos, name, about
    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text(f'[repos]\nroot = "{root}"\n')
    onboard.run(None, None, None, None, False, False, ask=lambda _: next(answers), out=quiet)
    assert written()["repos"]["allow"] == ["acme/web"]


def test_an_unknown_repo_or_root_is_refused_and_nothing_is_written(root, tmp_path):
    with pytest.raises(onboard.Refused, match="isn't a checkout"):
        onboard.run(str(root), "Acme", "", ["nope"], False, False, out=quiet)
    with pytest.raises(onboard.Refused, match="isn't a folder"):
        onboard.run(str(tmp_path / "missing"), "Acme", "", None, False, False, out=quiet)
    assert not config.file_path().exists()


def test_a_guide_inside_a_repo_is_the_project_guide(root):
    guide = root / "api" / "REPOS.md"
    guide.write_text("api owns the money")
    assert paths.project_guide() == paths.repos_root() / "CLAUDE.md", "the default"
    onboard.run(str(root), "Acme", "", ["api"], False, False, out=quiet, guide=str(guide))
    assert paths.project_guide() == guide
    onboard.run(str(root), "Acme", "", ["api", "web"], False, False, out=quiet)
    assert paths.project_guide() == guide, "running onboard again keeps the guide"
    with pytest.raises(onboard.Refused, match="no such file"):
        onboard.run(str(root), "Acme", "", ["api"], False, False, out=quiet, guide=str(root / "nope.md"))


def test_scaffold_writes_a_valid_factory_md_only_where_there_is_none(root):
    (root / "web/docs/code-factory").mkdir(parents=True)
    (root / "web/docs/code-factory/FACTORY.md").write_text("kept")
    onboard.run(str(root), "Acme", "", ["api", "web"], True, False, out=quiet)
    spec = factory_md.load(root / "api")  # written into the checkout; origin/main gets it by PR
    assert spec.checks["test"] == "uv run pytest -q" and "{path}" in spec.test_one
    assert (root / "web/docs/code-factory/FACTORY.md").read_text() == "kept"


def test_a_dry_run_writes_nothing(root):
    shown = []
    onboard.run(str(root), "Acme", "", ["api"], True, True, out=shown.append)
    assert not config.file_path().exists() and not (root / "api/docs").exists()
    assert any("would write" in line for line in shown)


@pytest.mark.parametrize(
    ("files", "stack", "checks", "missing"),
    [
        ({"pnpm-lock.yaml": "", "package.json": '{"scripts": {"test": "vitest", "lint": "eslint ."}}'}, "pnpm",
         {"test": "pnpm test", "lint": "pnpm lint"}, []),
        ({"package.json": '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}'}, "npm", {}, ["test", "lint"]),
        ({"yarn.lock": "", "package.json": '{"scripts": {"lint": "eslint", "typecheck": "tsc"}}'}, "yarn",
         {"lint": "yarn lint", "typecheck": "yarn typecheck"}, ["test"]),
        ({"pyproject.toml": "[dependency-groups]\ndev = ['pytest', 'ruff']\n"}, "python (uv)",
         {"test": "uv run pytest -q", "lint": "uv run ruff check {changed:*.py}"}, []),
        ({"requirements.txt": "flask\npytest\n"}, "python (pip)", {"test": "uv run --no-project pytest -q"}, ["lint"]),
        ({"go.mod": ""}, "go", {"test": "go test ./...", "lint": "go vet ./..."}, []),
        ({"Cargo.toml": ""}, "rust", {"test": "cargo test"}, []),
        ({"Gemfile": "gem 'rubocop'\n", "spec/x_spec.rb": ""}, "ruby", {"test": "bundle exec rspec", "lint": "bundle exec rubocop"}, []),
        ({"Makefile": "test:\n\tpytest\n"}, "make", {"test": "make test"}, ["lint"]),
        ({}, "unknown", {}, ["test", "lint"]),
    ],
)
def test_a_scaffold_uses_only_commands_the_repo_shows_and_always_parses(tmp_path, files, stack, checks, missing):
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    found = onboard.detect(tmp_path)
    assert (found["stack"], found["missing"]) == (stack, missing)
    assert checks.items() <= found["checks"].items()
    spec = factory_md.parse(onboard.scaffold(tmp_path, "trunk"))
    assert spec.base_branch == "trunk" and "{path}" in spec.test_one
    assert spec.untested_paths == (["**"] if "test" in missing else []), "no test runner: a person checks"
    assert ".env" in spec.forbidden_paths and "**/migrations/**" in spec.decision_paths
    assert spec.limits["new_dependencies"] is False and "## Tests" in spec.body


def test_the_template_is_one_readable_file_in_the_package():
    text = onboard.TEMPLATE.read_text()
    assert "${setup}" in text and "${checks}" in text and "# Working in this repo" in text


def test_the_owner_is_the_last_two_segments_of_any_origin_url():
    for url, want in [
        ("git@github.com:acme/web.git", ("acme", "web")),
        ("https://github.com/acme/web", ("acme", "web")),
        ("/srv/git/acme/web.git", ("acme", "web")),
        ("ssh://git@git.example.com:2222/team/web.git", ("team", "web")),
    ]:
        assert paths.REMOTE.search(url).groups() == want, url
