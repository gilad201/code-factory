# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (while at 0.x, minor versions may break things).

## [Unreleased]

### Changed

- The docs present a repo's FACTORY.md as a choice: committed in the repo (everyone's factory follows
  it) or kept as your local override (only yours does), with when to pick each.

## [0.4.6] - 2026-12-20

### Changed

- `cfl status <task>` and the README say a task's cost is at API prices: on a subscription it's an
  estimate, not money spent per run.

## [0.4.5] - 2026-12-20

### Fixed

- `cfl status <task>` no longer shows "waiting for you" on a task that is done (its PR merged).
- `cfl skills` names `claude mcp add` only when your Claude doesn't have the cfl MCP yet.
- `cfl doctor` says "1 repo", not "1 repos".

## [0.4.4] - 2026-12-20

### Added

- `cfl skills` links the Claude skills that ship with cfl (use-code-factory, pr-review, onboard-repo)
  into `~/.claude/skills`; `cfl doctor` says when they aren't. No code-factory checkout needed.

### Fixed

- An install from PyPI failed every review step ("no .claude/skills/pr-review/SKILL.md beside cfl"): the
  skills weren't in the package. They ship in it now.

- A gate turned on after its step was passed (a project's `plan_approval` switched back on) no longer
  stops a task that already went on, to approve a plan whose work is done.

## [0.4.3] - 2026-12-17

### Fixed

- PR titles no longer come out as `fix: fix: ...` when the task's title or the model already wrote a type.
- `cfl up` with no Postgres binaries and no Docker says what to install, instead of a traceback.
- `cfl doctor` gives Linux install hints on Linux (apt, Docker), not Homebrew's and Docker Desktop's.
- `cfl status` says what a waiting task waits for ("waits for you: review and merge the PR"), not the
  decision's internal name.
- The README's images and links work on PyPI (they were relative to the repo).

### Changed

- The demo GIF is recorded again on the current version.

## [0.4.2] - 2026-12-16

### Changed

- Python 3.13 is supported: `requires-python` is now `>=3.13` (it was 3.14), and CI runs the tests on
  both.

## [0.4.1] - 2026-12-16

### Added

- `on_fail: develop` for your own steps in `pipelines.yaml` (#23): a failure goes back to develop with the
  step's output (the command's last lines, or an agent step's findings), like failed checks, for up to
  `limits.cycles` rounds; then the task fails and waits for you.

## [0.4.0] - 2026-12-16

### Added

- A failed task is something for you to act on, with the step it failed at: on the board (Fix it, Retry,
  Accept the checks, Close it), in `cfl decisions` and in the MCP's `decisions()` (`failed`, with its actions).
  `cfl attach ID` on it opens the failed step to fix it: its own Claude session (a copy) when it kept one,
  else a new session told the failure. What you change is committed as your develop round and the task goes
  on; with no change it offers a retry. Plan opens read-only.
- Every Claude step keeps its session for `cfl attach`: review and your agent steps too, and a run that
  failed. `cfl attach ID review` and `cfl attach ID <agent step>` open read-only. A task's kept sessions are
  deleted once it's over (closed, stopped, or done with no PR open); your own attach sessions stay.
- Agent steps in `pipelines.yaml`: a step with `prompt: prompts/x.md` (and an optional `model:`) runs a model
  with your prompt on the unit's change, read-only, like review: a security review, an accessibility pass, a
  docs check. A blocking or should-fix finding fails it; `on_fail: continue` lists the findings on the PR
  instead. See docs/pipelines.md.

### Fixed

- A done task shows its last step (`8/8 learn`), not the ready step of a rework round that came after learn.

## [0.3.0] - 2026-12-16

### Added

- `cfl status --project ID` lists one project's tasks, and `cfl status --json` prints the tasks (id, name, state,
  reason, title, project, where it is) and the daemon's state as JSON, for scripts. Both work with `--state`.
- `cfl --version`.
- `cfl try --remove` takes the demo back out: its clone, its tasks' worktrees and `[projects.try]`, once no
  try task is open (it asks first). The GitHub repo stays; it prints `gh repo delete` for you.

### Fixed

- Saying what's wrong with a ready PR (`pr_human_review`, anything but approved) sends it back to develop with
  your words, as you'd expect: review, checks and pr push the fix to the same PR, and it asks you again. It used
  to close the task as done and drop the answer. A conflict the recheck found with the moved base is resolved in
  that develop round. `cfl redo ID develop` also opens a done task whose PR is still open.

### Changed

- The board says only `safe to restart: no` while steps run; what runs is in its tooltip, so the factory's
  state keeps to its two rows.

## [0.2.1] - 2026-12-16

### Changed

- The board: a row behind the front card is one short line (for example `table-output: splitbill-try #5 is
  ready for review`), a lane waiting for you says what for (`waits for you to merge splitbill-try #6`,
  `waits for you to approve the plan`), and the factory's state sits in two rows, the second quieter
  (safe to restart, claims, today's cost).

## [0.2.0] - 2026-12-16

### Added

- A new dashboard look, from a style guide (`docs/design/style-guide.md`). The main page is a board: the
  one thing that needs you now in front (with its button), the rest behind it oldest first, what finished
  today with its PRs and cost, and the line, each open task as a lane of its steps with the one it's at lit
  (running, waiting for you, failed, next) and filters by group and project. State is a lamp (shape and
  colour) on every page instead of emoji; light and dark themes; the task page has its own lane.
- Steering a task while it runs: `cfl tell ID TEXT` sends your note, which a running Claude plan, develop
  or review gets at its next tool call (the next run reads it otherwise), and each step says what it did
  about it. `cfl skip` / `cfl unskip` change the steps, even mid-run; skipping review or checks keeps the
  PR a draft that says so. `cfl hold ID STEP...` (or `cfl add --stop-after`) stops after those steps with
  a `checkpoint` decision: continue, skip steps, or a note. `cfl tell --allow PATH --limit KEY=VALUE` lifts
  a FACTORY.md rule you name for that task only; the PR lists it. The same in the MCP (`tell`, `skip`,
  `unskip`, `hold`, `unhold`). Plan and develop now keep their Claude sessions; review's aren't kept.
- `cfl redo ID STEP [--note TEXT]` runs plan, develop, review or checks again with your note (plan and
  develop as a new round; the rest follows and the PR updates), and `cfl add-step ID STEP [--after STEP]`
  adds a step. Also in the MCP (`redo`, `add_step`).
- An `explore` step (`cfl add --explore`, or `cfl add-step ID explore`): a read-only run before plan that
  finds where the code is, what matters, the options and the questions, then stops at a checkpoint so you
  can attach to it (`cfl attach ID explore`) or add notes. Plan builds on it. `cfl ask ID QUESTION` asks
  the task's latest saved session (a read-only copy, which looks at the code again rather than answering
  from memory) without stopping it; what it costs counts in the task's cost. Also in the MCP (`ask`).
- The dashboard steers too: a task's page has redo (with a note), ask (with past questions and answers) and
  add-step forms, shows what explore found, and a checkpoint shows what its step did with your notes. The
  `use-code-factory` skill knows the steering tools and when the developer's words call for each.
- `cfl attach ID [plan|develop]`: continue a step's Claude session yourself, as a fork (plan read-only), or
  `--explore` with a read-only session of your own. The task waits meanwhile; on exit your develop changes
  go to review and checks as a develop round by you, and what you decided becomes notes you approve.
  If a step is running it offers to wait (the task paused meanwhile), and it resumes the task however it
  ends (Ctrl-C, a closed terminal).
- `cfl decisions [N]` lists what waits for you (with N, a plan's full text) and `cfl answer N TEXT` answers it.

- Every task has a short name, like `split-rounding`: made from its text when it is added, then by
  classify. `cfl rename ID NAME` (and the MCP's `rename`) gives it your own, which classify keeps. Every
  command and MCP tool that takes a task takes its name too, and status, the dashboard and notifications
  show it. `cfl up` names the tasks from before names from their titles.
- Where a task is in its pipeline, as `step 2/10 · plan`: in `cfl status`, `cfl status ID` (the pipeline
  with the current step marked), the MCP's status, and the dashboard.

## [0.1.1] - 2026-12-15

### Added

- `cfl try`: see the factory work in a few minutes. It asks how: on a private demo repo it makes for
  you (`<you>/splitbill-try`, a Python CLI with a real bug), or on a repo of yours with a task you
  describe (a starting FACTORY.md goes to your overrides folder when the repo has none), or not at all.
  `--yes` is the demo without asking, `--repo R --task TEXT` is your repo without asking.
- `cfl status ID`: one task's steps, PRs, cost and what it waits for.
- A FACTORY.md template (`src/cfl/factory_md_template.md`): safe defaults and working rules for any
  repo. `cfl onboard --scaffold` and `cfl try` fill it with the commands the repo's files show, now on
  evidence only (a `lint` script, ruff in pyproject, ...), for npm, pnpm, yarn, bun, uv, pip, Go,
  Cargo, Ruby and Makefiles. A repo with no test command gets `untested_paths: ["**"]`, so the scaffold
  works as written instead of failing its checks.

### Fixed

- `cfl status` shows a task from before projects under its repo's project, not `[?]`.

## [0.1.0] - 2026-12-03

The first public release. Install it with `uv tool install factory-floor`; the command is `cfl`.

### The factory

- A daemon on your machine takes tasks (a sentence, a GitHub or Linear issue, a Slack request, a PR to
  review) through classify, plan, develop, review, checks, pr, ready and learn, and opens draft PRs.
  It stops for a person at plan approval, review disputes and merges, and it never merges.
- `docs/code-factory/FACTORY.md` per repo: its setup, test and lint commands, forbidden and decision
  paths and limits. `cfl onboard`, `cfl doctor` and the `onboard-repo` skill write and check it.
- A dashboard on 127.0.0.1:7600, and an MCP so your own Claude can operate the factory
  (`use-code-factory` skill). The `pr-review` skill is the review step's checklist.
- What you tell it on tasks becomes reviewed docs in the repo (`learn`), read by every later run.

### Adjustable

- Agent backends: a model setting names the CLI that runs it. A bare name is Claude Code, and
  `codex:<model>` is OpenAI's Codex CLI, so one family can write the code and another review it. For a
  backend without per-path rules, develop puts back and refuses changes to forbidden, operator and
  `.claude/` paths at commit, and Codex runs with only the worktree writable. See docs/agents.md.
- Your own pipelines: `~/.code-factory/pipelines.yaml` sets the steps per task kind and adds command
  steps of your own, run per repo after develop. See docs/pipelines.md.
- Several projects in one factory: `cfl onboard --project <id>`. A task belongs to one project, and
  classify, plan and the guide are scoped to it. A project can have its own models, effort, gates and
  limits (`[projects.<id>.models]` and so on), and the dashboard filters tasks by project.

### Inputs and notifications

- `cfl claim github [LABELS]`: labelled GitHub issues become tasks through `gh` alone (no model). The
  earliest `cfl claim` comment owns an issue, and the PR says `Fixes owner/repo#N`.
- `cfl claim linear` and `cfl claim slack`, through your claude.ai connectors.
- Desktop notifications on macOS and Linux (`notify-send`), or Slack.

### Running it

- Postgres without Docker: `cfl up` runs your machine's own Postgres binaries in `~/.code-factory/pg/`
  when it finds them. Docker and an external `CFL_DSN` work too.
- Apache-2.0. CI on GitHub Actions (lint, tests against Postgres, build), and a tag-triggered PyPI release.

[Unreleased]: https://github.com/gilad201/code-factory/compare/v0.4.6...HEAD
[0.4.6]: https://github.com/gilad201/code-factory/compare/v0.4.5...v0.4.6
[0.4.5]: https://github.com/gilad201/code-factory/compare/v0.4.4...v0.4.5
[0.4.4]: https://github.com/gilad201/code-factory/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/gilad201/code-factory/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/gilad201/code-factory/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/gilad201/code-factory/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/gilad201/code-factory/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/gilad201/code-factory/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/gilad201/code-factory/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/gilad201/code-factory/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/gilad201/code-factory/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/gilad201/code-factory/releases/tag/v0.1.0
