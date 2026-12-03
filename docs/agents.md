# Agent backends: which CLI runs each step

Every model call goes through one function, `agents.ask`. The model setting picks the CLI:

```toml
# ~/.code-factory/config.toml
[models]
classify = "haiku"              # a bare name is Claude: claude -p --model haiku
plan     = "claude:opus"        # the same, spelled out
develop  = "codex:gpt-6-luna"      # OpenAI's Codex CLI: codex exec --model gpt-6-luna
review   = "opus"               # a different model family reviews the code
```

Model names change: `codex debug models` lists the ones your Codex account has. Or from your Claude, for every task from now on: `set_config("models.develop", "codex:gpt-6-luna")`.

Having one family write the code and another review it is a cheap way to catch what one model
misses about its own work.

## Backends

| | `claude` (default) | `codex` |
|---|---|---|
| CLI | [Claude Code](https://claude.com/claude-code), `claude -p` | [Codex CLI](https://developers.openai.com/codex), `codex exec` |
| Login | yours (`claude`) | yours (`codex login`) |
| Steps | all | all but the Linear and Slack ones (`models.linear`, `models.inputs`, and `models.wording` with `notify.via = "slack"`): they use claude.ai connectors |
| Edits limited to the worktree | per-tool permission rules | `--sandbox workspace-write` with `/tmp` and `$TMPDIR` taken out, so only the worktree is writable (plan, review and short calls run `read-only`) |
| Forbidden and decision paths | refused in the run | the run may write them; the commit puts them back and fails the step |
| Commands develop may run | only the repo's own check commands (FACTORY.md) | any command, inside that sandbox (network off by default) |
| Structured answers | `--json-schema` | `--output-schema` (strict; the factory adapts the schema) |
| Cost in USD, `limits.run_cost_usd` | recorded and enforced | not reported: tokens only, so costs show $0 and caps don't apply |
| Repo instructions | `CLAUDE.md`, `.claude/` | what Codex itself reads (`AGENTS.md`); the step's instructions go at the top of the prompt |
| Binary | `CFL_CLAUDE` (default `claude`) | `CFL_CODEX` (default `codex`) |

`cfl doctor` checks the CLI of every backend your `models.*` settings name.

### What "the commit enforces it" means

Claude Code can refuse an edit to a forbidden path while it runs. Codex can't, so for a backend
without per-path rules, develop checks the diff before committing. A change under a FACTORY.md
`forbidden_paths` glob, under one of the plan's operator paths, or anywhere in `.claude/` is put back
as it was, and the step fails with the paths named. Nothing is committed. The rest of the work stays
in the worktree for the next round.

Codex's sandbox usually stops the repo's own tests inside a develop run: `uv run pytest`, for one,
fails writing its cache in `~/.cache/uv`. So Codex codes without running the tests, and the factory's
checks step runs every check outside the sandbox afterwards: a change is never let through untested,
but a failing one costs a round.

### Checked against the real CLI

With codex-cli 0.173.0 (2026-12-03): a structured call (the strict schema round trip, token counts);
a develop run asked to also write outside its worktree, where Codex's default `workspace-write` let a
write to `/tmp` through (now closed: the factory turns those exceptions off, and home, `/tmp` and
`$TMPDIR` writes are refused); and a factory task end to end on factory-demo, with Claude Opus
planning and reviewing and Codex `gpt-6-luna` developing: the repo's checks passed and it became
[factory-demo#5](https://github.com/gilad201/factory-demo/pull/5) (develop: 426k tokens in, 7k out).

Changes under `.claude/` still work the way they do with Claude: through the `.cfl-claude/` stage,
shown to you as a diff to approve.

## Adding a backend

A backend is a module with an `ask` that takes `claude.ask`'s arguments and returns a `claude.Answer`
(see `src/cfl/codex.py`, about 200 lines):

1. Build the CLI's argv from the arguments it can honour. Refuse what it can't do safely: raise a
   `claude.ClaudeFailed` subclass (`connector_tools`, for example).
2. Run it with `claude.stream(argv, ...)`, which handles the JSON-lines stream, the deadline and
   killing a hung child.
3. Return the final text, the structured answer for `schema`, the model and the token counts.
4. Register it in `agents.BACKENDS` and `agents.BINARIES`. Add it to `agents.RULES` only if it
   enforces the allowed and disallowed tool rules inside the run.
5. Add tests with a fake `popen`, as `tests/test_codex.py` does. No test may run the real CLI.

Not yet built: Gemini CLI (no schema output, and replaced by Antigravity CLI for many accounts),
Aider, OpenCode, and any OpenAI-compatible endpoint. Pull requests welcome.
