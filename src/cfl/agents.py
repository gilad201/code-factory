"""Which agent CLI runs a model call: the backend named by the model's prefix.

A model setting is `<backend>:<model>` or a bare model name, which means Claude:

    models.develop = "sonnet"            # claude -p --model sonnet
    models.review  = "claude:opus"       # the same, spelled out
    models.develop = "codex:gpt-6-luna"     # codex exec --model gpt-6-luna

Every step calls `agents.ask` with claude.ask's arguments and gets a claude.Answer back. A backend that
can't keep a call's promise refuses it rather than run it without: connector calls (Linear, Slack) need
Claude, and a backend without per-path rules (enforces_rules) has develop check the diff instead.

Only Claude takes the developer's notes while it runs (`inbox`, steer.py); another backend gets them in its
next step's prompt.

Adding a backend: a module with an `ask` of the same signature that raises a claude.ClaudeFailed on
failure, an entry in BACKENDS, and its name in RULES if it enforces allowed and disallowed tool rules
inside the run.
"""

from cfl import claude, codex

BACKENDS = {"claude": claude.ask, "codex": codex.ask}
RULES = {"claude"}  # backends that enforce allowed/disallowed tool rules and permission modes in the run
BINARIES = {"claude": ("CFL_CLAUDE", "claude"), "codex": ("CFL_CODEX", "codex")}


class UnknownBackend(claude.ClaudeFailed):
    """A model names a backend that isn't in BACKENDS."""


def split(model: str) -> tuple[str, str]:
    """(backend, the model name that backend takes). A bare name, or one whose prefix isn't a word, is
    Claude's: `claude-opus-5-5` and `us.anthropic.claude...` stay whole."""
    backend, sep, name = model.partition(":")
    if not sep or not backend.isidentifier():
        return "claude", model
    if backend not in BACKENDS:
        raise UnknownBackend(f"unknown agent backend {backend!r} in model {model!r}; known: {', '.join(BACKENDS)}")
    return backend, name


def backend_of(model: str) -> str:
    return split(model)[0]


def enforces_rules(model: str) -> bool:
    return backend_of(model) in RULES


def ask(prompt: str, *, model: str, **kwargs) -> claude.Answer:
    backend, name = split(model)
    if kwargs.get("connector_tools") and backend != "claude":
        raise claude.ClaudeFailed(f"{model}: connector calls (Linear, Slack) need a claude model")
    if backend != "claude":
        kwargs.pop("inbox", None)  # no way into a running run: its notes wait for the next step
        kwargs.pop("keep_session", None)  # nothing for cfl attach to resume
        kwargs.pop("session_id", None)
        if kwargs.get("resume"):
            raise claude.ClaudeFailed(f"{model}: resuming a Claude session needs a claude model")
    return BACKENDS[backend](prompt, model=name, **kwargs)
