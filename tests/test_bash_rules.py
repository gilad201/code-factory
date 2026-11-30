"""develop.bash_rules: the Bash rules that let develop and review run a repo's own check commands."""

from types import SimpleNamespace

from cfl.develop import bash_rules


def _spec(test_one, **checks):
    return SimpleNamespace(checks=checks, test_one=test_one)


def test_a_plain_command_gets_its_command_and_subcommand():
    spec = _spec("uv run pytest -q {path}", test="uv run pytest -q", lint="uv run ruff check .")
    assert bash_rules(spec) == ["Bash(uv run *)"]


def test_an_env_prefix_is_kept_as_written_and_also_dropped():
    # core's FACTORY.md: the rule used to be `Bash(env uv *)`, which matches no command at all.
    env = "env PYTHONPATH=core_sdk/python/src:core_mcp/src"
    spec = _spec(
        f"{env} uv run pytest -q {{path}}",
        test=f"{env} uv run pytest tests -q",
        lint="git diff --check origin/main...HEAD",
    )
    assert bash_rules(spec) == [
        f"Bash({env} uv run *)",
        "Bash(git diff *)",
        "Bash(uv run *)",
    ]


def test_a_bare_assignment_prefix_is_kept_as_written_and_also_dropped():
    spec = _spec("CI=1 npm test -- {path}", test="CI=1 npm test")
    assert bash_rules(spec) == ["Bash(CI=1 npm test *)", "Bash(npm test *)"]


def test_shell_syntax_in_a_rule_drops_that_rule():
    # the prefix with `$(pwd)` would be no rule a model could match; the command without it is fine
    spec = _spec("make test-one P={path}", test="make $(TARGET) x", lint="FOO=$(pwd) make lint")
    assert bash_rules(spec) == ["Bash(make lint *)", "Bash(make test-one *)"]


def test_a_command_too_short_gets_no_rule():
    assert bash_rules(_spec("pytest", test="env A=1 pytest")) == []
