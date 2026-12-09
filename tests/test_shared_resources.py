from __future__ import annotations

import asyncio
import os
from pathlib import Path
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from semantic_text2sql.api import create_app
from semantic_text2sql.database import DatabaseError
from semantic_text2sql.llm import GroqSQLModel
from semantic_text2sql.postgres import PostgresRegistry
from semantic_text2sql.resources import (
    AppResources,
    ResourceCapacityError,
    ResourceSettings,
    provider_client,
    use_resources,
)
from semantic_text2sql.runtime import RequestBudget, RequestBudgetExceeded, use_request_budget
from semantic_text2sql.workflow_checkpoints import WorkflowCheckpoints


def test_http_reuse_retries_credentials_cookies_and_shutdown(monkeypatch: Any) -> None:
    monkeypatch.setattr("semantic_text2sql.llm._groq_retry_delay", lambda _: 0)
    clients: list[httpx.AsyncClient] = []
    requests: list[httpx.Request] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        client = httpx.AsyncClient(**kwargs)
        clients.append(client)
        return client

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429)
        return httpx.Response(200, headers={"set-cookie": "private=value"}, json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })

    async def scenario() -> None:
        resources = AppResources(ResourceSettings(), client_factory=factory)
        app = create_app(resources=resources)
        async with app.router.lifespan_context(app):
            transport = httpx.MockTransport(respond)
            a, b = [GroqSQLModel(key, "https://example.test/v1", transport=transport)
                    for key in ("first", "second")]
            budget = RequestBudget(10)
            with use_request_budget(budget):
                _, usage = await budget.wait(a.complete_detailed("model", "a"), kind="model")
            await b.complete_detailed("model", "b")
            assert budget.model_calls == 2 and usage.provider_retries == 1
            assert len(clients) == 1 and not clients[0].is_closed
            assert [r.headers["authorization"] for r in requests] == [
                "Bearer first", "Bearer first", "Bearer second",
            ]
            assert not any("cookie" in r.headers for r in requests)
        assert clients[0].is_closed

    monkeypatch.setenv("TEXT2SQL_EMBEDDING_PRELOAD", "false")
    monkeypatch.setenv("TEXT2SQL_GRAPH_ENABLED", "false")
    asyncio.run(scenario())


def test_provider_wait_and_http_cancellation_release_capacity() -> None:
    async def scenario() -> None:
        resources = AppResources(ResourceSettings(provider_concurrency=1, pool_timeout=.2))
        entered = asyncio.Event()

        async def handler(_: httpx.Request) -> httpx.Response:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError

        async def call() -> None:
            async with provider_client("test", timeout=1, transport=transport) as client:
                await client.get("https://example.test/")

        transport = httpx.MockTransport(handler)
        resources.open()
        try:
            with use_resources(resources):
                active = asyncio.create_task(call())
                await asyncio.wait_for(entered.wait(), 1)
                waiting = asyncio.create_task(call())
                await asyncio.sleep(0)
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                with pytest.raises(httpx.PoolTimeout):
                    await call()
                active.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await active
                async with provider_client("test", timeout=1, transport=transport):
                    pass
        finally:
            await resources.close_http()
            resources.close_workers()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["diagnostic", "crew"])
def test_cancelled_thread_retains_slot_until_native_work_finishes(kind: Any) -> None:
    async def scenario() -> None:
        resources = AppResources(ResourceSettings(diagnostics=1, crew=1, pool_timeout=.04))
        release, started = Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def block() -> None:
            loop.call_soon_threadsafe(started.set)
            release.wait(2)

        resources.open()
        try:
            first = asyncio.create_task(resources.run(kind, block))
            await asyncio.wait_for(started.wait(), 1)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            with pytest.raises(ResourceCapacityError):
                await resources.run(kind, lambda: None)
            # DB/budget work can continue while a CrewAI or diagnostic thread remains occupied.
            assert await resources.run("work", lambda: 7) == 7
        finally:
            release.set()
            await resources.drain_workers(1)
            resources.close_workers()

    asyncio.run(scenario())


def test_chat_overload_cancellation_and_shutdown(tmp_path: Path, monkeypatch: Any) -> None:
    entered, cancelled = Event(), Event()

    class Held:
        async def complete_structured_task(self, *args: Any) -> Any:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        complete_detailed = complete_structured_task

    for key, value in {
        "TEXT2SQL_EMBEDDING_PRELOAD": "false", "TEXT2SQL_GRAPH_ENABLED": "false",
        "TEXT2SQL_DATABASE_ROOT": str(tmp_path),
        "TEXT2SQL_CONVERSATIONAL_AGENT_ENABLED": "true",
        "TEXT2SQL_ASSISTANT_PROVIDER": "groq",
    }.items():
        monkeypatch.setenv(key, value)
    resources = AppResources(ResourceSettings(active_jobs=1, pending_jobs=1, shutdown_grace=.01))
    app = create_app(resources=resources, conversation_completers={"groq": Held()})
    payload = {"session_id": "running", "db_id": "books", "message": "Count books"}
    with TestClient(app) as client:
        active = client.post("/api/chat/jobs", json=payload)
        assert active.status_code == 202
        assert entered.wait(1)
        queued = client.post("/api/chat/jobs", json={**payload, "session_id": "queued"})
        assert queued.status_code == 202
        assert client.post("/api/chat/jobs", json=payload).status_code == 429
        assert client.post("/api/chat", json=payload).status_code == 429
        assert client.delete("/api/chat/jobs/" + queued.json()["job_id"]).json() == {
            "job_id": queued.json()["job_id"], "status": "cancelled",
        }
    assert cancelled.is_set()
    assert not resources.started


def test_real_analytical_pool_isolation_cleanup_and_deadline() -> None:
    dsn = os.getenv("TEXT2SQL_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires disposable PostgreSQL.")
    registry = PostgresRegistry({"one": dsn, "two": dsn})
    registry.open(maximum=1, timeout=.5)
    try:
        with registry.connect("one") as conn:
            pid = conn.info.backend_pid
            conn.execute("SET application_name = 'borrower'")
            with use_request_budget(RequestBudget(.04)), pytest.raises(DatabaseError) as err:
                registry.execute("one", "SELECT 1", max_rows=1)
            assert err.value.code == "SQL_EXECUTION_FAILED"
            with registry.connect("two") as other:
                assert other.info.backend_pid != pid
        with pytest.raises(DatabaseError):
            registry.execute("one", "SELECT 1 / 0", max_rows=1)
        with registry.connect("one") as conn:
            assert conn.info.backend_pid == pid
            assert conn.execute("SHOW application_name").fetchone() != ("borrower",)
            assert conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert registry.pool_stats()["one"]["connections_num"] == 1
    finally:
        registry.close()


def test_real_lease_cancellation_does_not_starve_checkpoints_or_reset_budget() -> None:
    dsn = os.getenv("TEXT2SQL_TEST_WORKFLOW_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires disposable PostgreSQL.")

    async def scenario() -> None:
        journal = WorkflowCheckpoints(
            dsn, settings=ResourceSettings(checkpoint_max=1, workflow_leases=1, budget_max=1),
        )
        identity = uuid4().hex
        entered = asyncio.Event()

        async def hold() -> None:
            async with journal.lease(identity) as acquired:
                assert acquired
                entered.set()
                await asyncio.Event().wait()

        await journal.open(setup=True)
        try:
            lease = asyncio.create_task(hold())
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(journal.record(identity, "STARTED"), 2)
            a = await journal.budget(identity, "owner", RequestBudget(10, 1), allow_create=True)
            b = await journal.budget(identity, "owner", RequestBudget(10, 1), allow_create=False)
            outcomes = await asyncio.gather(a.reserve("model"), b.reserve("model"),
                                            return_exceptions=True)
            assert sum(isinstance(x, RequestBudgetExceeded) for x in outcomes) == 1
            lease.cancel()
            with pytest.raises(asyncio.CancelledError):
                await lease
            async with journal.lease(identity) as acquired:
                assert acquired
            with psycopg.connect(dsn) as conn:
                assert conn.execute("SELECT model_calls FROM queryflow_execution_budget "
                                    "WHERE run_id = %s", (identity,)).fetchone() == (1,)
        finally:
            await journal.close()

    asyncio.run(scenario())
