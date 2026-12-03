"""Which backend runs a call: the model's prefix, Claude by default, and calls a backend can't keep refused."""

import pytest

from cfl import agents, claude, config


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("sonnet", ("claude", "sonnet")),
        ("claude:opus", ("claude", "opus")),
        ("codex:gpt-6-luna", ("codex", "gpt-6-luna")),
        ("claude-opus-5-5", ("claude", "claude-opus-5-5")),
        ("us.anthropic.claude-sonnet-5-5:0", ("claude", "us.anthropic.claude-sonnet-5-5:0")),
    ],
)
def test_the_prefix_names_the_backend_and_a_bare_name_is_claude(model, expected):
    assert agents.split(model) == expected


def test_an_unknown_backend_is_refused():
    with pytest.raises(agents.UnknownBackend, match="known: claude, codex"):
        agents.split("gemini:pro")


def test_ask_calls_the_backend_with_the_bare_model(monkeypatch):
    calls = []
    monkeypatch.setitem(agents.BACKENDS, "codex", lambda prompt, **kw: calls.append((prompt, kw)) or "answer")
    assert agents.ask("p", model="codex:gpt-6-luna", schema={"type": "object"}) == "answer"
    assert calls == [("p", {"model": "gpt-6-luna", "schema": {"type": "object"}})]


def test_a_connector_call_needs_claude(monkeypatch):
    monkeypatch.setitem(agents.BACKENDS, "codex", lambda *a, **kw: pytest.fail("must not run"))
    with pytest.raises(claude.ClaudeFailed, match="need a claude model"):
        agents.ask("p", model="codex:gpt-6-luna", connector_tools=("mcp__claude_ai_Slack__x",))


def test_only_claude_enforces_tool_rules_in_the_run():
    assert agents.enforces_rules("opus") and not agents.enforces_rules("codex:gpt-6-luna")


@pytest.mark.parametrize("value", ["codex:gpt-6-luna", "claude:opus", "haiku"])
def test_a_model_setting_takes_any_known_backend(value):
    config.check("models.develop", value)


@pytest.mark.parametrize(
    ("key", "value", "why"),
    [
        ("models.develop", "gemini:pro", "unknown agent backend"),
        ("models.develop", "", "expected a model name"),
        ("models.develop", 3, "expected a model name"),
        ("models.linear", "codex:gpt-6-luna", "claude.ai connectors"),
        ("models.inputs", "codex:gpt-6-luna", "claude.ai connectors"),
    ],
)
def test_a_model_setting_that_cant_run_is_refused(key, value, why):
    with pytest.raises(config.Invalid, match=why):
        config.check(key, value)
