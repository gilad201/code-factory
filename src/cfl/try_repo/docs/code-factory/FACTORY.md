---
version: 1
modes: [local]
base_branch: main
setup:
  - uv sync
checks:
  test: uv run pytest -q
  lint: uv run ruff check {changed:*.py}
test_one: uv run pytest -q {path}
acceptance: >-
  tests/ has one file per module (tests/test_core.py, tests/test_cli.py). A fix adds or changes a test
  that fails on the base commit and passes after.
forbidden_paths:
  - .github/**
  - uv.lock
decision_paths:
  - pyproject.toml
limits:
  new_dependencies: false
  max_files: 10
  max_changed_lines: 200
---

# Working in splitbill

- Money is int cents in `core.py`. Never use floats for amounts there.
- Shares must always add up to the total: a split that can't be even gives the extra cents to the
  first people, one cent each.
- Keep the CLI's plain output unchanged when adding options.
