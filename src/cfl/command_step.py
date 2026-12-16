"""Your own pipeline step (pipelines.yaml): its command, run in the unit's worktree like a FACTORY.md check.

It sees develop's commit: `{changed}` and `{changed:<glob>}` are the diff's files against the base, and a
command whose placeholders all come out empty is skipped (as checks does). A repo not in the step's
`repos` skips it. A failing command fails the step, so the task fails and a person can retry it, unless
the step says `on_fail: continue`: then it finishes with passed false, and the PR says so; or `on_fail:
develop`: it finishes with passed false and the pipeline gives develop another round with its output.
"""

import subprocess

from cfl import checks, factory_md, pipelines, workspace
from cfl.step_types import Context, Result

TAIL_LINES = 40


def run(ctx: Context, name: str, log=print) -> Result:
    step = pipelines.load().steps.get(name)
    if step is None:
        raise RuntimeError(f"the {name} step isn't in {pipelines.path()} any more")
    repo = ctx.conn.execute("SELECT repo FROM units WHERE id = %s", (ctx.unit_id,)).fetchone()[0]
    out = {"step": name, "command": step.run, "on_fail": step.on_fail}
    if step.repos and repo not in step.repos:
        return Result(out | {"skipped": f"{repo} isn't in its repos", "passed": True})
    repo_dir = workspace.unit_dir(ctx.conn, ctx.unit_id, log)
    command = step.run
    if checks.CHANGED.search(command):
        spec = factory_md.load(repo_dir)
        base = checks._git(repo_dir, "merge-base", f"origin/{spec.base_branch if spec else 'main'}", "HEAD").strip()
        changed = [f for f in checks._git(repo_dir, "diff", "--name-only", base, "HEAD").split() if (repo_dir / f).exists()]
        command = checks._with_changed(command, changed)
        if command is None:
            return Result(out | {"skipped": "no changed file fills its placeholders", "passed": True})
    log(f"{name}: {command}")
    try:
        done = workspace.run_in(repo_dir, command, timeout=step.timeout, log=log)
    except subprocess.TimeoutExpired:
        done = subprocess.CompletedProcess(command, 124, "", f"took over {step.timeout}s")
    tail = "\n".join(((done.stdout or "") + (done.stderr or "")).strip().splitlines()[-TAIL_LINES:])
    out |= {"command": command, "exit_code": done.returncode, "passed": done.returncode == 0, "tail": tail}
    if done.returncode != 0 and step.on_fail == "fail":
        raise RuntimeError(f"{name} failed (exit {done.returncode}): `{command}`\n{tail[-600:]}")
    return Result(out)
