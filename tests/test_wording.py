"""wording.line: `<type>: <what>`, with one type even when the model or the task's title already wrote one."""

import pytest

from cfl import claude, wording


def says(text):
    return lambda prompt, **kw: claude.Answer({"line": text}, "", "haiku", 0.0, 0, 0)


@pytest.mark.parametrize(
    ("kind", "written", "line"),
    [
        ("bug", "fix: distribute the remainder so shares sum to total", "fix: distribute the remainder so shares sum to total"),
        ("bug", "Fix(core): fix: keep cents.", "fix: keep cents"),
        ("feature", "feat!: add a --json flag", "feat: add a --json flag"),
        ("feature", "add a --json flag", "feat: add a --json flag"),
        ("chore", "fixture data for the tests", "chore: fixture data for the tests"),
    ],
)
def test_one_type_prefix(kind, written, line):
    assert wording.line(None, kind, "title", {}, "fallback", ask=says(written)) == line


def test_a_fallback_title_with_a_type_gets_no_second_one():
    def fails(prompt, **kw):
        raise claude.ClaudeFailed("no answer")

    assert wording.line(None, "bug", "title", {}, "fix: shares lose a cent", ask=fails) == "fix: shares lose a cent"
