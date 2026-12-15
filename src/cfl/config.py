"""The developer's settings: `~/.code-factory/config.toml`, over the defaults below, under what the MCP
changed at runtime (the `config` table). One accessor, `get`, for every setting.

An unknown key or a wrong type is an error, as in FACTORY.md: a typo must not silently drop a setting.
Some settings are read by steps not built yet (pr.ready_after_review): they are accepted now so a config
file written today keeps working. notify is read (by `cfl notify`); the old `notify = "..."` string is
still read, as the section.
The [inputs] settings are read by `cfl claim` (inputs.py).
The [overrides] settings are read by factory_md from the file only (set_runtime refuses them).
explain.style is read by `cfl explain` (explain.py).
"""

import json
import re
import tomllib
from pathlib import Path

from cfl import paths

DEFAULTS: dict = {
    "models": {
        "classify": "haiku",
        "explore": "opus",
        "plan": "opus",
        "develop": "sonnet",
        "review": "opus",
        "learn": "sonnet",
        "wording": "haiku",
        "linear": "haiku",
        "inputs": "haiku",
    },
    "effort": {"explore": "high", "plan": "high", "develop": "high", "review": "high", "learn": "medium"},
    "concurrency": {"per_repo": 3, "total": 3},
    "gates": {"plan_approval": True, "post_review": True},
    "limits": {"cycles": 2, "run_cost_usd": {}},
    # Written by `cfl onboard`. name/about tell classify what the project is; guide is the project-level
    # CLAUDE.md ("" = <repos.root>/CLAUDE.md; set it when the root holds other projects too). allow lists the
    # repos (owner/name) the factory may work on and open PRs in; empty means every checkout under root.
    "project": {"name": "", "about": "", "guide": ""},
    "repos": {"root": "~/code", "allow": []},
    "pr": {"ready_after_review": True, "recheck": True},  # recheck: the daemon checks open PRs again when the base moves
    "linear": {"sync": False, "team": "", "project": ""},  # on: an issue per task in linear.team
    # Every input is off until `cfl claim` registers it. timer_minutes is the default for `cfl claim --timer`.
    # linear.team "" means any team. "started" is in states so that a claim this machine posted but never
    # confirmed (a timeout) is picked up again. Slack items become issues in linear.team / linear.project.
    "inputs": {
        "timer_minutes": 15,
        "max_per_sync": 5,
        "linear": {"team": "", "states": ["triage", "backlog", "unstarted", "started"]},
    },
    "learn": {"developer": ""},  # the handle in docs/code-factory/NAME.DEV.md; empty: from git's user.email
    "notify": {
        "enabled": True,
        "via": "desktop",
        "slack_channel": "",  # empty: a DM to you (the connected Slack user); else a #channel-name or a channel id
    },
    # dir "": <cfl home>/overrides (~/.code-factory/overrides). repos: <repo folder name> = "<folder>", one repo's
    # own folder, wins over dir. Read from config.toml only (factory_md.override_settings).
    "overrides": {"dir": "", "repos": {}},
    # style: "adhd" (default), "plain" (the prompt before styles) or an absolute or ~ path to your own rules file
    "explain": {"style": "adhd"},
    "paused": False,
    # postgres: where cfl's state runs (pg.py). auto: chosen on the first `cfl up` and kept; local: the
    # machine's Postgres binaries, no Docker; docker: the compose.yaml container. Read from config.toml only.
    "state": {"postgres": "auto"},
}
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
NOTIFY = frozenset({"desktop", "slack"})
POSTGRES = ("auto", "local", "docker")
LEGACY_NOTIFY = frozenset({"desktop", "slack", "none"})  # the old `notify = "..."` string
SLACK_CHANNEL = re.compile(r"#[a-z0-9][a-z0-9._-]{0,79}|[CG][A-Z0-9]{8,}")
OPEN_TABLES = frozenset({"limits.run_cost_usd", "overrides.repos"})  # step -> cap; repo folder name -> folder
OPEN_EXAMPLES = {"limits.run_cost_usd": "e.g. plan = 5.0", "overrides.repos": '# e.g. api = "~/cf-overrides/api"'}
LINEAR_LABEL = re.compile(r"cf-[a-z0-9][a-z0-9-]{0,58}")
INPUT_STATES = ("triage", "backlog", "unstarted", "started")  # Linear status types a claim picks up
SLACK_KINDS = ("alert", "bug", "task")
CONNECTOR_MODELS = frozenset({"models.linear", "models.inputs"})  # steps that only call claude.ai connectors
TIMER_MAX = 1440  # minutes: a day
LOOKBACK_MAX = 7 * 1440  # minutes: how far back one requested Slack run may read (a week)


class Invalid(ValueError):
    """The setting can't be used; the message says which and why."""


def file_path() -> Path:
    return paths.home() / "config.toml"


def load_file(path: Path | None = None) -> dict:
    """The developer's file, validated, flattened to dotted keys. No file means no overrides."""
    path = path or file_path()
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise Invalid(f"{path}: {error}") from None
    _legacy_notify(data)
    tables = data.pop("projects", None)
    flat = _flatten(data)
    for key, value in flat.items():
        check(key, value)
    if tables is not None:
        for project_id, table in _projects(tables, path).items():
            for field_name, value in table.items():
                if field_name in PROJECT_SETTINGS:  # its own settings, checked as the global ones are
                    for key, setting in _flatten({field_name: value}).items():
                        try:
                            check(key, setting)
                        except Invalid as error:
                            raise Invalid(f"{path}: projects.{project_id}.{error}") from None
                        flat[f"projects.{project_id}.{key}"] = setting
                else:
                    flat[f"projects.{project_id}.{field_name}"] = value
        flat["projects"] = sorted(tables)
    return flat


PROJECT_ID = re.compile(r"[a-z][a-z0-9_-]{0,30}")
PROJECT_SETTINGS = ("models", "effort", "gates", "limits")  # a project's own: these settings for its tasks
PROJECT_FIELDS = {"name": str, "about": str, "guide": str, "root": str, "allow": list} | dict.fromkeys(PROJECT_SETTINGS, dict)


def _projects(tables, path: Path) -> dict:
    """[projects.<id>] tables (projects.py), checked: a short lowercase id, known fields of the right type,
    a root, and repos written owner/name."""
    if not isinstance(tables, dict) or not tables:
        raise Invalid(f"{path}: projects: expected [projects.<id>] tables")
    for project_id, table in tables.items():
        at = f"{path}: projects.{project_id}"
        if not PROJECT_ID.fullmatch(project_id):
            raise Invalid(f"{at}: a project id is a short lowercase word (a-z, 0-9, _ and -)")
        if not isinstance(table, dict) or (unknown := set(table) - set(PROJECT_FIELDS)):
            raise Invalid(f"{at}: expected the keys {sorted(PROJECT_FIELDS)}" + (f", got {sorted(unknown)}" if isinstance(table, dict) else ""))
        for field_name, kind in PROJECT_FIELDS.items():
            if field_name in table and not isinstance(table[field_name], kind):
                raise Invalid(f"{at}.{field_name}: expected {kind.__name__}, got {type(table[field_name]).__name__}")
        if not table.get("root"):
            raise Invalid(f"{at}.root: every project needs the folder that holds its checkouts")
        if bad := [r for r in table.get("allow", []) if not (isinstance(r, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", r))]:
            raise Invalid(f"{at}.allow: expected owner/name repos, got {bad}")
    return tables


def check(key: str, value) -> None:
    default = _default(key)
    if key.startswith("effort.") and value not in EFFORTS:
        raise Invalid(f"{key}: {value!r} is not one of {sorted(EFFORTS)}")
    if key == "state.postgres" and value not in POSTGRES:
        raise Invalid(f"state.postgres: {value!r} is not one of {list(POSTGRES)}")
    if key.startswith("models."):
        _check_model(key, value)
        return
    if key == "overrides.dir":
        if not isinstance(value, str) or (value and not Path(value).expanduser().is_absolute()):
            raise Invalid(f"overrides.dir: expected empty (~/.code-factory/overrides) or an absolute or ~ path, got {value!r}")
        return
    if key.startswith("overrides.repos."):
        name = key.removeprefix("overrides.repos.")
        if (
            not isinstance(value, str)
            or not value
            or not Path(value).expanduser().is_absolute()
            or name.startswith(".")
            or name.endswith(".off")
        ):
            raise Invalid(f"{key}: expected the absolute or ~ path of that repo's override folder, got {value!r}")
        return
    if key == "explain.style":
        if not isinstance(value, str) or not (value in ("adhd", "plain") or Path(value).expanduser().is_absolute()):
            raise Invalid(
                f"explain.style: expected 'adhd', 'plain' or the absolute or ~ path of your own rules file, got {value!r}"
            )
        return  # the file is not checked here: load_file runs on every get; the explain step reports an unreadable one
    if key == "notify":
        raise Invalid("notify is a section now: set notify.enabled, notify.via or notify.slack_channel")
    if key == "notify.via" and (not isinstance(value, str) or value not in NOTIFY):
        raise Invalid(f"notify.via: {value!r} is not one of {sorted(NOTIFY)}")
    if key == "notify.slack_channel" and isinstance(value, str) and value and not SLACK_CHANNEL.fullmatch(value):
        raise Invalid(f"notify.slack_channel: expected empty (a DM to you), a #channel-name or a channel id, got {value!r}")
    if key == "inputs.timer_minutes" and (not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= TIMER_MAX):
        raise Invalid(f"{key}: expected a whole number of minutes from 1 to {TIMER_MAX}, got {value!r}")
    if key == "inputs.linear.states" and (not isinstance(value, list) or not value or any(s not in INPUT_STATES for s in value)):
        raise Invalid(f"{key}: expected a non-empty list of {list(INPUT_STATES)}, got {value!r}")
    if key.startswith(("limits.run_cost_usd.", "concurrency.")) or key in ("limits.cycles", "inputs.max_per_sync"):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise Invalid(f"{key}: expected a number above 0, got {value!r}")
        return
    if default is not None and type(value) is not type(default):
        raise Invalid(f"{key}: expected {type(default).__name__}, got {type(value).__name__}")


def _check_model(key: str, value) -> None:
    """A model is a bare Claude model name or `<backend>:<model>` (agents.py)."""
    from cfl import agents  # here, not at the top: agents loads the backends, and every module loads config

    if not isinstance(value, str) or not value.strip():
        raise Invalid(f"{key}: expected a model name such as 'sonnet' or 'codex:gpt-6-luna', got {value!r}")
    try:
        backend = agents.backend_of(value)
    except agents.UnknownBackend as error:
        raise Invalid(f"{key}: {error}") from None
    if key in CONNECTOR_MODELS and backend != "claude":
        raise Invalid(f"{key}: {value!r} can't run this step, which reads Linear or Slack through claude.ai connectors; use a claude model")


def get(key: str, conn=None, file: dict | None = None):
    """The runtime value (the config table), else the file's, else the default."""
    if conn is not None:
        row = conn.execute("SELECT value FROM config WHERE key = %s", (key,)).fetchone()
        if row is not None:
            return row[0]
    file = load_file() if file is None else file
    if key in file:
        return file[key]
    return _default(key)


def effective(conn=None) -> dict:
    """Every setting, its value and where it came from: default, file or runtime."""
    file = load_file()
    runtime = dict(conn.execute("SELECT key, value FROM config").fetchall()) if conn is not None else {}
    keys = sorted(set(_flatten(DEFAULTS)) | set(file) | set(runtime))
    out = {}
    for key in keys:
        source = "runtime" if key in runtime else "file" if key in file else "default"
        out[key] = {"value": runtime.get(key, file.get(key, _default(key))), "from": source}
    return out


def set_runtime(conn, key: str, value) -> None:
    if key == "overrides" or key.startswith("overrides."):
        raise Invalid("overrides.* is read from config.toml only: every step reads it without the runtime settings")
    if key == "projects" or key.startswith("projects."):
        raise Invalid("projects.* is read from config.toml only: `cfl onboard --project <id>` writes it")
    if key == "state" or key.startswith("state."):
        raise Invalid("state.* is read from config.toml only: it says where the runtime settings themselves are kept")
    check(key, value)
    conn.execute(
        "INSERT INTO config (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,"
        " updated_at = now()",
        (key, json.dumps(value)),
    )


def unset_runtime(conn, key: str) -> None:
    conn.execute("DELETE FROM config WHERE key = %s", (key,))


def model_for(conn, task_id: str, step: str) -> str:
    """A task's own model for the step wins over its project's, which wins over the settings."""
    row = conn.execute("SELECT models->>%s FROM tasks WHERE id = %s", (step, task_id)).fetchone()
    return row[0] if row and row[0] else str(for_task(f"models.{step}", conn, task_id))


def for_task(key: str, conn, task_id: str | None):
    """A setting for one task: its project's own (`[projects.<id>.models]`, `.effort`, `.gates`, `.limits`),
    else the setting as `get` reads it (runtime, file, default)."""
    if task_id is not None and key.split(".", 1)[0] in PROJECT_SETTINGS:
        from cfl import projects  # here: projects imports config

        try:
            project = projects.of_task(conn, task_id)
        except Invalid:
            project = None
        if project is not None and key in project.settings:
            return project.settings[key]
    return get(key, conn)


def template() -> str:
    """A starting config.toml: every setting, commented out at its default."""
    lines = ["# code-factory local settings. Uncomment to change; unknown keys are an error.", ""]
    lines += [f"# {key} = {_toml(value)}" for key, value in DEFAULTS.items() if not isinstance(value, dict)]
    lines.append("")  # top-level keys before any [section], as TOML requires
    for section, values in DEFAULTS.items():
        if isinstance(values, dict):
            lines += _template_table(section, values)
            lines.append("")
    return "\n".join(lines)


def labels(text: str) -> list[str]:
    """The cf-<name> labels in a comma-separated list: stripped, deduplicated, sorted."""
    found = {part.strip() for part in text.split(",") if part.strip()}
    if bad := next((label for label in found if not LINEAR_LABEL.fullmatch(label)), None):
        raise Invalid(f"labels: expected comma-separated cf-<name> labels, got {bad!r}")
    return sorted(found)


def _template_table(name: str, values: dict) -> list[str]:
    """A table's commented lines: its own keys first, then its sub-tables (TOML needs that order)."""
    lines = [f"# [{name}]"]
    lines += [f"# {key} = {_toml(value)}" for key, value in values.items() if not isinstance(value, dict)]
    for key, value in ((k, v) for k, v in values.items() if isinstance(v, dict)):
        sub = f"{name}.{key}"
        lines += [f"# [{sub}]   {OPEN_EXAMPLES[sub]}"] if sub in OPEN_TABLES else _template_table(sub, value)
    return lines


def _default(key: str):
    if key == "projects" or key.startswith("projects."):
        return None  # [projects.<id>] tables have no defaults: no table, one project from [project] and [repos]
    node = DEFAULTS
    parts = key.split(".")
    for i, part in enumerate(parts):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif ".".join(parts[:i]) in OPEN_TABLES and i == len(parts) - 1:
            return None
        else:
            raise Invalid(f"unknown setting {key!r} (a typo must not silently drop a setting)")
    return node


def _legacy_notify(data: dict) -> None:
    """The old `notify = "desktop" | "slack" | "none"` becomes the section, in place."""
    value = data.get("notify")
    if not isinstance(value, str):
        return
    if value not in LEGACY_NOTIFY:
        raise Invalid(f"notify: {value!r} is not one of {sorted(LEGACY_NOTIFY)}")
    data["notify"] = {"enabled": False} if value == "none" else {"enabled": True, "via": value}


def _flatten(data: dict, prefix: str = "") -> dict:
    flat = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and (name in OPEN_TABLES or isinstance(_default(name), dict)):
            flat |= _flatten(value, f"{name}.")
        else:
            flat[name] = value
    return flat


def _toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    return json.dumps(value)
