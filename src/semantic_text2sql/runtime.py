"""Shared bounded-runtime primitives for one Text-to-SQL request."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import TypeVar

T = TypeVar("T")

class RequestBudgetExceeded(TimeoutError):
    pass


@dataclass
class RequestBudget:
    timeout_seconds: float
    max_model_calls: int = 6
    max_database_calls: int = 12
    started_at: float = field(default_factory=monotonic)
    model_calls: int = 0
    database_calls: int = 0
    delegation_calls: int = 0
    collaboration_calls: int = 0
    durable_reserve: Callable[[str], None] | None = field(default=None, repr=False)
    durable_record: Callable[[int | None, int | None], None] | None = field(
        default=None, repr=False,
    )

    async def record_tokens(self, input_tokens: int | None, output_tokens: int | None) -> None:
        if self.durable_record and (input_tokens is not None or output_tokens is not None):
            await asyncio.to_thread(self.durable_record, input_tokens, output_tokens)

    async def reserve(self, kind: str) -> None:
        if self.durable_reserve and kind in {
            "model", "database", "repair", "delegation", "collaboration",
        }:
            await asyncio.to_thread(self.claim, kind)
        else:
            self.claim(kind)
    _lock: Lock = field(default_factory=Lock, repr=False)

    def remaining(self) -> float:
        return max(0.0, self.started_at + self.timeout_seconds - monotonic())

    def model_call_available(self) -> bool:
        """Check retry feasibility without reserving a call; claim remains authoritative."""
        with self._lock:
            cap = _MODEL_CALL_CAP.get()
            return (
                self.remaining() > 0
                and self.model_calls < self.max_model_calls
                and not (cap is not None and cap[0] == id(self) and self.model_calls >= cap[1])
            )

    async def wait(self, operation: Awaitable[T], *, kind: str) -> T:
        try:
            await self.reserve(kind)
        except (RequestBudgetExceeded, asyncio.CancelledError):
            _close_unstarted(operation)
            raise
        remaining = self.remaining()
        if remaining <= 0:
            _close_unstarted(operation)
            raise RequestBudgetExceeded("The request deadline was exhausted.")
        try:
            return await asyncio.wait_for(operation, timeout=remaining)
        except RequestBudgetExceeded:
            raise
        except TimeoutError as exc:
            raise RequestBudgetExceeded("The request deadline was exhausted.") from exc

    def claim(self, kind: str) -> None:
        """Atomically reserve one real provider or database operation."""
        with self._lock:
            if self.remaining() <= 0:
                raise RequestBudgetExceeded("The request deadline was exhausted.")
            if kind == "model":
                cap = _MODEL_CALL_CAP.get()
                if cap is not None and cap[0] == id(self) and self.model_calls >= cap[1]:
                    raise RequestBudgetExceeded("The specialist model-call cap was exhausted.")
                if self.model_calls >= self.max_model_calls:
                    raise RequestBudgetExceeded("The request model-call budget was exhausted.")
                if self.durable_reserve:
                    self.durable_reserve(kind)
                self.model_calls += 1
            elif kind == "database":
                if self.database_calls >= self.max_database_calls:
                    raise RequestBudgetExceeded("The request database-call budget was exhausted.")
                if self.durable_reserve:
                    self.durable_reserve(kind)
                self.database_calls += 1
            elif kind in {"delegation", "collaboration"}:
                count = self.delegation_calls if kind == "delegation" else self.collaboration_calls
                if count >= 2:
                    raise RequestBudgetExceeded("The collaboration budget was exhausted.")
                if self.durable_reserve:
                    self.durable_reserve(kind)
                if kind == "delegation":
                    self.delegation_calls += 1
                else:
                    self.collaboration_calls += 1
            elif kind == "repair" and self.durable_reserve:
                self.durable_reserve(kind)


def _close_unstarted(operation: Awaitable[object]) -> None:
    close = getattr(operation, "close", None)
    if callable(close):
        close()


_ACTIVE_BUDGET: ContextVar[RequestBudget | None] = ContextVar(
    "text2sql_active_request_budget", default=None
)
_MODEL_CALL_CAP: ContextVar[tuple[int, int] | None] = ContextVar("model_call_cap", default=None)


@contextmanager
def model_call_cap(budget: RequestBudget, maximum: int) -> Iterator[None]:
    """Limit a specialist's calls, including provider retries, on the same budget."""
    token = _MODEL_CALL_CAP.set((id(budget), budget.model_calls + maximum))
    try:
        yield
    finally:
        _MODEL_CALL_CAP.reset(token)


def active_request_budget() -> RequestBudget | None:
    return _ACTIVE_BUDGET.get()


@contextmanager
def use_request_budget(budget: RequestBudget) -> Iterator[None]:
    token = _ACTIVE_BUDGET.set(budget)
    try:
        yield
    finally:
        _ACTIVE_BUDGET.reset(token)
