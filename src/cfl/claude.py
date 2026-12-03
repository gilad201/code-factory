"""`claude -p`: every model call the factory makes, under the developer's own Claude login.

Three shapes. `minimal` (classify, short judgements): no tools, no MCP servers, no settings, no skills,
and our own system prompt, so a call costs what its prompt costs (~1k tokens, not the ~100k a full
session loads). The others are a project session (plan, develop, review): the repo's CLAUDE.md,
settings and skills load as in a developer's session, but nothing of the developer's own (user
settings, plugins, MCP servers) and no hooks, so a run depends only on the repo (develop.md, "Taken
out"). `tools` and `permission_mode` bound what it may do.

The third, connector (Linear): the developer's claude.ai connectors load, only the named tools may
run (`connector_tools`, plus ToolSearch to load them); any other tool is refused, never asked.

The output is stream-json: each event is summarised as one redacted line to the caller's `log` while the
call runs (a tool and its main argument, short text, the end; never file contents), and the Answer comes
from the final result event.
"""

import json
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cfl import redact


class ClaudeFailed(RuntimeError):
    """The call didn't produce a result; the message says why."""


@dataclass(frozen=True)
class Answer:
    structured: dict | None
    text: str
    model: str | None
    cost_usd: float
    tokens_in: int
    tokens_out: int
    denied: tuple[str, ...] = ()  # commands the run asked for and its permissions refused


Popen = Callable[..., subprocess.Popen]

TEXT_CHARS = 200
COMMAND_CHARS = 200
LINE_CHARS = 300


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
    popen: Popen = subprocess.Popen,
    log: Callable[[str], None] | None = None,
) -> Answer:
    argv = [
        os.environ.get("CFL_CLAUDE", "claude"),
        "-p",
        "--model",
        model,
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
    ]
    if connector_tools:
        # no --strict-mcp-config and no --tools: either one hides the claude.ai connectors. The connector
        # tools are deferred, so ToolSearch must be allowed to load them; dontAsk refuses everything else.
        argv += ["--setting-sources", "", "--disable-slash-commands", "--permission-mode", "dontAsk"]
        argv += ["--allowedTools", ",".join(("ToolSearch", *connector_tools))]
    elif minimal:
        argv += ["--tools", "", "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands"]
    else:
        argv += [
            "--strict-mcp-config",
            "--setting-sources",
            "project",
            "--settings",
            '{"disableAllHooks": true}',
        ]
        argv += ["--tools", ",".join(tools)] if tools else []
        argv += ["--allowedTools", ",".join(allowed_tools)] if allowed_tools else []
        argv += ["--disallowedTools", ",".join(disallowed_tools)] if disallowed_tools else []
        argv += ["--permission-mode", permission_mode] if permission_mode else []
    argv += ["--effort", effort] if effort else []
    argv += ["--max-budget-usd", str(max_budget_usd)] if max_budget_usd else []
    argv += ["--append-system-prompt", append_system] if append_system else []
    if system:
        argv += ["--system-prompt", system]
    if schema:
        argv += ["--json-schema", json.dumps(schema)]
    argv.append(prompt)
    reply = None

    def on_event(event: dict) -> None:
        nonlocal reply
        if event.get("type") == "result":
            reply = event
        if log:
            for text in event_lines(event, cwd):
                log(text)

    code, stderr, last_raw, timed_out = stream(argv, cwd=cwd, timeout=timeout, popen=popen, on_event=on_event)
    if timed_out:
        raise ClaudeFailed(f"claude -p took over {timeout}s")
    if reply is None:
        raise ClaudeFailed(f"claude -p exited {code}: {(stderr or last_raw).strip()[:300]}")
    if reply.get("is_error") or code != 0:
        raise ClaudeFailed(f"claude -p: {str(reply.get('result') or reply.get('subtype'))[:300]}")
    if schema and not isinstance(reply.get("structured_output"), dict):
        raise ClaudeFailed("claude -p returned no structured output for the schema")
    usage = reply.get("modelUsage") or {}
    return Answer(
        structured=reply.get("structured_output"),
        text=str(reply.get("result") or ""),
        model=next(iter(usage), None),
        cost_usd=float(reply.get("total_cost_usd") or 0),
        tokens_in=sum(
            u.get("inputTokens", 0) + u.get("cacheCreationInputTokens", 0) + u.get("cacheReadInputTokens", 0)
            for u in usage.values()
        ),
        tokens_out=sum(u.get("outputTokens", 0) for u in usage.values()),
        denied=tuple(
            str(
                (d.get("tool_input") or {}).get("command")
                or (d.get("tool_input") or {}).get("file_path")
                or d.get("tool_name")
            )
            for d in reply.get("permission_denials") or []
        ),
    )


def child_env() -> dict[str, str]:
    """The environment for an agent CLI: ours, without this tool's own virtualenv."""
    return {k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"}}


def stream(
    argv: list[str],
    *,
    cwd: Path | None,
    timeout: int,
    popen: Popen,
    on_event: Callable[[dict], None],
) -> tuple[int, str, str, bool]:
    """Run an agent CLI that prints one JSON event per line, calling `on_event` for each, under a deadline.
    Returns (exit code, stderr, the last line that wasn't a JSON object, timed out). Shared by every backend."""
    last_raw, stopped = "", threading.Event()
    with tempfile.TemporaryFile() as errors:
        child = popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=errors, text=True, errors="replace", env=child_env())

        def read() -> None:
            nonlocal last_raw
            for line in child.stdout:
                line = line.strip()
                if stopped.is_set():
                    return
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    event = None
                if not isinstance(event, dict):
                    last_raw = line
                    continue
                on_event(event)

        # The pipe stays open as long as anything the child started holds it, so the end of the output is
        # not the end of the wait: the reader is a thread, and the deadline is joined against it.
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        timed_out = False
        try:
            reader.join(timeout)
            try:
                if not reader.is_alive():
                    child.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            timed_out = reader.is_alive() or child.poll() is None
        finally:
            stopped.set()
            if child.poll() is None:
                child.kill()
            code = child.wait()
        errors.seek(0)
        stderr = errors.read().decode(errors="replace")
    return code, stderr, last_raw, timed_out


def event_lines(event: dict, cwd: Path | None = None) -> list[str]:
    """One stream-json event as log lines: what the run is doing, never what it read or wrote (tool results,
    file contents and edited text stay out) and with secrets masked."""
    kind = event.get("type")
    lines: list[str] = []
    if kind == "system" and event.get("subtype") == "init":
        lines = [f"claude: {event.get('model')} started"]
    elif kind == "assistant":
        for item in (event.get("message") or {}).get("content") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                lines.append("says: " + _squash(item.get("text"))[:TEXT_CHARS])
            elif item.get("type") == "tool_use":
                lines.append(_tool_line(str(item.get("name")), item.get("input") or {}, cwd))
    elif kind == "result":
        cost = float(event.get("total_cost_usd") or 0)
        lines = [f"done: {event.get('subtype')}, ${cost:.4f}, {event.get('num_turns')} turns"]
    return [redact.redact(line)[:LINE_CHARS] for line in lines]


def _tool_line(name: str, args: dict, cwd: Path | None) -> str:
    if name in {"Read", "Edit", "Write", "NotebookEdit"}:
        return f"{name} {_relative(args.get('file_path') or args.get('notebook_path'), cwd)}"
    if name == "Grep":
        where = f" in {_relative(args['path'], cwd)}" if args.get("path") else ""
        return f"Grep {args.get('pattern')}{where}"
    if name == "Glob":
        return f"Glob {args.get('pattern')}"
    if name == "Bash":
        return f"Bash: {_squash(args.get('command'))[:COMMAND_CHARS]}"
    if name == "WebFetch":
        return f"WebFetch {args.get('url')}"
    if name == "ToolSearch":
        return f"ToolSearch {args.get('query')}"
    return name


def _relative(path: object, cwd: Path | None) -> str:
    path = str(path or "")
    try:
        return str(Path(path).relative_to(cwd)) if cwd else path
    except ValueError:
        return path


def _squash(text: object) -> str:
    return " ".join(str(text or "").split())
