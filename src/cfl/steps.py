"""The step handlers, by name. A step not here fails with "isn't built yet" (each lands in its own task)."""

from cfl import (
    agent_step,
    checks,
    classify,
    command_step,
    develop,
    explore,
    learn,
    linear,
    pipelines,
    plan,
    post,
    pr,
    ready,
    recheck,
    review,
)
from cfl.step_types import Context, Handler, Result

__all__ = ["HANDLERS", "Context", "Handler", "Result", "handler"]

HANDLERS: dict[str, Handler] = {
    "classify": classify.run,
    "explore": explore.run,
    "plan": plan.run,
    "develop": develop.run,
    "checks": checks.run,
    "review": review.run,
    "pr": pr.run,
    "ready": ready.run,
    "recheck": recheck.run,
    "post": post.run,
    "linear": linear.run,
    "learn": learn.run,
}


def handler(step: str) -> Handler | None:
    """The built-in step's handler, or the command of one of yours (pipelines.yaml); None when it is neither.
    An invalid pipelines.yaml raises: the step fails with what is wrong in it."""
    if step in HANDLERS:
        return HANDLERS[step]
    if (mine := pipelines.load().steps.get(step)) is not None:
        return (lambda ctx: agent_step.run(ctx, step)) if mine.agent else (lambda ctx: command_step.run(ctx, step))
    return None
