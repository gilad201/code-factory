"""The step handlers, by name. A step not here fails with "isn't built yet" (each lands in its own task)."""

from cfl import (
    checks,
    classify,
    develop,
    learn,
    linear,
    plan,
    post,
    pr,
    ready,
    recheck,
    review,
)
from cfl.step_types import Context, Handler, Result

__all__ = ["HANDLERS", "Context", "Handler", "Result"]

HANDLERS: dict[str, Handler] = {
    "classify": classify.run,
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
