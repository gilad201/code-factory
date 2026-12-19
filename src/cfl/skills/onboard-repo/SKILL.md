---
name: onboard-repo
description: Write or finish a repo's docs/code-factory/FACTORY.md — the contract the code factory follows in that repo (setup, test, lint and one-test commands, forbidden and decision paths, limits, and what is particular about working there). Use when onboarding a repo to code-factory, when `cfl doctor --repo` reports FACTORY.md missing or invalid, or when a FACTORY.md written from code-factory's template (cfl onboard --scaffold, or cfl try's override) should become the repo's own.
---

# Onboard a repo to the code factory

The factory develops in a repo only when the repo has `docs/code-factory/FACTORY.md`. Without one it
plans there but never opens a PR. The format is `docs/factory-md.md` in the code-factory repo, and
`src/cfl/factory_md.py` validates it: an unknown key is an error.

Work in the repo's own checkout. Never run anything that deploys, migrates or touches a shared
environment. Leave the result uncommitted for the developer to review, unless they ask you to commit
it on a branch.

## Step 1 — Read the repo

Read `CLAUDE.md`, `README.md`, the CI workflow files (`.github/workflows/*`), the package manifests and
lockfiles, and any toolchain pins (`mise.toml`, `.tool-versions`, `.nvmrc`, `.python-version`). CI is
the best evidence of the commands that really gate a merge.

## Step 2 — Find the commands, and prove them

Each command runs from the repo root in a **fresh** worktree:

```bash
git worktree add --detach /tmp/onboard-check origin/HEAD && cd /tmp/onboard-check
```

| Key | What to find | Prove it |
|---|---|---|
| `setup` | the steps that make a fresh clone testable (install, codegen, build shared packages first in a monorepo) | run them in order; each exits 0 |
| `checks.test` | the full test command CI runs | it passes on the base branch |
| `checks.lint` | the lint command CI runs. If CI lints only changed files, or the base doesn't pass repo-wide, use `{changed}` or `{changed:<glob>}` | it passes on the base branch |
| `checks.typecheck` | optional, when CI typechecks | it passes on the base branch |
| `test_one` | one test file, with `{path}` | run it on one real test file |
| `requires` | tools the machine needs (`docker info`, `pnpm --version`) | each exits 0 |

A command that fails on the untouched base branch is wrong for the factory: it would fail every
change. Fix the command or narrow it (`{changed}`), and say what you found.

Remove the worktree when done: `git worktree remove --force /tmp/onboard-check`.

## Step 3 — Paths and limits

- `forbidden_paths`: what the factory must never edit — CI config, lockfiles, generated code,
  vendored code, secrets, release files.
- `decision_paths`: where any change needs a person's decision before code — migrations and schema,
  auth and permissions, pricing and billing, public API shapes, defaults and thresholds, anything that
  changes what users see or what data means. When in doubt, list it.
- `limits`: keep `new_dependencies: false` unless the owners say otherwise.
- `context_repos`: sibling repos (owner/name) a change here usually needs to read first.
- `shared_paths`: files most tasks touch (a changelog), so two tasks may run together.
- `untested_paths`: parts of the repo with no test runner (a UI app with no tests). Without it, a change
  only there can never pass checks, because no test can be added to prove it.
- `blocked_skills` / `blocked_agents`: `.claude/` skills or agents that reach production or a live
  system; the factory removes them from its worktrees.

## Step 4 — The body

Below the frontmatter, a short section with only what an agent can't get from `CLAUDE.md`: where the
risky parts are, what a good change looks like here, what reviewers here reject. Link `CLAUDE.md`
rather than repeating it.

## Step 5 — Check it

```bash
cfl doctor --repo <path to the checkout>
```

It validates the file and runs `requires`. Fix anything it reports, then show the developer the file
and what you proved in Step 2.
