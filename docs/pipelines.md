# Your own pipelines: `~/.code-factory/pipelines.yaml`

Each task kind has a built-in pipeline (the steps after classify):

| Kind | Built-in steps |
|---|---|
| bug, alert, feature | plan, develop, review, checks, pr, ready, learn |
| chore | develop, review, checks, pr, learn |
| pr-review | review, post |

`pipelines.yaml` changes them, and adds steps of your own: a command that runs in each repo's
worktree on develop's commit, like a FACTORY.md check.

```yaml
pipelines:
  feature: [plan, develop, review, checks, security, pr, ready, learn]
  chore: [develop, checks, pr]          # no review for chores
steps:
  security:
    run: semgrep --error --config auto {changed:*.py}
    timeout: 600         # seconds; default 1800
    on_fail: fail        # fail (default): the task fails, retry it; continue: noted on the PR, goes on
    repos: [acme/api]    # only these repos run it; default every repo
```

A kind you don't list keeps its built-in pipeline. The file is read when a task is classified (or
added with a kind), so a task keeps the pipeline it started with. `cfl doctor` shows what the file
changes, or what is wrong with it.

## Your steps

- **Where they run:** per repo, in the unit's worktree, after `develop`, and before `pr` so the PR can
  show the result. They run again in every develop round, like `checks`.
- **What they see:** `{changed}` and `{changed:<glob>}` become the diff's files against the base, as
  in FACTORY.md checks. A command whose placeholders all come out empty is skipped. A repo's mise
  toolchain is used when it pins one.
- **Failing:** with `on_fail: fail`, a non-zero exit fails the step and the task, with the command's
  last lines in the error. Fix the cause and `cfl retry` the task. With `on_fail: continue`, the step
  finishes and the PR lists it under "Your steps" as failed and let through.
- **Trust:** the command comes from your own file and runs as you, like the commands in FACTORY.md.

Use FACTORY.md `checks` for what a repo requires of every change (its tests and lint). Use your own
steps for what *you* want on top: a scanner, a build, a slower e2e suite, only in some repos.

## What the file is checked for

A mistake makes the whole file invalid, so a typo never quietly changes what a task does:

- kinds are the built-in ones, and steps are built-in or defined under `steps`, each listed once;
- the per-repo steps (develop, review, checks, pr, ready and yours) form one block, with plan before
  it and learn and post after it;
- review, checks and your steps come after develop, your steps come before pr, and ready needs pr
  before it;
- a step's name is a short lowercase word that isn't a built-in step's name, and its keys are `run`,
  `timeout`, `on_fail` and `repos`.

A task can still skip any step, yours included: `cfl add "..." --pipeline ...`, or `skip`/`only`
through the MCP.

## Not yet

- Steps of yours that run once for the task (before or after the repos' steps).
- Steps that run a model (an agent step with its own prompt).
- A failed step of yours sending the work back to develop, the way failed checks do.
