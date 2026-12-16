"""Your own pipelines: `~/.code-factory/pipelines.yaml`, read on every use and refused whole when invalid.

    pipelines:                     # per task kind: the steps after classify, in order
      feature: [plan, develop, review, checks, security, pr, ready, learn]
      chore: [develop, checks, pr]
    steps:                         # your own steps: a command in the repo's worktree, or a model with your prompt
      security:
        run: semgrep --error --config auto {changed}
        timeout: 600               # seconds (default 1800)
        on_fail: fail              # fail: the task fails (fix or retry it); continue: noted on the PR, goes on;
                                   # develop: develop fixes it in another round, as with failed checks
        repos: [acme/api]          # only these repos run it (default: every repo)
      a11y:
        prompt: prompts/a11y.md    # an agent step (agent_step.py): your prompt, read-only on the worktree
        model: opus                # or codex:<model>; default: the task's review model

A kind not listed keeps its built-in pipeline (pipeline.DEFAULT_PIPELINES). Your own steps run per repo,
like checks: after develop (which must come before them), before pr, and again each develop round. They
take `{changed}` and `{changed:<glob>}` as FACTORY.md checks do.

The checks (any one fails the whole file, so a typo never quietly changes what a task does):
- kinds are the built-in ones; steps are built-in or defined under `steps`, each at most once;
- the per-repo steps (develop, review, checks, pr, ready and your own) are one block, plan comes before it,
  learn and post after it; review, checks and your own come after develop, and ready after pr;
- a step name is a short lowercase word that doesn't shadow a built-in one;
- a step has `run` or `prompt`, not both; a prompt is a file that exists (relative to ~/.code-factory), and
  a model names a known backend.
"""

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from cfl import agents, config, paths
from cfl.pipeline import DEFAULT_PIPELINES, EXPLORE, UNIT_STEPS, pipeline_for

BUILT_IN = frozenset({s for p in DEFAULT_PIPELINES.values() for s in p} | {EXPLORE})
NAME = re.compile(r"[a-z][a-z0-9_-]{0,30}")
STEP_KEYS = frozenset({"run", "prompt", "model", "timeout", "on_fail", "repos"})
ON_FAIL = ("fail", "continue", "develop")
DEFAULT_TIMEOUT = 1800
RESERVED = BUILT_IN | {"classify", "linear", "recheck"}


class Invalid(config.Invalid):
    """pipelines.yaml can't be used; the message says where and why. A config.Invalid, so every place that
    reports a broken config.toml reports this too."""


@dataclass(frozen=True)
class Step:
    name: str
    run: str = ""  # a command step: the command
    timeout: int = DEFAULT_TIMEOUT
    on_fail: str = "fail"
    repos: tuple[str, ...] = ()
    prompt: Path | None = None  # an agent step: the prompt file
    model: str = ""  # an agent step's model; "": the task's review model

    @property
    def agent(self) -> bool:
        return self.prompt is not None


@dataclass(frozen=True)
class Pipelines:
    by_kind: dict[str, tuple[str, ...]]  # every kind: yours, else the built-in one
    steps: dict[str, Step]
    path: Path | None = None  # None: no file, the built-in pipelines

    @property
    def unit_steps(self) -> frozenset[str]:
        return frozenset(self.steps)

    @property
    def rework_steps(self) -> frozenset[str]:
        """Yours with `on_fail: develop`: a failure gets another develop round, like failed checks."""
        return frozenset(name for name, s in self.steps.items() if s.on_fail == "develop")


def for_kind(kind: str, skip: tuple[str, ...] = (), only: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The kind's steps from pipelines.yaml (else built in), minus `skip`, or just `only`."""
    return pipeline_for(kind, skip, only, load().by_kind)


def step_names() -> frozenset[str]:
    """Every step a task may skip or name in `only`: the built-in ones and yours."""
    return BUILT_IN | load().unit_steps


def path() -> Path:
    return paths.home() / "pipelines.yaml"


def load(file: Path | None = None) -> Pipelines:
    file = file or path()
    if not file.is_file():
        return Pipelines(dict(DEFAULT_PIPELINES), {})
    try:
        data = yaml.safe_load(file.read_text()) or {}
    except yaml.YAMLError as error:
        raise Invalid(f"{file}: {error}") from None
    return parse(data, file)


def parse(data, file: Path | None = None) -> Pipelines:
    where = f"{file}: " if file else ""
    if not isinstance(data, dict) or set(data) - {"pipelines", "steps"}:
        raise Invalid(f"{where}expected a mapping with `pipelines` and `steps`, got {sorted(data) if isinstance(data, dict) else type(data).__name__}")
    steps = {name: _step(name, spec, where) for name, spec in (data.get("steps") or {}).items()}
    by_kind = dict(DEFAULT_PIPELINES)
    for kind, listed in (data.get("pipelines") or {}).items():
        if kind not in DEFAULT_PIPELINES:
            raise Invalid(f"{where}pipelines.{kind}: not a task kind; expected one of {sorted(DEFAULT_PIPELINES)}")
        by_kind[kind] = _pipeline(kind, listed, steps, where)
    return Pipelines(by_kind, steps, file)


def _step(name, spec, where: str) -> Step:
    at = f"{where}steps.{name}"
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise Invalid(f"{at}: a step name is a short lowercase word (a-z, 0-9, _ and -)")
    if name in RESERVED:
        raise Invalid(f"{at}: {name!r} is a built-in step; give yours another name")
    if not isinstance(spec, dict) or (unknown := set(spec) - STEP_KEYS):
        raise Invalid(f"{at}: expected keys {sorted(STEP_KEYS)}" + (f", got {sorted(unknown)}" if isinstance(spec, dict) else ""))
    run, prompt, model = spec.get("run"), spec.get("prompt"), spec.get("model")
    if (run is None) == (prompt is None):
        raise Invalid(f"{at}: give it `run` (a command) or `prompt` (a model with your prompt), not both or neither")
    if run is not None and (not isinstance(run, str) or not run.strip()):
        raise Invalid(f"{at}.run: expected the command to run, as a string")
    if prompt is not None:
        if not isinstance(prompt, str) or not prompt.strip():
            raise Invalid(f"{at}.prompt: expected a prompt file's path (relative to {paths.home()})")
        prompt = paths.home() / Path(prompt.strip()).expanduser()
        if not prompt.is_file():
            raise Invalid(f"{at}.prompt: no file at {prompt}")
    if model is not None:
        if run is not None:
            raise Invalid(f"{at}.model: only a `prompt` step runs a model")
        if not isinstance(model, str) or not model.strip():
            raise Invalid(f"{at}.model: expected a model name, e.g. opus or codex:<model>")
        try:
            agents.split(model.strip())
        except agents.UnknownBackend as error:
            raise Invalid(f"{at}.model: {error}") from None
    timeout = spec.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 4 * 3600:
        raise Invalid(f"{at}.timeout: expected whole seconds from 1 to 14400, got {timeout!r}")
    on_fail = spec.get("on_fail", "fail")
    if on_fail not in ON_FAIL:
        raise Invalid(f"{at}.on_fail: expected one of {list(ON_FAIL)}, got {on_fail!r}")
    repos = spec.get("repos", [])
    if not isinstance(repos, list) or not all(isinstance(r, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", r) for r in repos):
        raise Invalid(f"{at}.repos: expected a list of owner/name repos, got {repos!r}")
    return Step(name, (run or "").strip(), timeout, on_fail, tuple(repos), prompt, (model or "").strip())


def _pipeline(kind: str, listed, steps: dict[str, Step], where: str) -> tuple[str, ...]:
    at = f"{where}pipelines.{kind}"
    if not isinstance(listed, list) or not listed or not all(isinstance(s, str) for s in listed):
        raise Invalid(f"{at}: expected a non-empty list of step names")
    if unknown := [s for s in listed if s not in BUILT_IN and s not in steps]:
        raise Invalid(f"{at}: unknown steps {unknown}; built-in: {sorted(BUILT_IN)}, yours: {sorted(steps) or 'none'}")
    if len(set(listed)) != len(listed):
        raise Invalid(f"{at}: a step is listed twice")
    unit = UNIT_STEPS | set(steps)
    at_unit = [i for i, s in enumerate(listed) if s in unit]
    if at_unit and at_unit != list(range(at_unit[0], at_unit[-1] + 1)):
        raise Invalid(f"{at}: the per-repo steps ({', '.join(s for s in listed if s in unit)}) must be one block")
    pos = {s: i for i, s in enumerate(listed)}

    def before(a: str, b: str, why: str) -> None:
        if a in pos and b in pos and pos[a] > pos[b]:
            raise Invalid(f"{at}: {a} must come before {b} ({why})")

    before("plan", listed[at_unit[0]] if at_unit else "plan", "a plan is made once, before the repos' steps")
    for s in ("review", "checks", "pr", *steps):
        before("develop", s, "it works on develop's commit")
    if "ready" in pos and "pr" not in pos:
        raise Invalid(f"{at}: ready needs pr (it marks the PR ready)")
    before("pr", "ready", "it marks the PR ready")
    for s in steps:
        if s in pos and "develop" not in pos:
            raise Invalid(f"{at}: {s} needs develop (your steps run on develop's commit)")
        before(s, "pr", "the PR shows its result")
    for s in ("learn", "post"):
        if s in pos and at_unit and pos[s] < at_unit[-1]:
            raise Invalid(f"{at}: {s} must come after the per-repo steps")
    return tuple(listed)
