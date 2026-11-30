"""claude -p: the argv for each shape, every way a call can fail named, and the stream of events a running
call writes to the caller's log."""

import io
import json
import shlex
import threading
import time

import pytest

from cfl import claude

OK = {
    "is_error": False,
    "result": '{"kind": "bug"}',
    "structured_output": {"kind": "bug"},
    "total_cost_usd": 0.0003,
    "modelUsage": {
        "claude-haiku-5-5": {"inputTokens": 2, "cacheCreationInputTokens": 1191, "outputTokens": 221}
    },
}
INIT = {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"}
ASSISTANT = {"type": "assistant", "message": {"content": [{"type": "text", "text": "looking"}]}}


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


def fake(reply, code=0, seen=None):
    """A popen whose child has already printed its stream: init, an assistant turn, then the result."""

    def popen(argv, **kw):
        if seen is not None:
            seen.append((argv, kw))
        kw["stderr"].write(b"boom")
        if isinstance(reply, str):
            return Child(reply, code)
        events = [INIT, ASSISTANT, {"type": "result", **reply}]
        return Child("".join(json.dumps(e) + "\n" for e in events), code)

    return popen


def test_a_minimal_call_has_no_tools_no_mcp_no_settings_and_reads_the_structured_output():
    seen = []
    answer = claude.ask("p", model="haiku", system="s", schema={"type": "object"}, popen=fake(OK, seen=seen))
    argv = seen[0][0]
    assert argv[1:3] == ["-p", "--model"] and argv[-1] == "p"
    assert argv[argv.index("--output-format") + 1] == "stream-json" and "--verbose" in argv
    for flag in (
        "--tools",
        "--strict-mcp-config",
        "--setting-sources",
        "--disable-slash-commands",
        "--json-schema",
    ):
        assert flag in argv
    assert answer.structured == {"kind": "bug"} and answer.model == "claude-haiku-5-5"
    assert answer.tokens_in == 1193 and answer.tokens_out == 221 and answer.cost_usd == pytest.approx(0.0003)


def test_a_project_session_loads_the_repo_but_nothing_of_the_developers_and_no_hooks():
    seen = []
    claude.ask(
        "p",
        model="opus",
        minimal=False,
        tools=("Read", "Grep"),
        permission_mode="plan",
        effort="high",
        max_budget_usd=3,
        popen=fake(OK, seen=seen),
    )
    argv = seen[0][0]
    assert argv[argv.index("--setting-sources") + 1] == "project"
    assert argv[argv.index("--settings") + 1] == '{"disableAllHooks": true}' and "--strict-mcp-config" in argv
    assert (
        argv[argv.index("--tools") + 1] == "Read,Grep" and argv[argv.index("--permission-mode") + 1] == "plan"
    )
    assert argv[argv.index("--effort") + 1] == "high" and argv[argv.index("--max-budget-usd") + 1] == "3"
    assert "--disable-slash-commands" not in argv, "the repo's skills load"


def test_a_connector_call_loads_the_claude_ai_connectors_and_may_use_only_the_named_tools():
    seen = []
    answer = claude.ask(
        "p",
        model="haiku",
        schema={"type": "object"},
        connector_tools=("mcp__claude_ai_Linear__get_issue",),
        popen=fake(OK, seen=seen),
    )
    argv = seen[0][0]
    assert "--strict-mcp-config" not in argv, "that flag would hide the claude.ai connectors"
    assert "--tools" not in argv, "any --tools list hides the claude.ai connectors"
    assert argv[argv.index("--allowedTools") + 1] == "ToolSearch,mcp__claude_ai_Linear__get_issue"
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert "--disable-slash-commands" in argv
    assert answer.structured == {"kind": "bug"}


@pytest.mark.parametrize(
    ("reply", "code", "why"),
    [
        ("not json", 1, "exited 1: boom"),
        ({"is_error": True, "result": "Not logged in"}, 1, "Not logged in"),
        ({**OK, "structured_output": None}, 0, "no structured output"),
    ],
)
def test_a_call_that_fails_says_why(reply, code, why):
    seen = []
    with pytest.raises(claude.ClaudeFailed, match=why):
        claude.ask("p", model="haiku", schema={"type": "object"}, popen=fake(reply, code, seen))
    assert "stream-json" in seen[0][0]


def test_a_timeout_is_a_failure_not_a_hang(tmp_path, monkeypatch):
    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\nexec sleep 5\n")
    slow.chmod(0o755)
    monkeypatch.setenv("CFL_CLAUDE", str(slow))
    started = time.monotonic()
    with pytest.raises(claude.ClaudeFailed, match="took over"):
        claude.ask("p", model="haiku", timeout=1)
    assert time.monotonic() - started < 4


def test_a_timeout_holds_even_when_a_grandchild_keeps_the_output_open(tmp_path, monkeypatch):
    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\nsleep 5 &\nwait\n")
    slow.chmod(0o755)
    monkeypatch.setenv("CFL_CLAUDE", str(slow))
    started = time.monotonic()
    with pytest.raises(claude.ClaudeFailed, match="took over"):
        claude.ask("p", model="haiku", timeout=1)
    assert time.monotonic() - started < 3


def test_commands_the_permissions_refused_are_kept():
    reply = {
        **OK,
        "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "cd local && uv run pytest"}}],
    }
    assert claude.ask("p", model="haiku", popen=fake(reply)).denied == ("cd local && uv run pytest",)
    assert claude.ask("p", model="haiku", popen=fake(OK)).denied == ()
    edit = {
        **OK,
        "permission_denials": [{"tool_name": "Edit", "tool_input": {"file_path": "migrations/001.sql"}}],
    }
    assert claude.ask("p", model="haiku", popen=fake(edit)).denied == ("migrations/001.sql",)


def test_a_running_call_writes_each_event_to_the_log_before_it_ends(tmp_path, monkeypatch):
    tool_turn = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": str(tmp_path / "local/src/cfl/ops.py")}},
                {"type": "tool_use", "name": "Bash", "input": {"command": "uv run pytest -q"}},
                {"type": "text", "text": "reading the code"},
            ]
        },
    }
    result = {"type": "result", "subtype": "success", **OK}

    def emit(event):
        return f"printf '%s\\n' {shlex.quote(json.dumps(event))}\n"

    stub = tmp_path / "stub"
    stub.write_text(
        "#!/bin/sh\n"
        + emit(INIT)
        + emit(tool_turn)
        + 'while [ ! -f "$GO" ]; do sleep 0.05; done\n'
        + emit(result)
    )
    stub.chmod(0o755)
    monkeypatch.setenv("CFL_CLAUDE", str(stub))
    go = tmp_path / "go"
    monkeypatch.setenv("GO", str(go))

    lines, answers = [], []
    worker = threading.Thread(
        target=lambda: answers.append(
            claude.ask("p", model="haiku", schema={"type": "object"}, cwd=tmp_path, log=lines.append)
        )
    )
    worker.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not {"Read local/src/cfl/ops.py", "Bash: uv run pytest -q"} <= set(lines):
        time.sleep(0.05)
    still_running = worker.is_alive()
    go.touch()
    worker.join(timeout=10)

    assert {"Read local/src/cfl/ops.py", "Bash: uv run pytest -q"} <= set(lines)
    assert still_running, "the lines were written while the call ran"
    (answer,) = answers
    assert answer.structured == {"kind": "bug"} and answer.model == "claude-haiku-5-5"
    assert answer.tokens_in == 1193 and answer.tokens_out == 221 and answer.cost_usd == pytest.approx(0.0003)
    assert lines[0] == "claude: claude-haiku-5-5 started" and lines[-1].startswith("done: success")


def test_event_lines_name_the_tool_and_its_main_argument_but_never_contents_or_secrets(tmp_path):
    def tools(*uses):
        content = [{"type": "tool_use", "name": n, "input": i} for n, i in uses]
        return claude.event_lines({"type": "assistant", "message": {"content": content}}, tmp_path)

    assert tools(("Write", {"file_path": str(tmp_path / "src/x.py"), "content": "FILE BODY"})) == ["Write src/x.py"]
    edit = tools(("Edit", {"file_path": "/elsewhere/y.py", "old_string": "OLD TEXT", "new_string": "NEW TEXT"}))
    assert edit == ["Edit /elsewhere/y.py"]
    assert tools(("Grep", {"pattern": "foo", "path": str(tmp_path / "src")})) == ["Grep foo in src"]
    assert tools(("Grep", {"pattern": "foo"})) == ["Grep foo"]
    assert tools(("Glob", {"pattern": "**/*.py"})) == ["Glob **/*.py"]
    assert tools(("WebFetch", {"url": "https://x.dev/a", "prompt": "p"})) == ["WebFetch https://x.dev/a"]
    assert tools(("StructuredOutput", {"summary": "SECRET PLAN"})) == ["StructuredOutput"]
    assert tools(("mcp__linear__get_issue", {"id": "ALI-1"})) == ["mcp__linear__get_issue"]
    assert tools(("Bash", {"command": "uv  run\n  pytest"})) == ["Bash: uv run pytest"]

    token = "ghp_" + "a1B2c3D4e5" * 3 + "xyz123"
    secret_lines = tools(
        ("Bash", {"command": 'curl -H "Authorization: Bearer abc.def" https://x'}),
        ("Bash", {"command": f"GH_TOKEN={token} gh pr list"}),
        ("Bash", {"command": "git clone https://me:hunter2@github.com/a/b"}),
    )
    assert secret_lines == [
        'Bash: curl -H "Authorization: Bearer ***" https://x',
        "Bash: GH_TOKEN=*** gh pr list",
        "Bash: git clone https://***@github.com/a/b",
    ]
    assert "abc.def" not in "".join(secret_lines) and token not in "".join(secret_lines)

    assert claude.event_lines({"type": "user", "message": {"content": [{"type": "tool_result", "content": "X"}]}}) == []
    thinking = {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"}]}}
    assert claude.event_lines(thinking) == []
    (says,) = claude.event_lines(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "word " * 200}]}}
    )
    assert says.startswith("says: word word") and len(says) <= 300
    done = {"type": "result", "subtype": "success", "total_cost_usd": 0.0003, "num_turns": 4}
    assert claude.event_lines(done) == ["done: success, $0.0003, 4 turns"]
    assert claude.event_lines({"type": "system", "subtype": "hook_started"}) == []
