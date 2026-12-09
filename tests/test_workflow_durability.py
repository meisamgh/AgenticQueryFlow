from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from semantic_text2sql.conversational_agent import AgentDecision, ToolInput
from semantic_text2sql.models import ChatRequest
from semantic_text2sql.workflow_checkpoints import WorkflowCheckpoints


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
                assert (await second.latest(identity))["ready_decision"] is None
                assert (await second.latest(identity))["status"] == "IN_FLIGHT"
        finally:
            await second.close()

    asyncio.run(exercise())
