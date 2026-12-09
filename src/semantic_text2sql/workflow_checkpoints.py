"""Opt-in PostgreSQL journal and encrypted pre-tool decision checkpoints."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import time
from typing import Any, Literal, TypedDict, cast
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from psycopg import AsyncConnection, Connection
from psycopg_pool import AsyncConnectionPool, ConnectionPool, PoolClosed, PoolTimeout

from semantic_text2sql.durable_budget import SETUP_SQL, load_budget
from semantic_text2sql.resources import ResourceSettings, run_blocking
from semantic_text2sql.runtime import RequestBudget, RequestBudgetExceeded, remaining_timeout

type WorkflowStatus = Literal["STARTED", "FINISHED", "FAILED", "CANCELLED", "READY", "IN_FLIGHT"]


class WorkflowMilestone(TypedDict):
    schema_version: int
    run_id: str
    status: WorkflowStatus
    recorded_at: float
    ready_decision: str | None


def _record(state: WorkflowMilestone) -> WorkflowMilestone:
    return state


class WorkflowCheckpoints:
    def __init__(
        self, dsn: str, encryption_key: bytes | None = None,
        *, settings: ResourceSettings | None = None,
    ) -> None:
        self._dsn = dsn
        self._key = encryption_key
        self._pool: AsyncConnectionPool[AsyncConnection[Any]] | None = None
        self._lease_pool: AsyncConnectionPool[AsyncConnection[Any]] | None = None
        self._budget_pool: ConnectionPool[Connection[Any]] | None = None
        self._graph: Any = None
        self._settings = settings or ResourceSettings.from_environment()

    @classmethod
    def from_environment(
        cls, settings: ResourceSettings | None = None,
    ) -> WorkflowCheckpoints | None:
        dsn = os.getenv("TEXT2SQL_WORKFLOW_POSTGRES_DSN")
        if not dsn:
            return None
        raw_key = os.getenv("TEXT2SQL_WORKFLOW_KEY")
        if not raw_key:
            return cls(dsn, settings=settings)
        try:
            key = bytes.fromhex(raw_key)
            if len(key) != 32:
                raise ValueError
        except ValueError:
            raise ValueError("TEXT2SQL_WORKFLOW_KEY must be 64 hexadecimal characters") from None
        return cls(dsn, key, settings=settings)

    async def open(self, *, setup: bool = False) -> None:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from langgraph.checkpoint.serde.encrypted import EncryptedSerializer
        from psycopg.rows import dict_row
        settings = self._settings
        timeout = settings.pool_timeout
        pool = AsyncConnectionPool(
            self._dsn, min_size=settings.checkpoint_min, max_size=settings.checkpoint_max,
            timeout=timeout, open=False, max_waiting=settings.checkpoint_max * 2,
            kwargs={
                "autocommit": True, "prepare_threshold": 0,
                "row_factory": dict_row, "client_encoding": "UTF8", "connect_timeout": 5,
                "options": "-c statement_timeout=5000",
            },
        )
        leases = AsyncConnectionPool(
            self._dsn, min_size=0, max_size=settings.workflow_leases, timeout=timeout,
            max_waiting=settings.workflow_leases * 2, open=False,
            kwargs={"autocommit": True, "row_factory": dict_row, "connect_timeout": 5,
                    "options": "-c statement_timeout=3000"},
        )
        budgets = ConnectionPool(
            self._dsn, min_size=settings.budget_min, max_size=settings.budget_max,
            timeout=timeout, max_waiting=settings.budget_max * 2, open=False,
            kwargs={"connect_timeout": 3, "options": "-c statement_timeout=3000"},
        )
        # Assign ownership before the first await so partial startup can unwind.
        self._pool, self._lease_pool, self._budget_pool = pool, leases, budgets
        try:
            await pool.open(wait=True, timeout=timeout)
            await leases.open()
            await run_blocking(budgets.open, wait=True, timeout=timeout)
            serde = EncryptedSerializer.from_pycryptodome_aes(key=self._key) if self._key else None
            saver = AsyncPostgresSaver(cast(Any, pool), serde=serde)  # configured with dict_row
            if setup:
                await saver.setup()
                async with pool.connection() as conn, conn.transaction():
                    for statement in SETUP_SQL.split(";"):
                        if statement.strip():
                            await conn.execute(statement)
            graph = StateGraph(WorkflowMilestone)
            graph.add_node("record", _record)
            graph.add_edge(START, "record")
            graph.add_edge("record", END)
            self._graph = graph.compile(checkpointer=saver)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        operations = [pool.close() for pool in (self._lease_pool, self._pool) if pool is not None]
        if self._budget_pool is not None:
            operations.append(asyncio.to_thread(self._budget_pool.close))
        results = await asyncio.gather(*operations, return_exceptions=True)
        self._pool = None
        self._lease_pool = None
        self._budget_pool = None
        self._graph = None
        for result in results:
            if isinstance(result, BaseException):
                raise result

    @asynccontextmanager
    async def lease(self, run_id: str) -> AsyncIterator[bool]:
        if self._lease_pool is None:
            raise RuntimeError("Workflow lease pool is not open")
        key = int.from_bytes(bytes.fromhex(run_id)[:8], "big", signed=True)
        try:
            async with self._lease_pool.connection(
                timeout=remaining_timeout(self._settings.pool_timeout),
            ) as conn:
                try:
                    cursor = await conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (key,))
                    row = await cursor.fetchone()
                    locked = bool(row and row["locked"])
                except BaseException:
                    # The server may have acquired the session lock before cancellation.
                    await conn.close()
                    raise
                try:
                    yield locked
                finally:
                    if locked:
                        try:
                            await conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
                        except BaseException:
                            await conn.close()
                            raise
        except (PoolTimeout, PoolClosed) as exc:
            raise RequestBudgetExceeded("Workflow lease capacity unavailable.") from exc

    def run_identity(self, request: dict[str, Any], scope: str) -> str:
        if self._key is None:
            raise ValueError("Durable retry requires TEXT2SQL_WORKFLOW_KEY")
        serialized = json.dumps([1, scope, request], sort_keys=True, separators=(",", ":"))
        return hmac.new(self._key, serialized.encode(), hashlib.sha256).hexdigest()

    async def latest(self, run_id: str) -> dict[str, Any]:
        if self._graph is None:
            raise RuntimeError("Checkpoint pool is not open")
        snapshot = await self._graph.aget_state({"configurable": {"thread_id": run_id}})
        return dict(snapshot.values)

    async def record_delegation(self, run_id: str, event: dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb

        if self._pool is None:
            raise RuntimeError("Checkpoint pool is not open")
        timeout = remaining_timeout(self._settings.pool_timeout)
        async with self._pool.connection(timeout=timeout) as conn:
            await conn.execute("""
                INSERT INTO queryflow_delegation_event (event_id, run_id, event)
                VALUES (%s, %s, %s) ON CONFLICT (event_id) DO NOTHING
            """, (event["message_id"], run_id, Jsonb(event)))

    async def budget(
        self, run_id: str, session_id: str, initial: RequestBudget, *, allow_create: bool,
    ) -> RequestBudget:
        if self._budget_pool is None:
            raise RequestBudgetExceeded("Durable budget pool is unavailable.")
        return await run_blocking(
            load_budget, self._dsn, run_id, session_id, initial, allow_create=allow_create,
            pool=self._budget_pool, pool_timeout=self._settings.pool_timeout,
        )

    async def record(
        self, run_id: str,
        status: str,
        *,
        ready_decision: str | None = None,
    ) -> None:
        if status not in ("STARTED", "FINISHED", "FAILED", "CANCELLED", "READY", "IN_FLIGHT"):
            raise ValueError("Invalid workflow status")
        if self._graph is None:
            raise RuntimeError("Checkpoint pool is not open")
        if ready_decision is not None and (status != "READY" or self._key is None):
            raise ValueError("Decision checkpoints require encrypted READY state")
        await self._graph.ainvoke(
            WorkflowMilestone(
                schema_version=1, run_id=run_id,
                status=cast(WorkflowStatus, status), recorded_at=time(),
                ready_decision=ready_decision,
            ),
            config={"configurable": {"thread_id": run_id}},
        )

    async def history(self, run_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        if self._graph is None:
            raise RuntimeError("Checkpoint pool is not open")
        return [
            {"checkpoint_id": snapshot.config["configurable"]["checkpoint_id"],
             "values": dict(snapshot.values)}
            async for snapshot in self._graph.aget_state_history(
                {"configurable": {"thread_id": run_id}}, limit=max(1, min(limit, 100)),
            )
        ]


async def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["setup", "smoke"])
    args = parser.parse_args()
    journal = WorkflowCheckpoints.from_environment()
    if journal is None:
        parser.error("Set TEXT2SQL_WORKFLOW_POSTGRES_DSN to a dedicated state database.")
        return
    await journal.open(setup=args.command == "setup")
    try:
        if args.command == "smoke":
            run_id = uuid4().hex
            await journal.record(run_id, "STARTED")
            await journal.close()
            await journal.open()
            await journal.record(run_id, "FINISHED")
            assert {item["values"].get("status") for item in await journal.history(run_id)} >= {
                "STARTED", "FINISHED",
            }
            print("PostgreSQL milestone history survived a pool restart.")
    finally:
        await journal.close()


if __name__ == "__main__":
    asyncio.run(_main())
