"""codex exec: the argv for each kind of call, the JSONL stream read into an Answer, strict schemas, and
every way a call can fail named."""

import io
import json
import os
import pathlib

import pytest

from cfl import codex

SCHEMA = {
    "type": "object",
    "properties": {"kind": {"type": "string"}, "note": {"type": "string"}},
    "required": ["kind"],
    "additionalProperties": False,
}


class Child:
    def __init__(self, stdout, code):
        self.stdout = io.StringIO(stdout)
        self.returncode = code

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


def events(message='{"kind": "bug", "note": null}', extra=()):
    return [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "turn.started"},
        {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "bash -lc ls", "status": "in_progress"}},
        {"type": "item.completed", "item": {"id": "i2", "type": "file_change", "changes": [{"path": "/w/src/a.py", "kind": "update"}]}},
        *extra,
        {"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": message}},
        {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 50, "reasoning_output_tokens": 20}},
    ]


def fake(stream, code=0, seen=None):
    def popen(argv, **kw):
        if seen is not None:
            seen.append((argv, kw))
            schema_at = argv.index("--output-schema") + 1 if "--output-schema" in argv else None
            if schema_at:
                seen.append(json.loads(pathlib.Path(argv[schema_at]).read_text()))
        kw["stderr"].write(b"boom")
        return Child("".join(json.dumps(e) + "\n" for e in stream), code)

    return popen


def test_a_minimal_call_is_read_only_ephemeral_and_ignores_the_users_codex_config():
    seen = []
    answer = codex.ask("p", model="gpt-6-luna", system="be brief", schema=SCHEMA, popen=fake(events(), seen=seen))
    argv, _ = seen[0]
    assert argv[0] == os.environ["CFL_CODEX"] and argv[1] == "exec"
    for flag in ("--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check"):
        assert flag in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--model") + 1] == "gpt-6-luna"
    assert argv[-1].startswith("<instructions>\nbe brief\n</instructions>") and argv[-1].endswith("\n\np")
    assert seen[1]["required"] == ["kind", "note"] and seen[1]["properties"]["note"]["type"] == ["string", "null"]
    assert answer.structured == {"kind": "bug"}, "the null the strict schema allowed is dropped again"
    assert answer.model == "codex:gpt-6-luna" and not answer.cost_usd
    assert (answer.tokens_in, answer.tokens_out) == (1000, 70)


def test_a_develop_call_may_write_in_its_worktree_and_a_plan_may_not(tmp_path):
    seen = []
    common = {"model": "gpt-6-luna", "minimal": False, "cwd": tmp_path, "tools": ("Read", "Edit", "Bash"), "effort": "max"}
    codex.ask("p", **common, popen=fake(events("done"), seen=seen))
    argv = seen[0][0]
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"
    assert argv[argv.index("--cd") + 1] == str(tmp_path)
    assert "model_reasoning_effort=max" in argv
    assert "sandbox_workspace_write.exclude_slash_tmp=true" in argv
    assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in argv
    seen.clear()
    codex.ask("p", **common, permission_mode="plan", popen=fake(events("done"), seen=seen))
    assert seen[0][0][seen[0][0].index("--sandbox") + 1] == "read-only"
    assert "sandbox_workspace_write.exclude_slash_tmp=true" not in seen[0][0]


def test_the_binary_comes_from_cfl_codex(monkeypatch):
    monkeypatch.setenv("CFL_CODEX", "/opt/codex")
    seen = []
    codex.ask("p", model="m", popen=fake(events("hi"), seen=seen))
    assert seen[0][0][0] == "/opt/codex"


def test_a_connector_call_is_refused_before_anything_runs():
    with pytest.raises(codex.CodexFailed, match="claude backend"):
        codex.ask("p", model="m", connector_tools=("mcp__claude_ai_Linear__get_issue",), popen=None)


@pytest.mark.parametrize(
    ("stream", "code", "why"),
    [
        (events(extra=[{"type": "turn.failed", "error": {"message": "rate limited"}}]), 1, "rate limited"),
        ([{"type": "error", "message": "not logged in"}], 1, "not logged in"),
        ([{"type": "thread.started"}], 2, "exited 2: boom"),
        (events("not json"), 0, "no structured output"),
    ],
)
def test_every_failure_is_a_codex_failed_that_says_why(stream, code, why):
    with pytest.raises(codex.CodexFailed, match=why):
        codex.ask("p", model="m", schema=SCHEMA, popen=fake(stream, code))


def test_codex_failed_is_handled_wherever_claude_failed_is():
    from cfl import claude

    assert issubclass(codex.CodexFailed, claude.ClaudeFailed)


def test_the_log_says_what_the_run_does_never_what_it_read(tmp_path):
    lines = []
    codex.ask("p", model="m", cwd=tmp_path, popen=fake(events("all good")), log=lines.append)
    assert lines[0] == "codex: started"
    assert "Bash: bash -lc ls" in lines
    assert "Edit /w/src/a.py" in lines
    assert "says: all good" in lines
    assert lines[-1] == "done: 1000 tokens in, 50 out"


def test_strict_schema_leaves_a_strict_schema_alone_and_reaches_nested_objects():
    strict = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}
    assert codex.strict_schema(strict) == (strict, False)
    nested = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"enum": ["a", "b"]}}, "required": ["x"]}}},
        "required": ["items"],
    }
    out, changed = codex.strict_schema(nested)
    item = out["properties"]["items"]["items"]
    assert changed and item["required"] == ["x", "y"] and item["additionalProperties"] is False
    assert item["properties"]["y"] == {"anyOf": [{"enum": ["a", "b"]}, {"type": "null"}]}
    assert codex.drop_nulls({"items": [{"x": 1, "y": None}]}, nested) == {"items": [{"x": 1}]}
    assert nested["properties"]["items"]["items"]["required"] == ["x"], "the caller's schema is untouched"
