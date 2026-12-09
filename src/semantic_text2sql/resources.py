"""Application-owned transport and worker capacity; never owns analytical state."""

from __future__ import annotations

import asyncio
import logging
import math
import os
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from functools import partial
from http.cookiejar import CookieJar, DefaultCookiePolicy
from time import monotonic
from typing import Any, Literal

import httpx
from starlette.types import ASGIApp, Receive, Scope, Send

WorkerKind = Literal["work", "diagnostic", "crew"]
logger = logging.getLogger(__name__)


def _number(name: str, default: float, minimum: float, *, integer: bool = False) -> float:
    try:
        raw = os.getenv("TEXT2SQL_" + name, str(default))
        value = int(raw) if integer else float(raw)
        if math.isfinite(value) and value >= minimum:
            return value
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"Invalid TEXT2SQL_{name}: expected a number >= {minimum}.")


@dataclass(frozen=True)
class ResourceSettings:
    http_connections: int = 50
    http_keepalive: int = 20
    http_expiry: float = 30
    http_connect: float = 5
    http_read: float = 30
    http_write: float = 10
    pool_timeout: float = 5
    provider_concurrency: int = 10
    active_jobs: int = 20
    pending_jobs: int = 20
    workers: int = 12
    diagnostics: int = 5
    crew: int = 4
    shutdown_grace: float = 10
    analytics_max: int = 5
    budget_min: int = 1
    budget_max: int = 4
    checkpoint_min: int = 1
    checkpoint_max: int = 4
    workflow_leases: int = 2

    @classmethod
    def from_environment(cls) -> ResourceSettings:
        def limit(name: str, default: int, minimum: int = 1) -> int:
            return int(_number(name, default, minimum, integer=True))

        return cls(
            http_connections=limit("HTTP_MAX_CONNECTIONS", 50),
            http_keepalive=limit("HTTP_MAX_KEEPALIVE_CONNECTIONS", 20, 0),
            http_expiry=_number("HTTP_KEEPALIVE_EXPIRY", 30, 0),
            http_connect=_number("HTTP_CONNECT_TIMEOUT", 5, .001),
            http_read=_number("HTTP_READ_TIMEOUT", 30, .001),
            http_write=_number("HTTP_WRITE_TIMEOUT", 10, .001),
            pool_timeout=_number("HTTP_POOL_TIMEOUT", 5, .001),
            provider_concurrency=limit("PROVIDER_MAX_CONCURRENCY", 10),
            active_jobs=limit("MAX_ACTIVE_JOBS", 20),
            pending_jobs=limit("MAX_PENDING_JOBS", 20, 0),
            workers=limit("MAX_WORKER_CONCURRENCY", 12),
            diagnostics=limit("MAX_DIAGNOSTIC_CONCURRENCY", 5),
            crew=limit("MAX_CREW_CONCURRENCY", 4),
            shutdown_grace=_number("SHUTDOWN_GRACE_SECONDS", 10, 0),
            analytics_max=limit("ANALYTICS_POOL_MAX_SIZE", 5),
            budget_min=limit("BUDGET_POOL_MIN_SIZE", 1, 0),
            budget_max=limit("BUDGET_POOL_MAX_SIZE", 4),
            checkpoint_min=limit("WORKFLOW_POOL_MIN_SIZE", 1, 0),
            checkpoint_max=limit("WORKFLOW_POOL_MAX_SIZE", 4),
            workflow_leases=limit("WORKFLOW_MAX_LEASES", 2),
        )

    def __post_init__(self) -> None:
        if (self.http_keepalive > self.http_connections or self.budget_min > self.budget_max
                or self.checkpoint_min > self.checkpoint_max):
            raise ValueError("A resource minimum or keepalive limit exceeds its pool maximum.")


class _RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False


class ResourceCapacityError(TimeoutError):
    """No capacity was available within the configured wait."""


class _Admission:
    def __init__(self, maximum: int) -> None:
        self.slots = asyncio.BoundedSemaphore(maximum)
        self.max_waiting = maximum * 2
        self.active = 0
        self.waiting = 0
        self.timeouts = 0

    async def acquire(self, timeout: float) -> None:
        if timeout <= 0 or self.waiting >= self.max_waiting:
            self.timeouts += 1
            raise ResourceCapacityError("Service capacity was not available in time.")
        self.waiting += 1
        try:
            async with asyncio.timeout(timeout):
                await self.slots.acquire()
        except TimeoutError as exc:
            self.timeouts += 1
            raise ResourceCapacityError("Service capacity was not available in time.") from exc
        finally:
            self.waiting -= 1
        self.active += 1

    def release(self) -> None:
        self.active -= 1
        self.slots.release()


class AppResources:
    def __init__(
        self, settings: ResourceSettings, *,
        client_factory: Callable[..., httpx.AsyncClient] = httpx.AsyncClient,
    ) -> None:
        self.settings = settings
        self._factory = client_factory
        self._clients: dict[tuple[str, str, float, int], httpx.AsyncClient] = {}
        self._providers: dict[str, _Admission] = {}
        self._workers: dict[WorkerKind, tuple[_Admission, ThreadPoolExecutor]] = {}
        self._running: set[asyncio.Future[Any]] = set()
        self.started = False
        self.http_counts: dict[str, int] = {}

    def open(self) -> None:
        if self.started:
            raise RuntimeError("Application resources are already open.")
        capacities: tuple[tuple[WorkerKind, int], ...] = (
            ("work", self.settings.workers),
            ("diagnostic", self.settings.diagnostics),
            ("crew", self.settings.crew),
        )
        for kind, maximum in capacities:
            self._workers[kind] = (
                _Admission(maximum),
                ThreadPoolExecutor(max_workers=maximum, thread_name_prefix=f"queryflow-{kind}"),
            )
        self.started = True

    async def drain_workers(self, timeout: float) -> None:
        if self._running:
            _, pending = await asyncio.wait(tuple(self._running), timeout=timeout)
            if pending:
                logger.warning("queryflow_workers_still_running count=%d", len(pending))

    async def close_http(self) -> None:
        results = await asyncio.gather(
            *(client.aclose() for client in self._clients.values()), return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                logger.warning("queryflow_http_cleanup_failure type=%s", type(result).__name__)
        self._clients.clear()

    def close_workers(self) -> None:
        self.started = False
        for _, executor in self._workers.values():
            executor.shutdown(wait=False, cancel_futures=True)
        self._workers.clear()
        self._providers.clear()

    @asynccontextmanager
    async def http(
        self, provider: str, base_url: str, timeout: float,
        transport: httpx.AsyncBaseTransport | None,
    ) -> AsyncIterator[httpx.AsyncClient]:
        from semantic_text2sql.runtime import remaining_timeout

        conf = self.settings
        gate = self._providers.get(provider)
        if gate is None:
            gate = _Admission(conf.provider_concurrency)
            self._providers[provider] = gate
        started = monotonic()
        await gate.acquire(remaining_timeout(min(conf.pool_timeout, timeout)))
        key = (provider, base_url, timeout, id(transport))
        try:
            if key not in self._clients:
                self._clients[key] = self._factory(
                    base_url=base_url, transport=transport,
                    cookies=CookieJar(policy=_RejectCookies()),
                    limits=httpx.Limits(
                        max_connections=conf.http_connections,
                        max_keepalive_connections=conf.http_keepalive,
                        keepalive_expiry=conf.http_expiry,
                    ),
                    timeout=httpx.Timeout(
                        connect=min(timeout, conf.http_connect), read=min(timeout, conf.http_read),
                        write=min(timeout, conf.http_write), pool=min(timeout, conf.pool_timeout),
                    ),
                    event_hooks={"response": [self._observe_response]},
                )
            yield self._clients[key]
        except httpx.RequestError as exc:
            self._count(type(exc).__name__)
            raise
        finally:
            gate.release()
            logger.debug("queryflow_provider provider=%s elapsed_ms=%d active=%d waiting=%d",
                         provider, (monotonic() - started) * 1000, gate.active, gate.waiting)

    def _count(self, name: str) -> None:
        self.http_counts[name] = self.http_counts.get(name, 0) + 1

    async def _observe_response(self, response: httpx.Response) -> None:
        self._count("responses")
        if response.status_code == 429:
            self._count("rate_limited")

    async def run[T](self, kind: WorkerKind, fn: Callable[[], T]) -> T:
        from semantic_text2sql.runtime import remaining_timeout

        gate, executor = self._workers[kind]
        await gate.acquire(remaining_timeout(self.settings.pool_timeout))
        try:
            future = asyncio.get_running_loop().run_in_executor(executor, copy_context().run, fn)
        except BaseException:
            gate.release()
            raise
        self._running.add(future)

        def finished(done: asyncio.Future[T]) -> None:
            gate.release()
            self._running.discard(done)
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        # A cancelled waiter must not free a slot while native work is still running.
        return await asyncio.shield(future)


_RESOURCES: ContextVar[AppResources | None] = ContextVar("queryflow_resources", default=None)


@contextmanager
def use_resources(resources: AppResources) -> Iterator[None]:
    token = _RESOURCES.set(resources)
    try:
        yield
    finally:
        _RESOURCES.reset(token)


class ResourceScopeMiddleware:
    def __init__(self, app: ASGIApp, resources: AppResources) -> None:
        self.app, self.resources = app, resources

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self.resources.started:
            with use_resources(self.resources):
                await self.app(scope, receive, send)
        else:
            await self.app(scope, receive, send)


@asynccontextmanager
async def provider_client(
    provider: str, *, base_url: str = "", timeout: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    resources = _RESOURCES.get()
    if resources is not None:
        try:
            async with resources.http(provider, base_url, timeout, transport) as client:
                yield client
        except ResourceCapacityError as exc:
            raise httpx.PoolTimeout(str(exc)) from exc
    else:
        async with httpx.AsyncClient(
            base_url=base_url, timeout=timeout, transport=transport,
        ) as client:
            yield client


async def provider_post(
    client: httpx.AsyncClient, url: str, **kwargs: Any,
) -> httpx.Response:
    from semantic_text2sql.runtime import remaining_timeout

    timeout = remaining_timeout(float("inf"))
    try:
        async with asyncio.timeout(None if math.isinf(timeout) else timeout):
            return await client.post(url, **kwargs)
    except TimeoutError as exc:
        raise httpx.TimeoutException("Provider request deadline elapsed.") from exc


async def _run[T, **P](
    kind: WorkerKind, fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs,
) -> T:
    resources = _RESOURCES.get()
    if resources is None:
        return await asyncio.to_thread(fn, *args, **kwargs)
    return await resources.run(kind, partial(fn, *args, **kwargs))


async def run_blocking[T, **P](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    return await _run("work", fn, *args, **kwargs)


async def run_diagnostic[T, **P](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    return await _run("diagnostic", fn, *args, **kwargs)


async def run_crew[T, **P](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    return await _run("crew", fn, *args, **kwargs)
