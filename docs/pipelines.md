# Your own pipelines: `~/.code-factory/pipelines.yaml`

Each task kind has a built-in pipeline (the steps after classify):

| Kind | Built-in steps |
|---|---|
| bug, alert, feature | plan, develop, review, checks, pr, ready, learn |
| chore | develop, review, checks, pr, learn |
| pr-review | review, post |

`pipelines.yaml` changes them, and adds steps of your own that run in each repo's worktree on
develop's commit: a command, like a FACTORY.md check, or a model with your own prompt.

```yaml
pipelines:
  feature: [plan, develop, review, checks, security, pr, ready, learn]
  chore: [develop, checks, pr]          # no review for chores
steps:
  security:
    run: semgrep --error --config auto {changed:*.py}
    timeout: 600         # seconds; default 1800
    on_fail: develop     # fail (default): the task fails; continue: noted on the PR, goes on; develop: develop fixes it
    repos: [acme/api]    # only these repos run it; default every repo
  a11y:
    prompt: prompts/a11y.md   # a model with your prompt (relative to ~/.code-factory)
    model: opus               # or codex:<model>; default: the task's review model
    on_fail: continue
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
  last lines in the error. The task waits for you: `cfl attach` it to fix the cause, or `cfl retry` it.
  With `on_fail: continue`, the step finishes and the PR lists it under "Your steps" as failed and let
  through.
- **Sent back to develop:** with `on_fail: develop`, a failure works like failed `checks`: develop gets
  another round with the step's output (the command and its last lines, or an agent step's findings),
  then review, checks and your steps run again. After `limits.cycles` rounds the task fails and waits
  for you; a retry then gives develop one more round. Use it for failures develop can fix (a scanner, a
  linter, an agent review), not for ones it can't (credentials, a flaky service).
- **Trust:** the command comes from your own file and runs as you, like the commands in FACTORY.md.

## Agent steps

A step with `prompt:` instead of `run:` runs a model with your prompt: a security review, an accessibility
pass, a docs check.

- **Read-only:** it gets review's tools: read and search the worktree, and `git diff`, `log` and `show`.
  It can't write or run anything else. On Codex it runs in the read-only sandbox.
- **What it sees:** your prompt file as its instructions; the change (`git diff base..HEAD`), the task's
  text and develop's brief; and your notes (`cfl tell`), like any model step.
- **Its verdict:** it answers with a summary and findings, each `blocking`, `should-fix` or `nit`. As in
  review, the factory decides: a blocking or should-fix finding fails the step, nits don't. `on_fail`
  works as for commands. With `continue`, the PR lists the findings under "Your steps"; with `develop`,
  develop fixes them in another round.
- **Model and cost:** `model` takes any backend (`opus`, `codex:<model>`); without it, the task's review
  model. A run is capped by `limits.run_cost_usd.review` and the step's `timeout`. `cfl doctor` checks the
  CLI of the backend it names.

A prompt that works well says what to look for and what counts as a problem, for example:

```markdown
Check the change for accessibility problems in the UI it touches: missing labels and alt text,
colour-only meaning, keyboard traps, focus order. A problem the change brings is should-fix;
something that was there before isn't a finding.
```

Use FACTORY.md `checks` for what a repo requires of every change (its tests and lint). Use your own
steps for what *you* want on top: a scanner, a build, a slower e2e suite, only in some repos.

## What the file is checked for

A mistake makes the whole file invalid, so a typo never quietly changes what a task does:

- kinds are the built-in ones, and steps are built-in or defined under `steps`, each listed once;
- the per-repo steps (develop, review, checks, pr, ready and yours) form one block, with plan before
  it and learn and post after it;
- review, checks and your steps come after develop, your steps come before pr, and ready needs pr
  before it;
- a step's name is a short lowercase word that isn't a built-in step's name, and its keys are `run` or
  `prompt` (one of them), `model` (with `prompt`), `timeout`, `on_fail` and `repos`;
- a prompt file exists, and a model names a known backend.

A task can still skip any step, yours included: `cfl add "..." --pipeline ...`, or `skip`/`only`
through the MCP.

## Not yet

- Steps that run once for the whole task, across its repos (an e2e suite over both, a notification with
  every PR link). Planned as subtasks: a main task whose children each make one PR, with the main's own
  steps after them. See docs/design/subtasks.md.
