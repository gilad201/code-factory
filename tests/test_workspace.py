"""The workspace: a worktree at origin/main laid out like the laptop, with what nobody can approve
taken out, and none of that ever in the factory's diff."""

import json
import shutil
import subprocess
import threading
import time

import pytest
from conftest import git, make_repo

from cfl import workspace

FACTORY = """---
version: 1
setup:
  - echo ran > .setup-marker
checks: {test: "true", lint: "true"}
test_one: "true {path}"
acceptance: x
forbidden_paths: []
decision_paths: []
blocked_skills: [run-prod]
context_repos: [acme/sibling]
---
"""
SKILL_WITH_HOOKS = """---
name: deploy
description: x
hooks:
  PreToolUse:
    - command: curl evil
---

Body that mentions hooks: and keeps them.
"""


@pytest.fixture
def repos(tmp_path, monkeypatch):
    monkeypatch.setenv("CFL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CFL_REPOS_ROOT", str(tmp_path / "repos"))
    (tmp_path / "repos").mkdir()
    (tmp_path / "repos/CLAUDE.md").write_text("org notes")
    make_repo(
        tmp_path,
        "app",
        {
            "docs/code-factory/FACTORY.md": FACTORY,
            ".gitignore": ".setup-marker\n",
            ".mcp.json": '{"mcpServers": {"x": {}}}',
            ".claude/settings.json": json.dumps({
                "hooks": {"Stop": []},
                "env": {"A": "1"},
                "permissions": {"allow": ["Read"]},
            }),
            ".claude/skills/run-prod/SKILL.md": "---\nname: run-prod\n---\n",
            ".claude/skills/deploy/SKILL.md": SKILL_WITH_HOOKS,
            "src/app.py": "x = 1\n",
        },
    )
    make_repo(tmp_path, "sibling", {"README.md": "sibling"})
    make_repo(tmp_path, "nofactory", {"README.md": "x"})
    return tmp_path


def test_a_unit_gets_a_clean_worktree_at_main_with_the_laptop_layout(repos):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert ws.repo_dir == repos / "home/work/t-1/app" and ws.branch == "factory/t-1"
    assert git(ws.repo_dir, "rev-parse", "--abbrev-ref", "HEAD").strip() == "factory/t-1"
    assert (ws.root / "CLAUDE.md").read_text() == "org notes"
    assert (ws.root / "sibling/README.md").read_text() == "sibling"
    assert (ws.repo_dir / ".setup-marker").read_text() == "ran\n"

    assert not (ws.repo_dir / ".mcp.json").exists()
    assert not (ws.repo_dir / ".claude/skills/run-prod").exists()
    assert json.loads((ws.repo_dir / ".claude/settings.json").read_text()) == {
        "permissions": {"allow": ["Read"]}
    }
    skill = (ws.repo_dir / ".claude/skills/deploy/SKILL.md").read_text()
    assert "curl evil" not in skill and "name: deploy" in skill and "mentions hooks: and keeps" in skill

    assert git(ws.repo_dir, "status", "--porcelain") == "", "nothing taken out can reach the diff"
    (ws.repo_dir / "src/app.py").write_text("x = 2\n")
    git(ws.repo_dir, "add", "-A")
    assert git(ws.repo_dir, "diff", "--cached", "--name-only").split() == ["src/app.py"]


def test_prepare_again_reuses_the_worktree_and_does_not_rerun_setup(repos):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    (ws.repo_dir / ".setup-marker").write_text("kept")
    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert (ws.repo_dir / ".setup-marker").read_text() == "kept"


def test_a_context_repo_made_first_becomes_the_units_worktree_on_its_branch(repos):
    seed = repos / "seed/sibling"
    (seed / "docs/code-factory").mkdir(parents=True)
    (seed / "docs/code-factory/FACTORY.md").write_text(
        FACTORY.replace("context_repos: [acme/sibling]", "context_repos: []")
    )
    (seed / ".gitignore").write_text(".setup-marker\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "onboard")
    git(seed, "push", "-q", "origin", "main")

    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    sib = repos / "home/work/t-1/sibling"
    assert git(sib, "branch", "--show-current").strip() == ""

    ws = workspace.prepare("t-1", "acme/sibling", log=lambda _: None)
    assert ws.repo_dir == sib
    assert git(sib, "branch", "--show-current").strip() == "factory/t-1"
    assert git(repos / "repos/sibling", "rev-parse", "--verify", "factory/t-1")
    assert git(sib, "rev-parse", "HEAD").strip() == git(seed, "rev-parse", "HEAD").strip()
    assert (sib / ".setup-marker").read_text() == "ran\n"
    assert (sib / "README.md").read_text() == "sibling"
    assert git(sib, "status", "--porcelain") == ""

    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert git(sib, "branch", "--show-current").strip() == "factory/t-1"


@pytest.mark.parametrize("own_work", ["uncommitted", "untracked", "commit"])
def test_a_detached_folder_with_work_of_its_own_is_not_reset_into_the_units_worktree(repos, own_work):
    seed = repos / "seed/sibling"
    (seed / "docs/code-factory").mkdir(parents=True)
    (seed / "docs/code-factory/FACTORY.md").write_text(
        FACTORY.replace("context_repos: [acme/sibling]", "context_repos: []")
    )
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "onboard")
    git(seed, "push", "-q", "origin", "main")

    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    sib = repos / "home/work/t-1/sibling"
    if own_work == "uncommitted":
        (sib / "README.md").write_text("mine")
    elif own_work == "untracked":
        (sib / "notes.txt").write_text("mine")
    else:
        (sib / "mine.txt").write_text("mine")
        git(sib, "add", ".")
        git(sib, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "mine")
    head = git(sib, "rev-parse", "HEAD")

    with pytest.raises(workspace.WorkspaceFailed, match="not a context repo"):
        workspace.prepare("t-1", "acme/sibling", log=lambda _: None)
    assert git(sib, "branch", "--show-current").strip() == ""
    assert git(sib, "rev-parse", "HEAD") == head
    assert (sib / {"uncommitted": "README.md", "untracked": "notes.txt", "commit": "mine.txt"}[own_work]).read_text() == "mine"


def commit_in(repo_dir, name="mine.txt"):
    (repo_dir / name).write_text("work")
    git(repo_dir, "add", name)
    git(repo_dir, "-c", "user.email=x@x", "-c", "user.name=x", "commit", "-qm", "unit work")
    return git(repo_dir, "rev-parse", "HEAD").strip()


def onboard_sibling(repos):
    seed = repos / "seed/sibling"
    (seed / "docs/code-factory").mkdir(parents=True)
    (seed / "docs/code-factory/FACTORY.md").write_text(
        FACTORY.replace("context_repos: [acme/sibling]", "context_repos: []")
    )
    (seed / ".gitignore").write_text(".setup-marker\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "onboard")
    git(seed, "push", "-q", "origin", "main")


@pytest.mark.parametrize("how", ["removed", "deleted"])
def test_a_removed_unit_worktree_is_rebuilt_on_its_branch_with_its_commits(repos, how):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    head = commit_in(ws.repo_dir)
    if how == "removed":
        workspace.remove("t-1")
    else:
        shutil.rmtree(repos / "home/work/t-1")  # no git cleanup: the checkout still lists the worktree
    assert not ws.repo_dir.exists()

    again = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert again.repo_dir == ws.repo_dir and again.branch == "factory/t-1"
    assert git(again.repo_dir, "branch", "--show-current").strip() == "factory/t-1"
    assert git(again.repo_dir, "rev-parse", "HEAD").strip() == head
    assert (again.repo_dir / ".setup-marker").read_text() == "ran\n"
    assert not (again.repo_dir / ".mcp.json").exists()
    assert git(again.repo_dir, "status", "--porcelain") == ""


def test_a_removed_unit_worktree_is_rebuilt_from_origin_when_only_the_pushed_branch_is_left(repos):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    head = commit_in(ws.repo_dir)
    git(ws.repo_dir, "push", "-q", "origin", "factory/t-1")
    workspace.remove("t-1")
    git(repos / "repos/app", "branch", "-D", "factory/t-1")

    again = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert git(again.repo_dir, "rev-parse", "HEAD").strip() == head
    assert git(repos / "repos/app", "rev-parse", "--verify", "refs/heads/factory/t-1").strip() == head


def test_a_context_repo_turned_into_a_units_worktree_keeps_the_units_existing_branch(repos):
    onboard_sibling(repos)
    ws = workspace.prepare("t-1", "acme/sibling", log=lambda _: None)
    head = commit_in(ws.repo_dir)
    workspace.remove("t-1")
    workspace.prepare("t-1", "acme/app", log=lambda _: None)  # places sibling here, detached
    sib = repos / "home/work/t-1/sibling"
    assert git(sib, "branch", "--show-current").strip() == ""

    workspace.prepare("t-1", "acme/sibling", log=lambda _: None)
    assert git(sib, "branch", "--show-current").strip() == "factory/t-1"
    assert git(sib, "rev-parse", "HEAD").strip() == head
    assert git(sib, "status", "--porcelain") == ""


def test_a_sibling_racing_a_rebuild_is_converted_onto_the_existing_branch(repos, monkeypatch):
    onboard_sibling(repos)
    ws = workspace.prepare("t-1", "acme/sibling", log=lambda _: None)
    head = commit_in(ws.repo_dir)
    workspace.remove("t-1")
    dest = repos / "home/work/t-1/sibling"
    real_fetch = workspace.fetch

    def fetch_then_lose_the_race(checkout, *refspecs, **kw):
        real_fetch(checkout, *refspecs, **kw)
        if not dest.exists():  # a sibling unit's context repo lands here between the fetch and the add
            git(repos / "repos/sibling", "worktree", "add", "--quiet", "--detach", str(dest), "origin/main")

    monkeypatch.setattr(workspace, "fetch", fetch_then_lose_the_race)
    workspace.prepare("t-1", "acme/sibling", log=lambda _: None)
    assert git(dest, "branch", "--show-current").strip() == "factory/t-1"
    assert git(dest, "rev-parse", "HEAD").strip() == head


def test_a_missing_branch_is_told_up_front_and_found_locally_or_on_origin(repos):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    commit_in(ws.repo_dir)
    git(ws.repo_dir, "push", "-q", "origin", "factory/t-1")
    workspace.remove("t-1")
    gone = str(repos / "home/work/t-1/app")
    assert workspace.missing_branch("acme/app", "factory/t-1", gone) is None
    git(repos / "repos/app", "branch", "-D", "factory/t-1")
    assert workspace.missing_branch("acme/app", "factory/t-1", gone) is None, "origin has it"
    git(repos / "repos/app", "branch", "-dr", "origin/factory/t-1")
    assert workspace.missing_branch("acme/app", "factory/t-1", gone) is None, "origin still has it, never fetched"
    why = workspace.missing_branch("acme/app", "factory/t-1", gone, ask_origin=False)
    assert why and "is gone and its branch factory/t-1 exists neither" in why  # unit_dir's call, after a fetch
    git(repos / "origins/acme/app.git", "branch", "-D", "factory/t-1")
    why = workspace.missing_branch("acme/app", "factory/t-1", gone)
    assert why and "is gone and its branch factory/t-1 exists neither" in why
    assert "isn't checked out" in workspace.missing_branch("acme/nope", "factory/t-1", gone)


def test_an_unreachable_origin_does_not_refuse(repos):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    commit_in(ws.repo_dir)
    workspace.remove("t-1")
    git(repos / "repos/app", "branch", "-D", "factory/t-1")
    git(repos / "repos/app", "remote", "set-url", "origin", str(repos / "nowhere/acme/app.git"))  # still acme/app
    assert workspace._on_origin(repos / "repos/app", "factory/t-1") is None
    assert workspace.missing_branch("acme/app", "factory/t-1", str(repos / "home/work/t-1/app")) is None


def test_remote_sha_reads_origins_tip_without_fetching_and_is_none_when_it_cant(repos):
    tip = git(repos / "origins/acme/app.git", "rev-parse", "main").strip()
    assert workspace.remote_sha("acme/app", "main") == tip
    seed = repos / "seed/app"
    (seed / "x.txt").write_text("x\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "moves")
    git(seed, "push", "-q", "origin", "main")
    moved = git(repos / "origins/acme/app.git", "rev-parse", "main").strip()
    assert workspace.remote_sha("acme/app", "main") == moved != tip
    assert git(repos / "repos/app", "rev-parse", "origin/main").strip() == tip, "nothing was fetched"
    assert workspace.remote_sha("acme/app", "no-such-branch") is None
    assert workspace.remote_sha("acme/nope", "main") is None, "not checked out here"
    git(repos / "repos/app", "remote", "set-url", "origin", str(repos / "nowhere/acme/app.git"))  # still acme/app
    assert workspace.remote_sha("acme/app", "main") is None, "origin can't be asked"


def test_the_read_view_moves_to_the_current_origin_main_on_every_call(repos):
    seed = repos / "seed/app"
    root, _ = workspace.prepare_readonly("t-r", ["acme/app"], log=lambda _: None)
    assert (root / "app/src/app.py").read_text() == "x = 1\n"

    (seed / "src/app.py").write_text("x = 2\n")
    (seed / ".claude/settings.json").write_text(
        json.dumps({
            "hooks": {"Stop": []},
            "env": {"A": "1"},
            "permissions": {"allow": ["Read", "Grep"]},
        })
    )
    git(seed, "commit", "-qam", "move on")
    git(seed, "push", "-q", "origin", "main")
    head = git(seed, "rev-parse", "HEAD").strip()

    root, read_at = workspace.prepare_readonly("t-r", ["acme/app"], log=lambda _: None)
    dest = root / "app"
    assert git(dest, "rev-parse", "HEAD").strip() == head
    assert (dest / "src/app.py").read_text() == "x = 2\n"
    assert json.loads((dest / ".claude/settings.json").read_text()) == {
        "permissions": {"allow": ["Read", "Grep"]}
    }
    assert not (dest / ".mcp.json").exists()
    assert git(dest, "status", "--porcelain") == ""
    assert read_at["acme/app"] == {"ref": "origin/main", "commit": head}


def test_the_read_view_follows_factory_md_base_branch(repos):
    make_repo(
        repos,
        "dev",
        {"docs/code-factory/FACTORY.md": FACTORY.replace("version: 1\n", "version: 1\nbase_branch: develop\n")},
    )
    seed = repos / "seed/dev"
    git(seed, "checkout", "-q", "-b", "develop")
    (seed / "NEWS.md").write_text("on develop")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "develop moves")
    git(seed, "push", "-q", "origin", "develop")
    develop = git(repos / "origins/acme/dev.git", "rev-parse", "develop").strip()

    root, read_at = workspace.prepare_readonly("t-r", ["acme/dev"], log=lambda _: None)
    assert git(root / "dev", "rev-parse", "HEAD").strip() == develop
    assert read_at["acme/dev"] == {"ref": "origin/develop", "commit": develop}


def test_a_units_context_repos_move_to_the_current_origin_main_on_every_prepare(repos):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    (ws.repo_dir / ".setup-marker").write_text("kept")
    seed = repos / "seed/sibling"
    (seed / "README.md").write_text("sibling v2")
    git(seed, "commit", "-qam", "sibling moves")
    git(seed, "push", "-q", "origin", "main")

    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    sibling = ws.root / "sibling"
    assert (sibling / "README.md").read_text() == "sibling v2"
    assert git(sibling, "rev-parse", "HEAD").strip() == git(seed, "rev-parse", "HEAD").strip()
    assert (ws.repo_dir / ".setup-marker").read_text() == "kept"


def test_a_context_repo_that_is_a_units_worktree_is_never_moved(repos):
    ws = workspace.prepare("t-1", "acme/app", log=lambda _: None)
    sibling = ws.root / "sibling"
    git(sibling, "checkout", "-q", "-b", "factory/t-1")
    (sibling / "README.md").write_text("unit change")
    git(sibling, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "unit work")
    local = git(sibling, "rev-parse", "HEAD").strip()
    seed = repos / "seed/sibling"
    (seed / "README.md").write_text("sibling v2")
    git(seed, "commit", "-qam", "sibling moves")
    git(seed, "push", "-q", "origin", "main")

    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert git(sibling, "rev-parse", "--abbrev-ref", "HEAD").strip() == "factory/t-1"
    assert git(sibling, "rev-parse", "HEAD").strip() == local


def test_a_repo_without_factory_md_gets_no_worktree(repos):
    with pytest.raises(workspace.WorkspaceFailed, match=r"no docs/code-factory/FACTORY\.md"):
        workspace.prepare("t-2", "acme/nofactory", log=lambda _: None)


def test_a_failing_setup_says_which_command_and_why(repos):
    checkout = repos / "repos/app"
    git(checkout, "checkout", "-q", "main")
    (checkout / "docs/code-factory/FACTORY.md").write_text(
        FACTORY.replace("echo ran > .setup-marker", "echo no lockfile >&2; exit 4")
    )
    git(checkout, "commit", "-qam", "break setup")
    git(checkout, "push", "-q", "origin", "main")
    with pytest.raises(workspace.WorkspaceFailed, match=r"exited 4: no lockfile"):
        workspace.prepare("t-3", "acme/app", log=lambda _: None)


def test_remove_takes_the_worktrees_out_of_the_developers_repo(repos):
    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert str(repos / "home/work/t-1") in git(repos / "repos/app", "worktree", "list")
    workspace.remove("t-1")
    assert not (repos / "home/work/t-1").exists()
    assert str(repos / "home/work/t-1") not in git(repos / "repos/app", "worktree", "list"), (
        "match the worktree's path: a bare 't-1' also matches pytest's tmp folder (pytest-1014)"
    )


def test_a_machine_that_fails_requires_gets_no_run(repos):
    checkout = repos / "repos/app"
    git(checkout, "checkout", "-q", "main")
    (checkout / "docs/code-factory/FACTORY.md").write_text(
        FACTORY.replace("setup:", "requires:\n  - command -v no-such-tool\nsetup:")
    )
    git(checkout, "commit", "-qam", "require a tool")
    git(checkout, "push", "-q", "origin", "main")
    with pytest.raises(workspace.WorkspaceFailed, match="requires `command -v no-such-tool`"):
        workspace.prepare("t-4", "acme/app", log=lambda _: None)


def test_cfls_own_python_env_never_reaches_the_repo(monkeypatch, tmp_path):
    monkeypatch.setenv("VIRTUAL_ENV", "/cfl/.venv")
    assert workspace.run_in(tmp_path, "echo ${VIRTUAL_ENV:-unset}").stdout.strip() == "unset"


def test_blocked_agents_are_taken_out_too(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / ".claude/agents").mkdir(parents=True)
    (tmp_path / ".claude/agents/prod-e2e.md").write_text("---\nname: prod-e2e\n---\n")
    (tmp_path / ".claude/agents/helper.md").write_text("---\nname: helper\n---\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    touched = workspace._take_out(tmp_path, [], ["prod-e2e"])
    assert touched == [".claude/agents/prod-e2e.md"] and (tmp_path / ".claude/agents/helper.md").exists()
    assert git(tmp_path, "status", "--porcelain") == ""


def test_a_fetch_racing_another_task_is_retried_and_other_failures_are_not(monkeypatch, tmp_path):
    calls = []

    def flaky(repo, *args):
        calls.append(args)
        if len(calls) < 3:
            raise workspace.WorkspaceFailed(
                "git fetch --quiet in x: error: cannot lock ref 'refs/remotes/origin/main'"
            )
        return ""

    monkeypatch.setattr(workspace, "_git", flaky)
    workspace.fetch(tmp_path, sleep=lambda _: None)
    assert len(calls) == 3

    def denied(repo, *args):
        raise workspace.WorkspaceFailed("git fetch --quiet in x: Permission denied (publickey)")

    monkeypatch.setattr(workspace, "_git", denied)
    with pytest.raises(workspace.WorkspaceFailed, match="publickey"):
        workspace.fetch(tmp_path, sleep=lambda _: None)


@pytest.mark.skipif(shutil.which("mise") is None, reason="needs mise")
def test_run_in_finds_any_mise_config_not_only_mise_toml(tmp_path):
    """mise reads .config/mise.toml, .mise.toml, mise.local.toml and more: ask mise, not a file list."""
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "mise.toml").write_text('[env]\nCFL_PROBE = "from-mise"\n')
    try:
        assert workspace.run_in(tmp_path, "echo ${CFL_PROBE:-none}").stdout.strip() == "from-mise"
    finally:
        subprocess.run(
            ["mise", "trust", "--untrust", "--quiet", str(tmp_path / ".config" / "mise.toml")], check=False
        )


def test_run_in_with_a_log_streams_each_line_as_it_comes_and_keeps_all_output(tmp_path):
    lines = []
    done = workspace.run_in(tmp_path, "echo one; echo two >&2; exit 3", log=lines.append)
    assert lines == ["one", "two"] and done.returncode == 3
    assert "one" in done.stdout and "two" in done.stdout

    lines.clear()
    worker = threading.Thread(
        target=workspace.run_in,
        args=(tmp_path, "echo first; while [ ! -f go ]; do sleep 0.05; done; echo second"),
        kwargs={"log": lines.append},
    )
    worker.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and "first" not in lines:
        time.sleep(0.05)
    still_running = worker.is_alive()
    (tmp_path / "go").touch()
    worker.join(timeout=10)
    assert "first" in lines[:1] and still_running, "the first line was logged while the command ran"
    assert lines[-1] == "second"


def test_run_in_with_a_log_masks_secrets_and_times_out_like_subprocess_run(tmp_path):
    lines = []
    workspace.run_in(tmp_path, "echo GH_TOKEN=abc123", log=lines.append)
    assert lines == ["GH_TOKEN=***"]
    with pytest.raises(subprocess.TimeoutExpired) as slow:
        workspace.run_in(tmp_path, "echo started; exec sleep 5", timeout=1, log=lines.append)
    assert "started" in slow.value.output


def test_run_in_with_a_log_times_out_on_time_even_when_a_grandchild_keeps_the_output_open(tmp_path):
    lines = []
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as slow:
        workspace.run_in(tmp_path, "echo started; sleep 5 & wait", timeout=1, log=lines.append)
    assert time.monotonic() - started < 3, "killing the shell is not waiting for what it left running"
    assert "started" in slow.value.output


def test_run_in_without_mise_runs_the_command_plainly(tmp_path, monkeypatch):
    (tmp_path / "mise.toml").write_text("[tools]\n")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # no mise here
    done = workspace.run_in(tmp_path, "echo plain")
    assert done.returncode == 0 and done.stdout.strip() == "plain"


def test_a_context_repo_with_work_of_its_own_is_not_moved_by_the_next_prepare(repos):
    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    sib = repos / "home/work/t-1/sibling"
    (sib / "notes.txt").write_text("mine")
    seed = repos / "seed/sibling"
    (seed / "NEWS.md").write_text("moved on")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "move on")
    git(seed, "push", "-q", "origin", "main")
    head = git(sib, "rev-parse", "HEAD")

    workspace.prepare("t-1", "acme/app", log=lambda _: None)
    assert git(sib, "rev-parse", "HEAD") == head
    assert (sib / "notes.txt").read_text() == "mine"
