"""`codex exec`: a model call through OpenAI's Codex CLI, under the developer's own Codex login.

Chosen per step with a `codex:` model, e.g. `models.develop = "codex:gpt-6-luna"` (agents.py; your
account's models: `codex debug models`). It takes
the same arguments as `claude.ask` and returns the same Answer, with these differences:

- No per-path or per-command permission rules. A call that may edit (its tools include Edit or Write and
  it isn't a plan) runs in Codex's `workspace-write` sandbox with /tmp and $TMPDIR taken out of it, so
  only the worktree is writable; every other call runs `read-only`. The repo's own tests often can't
  run inside it (a tool's cache outside the worktree); the checks step runs them afterwards, outside. The
  allowed and disallowed tool rules can't be enforced inside the run, so develop enforces the
  forbidden and decision paths on the diff afterwards (agents.enforces_rules).
- No claude.ai connectors: Linear and Slack calls need the claude backend (agents.ask refuses them).
- No USD cost: Codex reports tokens only, so cost_usd is 0 and limits.run_cost_usd can't cap a run.
- The system prompt and the step instructions go at the top of the prompt, since `codex exec` has no
  flag for them.
- Codex's structured output is strict: every property required, no extra ones. strict_schema makes a
  schema so (an optional property becomes required and nullable), and the nulls are dropped again
  from the answer, so a step reads what it would read from Claude.

`--ignore-user-config` and `--ephemeral`: a run depends on the repo, not on the developer's own Codex
settings, and leaves no session behind. The login (CODEX_HOME) is still used.
"""

import copy
import json
import os
import subprocess
import tempfile
from pathlib import Path

from cfl import claude, redact

WRITE_TOOLS = {"Edit", "Write", "NotebookEdit"}
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})  # config.EFFORTS; Codex takes each as is
# workspace-write also lets a run write /tmp and $TMPDIR by default; a real run wrote outside its worktree
# through them. With these, only the worktree is writable (checked against codex-cli 0.173.0).
STRICT_WRITE = ("-c", "sandbox_workspace_write.exclude_slash_tmp=true", "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true")


class CodexFailed(claude.ClaudeFailed):
    """The call didn't produce a result; the message says why. A ClaudeFailed, so every step that handles
    a failed model call handles this one too."""


def sandbox(tools: tuple[str, ...], permission_mode: str | None, minimal: bool) -> str:
    if minimal or permission_mode == "plan" or not WRITE_TOOLS & set(tools):
        return "read-only"
    return "workspace-write"


def strict_schema(schema: dict) -> tuple[dict, bool]:
    """(the schema as Codex's strict mode wants it, whether anything optional was made nullable)."""
    changed = False

    def walk(node):
        nonlocal changed
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        node = {key: walk(value) for key, value in node.items()}
        props = node.get("properties")
        if node.get("type") == "object" and isinstance(props, dict):
            required = set(node.get("required") or ())
            for name in props:
                if name not in required:
                    props[name] = _nullable(props[name])
                    changed = True
            node["required"] = list(props)
            node["additionalProperties"] = False
        return node

    return walk(copy.deepcopy(schema)), changed


def _nullable(prop: dict) -> dict:
    kind = prop.get("type")
    if isinstance(kind, str):
        return {**prop, "type": [kind, "null"]} if kind != "null" else prop
    if isinstance(kind, list):
        return prop if "null" in kind else {**prop, "type": [*kind, "null"]}
    return {"anyOf": [prop, {"type": "null"}]}


def drop_nulls(value, schema: dict):
    """Take out the properties strict_schema made nullable when the answer left them null."""
    if isinstance(value, list):
        items = schema.get("items") if isinstance(schema, dict) else None
        return [drop_nulls(v, items or {}) for v in value]
    if not isinstance(value, dict) or not isinstance(schema, dict):
        return value
    props = schema.get("properties") or {}
    required = set(schema.get("required") or ())
    return {
        key: drop_nulls(v, props.get(key) or {})
        for key, v in value.items()
        if not (v is None and key in props and key not in required)
    }


def prompt_with(prompt: str, system: str | None, append_system: str | None) -> str:
    parts = [f"<instructions>\n{text.strip()}\n</instructions>" for text in (system, append_system) if text]
    return "\n\n".join([*parts, prompt])


def ask(
    prompt: str,
    *,
    model: str,
    system: str | None = None,
    schema: dict | None = None,
    minimal: bool = True,
    cwd: Path | None = None,
    tools: tuple[str, ...] = (),
    allowed_tools: tuple[str, ...] = (),
    disallowed_tools: tuple[str, ...] = (),
    connector_tools: tuple[str, ...] = (),
    permission_mode: str | None = None,
    effort: str | None = None,
    append_system: str | None = None,
    max_budget_usd: float | None = None,
    timeout: int = 300,
    popen: claude.Popen = subprocess.Popen,
    log=None,
) -> claude.Answer:
    del allowed_tools, disallowed_tools, max_budget_usd  # can't be enforced in a Codex run (see the docstring)
    if connector_tools:
        raise CodexFailed("connector calls (Linear, Slack) need the claude backend")
    argv = [
        os.environ.get("CFL_CODEX", "codex"),
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--sandbox",
        sandbox(tools, permission_mode, minimal),
        "--model",
        model,
    ]
    if argv[argv.index("--sandbox") + 1] == "workspace-write":
        argv += STRICT_WRITE
    if cwd:
        argv += ["--cd", str(cwd)]
    if effort in EFFORTS:
        argv += ["-c", f"model_reasoning_effort={effort}"]
    message, usage, failure = None, {}, None

    def on_event(event: dict) -> None:
        nonlocal message, usage, failure
        kind = event.get("type")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if kind == "item.completed" and item.get("type") == "agent_message":
            message = str(item.get("text") or "")
        elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
            for key, count in event["usage"].items():
                if isinstance(count, int):
                    usage[key] = usage.get(key, 0) + count
        elif kind in {"turn.failed", "error"}:
            error = event.get("error")
            failure = str((error.get("message") if isinstance(error, dict) else error) or event.get("message") or kind)
        if log:
            for text in event_lines(event, cwd):
                log(text)

    with tempfile.TemporaryDirectory() as tmp:
        strict, loosened = strict_schema(schema) if schema else (None, False)
        if strict:
            schema_file = Path(tmp) / "schema.json"
            schema_file.write_text(json.dumps(strict))
            argv += ["--output-schema", str(schema_file)]
        argv.append(prompt_with(prompt, system, append_system))
        code, stderr, last_raw, timed_out = claude.stream(
            argv, cwd=cwd, timeout=timeout, popen=popen, on_event=on_event
        )
    if timed_out:
        raise CodexFailed(f"codex exec took over {timeout}s")
    if failure:
        raise CodexFailed(f"codex exec: {redact.redact(failure)[:300]}")
    if message is None or code != 0:
        raise CodexFailed(f"codex exec exited {code}: {redact.redact((stderr or last_raw).strip())[:300]}")
    structured = None
    if schema:
        try:
            structured = json.loads(message)
        except json.JSONDecodeError:
            structured = None
        if not isinstance(structured, dict):
            raise CodexFailed("codex exec returned no structured output for the schema")
        if loosened:
            structured = drop_nulls(structured, schema)
    return claude.Answer(
        structured=structured,
        text=message,
        model=f"codex:{model}",
        cost_usd=0.0,
        tokens_in=usage.get("input_tokens", 0),
        tokens_out=usage.get("output_tokens", 0) + usage.get("reasoning_output_tokens", 0),
    )


def event_lines(event: dict, cwd: Path | None = None) -> list[str]:
    """One `--json` event as log lines, like claude.event_lines: what the run does, never what it read."""
    kind = event.get("type")
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    lines: list[str] = []
    if kind == "thread.started":
        lines = ["codex: started"]
    elif kind == "item.started" and item.get("type") == "command_execution":
        lines = ["Bash: " + claude._squash(item.get("command"))[: claude.COMMAND_CHARS]]
    elif kind == "item.completed" and item.get("type") == "file_change":
        for change in item.get("changes") or []:
            if isinstance(change, dict):
                lines.append(f"Edit {claude._relative(change.get('path'), cwd)}")
    elif kind == "item.completed" and item.get("type") == "agent_message":
        lines = ["says: " + claude._squash(item.get("text"))[: claude.TEXT_CHARS]]
    elif kind == "turn.completed":
        usage = event.get("usage") or {}
        lines = [f"done: {usage.get('input_tokens', 0)} tokens in, {usage.get('output_tokens', 0)} out"]
    elif kind in {"turn.failed", "error"}:
        lines = [f"failed: {claude._squash(event.get('error') or event.get('message'))[: claude.TEXT_CHARS]}"]
    return [redact.redact(line)[: claude.LINE_CHARS] for line in lines]
