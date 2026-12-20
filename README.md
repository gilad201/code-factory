# code-factory

[![CI](https://github.com/gilad201/code-factory/actions/workflows/ci.yml/badge.svg)](https://github.com/gilad201/code-factory/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/gilad201/code-factory/blob/main/LICENSE)
![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)
![Status: alpha](https://img.shields.io/badge/status-alpha-orange.svg)

A local code factory for your software projects. It takes a task (a sentence, a GitHub or Linear issue, a
PR to review), plans it, writes the code, reviews it, runs the repo's own checks and opens a draft PR. It
runs on your machine with your own Claude Code (and, for any step you choose, Codex) and `gh` logins,
and it stops and asks you wherever a person should decide. It never merges.

![code-factory taking a bug fix and a feature on the factory-demo repo, at once, to two pull requests](https://raw.githubusercontent.com/gilad201/code-factory/main/docs/demo.gif)

*Two tasks on [factory-demo](https://github.com/gilad201/factory-demo), a bug fix and a feature, run at
once and come back as two PRs ([fix](https://github.com/gilad201/factory-demo/pull/12),
[feature](https://github.com/gilad201/factory-demo/pull/13)). The few minutes of work in between are cut.
Recorded with [VHS](https://github.com/charmbracelet/vhs) from [docs/demo.tape](https://github.com/gilad201/code-factory/blob/main/docs/demo.tape).*

```
task → classify → plan → (you approve) → develop ⇄ review → checks → draft PR → ready → (you merge) → learn
```

- **Onboarded repos only.** `cfl onboard` sets which repos of your project the factory may touch, and
  `cfl onboard --project <id>` adds more projects to the same factory.
  Each repo's FACTORY.md gives its commands, forbidden paths and decision paths. Commit it to the repo
  (`docs/code-factory/FACTORY.md`) so everyone's factory follows it, or keep it as your own local
  override (`~/.code-factory/overrides/`) so the repo stays untouched.
- **Decisions stay human.** Plan approval, review disputes and merges are yours. Everything else is
  automatic, with a dashboard and an MCP so your own Claude can operate it for you.
- **It learns.** What you tell it on tasks becomes reviewed docs in the repo, read by every later run.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gilad201/code-factory/main/docs/board-dark.png">
  <img src="https://raw.githubusercontent.com/gilad201/code-factory/main/docs/board.png" alt="The dashboard's board: the next decision for you in front, the rest queued behind it, what finished today, and the line, each task a lane of its steps with the one it is at lit">
</picture>

*The dashboard: what needs you first, then every task as a lane of its steps. The tasks are made up
([docs/design/screenshots.py](https://github.com/gilad201/code-factory/blob/main/docs/design/screenshots.py) renders them).*

**Start here: [docs/SETUP.md](https://github.com/gilad201/code-factory/blob/main/docs/SETUP.md)**, the walkthrough from install to your first PR. To try it
on something safe first, fork [factory-demo](https://github.com/gilad201/factory-demo): a small repo
with a real bug and a missing feature, and a FACTORY.md ready to go.

## Why code-factory

- **Many tasks at once, without the babysitting.** Hand it a batch of tasks and do other work. Each
  task gets its own worktree, and you come back to a queue of decisions and draft PRs, not to terminals.
- **Your repo's rules, written down.** FACTORY.md says how to set up, test and lint each repo, which
  paths are off limits and which need a person. The factory proves its work with your own checks.
- **The right model, and agent, for each step.** A cheap model classifies, a strong one plans and
  reviews, another writes the code. Claude Code by default; Codex for any step you choose
  (`models.develop = "codex:gpt-6-luna"`), so one model family can review another's work ([docs/agents.md](https://github.com/gilad201/code-factory/blob/main/docs/agents.md)). Every step records its tokens and what they would cost at API prices (on a Claude subscription that's an estimate, not money spent per run), and a budget can cap each step.
- **When a step fails, take it over.** The failure comes to you with the step and the reason.
  `cfl attach <task>` opens that step's own session in the task's worktree. Fix it with the model; when
  you exit, your change is committed and the task goes on to review, checks and the PR.
- **Your pipeline.** Change the steps per task kind and add your own, a command (a scanner, a build, an
  e2e suite) or a model with your prompt (a security review, an accessibility pass), in
  `~/.code-factory/pipelines.yaml` ([docs/pipelines.md](https://github.com/gilad201/code-factory/blob/main/docs/pipelines.md)).
- **Local and private.** No server, no new account: your machine, your `claude` and `gh` logins, state
  in a local Postgres.

## When not to use it

- You want a fully autonomous agent that merges on its own. code-factory always stops for a person.
- You need to run it for a team on a shared server. It is built for one developer's machine.
- Your code isn't on GitHub, or you have no Claude Code login. Today it needs both: Codex can run
  steps, but Claude still runs the Linear and Slack ones and is the default. Other forges are on the roadmap.

## Requirements

macOS or Linux, [Claude Code](https://claude.com/claude-code) (`claude`, logged in),
[GitHub CLI](https://cli.github.com) (`gh`, logged in), [uv](https://docs.astral.sh/uv/) (it fetches Python
when yours is older than 3.13; pip on an older Python only says "No matching distribution"), and Postgres
(`brew install postgresql@17` or `apt install postgresql`; cfl runs its own server, no setup) or Docker.
`cfl doctor` checks Postgres, `claude`, `gh` and git.

## Try it first

```sh
uv tool install factory-floor
cfl try
```

`cfl try` asks how you want to try it:

1. **On a demo repo:** it makes a private `<you>/splitbill-try` on your GitHub (a small Python CLI with
   a real rounding bug), onboards it as its own project, starts the factory and hands it the bug. A few
   minutes later there's a PR in that repo.
2. **On a repo of yours:** give a checkout's path or `owner/name` and say what to do. A repo without a
   FACTORY.md gets a starting one guessed from its files, written to your own overrides folder
   (`~/.code-factory/overrides/`), not into the repo.
3. **Nothing.**

It shows what it will do before it does it. `cfl try --yes` is the demo without asking, and
`cfl try --repo R --task "..."` is option 2 without asking. Done with the demo? `cfl try --remove` takes its
clone, worktrees and project back out (it asks first). The GitHub repo stays; it prints the
`gh repo delete` command.

## Quick start

```sh
uv tool install factory-floor                            # the cfl command (or --editable . from a checkout)
cfl onboard                                              # your project's folder, repos, name
cfl onboard --scaffold --yes                             # a starting FACTORY.md where a repo has none
cfl up                                                   # Postgres (local or Docker), the daemon, the dashboard
claude mcp add --scope user cfl -- cfl mcp               # let your Claude operate it
cfl add "add CSV export to the reports page"             # or ask your Claude
```

The dashboard is at http://127.0.0.1:7600.

## Commands

| Action | Command |
|---|---|
| Onboard a project | `cfl onboard [--project ID] [--root DIR] [--repo R]... [--name N] [--about TEXT] [--guide FILE] [--scaffold] [--yes] [--dry-run]` |
| Try it | `cfl try` (asks) · `cfl try --yes` (the demo repo) · `cfl try --repo R --task TEXT` · `cfl try --remove` |
| Start / stop / restart | `cfl up` · `cfl down` · `cfl restart` (waits for running steps, then down and up) |
| Check the machine, a repo | `cfl doctor` · `cfl doctor --repo PATH` |
| Tasks (ID: the id or the short name) | `cfl add "text" [--project ID] [--pipeline plan,develop] [--explore]` · `cfl status [-s open] [-p PROJECT] [--json]` · `cfl status ID` · `cfl rename ID NAME` · `cfl tell ID TEXT` · `cfl skip ID STEP…` · `cfl unskip ID STEP…` · `cfl hold ID STEP…` · `cfl unhold ID` · `cfl redo ID STEP [--note T]` · `cfl add-step ID STEP [--after S]` · `cfl attach ID [STEP] [--explore]` (a failed task: fix the failed step) · `cfl ask ID QUESTION` · `cfl decisions [N]` · `cfl answer N TEXT` · `cfl retry ID` · `cfl accept ID --reason TEXT` · `cfl pause ID` · `cfl resume ID` · `cfl stop ID` · `cfl close ID --reason TEXT` |
| Work that comes to you | `cfl claim` · `cfl claim github [LABELS]` · `cfl claim linear [LABELS]` · `cfl claim slack CHANNEL [--kinds bug,task]` |
| Teach it | `cfl learn knowledge REPO` · `cfl learn tasks [--repo R]` |
| Settings | `cfl config` · `cfl config --init` (`~/.code-factory/config.toml`) |
| Your own FACTORY.md for a repo | `cfl override [on\|off\|status] [REPO]` |
| The MCP | `cfl mcp` (tools: `add_tasks`, `status`, `task`, `decisions`, `answer`, `set_pipeline`, `pause`, `resume`, `retry`, `accept_checks`, `close`, `stop`, `rename`, `tell`, `skip`, `unskip`, `hold`, `unhold`, `redo`, `add_step`, `ask`, `watch`, `costs`, `config`, `set_config`, `claims`, `run_claim`) |

Environment: `CFL_HOME` (default `~/.code-factory`), `CFL_PG_PORT` (7601), `CFL_DSN`,
`CFL_DASHBOARD_PORT` (7600), `CFL_REPOS_ROOT` (overrides `repos.root`), `CFL_DEVELOPER` (your tag).

## Skills

They ship with cfl. `cfl skills` links them into `~/.claude/skills/`:

| Skill | What it does |
|---|---|
| `use-code-factory` | your Claude operates the factory through its MCP: adds work, walks you through decisions |
| `onboard-repo` | writes or finishes a repo's `docs/code-factory/FACTORY.md`, proving each command |
| `pr-review` | reviews any PR in a throwaway worktree; the factory's review step runs the same skill headless |

## How it is built

`src/cfl/`: a Python package with no server beyond your machine.

- `agents.py` picks the agent CLI for each model call from the model's prefix: `claude.py` (default) or
  `codex.py` ([docs/agents.md](https://github.com/gilad201/code-factory/blob/main/docs/agents.md)).
- `projects.py` is which project each repo and task belongs to; `paths.known_repos()` is every project's repos.
- `pipelines.py` reads your `pipelines.yaml`; `command_step.py` and `agent_step.py` run your own steps.
- `pipeline.py` decides what a task does next. It is pure: no clock, no database, no processes.
- `daemon.py` runs the tick. Each step runs as `cfl run-step <id>` in its own process (`runner.py`).
- `steps.py` maps step names to handlers: `classify`, `plan`, `develop`, `review`, `checks`, `pr`,
  `ready`, `post` and `learn`.
- `workspace.py` gives each unit its own git worktree under `~/.code-factory/work/`.
- `factory_md.py` reads and validates a repo's FACTORY.md ([docs/factory-md.md](https://github.com/gilad201/code-factory/blob/main/docs/factory-md.md)).
- `schema.sql` is the state in Postgres. It is re-runnable, and its `events` table is append-only.
- `dashboard.py` serves the web UI on 127.0.0.1:7600, and `mcp_server.py` serves the MCP on stdio.
- `prompts/` holds the generic step instructions. A repo's `docs/code-factory/<step>.md` overrides them.

## Development

```bash
uv sync
uv run pytest -q                                         # the pg tests need `cfl up` or CFL_TEST_DSN
uv run --group lint ruff check .
```

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](https://github.com/gilad201/code-factory/blob/main/CONTRIBUTING.md); report security issues
as [SECURITY.md](https://github.com/gilad201/code-factory/blob/main/SECURITY.md) says. Changes are listed in [CHANGELOG.md](https://github.com/gilad201/code-factory/blob/main/CHANGELOG.md).

## License

[Apache License 2.0](https://github.com/gilad201/code-factory/blob/main/LICENSE). Copyright 2026 Gilad Wein. Third-party notices are in [NOTICE](https://github.com/gilad201/code-factory/blob/main/NOTICE).
