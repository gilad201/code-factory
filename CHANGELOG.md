# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (while at 0.x, minor versions may break things).

## [Unreleased]

### Added

- Apache-2.0 license, NOTICE, contributing guide, security policy and code of conduct.
- CI on GitHub Actions (lint, tests against Postgres, build) and a tag-triggered PyPI release.
- Desktop notifications on Linux through `notify-send`.
- Agent backends: a model setting can name the CLI that runs it, `models.develop = "codex:gpt-6-luna"` for
  OpenAI's Codex CLI; a bare name is still Claude. For a backend without per-path rules, develop puts back
  and refuses changes to forbidden, operator and `.claude/` paths at commit. `cfl doctor` checks each named
  backend's CLI. See docs/agents.md.
- Several projects in one factory: `cfl onboard --project <id>` writes a `[projects.<id>]` table beside the
  `[project]`/`[repos]` pair (which stays a project). A task belongs to one project (`--project`, its GitHub
  issue's repo, or classify's pick); classify, plan and the guide are scoped to it.
- Your own pipelines: `~/.code-factory/pipelines.yaml` sets the steps per task kind and adds command steps
  of your own, run per repo after develop (again each round), with `{changed}`, `timeout`, `on_fail` and
  `repos`. The file is checked whole; `cfl doctor` reports it. See docs/pipelines.md.
- GitHub Issues as an input: `cfl claim github [LABELS]` turns labelled open issues in the allowed repos into
  tasks through `gh` alone (no model). The earliest `cfl claim` comment owns an issue, a claimed issue is
  assigned to you, and its PR says `Fixes owner/repo#N`.
- Postgres without Docker: `cfl up` runs the machine's own Postgres binaries in `~/.code-factory/pg/`
  when it finds them (`state.postgres`). Docker stays an option, and existing installs stay on it.

### Changed

- Codex runs that may edit no longer get Codex's default `/tmp` and `$TMPDIR` write access: only the
  worktree is writable (a real run wrote outside it). `effort = "max"` reaches Codex as max.
- Published on PyPI as `factory-floor` (`uv tool install factory-floor`). The command is still `cfl`.

## [0.1.0] - 2026-12-01

First version: the daemon, the pipeline (classify, plan, develop, review, checks, pr, ready, post,
learn), FACTORY.md, the dashboard, the MCP, `cfl onboard`, `cfl doctor`, Linear and Slack inputs,
and the `use-code-factory`, `onboard-repo` and `pr-review` skills.

[Unreleased]: https://github.com/gilad201/code-factory/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/gilad201/code-factory/releases/tag/v0.1.0
