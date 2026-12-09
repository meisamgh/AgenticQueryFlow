from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from semantic_text2sql.conversational_agent import AgentDecision, ToolInput
from semantic_text2sql.durable_budget import SETUP_SQL, load_budget
from semantic_text2sql.models import ChatRequest
from semantic_text2sql.runtime import RequestBudget, RequestBudgetExceeded
from semantic_text2sql.workflow_checkpoints import WorkflowCheckpoints


def test_unavailable_reservation_never_starts_external_operation() -> None:
    ran = False

    def unavailable(kind: str) -> None:
        raise RequestBudgetExceeded("Storage unavailable")

    async def external() -> None:
        nonlocal ran
        ran = True

    budget = RequestBudget(10, durable_reserve=unavailable)
    with pytest.raises(RequestBudgetExceeded):
        asyncio.run(budget.wait(external(), kind="model"))
    assert not ran
    assert budget.model_calls == 0


def test_real_budget_survives_process_exit_and_concurrent_claims() -> None:
    dsn = os.getenv("TEXT2SQL_TEST_WORKFLOW_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL state database")
    run_id = uuid4().hex
    with psycopg.connect(dsn) as conn:
        conn.execute(SETUP_SQL)
    child = subprocess.run([sys.executable, "-c",
        'import os,sys; from semantic_text2sql.durable_budget import load_budget; '
        'from semantic_text2sql.runtime import RequestBudget; '
        'b=load_budget(os.environ["TEXT2SQL_TEST_WORKFLOW_POSTGRES_DSN"],sys.argv[1],'
        '"owner",RequestBudget(30,2,1),allow_create=True); b.claim("model"); os._exit(17)',
        run_id], timeout=15, check=False)
    assert child.returncode == 17
    a = load_budget(dsn, run_id, "owner", RequestBudget(99, 99, 99), allow_create=False)
    b = load_budget(dsn, run_id, "owner", RequestBudget(99, 99, 99), allow_create=False)
    assert a.model_calls == 1 and a.max_model_calls == 2 and a.remaining() <= 30
    asyncio.run(a.record_tokens(7, None))
    asyncio.run(b.record_tokens(3, 5))
    a.claim("repair")
    a.claim("delegation")
    b.claim("delegation")
    with pytest.raises(RequestBudgetExceeded):
        a.claim("delegation")
    with psycopg.connect(dsn) as conn:
        assert conn.execute(
            "SELECT input_tokens, output_tokens, repair_calls "
            "FROM queryflow_execution_budget WHERE run_id = %s", (run_id,),
        ).fetchone() == (10, 5, 1)

    def claim(budget: RequestBudget) -> bool:
        try:
            budget.claim("model")
        except RequestBudgetExceeded:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(claim, [a, b])) == [False, True]
    with pytest.raises(RequestBudgetExceeded):
        load_budget(dsn, run_id, "wrong", RequestBudget(99), allow_create=False)
    with psycopg.connect(dsn) as conn:
        conn.execute("UPDATE queryflow_execution_budget SET deadline = now() WHERE run_id = %s",
                     (run_id,))
    with pytest.raises(RequestBudgetExceeded):
        a.claim("database")
    with pytest.raises(RequestBudgetExceeded):
        load_budget(dsn, run_id, "owner", RequestBudget(99), allow_create=True)


def test_postgres_ready_decision_survives_restart_and_serializes_lease() -> None:
    dsn = os.getenv("TEXT2SQL_TEST_WORKFLOW_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL state database")

    async def exercise() -> None:
        first = WorkflowCheckpoints(dsn, b"a" * 32)
        second = WorkflowCheckpoints(dsn, b"a" * 32)
        request = ChatRequest(session_id="test", db_id="shop", message="Count orders",
                              workflow_key=uuid4().hex * 2)
        identity = first.run_identity(request.model_dump(mode="json"), "assistant-v1")
        decision = AgentDecision(action="CALL_TOOL", intent="NEW_QUERY", tool="ask_data",
                                 tool_arguments=ToolInput(objective="Count orders"))
        await first.open(setup=True)
        await second.open()
        try:
            async with first.lease(identity) as acquired:
                assert acquired
                async with second.lease(identity) as contender:
                    assert not contender
                await first.record(identity, "READY", ready_decision=decision.model_dump_json())
        finally:
            await first.close()
        try:
            async with second.lease(identity) as acquired:
                assert acquired
                latest = await second.latest(identity)
                assert latest["status"] == "READY"
                assert AgentDecision.model_validate_json(latest["ready_decision"]) == decision
                await second.record(identity, "IN_FLIGHT")
                await second.budget(identity, request.session_id, RequestBudget(30),
                                    allow_create=True)
                event = {"message_id": uuid4().hex, "receiver": "Schema Expert"}
                await second.record_delegation(identity, event)
                await second.record_delegation(identity, event)
                with psycopg.connect(dsn) as conn:
                    assert conn.execute(
                        "SELECT event FROM queryflow_delegation_event WHERE run_id = %s",
                        (identity,),
                    ).fetchall() == [(event,)]
                assert (await second.latest(identity))["ready_decision"] is None
                assert (await second.latest(identity))["status"] == "IN_FLIGHT"
        finally:
            await second.close()

    asyncio.run(exercise())
