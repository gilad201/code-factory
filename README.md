# code-factory

A local code factory for one software project. It takes a task (a sentence, a Linear issue, a PR to
review), plans it, writes the code, reviews it, runs the repo's own checks and opens a draft PR. It
runs on your machine under your own Claude Code and `gh` logins, and it stops and asks you wherever a
person should decide. It never merges.

```
task → classify → plan → (you approve) → develop ⇄ review → checks → draft PR → ready → (you merge) → learn
```

- **Onboarded repos only.** `cfl onboard` sets which repos of your project the factory may touch.
  Each repo's `docs/code-factory/FACTORY.md` gives its commands, forbidden paths and decision paths.
- **Decisions stay human.** Plan approval, review disputes and merges are yours. Everything else is
  automatic, with a dashboard and an MCP so your own Claude can operate it for you.
- **It learns.** What you tell it on tasks becomes reviewed docs in the repo, read by every later run.

**Start here: [docs/SETUP.md](docs/SETUP.md)**, the walkthrough from install to your first PR.

## Quick start

```sh
uv tool install --editable .                             # the cfl command, from this checkout
cfl onboard                                              # your project's folder, repos, name
cfl onboard --scaffold --yes                             # a starting FACTORY.md where a repo has none
cfl up                                                   # Postgres in docker, the daemon, the dashboard
claude mcp add --scope user cfl -- cfl mcp               # let your Claude operate it
cfl add "add CSV export to the reports page"             # or ask your Claude
```

The dashboard is at http://127.0.0.1:7600.

## Commands

| Action | Command |
|---|---|
| Onboard a project | `cfl onboard [--root DIR] [--repo R]... [--name N] [--about TEXT] [--guide FILE] [--scaffold] [--yes] [--dry-run]` |
| Start / stop / restart | `cfl up` · `cfl down` · `cfl restart` (waits for running steps, then down and up) |
| Check the machine, a repo | `cfl doctor` · `cfl doctor --repo PATH` |
| Tasks | `cfl add "text" [--pipeline plan,develop]` · `cfl status [-s open]` · `cfl retry ID` · `cfl accept ID --reason TEXT` · `cfl pause ID` · `cfl resume ID` · `cfl stop ID` · `cfl close ID --reason TEXT` |
| Work that comes to you | `cfl claim` · `cfl claim linear [LABELS]` · `cfl claim slack CHANNEL [--kinds bug,task]` |
| Teach it | `cfl learn knowledge REPO` · `cfl learn tasks [--repo R]` |
| Settings | `cfl config` · `cfl config --init` (`~/.code-factory/config.toml`) |
| Your own FACTORY.md for a repo | `cfl override [on\|off\|status] [REPO]` |
| The MCP | `cfl mcp` (tools: `add_tasks`, `status`, `task`, `decisions`, `answer`, `set_pipeline`, `pause`, `resume`, `retry`, `accept_checks`, `close`, `stop`, `watch`, `costs`, `config`, `set_config`, `claims`, `run_claim`) |

Environment: `CFL_HOME` (default `~/.code-factory`), `CFL_PG_PORT` (7601), `CFL_DSN`,
`CFL_DASHBOARD_PORT` (7600), `CFL_REPOS_ROOT` (overrides `repos.root`), `CFL_DEVELOPER` (your tag).

## Skills

In `.claude/skills/`, to symlink into `~/.claude/skills/`:

| Skill | What it does |
|---|---|
| `use-code-factory` | your Claude operates the factory through its MCP: adds work, walks you through decisions |
| `onboard-repo` | writes or finishes a repo's `docs/code-factory/FACTORY.md`, proving each command |
| `pr-review` | reviews any PR in a throwaway worktree; the factory's review step runs the same skill headless |

## How it is built

`src/cfl/`: a Python package with no server beyond your machine.

- `pipeline.py` decides what a task does next. It is pure: no clock, no database, no processes.
- `daemon.py` runs the tick. Each step runs as `cfl run-step <id>` in its own process (`runner.py`).
- `steps.py` maps step names to handlers: `classify`, `plan`, `develop`, `review`, `checks`, `pr`,
  `ready`, `post` and `learn`.
- `workspace.py` gives each unit its own git worktree under `~/.code-factory/work/`.
- `factory_md.py` reads and validates a repo's FACTORY.md ([docs/factory-md.md](docs/factory-md.md)).
- `schema.sql` is the state in Postgres. It is re-runnable, and its `events` table is append-only.
- `dashboard.py` serves the web UI on 127.0.0.1:7600, and `mcp_server.py` serves the MCP on stdio.
- `prompts/` holds the generic step instructions. A repo's `docs/code-factory/<step>.md` overrides them.

## Development

```bash
uv sync
uv run pytest -q                                         # the pg tests need `cfl up` or CFL_TEST_DSN
uv run --group lint ruff check .
```

## Status

Private for now; no licence has been chosen yet.
