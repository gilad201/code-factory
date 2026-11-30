"""What a step handler gets and returns."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import psycopg


@dataclass(frozen=True)
class Context:
    conn: psycopg.Connection
    task_id: str
    unit_id: int | None
    step_id: int
    round: int
    cwd: Path


@dataclass(frozen=True)
class Result:
    output: dict = field(default_factory=dict)
    model: str | None = None
    cost_usd: float | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None

    def fields(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


Handler = Callable[[Context], Result]
