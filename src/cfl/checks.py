"""checks: plain code, no model. Is the unit's diff one the repo would accept?

1. The diff: not empty, no forbidden path, within the limits; the decision paths it touches noted.
2. The acceptance test: with the fix reverted it fails, with the fix it passes (develop.md, step 4). A change
   whose every code file is under FACTORY.md `untested_paths` (no test runner there) needs none; its files
   are recorded as `manual_check`, for a person to check in the running app.
3. The repo's own checks: test, lint ({changed} = the diff's files), typecheck.

A failure is a finished step with `passed: false` and every reason: the tick sends the unit back to
develop for another round with them.
"""

import fnmatch
import re
import shlex
import subprocess
from pathlib import Path

from cfl import develop, factory_md, steer, workspace
from cfl.step_types import Context, Result

TEST_FILE = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]+\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$")
TAIL = 15
CHANGED = re.compile(r"\{changed(?::([^}]+))?\}")  # {changed}, or {changed:*.py} for some files only


def run(ctx: Context, log=print) -> Result:
    repo_dir, brief_tests = _unit(ctx, log)
    spec = steer.for_task(ctx.conn, ctx.task_id, factory_md.load(repo_dir))  # with the rules the developer lifted
    return Result(check(repo_dir, spec, brief_tests, log=log))


def check(repo_dir: Path, spec: factory_md.FactoryMd, brief_tests: list[str] = (), log=None) -> dict:
    base = _git(repo_dir, "merge-base", f"origin/{spec.base_branch}", "HEAD").strip()
    changed = [f for f in _git(repo_dir, "diff", "--name-only", base, "HEAD").split() if f]
    # max_changed_lines bounds the code to review; test lines don't count, so more tests never fail it
    code_lines, test_lines = 0, 0
    for line in _git(repo_dir, "diff", "--numstat", base, "HEAD").splitlines():
        a, r, path = line.split("\t", 2)
        lines = (int(a) if a.isdigit() else 0) + (int(r) if r.isdigit() else 0)
        if TEST_FILE.search(path):
            test_lines += lines
        else:
            code_lines += lines
    out = {
        "base": base,
        "changed_files": changed,
        "lines_changed": code_lines + test_lines,
        "test_lines_changed": test_lines,
        "decision_paths_touched": [f for f in changed if factory_md.matches(f, spec.decision_paths)],
        "results": [],
        "failures": [],
    }
    failures = out["failures"]
    if not changed:
        failures.append("develop changed nothing")
        return {**out, "passed": False}
    if forbidden := [f for f in changed if factory_md.matches(f, spec.forbidden_paths)]:
        failures.append(f"forbidden paths changed: {', '.join(forbidden)}")
    limits = spec.limits
    if (cap := limits.get("max_files")) and len(changed) > cap:
        failures.append(f"{len(changed)} files changed; the limit is {cap} (split the plan)")
    if (cap := limits.get("max_changed_lines")) and code_lines > cap:
        failures.append(f"{code_lines} lines changed outside tests; the limit is {cap}")

    tests = _acceptance_tests(changed, brief_tests)
    code = [f for f in changed if not TEST_FILE.search(f)]
    if not tests and code and spec.untested_paths and all(factory_md.matches(f, spec.untested_paths) for f in code):
        # FACTORY.md says this part of the repo has no test runner: no test can prove the change, so a
        # person checks it in the running app (the PR says so); every other check still runs
        out["manual_check"] = sorted(code)
    elif not tests:
        failures.append("no acceptance test in the diff: a fix adds or changes a test that fails without it")
    else:
        failures += _fails_before_passes_after(repo_dir, spec, base, changed, tests, out["results"], log=log)

    for name in ("test", "lint", "typecheck"):
        command = spec.checks.get(name)
        if command is None:
            continue
        if CHANGED.search(command):
            command = _with_changed(command, [f for f in changed if (repo_dir / f).exists()])
            if command is None:
                continue
        if log:
            log(f"{name}: {command}")
        ok = _record(out["results"], name, workspace.run_in(repo_dir, command, log=log))
        if not ok:
            failures.append(f"{name} failed: `{command}`")
    return {**out, "passed": not failures}


def _with_changed(command: str, present: list[str]) -> str | None:
    """Each {changed} / {changed:<glob>} replaced by the diff's files (matching the glob); None (skip the
    check) when no placeholder has a file: a linter given a .sql or .yaml it can't parse fails on noise."""
    filled = []

    def files(match: re.Match) -> str:
        glob = match.group(1)
        picked = [
            f
            for f in present
            if glob is None or fnmatch.fnmatch(f, glob) or fnmatch.fnmatch(Path(f).name, glob)
        ]
        filled.extend(picked)
        return " ".join(shlex.quote(f) for f in picked)

    command = CHANGED.sub(files, command)
    return command if filled else None


def _fails_before_passes_after(repo_dir, spec, base, changed, tests, results, log=None) -> list[str]:
    failures = []
    source = [f for f in changed if f not in tests]
    if source:
        reverse = subprocess.run(
            ["git", "-C", str(repo_dir), "diff", base, "HEAD", "--", *source], capture_output=True, check=True
        ).stdout
        subprocess.run(
            ["git", "-C", str(repo_dir), "apply", "-R"], input=reverse, capture_output=True, check=True
        )
    try:
        # Python caches bytecode by mtime and size: a reverted file written in the same second as the fix,
        # and the same size, would leave a stale cache the "with the fix" run then trusts.
        no_cache = {"PYTHONDONTWRITEBYTECODE": "1"}
        before = []
        for t in tests:
            if log:
                log(f"before the fix: {_one(spec, t)}")
            done = workspace.run_in(repo_dir, _one(spec, t), env=no_cache, log=log)
            before.append(_record(results, f"before the fix: {t}", done))
    finally:
        subprocess.run(["git", "-C", str(repo_dir), "checkout", "--", "."], capture_output=True, check=True)
        subprocess.run(
            ["git", "-C", str(repo_dir), "clean", "-fdq", "--", *source], capture_output=True, check=False
        )
    if all(before):
        failures.append("the acceptance test passes without the fix: it doesn't test the change")
    after = []
    for t in tests:
        if log:
            log(f"with the fix: {_one(spec, t)}")
        after.append(
            _record(results, f"with the fix: {t}", workspace.run_in(repo_dir, _one(spec, t), log=log))
        )
    if not all(after):
        failures.append("the acceptance test fails with the fix")
    return failures


def _one(spec: factory_md.FactoryMd, test: str) -> str:
    return spec.test_one.replace("{path}", shlex.quote(test))


def _acceptance_tests(changed: list[str], brief_tests: list[str]) -> list[str]:
    named = {re.split(r"::|\s", t, maxsplit=1)[0] for t in brief_tests}
    tests = [f for f in changed if f in named]
    return tests or [f for f in changed if TEST_FILE.search(f)]


def _record(results: list, name: str, done: subprocess.CompletedProcess) -> bool:
    tail = (done.stdout + done.stderr).strip().splitlines()[-TAIL:]
    results.append({
        "check": name,
        "ok": done.returncode == 0,
        "exit": done.returncode,
        "tail": "\n".join(tail),
    })
    return done.returncode == 0


def _unit(ctx: Context, log=print) -> tuple[Path, list[str]]:
    repo_dir = workspace.unit_dir(ctx.conn, ctx.unit_id, log)
    brief = develop.brief(ctx)
    return repo_dir, [a["test"] for a in brief.get("acceptance", [])]


def _git(repo_dir: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args], capture_output=True, text=True, check=True
    ).stdout
