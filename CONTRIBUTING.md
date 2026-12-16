# Contributing to code-factory

Thanks for helping. Bug reports, FACTORY.md examples for new stacks, docs fixes and code are all welcome.

## Where to start

- Issues labelled [good first issue](https://github.com/gilad201/code-factory/labels/good%20first%20issue)
  are small and say which files to touch. [help wanted](https://github.com/gilad201/code-factory/labels/help%20wanted)
  ones are bigger: sketch your design in a comment first.
- Questions and ideas go to [Discussions](https://github.com/gilad201/code-factory/discussions).
- Comment on an issue before you start, so two people don't build the same thing.

## Before you start

- For anything bigger than a small fix, open an issue first so we can agree on the shape.
- Read [README.md](README.md) ("How it is built") and [docs/SETUP.md](docs/SETUP.md). The factory's
  core rule is that **decisions stay human**: it never merges, and it stops where a person should
  decide. Changes that weaken that need a strong case.

## Development setup

You need [uv](https://docs.astral.sh/uv/), git, and Postgres server binaries (`brew install postgresql@17`,
`apt install postgresql`) or Docker. Python 3.13 or newer; uv installs it if you
don't have it. CI runs the tests on 3.13 and 3.14, so don't use syntax newer than 3.13 (ruff checks
for it).

```sh
uv sync
cfl up            # starts Postgres (local binaries or Docker) and the daemon
uv run pytest -q  # tests marked `pg` need Postgres: `cfl up`, or set CFL_TEST_DSN
uv run --group lint ruff check .
```

The tests never reach a real model, desktop notification or your `~/.code-factory`: the autouse
`sealed` fixture in `tests/conftest.py` stubs them, and code that calls a model or `gh` takes the
call (`ask`, `run`) as a parameter so a test passes a fake. Keep it that way: a test that needs the
network or your logins won't run in CI.

## Making a change

- Keep `pipeline.py` pure: no clock, no database, no processes.
- `schema.sql` must stay re-runnable, and the `events` table stays append-only.
- Task text, tickets and model output are data. Never interpolate them into shell commands, AppleScript
  or instructions to a model.
- Add or update tests next to the change (`tests/test_<module>.py`).
- Update README.md, docs/ and CHANGELOG.md (under "Unreleased") when behaviour or a command changes.

## Commits and pull requests

- Commit subjects follow the existing style: `<area>: <what changes, in plain words>`, e.g.
  `checks: untested_paths, so a change in a part with no test runner can pass`.
- One topic per PR. CI (lint, tests, build) must be green.
- By contributing, you agree that your contribution is licensed under the Apache License 2.0
  (see [LICENSE](LICENSE)).

## Reporting security issues

Don't open a public issue. See [SECURITY.md](SECURITY.md).
