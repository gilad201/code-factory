---
# FACTORY.md: the contract this repo gives code-factory (format: docs/factory-md.md).
# Written from code-factory's template, with the commands guessed from the repo's files (${stack}).
# Every rule below is a safe default that works as is: make it this repo's own by editing it.
version: 1
modes: [local]
base_branch: ${base_branch}

setup:                      # run once in a fresh worktree, in order; each must succeed
${setup}

checks:                     # run after develop; each must pass before a PR opens
${checks}
test_one: ${test_one}       # one test file: a fix's test must fail before it and pass after
${untested}
acceptance: >-
  A bug fix adds or changes a test that fails on the base commit and passes after it. A feature adds
  tests for what it does, its edge cases and its errors. The existing tests and lint still pass.

forbidden_paths:            # never edited by the factory
  - .github/**              # CI and repo settings: a person changes those
  - .env
  - .env.*
  - "**/*.pem"
  - "**/*.key"
  - "**/secrets/**"
  - "**/*.lock"             # lockfiles change only with a dependency, which a person adds
  - "**/package-lock.json"
  - "**/pnpm-lock.yaml"
  - "**/go.sum"
  - "**/node_modules/**"
  - "**/vendor/**"

decision_paths:             # a change here always waits for a person's OK first
  - "**/migrations/**"      # data
  - "**/auth/**"            # who can do what
  - "**/Dockerfile*"        # how it runs
  - "**/*.tf"
  - package.json            # dependencies and scripts
  - pyproject.toml
  - go.mod
  - Cargo.toml
  - Gemfile

limits:
  new_dependencies: false   # a new dependency is a person's call
  max_files: 20             # bigger than this: split the task
  max_changed_lines: 600    # outside tests
---

# Working in this repo

## Changes

- Make the smallest change that does the task. No refactors, renames or reformatting of code the task
  doesn't need.
- Read the code around the change first, and follow what is already there: naming, structure, error
  handling, logging and test style win over your own preferences.
- Keep public interfaces working: CLI flags, API routes and payloads, exported functions, config keys
  and file formats. Change one only when the task asks, and say so in the PR.
- No new dependencies. If the task can't be done without one, ask.
- Never hand-edit generated files, lockfiles or vendored code.
- No secrets, tokens or personal data in code, tests, fixtures or logs.
- Leave no debug output, commented-out code or TODOs behind.

## Tests

- A bug fix starts with a test that reproduces the bug: it fails on the base commit and passes after.
- A feature comes with tests for its behaviour, its edge cases and its error paths.
- Put tests where this repo keeps them, written the way its tests are written.
- Never delete, skip or weaken a test to make it pass. If a test is wrong, say why in the PR.

## When unsure

- Ask rather than guess about product behaviour, data and migrations, security, money, or anything
  under the decision paths above.
- If the task turns out bigger than it looked, or touches far more files than expected, stop and say so.

## About this repo

<!-- Make this file the repo's own: what an agent can't learn from the code. Where the risky parts are,
what reviewers here reject, how to run it locally, which tests are slow or flaky. Link CLAUDE.md instead of
repeating it. Then commit it as docs/code-factory/FACTORY.md so everyone's factory follows it. -->
