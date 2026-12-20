# `docs/code-factory/FACTORY.md`: the contract a repo gives the factory

One file per repo, committed in it or kept as your local override (`~/.code-factory/overrides/<repo folder>/`,
see [SETUP](SETUP.md#give-each-repo-a-factorymd) for which to pick). Without one the factory plans in the repo but
never opens a PR there. Start one with
`cfl onboard --scaffold`, finish it with the `onboard-repo` skill, then keep it current with the repo's
owners and the factory's learning step (as reviewed PRs).

**The starting point for any repo** is [code-factory's template](../src/cfl/factory_md_template.md). It
has safe defaults and best-practice working rules, and `cfl onboard --scaffold` fills in the commands the
repo's files show. It works as written. Keep it as your own override (only your factory follows it), or
commit it as `docs/code-factory/FACTORY.md` once it fits the repo, so everyone's factory does.

It has two parts: **YAML frontmatter that plain code reads** (commands, paths, limits), and a
**markdown body that the agent reads** (what is particular about working here).

## The frontmatter

```yaml
---
version: 1
modes: [local]              # which factory may work here (local)
base_branch: main

requires:                   # checks the machine must pass first (`cfl doctor` runs them)
  - git lfs version

setup:                      # run once in a fresh worktree, in order; must succeed
  - uv sync --group dev

checks:                     # run by plain code after develop; all must pass
  test: uv run pytest -q
  lint: uv run ruff check {changed}   # {changed}: the diff's files, when CI lints only those
  # typecheck: uv run mypy src     (optional)
test_one: uv run pytest -q {path}  # one test file, for "fails before, passes after"

acceptance: >-              # how a fix proves itself, for the develop step
  tests/ mirrors src/. A fix adds or changes a test that fails on the base commit and passes after.

forbidden_paths:            # the factory never edits these (globs, repo-relative)
  - scripts/migrations/**
  - .github/**
  - uv.lock

decision_paths:             # a change here always goes to a person: plan approval, never ai-merge
  - src/db/**

limits:
  new_dependencies: false   # adding a dependency is a person's decision
  max_files: 20             # per unit; more means the plan should split it
  max_changed_lines: 600   # added + removed lines outside test files

blocked_skills: [prod-env, run-prod]       # removed from the clone: they touch prod
blocked_agents: [custom-metrics-e2e]       # .claude/agents/<name>.md removed the same way
context_repos: [acme/shared-lib]                  # siblings to read first (a hint, not a limit)
shared_paths: [docs/CHANGELOG.md, "gen/**"]       # edited by most tasks: never count as overlap between tasks
untested_paths: ["apps/mobile/**"]                 # no test runner here: a change only here needs no acceptance test
---
```

| Key | Required | Read by | Meaning |
|---|---|---|---|
| `version` | yes | all | `1` |
| `modes` | no (`[local]`) | all | which factory may open PRs here: `local` (a developer's machine, their credentials). A mode not listed only plans |
| `base_branch` | no (`main`) | develop, PR | the branch fixes start from and target |
| `requires` | no | doctor, workspace | shell checks the machine must pass (a tool, a build flag); a failure stops the run before setup, with the check named |
| `setup` | yes | develop, checks | commands that make a fresh worktree ready to test |
| `checks.test` | yes | checks | the full test command; non-zero exit fails the run |
| `checks.lint` | yes | checks | the lint command; `{changed}` is replaced by the diff's changed files (quoted, filtered to existing files), and the check is skipped when there are none |
| `checks.typecheck` | no | checks | an extra check, when the repo has one |
| `test_one` | yes | checks | one test file, `{path}` substituted; proves fail-before / pass-after |
| `acceptance` | yes | plan, develop | how a change proves itself here |
| `forbidden_paths` | yes (may be `[]`) | develop, checks | never edited; a diff touching one fails the checks |
| `decision_paths` | yes (may be `[]`) | plan, gate | a change here always needs a person |
| `limits.*` | no | checks | bounds a diff must stay inside. `max_changed_lines` counts lines outside test files (`tests/`, `test_*.py`, `*_test.py`, `*.test.ts` and the like), so tests never push a diff over it |
| `blocked_skills` | no | workspace | `.claude/skills/<name>` removed from the clone |
| `blocked_agents` | no | workspace | `.claude/agents/<name>.md` removed from the clone (an agent that reaches prod or a live system) |
| `context_repos` | no | plan, workspace | `owner/repo` siblings a change here usually needs: read first. A hint, not a limit: the factory can read every onboarded repo checked out under `repos.root` |
| `untested_paths` | no | checks | parts of the repo with no test runner (a UI app with no tests). A change whose every code file is under these needs no acceptance test: checks lists the files as `manual_check`, the PR asks a person to check them in the running app, and every other check still runs. A change that also touches tested code still needs its test |
| `shared_paths` | no | plan, the tick | files most tasks edit, so two tasks in this repo may run together although both list them. Globs as in `forbidden_paths`; added to the defaults `README.md` and `docs/TODO.md`. Files here never count as overlap between tasks |

`{changed}` works in any `checks.*` command, and `{changed:<glob>}` keeps only matching files
(`ruff check {changed:*.py}`: a linter given a `.sql` or `.yaml` it can't parse fails on noise); a
check whose placeholders all come out empty is skipped. Use it when the base branch doesn't pass the
repo-wide command (CI lints changed files only): the factory must hold a diff to what CI holds it to,
not to debt it didn't add.

Rules: commands run from the repo root with the repo's toolchain (`mise`); every glob is relative to
the repo root; an unknown key is an error (a typo must not silently drop a rule).

## The body

Short, specific, and only what an agent can't get from `CLAUDE.md`: where the risky parts are, what
a good change here looks like, what reviewers here reject. Link `CLAUDE.md` instead of repeating it.

## Next to it

- `docs/code-factory/CLAUDE.md`: the repo's shared guide, **only when its root `CLAUDE.md` is each
  developer's own** (gitignored, so a worktree of main has none). The factory hands it to every run
  in that repo; a root `CLAUDE.md` in git wins, since Claude Code loads it by itself.

- `docs/code-factory/NAME.DEV.md`: one developer's learned facts about the repo (NAME is the repo's
  name, DEV the developer's handle), written by `cfl learn` through reviewed PRs. The factory reads
  every developer's file, so each developer's knowledge reaches everyone's runs.
- `docs/code-factory/NAME.md`: the index that links to every `NAME.DEV.md`, rebuilt by `cfl learn`.

- A developer's own FACTORY.md for a repo, with an optional `CLAUDE.md`, at
  `~/.code-factory/overrides/<repo folder name>/` (or `overrides.dir` / `overrides.repos.<repo>` in
  config.toml). It wins over the repo's FACTORY.md and
  `docs/code-factory/CLAUDE.md`. It is never in a worktree or a PR, though the PR body says when one
  was used. While it is on, `docs/code-factory/**` is forbidden in that repo whatever its
  `forbidden_paths` list: develop is denied it, a commit carrying it is refused, and checks fail it.
  `cfl override on|off|status` manages it ([SETUP.md](SETUP.md)).

- `docs/code-factory/<step>.md`: the repo's own instructions for a step (`plan`, `develop`,
  `review`, …), only where the repo differs from the defaults (`src/cfl/prompts/<step>.md`).
- `CODEOWNERS`: `docs/code-factory/` is instructions to an agent with write tools; give it an owner.
