"""doctor: every failure names its fix; a repo's `requires` run in the repo; optional misses only warn."""

import os
import subprocess

from cfl import doctor

FACTORY = """---
version: 1
requires:
  - has-tool
  - missing-tool
setup: ["true"]
checks: {test: "true", lint: "true"}
test_one: "true {path}"
acceptance: x
forbidden_paths: []
decision_paths: []
---
"""


def done(code=0, out="", err=""):
    return subprocess.CompletedProcess("x", code, out, err)


def test_a_missing_tool_fails_with_its_fix(tmp_path, monkeypatch):
    checks = {
        c.name: c for c in doctor.machine(lambda cmd: done(1) if "lfs" in cmd else done(0, "v1"), tmp_path)
    }
    assert not checks["git-lfs"].ok and "brew install git-lfs" in checks["git-lfs"].detail
    assert checks["docker"].ok and checks["docker"].detail == "v1"
    assert "Linear key" not in checks, "Linear goes through the developer's claude.ai connector: no key"


def test_a_repo_runs_its_requires_in_the_repo_and_names_the_failure(tmp_path):
    (tmp_path / "docs/code-factory").mkdir(parents=True)
    (tmp_path / "docs/code-factory/FACTORY.md").write_text(FACTORY)
    seen = []

    def run(command, cwd):
        seen.append(cwd)
        return done(0) if command == "has-tool" else done(1, err="nope: no drawtext")

    checks = doctor.repo(tmp_path, run)
    assert [c.ok for c in checks] == [True, True, False]
    assert checks[2].detail == "nope: no drawtext"
    assert seen == [tmp_path, tmp_path]


def test_a_repo_without_factory_md_is_a_warning_not_a_failure(tmp_path):
    (check,) = doctor.repo(tmp_path)
    assert not check.ok and not check.required


def test_doctor_lists_overrides_with_their_paths_and_says_when_factory_md_comes_from_one(tmp_path):
    from test_factory_md import GOOD, override, write_config

    from cfl import config, paths

    root = paths.home() / "overrides"
    override(root / "core")
    override(root / "web.off")
    checks = {c.name: c for c in doctor.machine(lambda cmd: done(0, "v1"), tmp_path, repos={})}
    check = checks["overrides"]
    assert check.ok and not check.required
    assert (
        f"dir {root}" in check.detail
        and f"on: core ({root / 'core'}" in check.detail
        and "off: web" in check.detail
    )

    write_config(f'[overrides]\ndir = "{tmp_path}/elsewhere"\n')
    detail = {c.name: c for c in doctor.machine(lambda cmd: done(0), tmp_path, repos={})}["overrides"].detail
    assert detail.startswith(f"dir {tmp_path}/elsewhere") and detail.endswith("none")

    config.file_path().unlink()
    override(root / "bad", GOOD.replace("version: 1", "version: 2"))
    bad = {c.name: c for c in doctor.machine(lambda cmd: done(0), tmp_path, repos={})}["overrides"]
    assert not bad.ok and not bad.required and "invalid" in bad.detail

    check = doctor.repo(tmp_path / "core", lambda command, cwd: done(0))[0]
    assert check.ok and "local override" in check.detail and str(root / "core/FACTORY.md") in check.detail


def test_a_cloud_only_repo_fails_locally(tmp_path):
    (tmp_path / "docs/code-factory").mkdir(parents=True)
    (tmp_path / "docs/code-factory/FACTORY.md").write_text(
        FACTORY.replace("version: 1", "version: 1\nmodes: [cloud]").replace("  - missing-tool\n", "")
    )
    checks = doctor.repo(tmp_path, lambda c, cwd: done(0))
    assert any(c.name == "mode" and not c.ok for c in checks)


def test_git_lfs_and_mise_only_warn_when_missing(tmp_path):
    checks = {
        c.name: c
        for c in doctor.machine(
            lambda cmd: done(1) if ("lfs" in cmd or "mise" in cmd) else done(0, "v1"), tmp_path
        )
    }
    for name in ("git-lfs", "mise"):
        assert not checks[name].ok and checks[name].required is False, name
    assert checks["docker"].required is True


def test_a_checkout_behind_origin_main_reports_the_factory_md_there(tmp_path):
    def git(*args, cwd=tmp_path / "repo"):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(tmp_path / "repo")], check=True, capture_output=True
    )
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, capture_output=True)
    (other / "docs/code-factory").mkdir(parents=True)
    (other / "docs/code-factory/FACTORY.md").write_text(FACTORY.replace("  - missing-tool\n", ""))
    git("add", ".", cwd=other)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x", cwd=other)
    git("push", "-q", "origin", "HEAD:main", cwd=other)
    git("fetch", "-q", "origin")

    checks = doctor.repo(tmp_path / "repo", lambda command, cwd: done(0))
    assert checks[0].ok and "on origin/main; not in your checkout yet" in checks[0].detail


def test_a_backend_named_by_a_model_setting_must_be_installed(tmp_path):
    from cfl import config

    config.file_path().parent.mkdir(parents=True, exist_ok=True)
    config.file_path().write_text('[models]\ndevelop = "codex:gpt-6-luna"\n')
    codex = os.environ["CFL_CODEX"]  # the sealed stub's path

    def run(cmd):
        return done(127) if cmd == f"{codex} --version" else done(0, "v1")

    checks = {c.name: c for c in doctor.machine(run, tmp_path, repos={})}
    assert not checks["codex"].ok and checks["codex"].required and "codex login" in checks["codex"].detail


def test_no_backend_check_when_every_model_is_claude(tmp_path):
    names = {c.name for c in doctor.machine(lambda cmd: done(0, "v1"), tmp_path, repos={})}
    assert "codex" not in names
