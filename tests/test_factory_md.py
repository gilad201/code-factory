"""FACTORY.md: what plain code reads must be exactly what the spec says, and a typo must fail loudly."""

import subprocess

import pytest

from cfl import config, factory_md, paths

GOOD = """---
version: 1
modes: [local]
requires:
  - git lfs version
setup:
  - uv sync
checks:
  test: uv run pytest -q
  lint: uv run ruff check {changed}
test_one: uv run pytest -q {path}
acceptance: >-
  A fix adds a test that fails before and passes after.
forbidden_paths: [.github/**]
decision_paths: []
limits:
  new_dependencies: false
blocked_skills: [run-prod]
context_repos: [acme/backend]
shared_paths: [docs/CHANGELOG.md]
---

# Body

Only what CLAUDE.md doesn't say.
"""


def test_a_valid_file_reads_every_field_and_the_body():
    spec = factory_md.parse(GOOD)
    assert spec.modes == {"local"} and spec.base_branch == "main"
    assert spec.checks == {"test": "uv run pytest -q", "lint": "uv run ruff check {changed}"}
    assert spec.requires == ["git lfs version"] and spec.blocked_skills == ["run-prod"]
    assert spec.limits == {"new_dependencies": False} and spec.shared_paths == ["docs/CHANGELOG.md"]
    assert spec.body.startswith("# Body")


def test_modes_default_to_local_only():
    assert factory_md.parse(GOOD.replace("modes: [local]\n", "")).modes == {"local"}


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (("blocked_skills:", "blocked_skill:"), "unknown key"),
        (("  lint: uv run ruff check {changed}\n", ""), "missing"),
        (("  test: uv", "  tests: uv"), "unknown key"),
        (("new_dependencies", "new_deps"), "unknown key"),
        (("version: 1", "version: 2"), "expected 1"),
        (("modes: [local]", "modes: [laptop]"), "modes"),
        (("{path}", "PATH"), "{path}"),
        (("forbidden_paths: [.github/**]", "forbidden_paths: .github/**"), "list of strings"),
    ],
)
def test_a_file_that_breaks_the_spec_is_refused_with_where(change, why):
    with pytest.raises(factory_md.Invalid, match=why):
        factory_md.parse(GOOD.replace(*change, 1))


@pytest.mark.parametrize("text", ["# no frontmatter\n", "---\nversion: 1\n"])
def test_no_frontmatter_is_refused(text):
    with pytest.raises(factory_md.Invalid):
        factory_md.parse(text)


def test_a_repo_without_the_file_has_none(tmp_path):
    assert factory_md.load(tmp_path) is None


def test_the_published_file_is_read_from_the_base_branch_not_the_checkout(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (tmp_path / "docs/code-factory").mkdir(parents=True)
    (tmp_path / "docs/code-factory/FACTORY.md").write_text(GOOD)
    git("add", ".")
    git("commit", "-qm", "x")
    git("checkout", "-q", "-b", "feature")
    git("rm", "-q", "docs/code-factory/FACTORY.md")
    git("commit", "-qm", "gone on this branch")
    assert factory_md.load(tmp_path) is None
    assert factory_md.load_published(tmp_path, ref="main", fetch=False).modes == {"local"}
    assert factory_md.load_published(tmp_path, ref="nope", fetch=False) is None


def override(folder, text=GOOD):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "FACTORY.md").write_text(text)
    return folder


def on_branch(name):
    return GOOD.replace("version: 1\n", f"version: 1\nbase_branch: {name}\n")


def write_config(text):
    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text(text)


def test_a_local_override_wins_over_the_repos_own_and_the_published_file(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    repo = tmp_path / "core"
    (repo / "docs/code-factory").mkdir(parents=True)
    (repo / "docs/code-factory/FACTORY.md").write_text(GOOD)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    git("add", ".")
    git("commit", "-qm", "x")
    assert factory_md.load(repo).base_branch == "main"
    override(paths.home() / "overrides/core", on_branch("develop"))
    assert factory_md.load(repo).base_branch == "develop"
    assert factory_md.load_published(repo, ref="main", fetch=False).base_branch == "develop"
    (tmp_path / "other/core").mkdir(parents=True)
    assert factory_md.load(tmp_path / "other/core").base_branch == "develop"


def test_an_override_always_forbids_docs_code_factory_whatever_it_lists(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    repo = tmp_path / "core"
    (repo / "docs/code-factory").mkdir(parents=True)
    (repo / "docs/code-factory/FACTORY.md").write_text(GOOD)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    git("add", ".")
    git("commit", "-qm", "x")
    assert factory_md.load(repo).forbidden_paths == [".github/**"], "no override, no forced glob"

    empty = GOOD.replace("forbidden_paths: [.github/**]", "forbidden_paths: []")
    override(paths.home() / "overrides/core", empty)
    assert factory_md.load(repo).forbidden_paths == ["docs/code-factory/**"]
    assert factory_md.load_published(repo, ref="main", fetch=False).forbidden_paths == ["docs/code-factory/**"]

    listed = GOOD.replace("forbidden_paths: [.github/**]", "forbidden_paths: [x/**, docs/code-factory/**]")
    override(paths.home() / "overrides/core", listed)
    assert factory_md.load(repo).forbidden_paths == ["x/**", "docs/code-factory/**"], "no duplicate"
    assert factory_md.parse(empty).forbidden_paths == [], "parse stays pure"


def test_config_toml_moves_the_overrides_root_and_a_repos_own_folder_wins(tmp_path):
    write_config(f'[overrides]\ndir = "{tmp_path}/root"\n[overrides.repos]\ncore = "{tmp_path}/mine/core-cf"\n')
    override(tmp_path / "root/web", on_branch("r"))
    override(paths.home() / "overrides/web", on_branch("h"))
    override(tmp_path / "root/core", on_branch("r"))
    override(tmp_path / "mine/core-cf", on_branch("develop"))
    assert factory_md.load(tmp_path / "web").base_branch == "r", "the configured root wins over the default"
    assert factory_md.load(tmp_path / "core").base_branch == "develop", "the repo's own folder wins over the root"
    assert factory_md.override_settings() == (tmp_path / "root", {"core": tmp_path / "mine/core-cf"})

    (tmp_path / "mine/core-cf").rename(tmp_path / "mine/core-cf.off")
    assert factory_md.override_dir(tmp_path / "core") is None
    assert factory_md.load(tmp_path / "x/core") is None, "a configured repo decides alone: root/core isn't read"


def test_an_override_that_is_off_or_has_no_factory_md_is_ignored(tmp_path):
    override(paths.home() / "overrides/core.off")
    assert factory_md.override_dir(tmp_path / "core") is None
    assert factory_md.load(tmp_path / "core") is None
    (paths.home() / "overrides/core").mkdir()
    (paths.home() / "overrides/core/CLAUDE.md").write_text("guide")
    assert factory_md.override_dir(tmp_path / "core") is None


def test_untested_paths_are_read_and_default_to_none():
    assert factory_md.parse(GOOD).untested_paths == []
    spec = factory_md.parse(GOOD.replace("shared_paths:", 'untested_paths: ["apps/mobile/**"]\nshared_paths:'))
    assert spec.untested_paths == ["apps/mobile/**"]
