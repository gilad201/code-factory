# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (while at 0.x, minor versions may break things).

## [Unreleased]

### Added

- `cfl try`: see the factory work in a few minutes. It asks how: on a private demo repo it makes for
  you (`<you>/splitbill-try`, a Python CLI with a real bug), or on a repo of yours with a task you
  describe (a starting FACTORY.md goes to your overrides folder when the repo has none), or not at all.
  `--yes` is the demo without asking, `--repo R --task TEXT` is your repo without asking.
- `cfl status ID`: one task's steps, PRs, cost and what it waits for.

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

[Unreleased]: https://github.com/gilad201/code-factory/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/gilad201/code-factory/releases/tag/v0.1.0
