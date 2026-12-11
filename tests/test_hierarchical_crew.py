import asyncio
import json
import os
from typing import Any

import pytest
from fastapi.testclient import TestClient

from semantic_text2sql.agent import TextToSQLAgent
from semantic_text2sql.api import create_app
from semantic_text2sql.crew_advisory import consult
from semantic_text2sql.models import TokenUsage
from semantic_text2sql.run_history import RunHistoryStore
from semantic_text2sql.runtime import RequestBudget


def test_hierarchy_requires_durable_budget() -> None:
    notes, _, ledger = asyncio.run(
        consult("Compare cohorts", None, "test", "test", RequestBudget(60), hierarchical=True)
    )
    assert not notes
    assert [(entry.kind, entry.status) for entry in ledger] == [("TOOL", "FAILED")]


def test_real_crew_manager_asks_one_selected_specialist(monkeypatch: Any) -> None:
    if os.getenv("TEXT2SQL_TEST_REAL_CREW") != "true":
        pytest.skip("Requires the optional CrewAI environment")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("CREWAI_TRACING_ENABLED", "false")
    events: list[dict[str, Any]] = []
    reservations: list[str] = []

    class Scripted:
        calls = 0

        async def complete_detailed(self, model: str, prompt: str) -> tuple[str, TokenUsage]:
            self.calls += 1
            if self.calls == 1:
                return (
                    'Thought: Ask the schema specialist.\nAction: Ask question to coworker\n'
                    'Action Input: {"coworker":"Schema Expert","question":"What is missing?",'
                    '"context":"Compare cohorts"}'
                ), TokenUsage()
            if self.calls == 2:
                return (
                    "Thought: Verify columns.\nAction: Read scoped schema\nAction Input: {}",
                    TokenUsage(),
                )
            if self.calls == 3:
                assert "verified_customer_key" in prompt
            return 'Final Answer: {"checks":["Verify grain"]}', TokenUsage()

    async def record(event: dict[str, Any]) -> None:
        events.append(event)

    model = Scripted()
    notes, _, ledger = asyncio.run(consult(
        "Compare cohorts", model, "test", "test",
        RequestBudget(60, durable_reserve=reservations.append), hierarchical=True,
        record_event=record,
        evidence=json.dumps({"candidate_sql": "SELECT 1", "evidence": {
            "schema": {"customers": ["verified_customer_key"]},
        }}),
    ))
    assert notes == ["Verify grain"]
    assert model.calls == 4
    assert reservations == ["collaboration", "model", "delegation", "model", "model", "model"]
    assert [(e["sender"], e["receiver"], e["kind"]) for e in events] == [
        ("Manager", "Schema Expert", "QUESTION"),
    ]
    assert sum(entry.component == "crew_delegation" for entry in ledger) == 1


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("scenario", ["metric", "mapping", "invalid_repair", "absent", "simple"])
def test_http_crew_repairs_candidate(
    tmp_path: Any, monkeypatch: Any, durable: bool, scenario: str, registry: Any,
) -> None:
    dsn = os.getenv("TEXT2SQL_TEST_WORKFLOW_POSTGRES_DSN")
    if os.getenv("TEXT2SQL_TEST_REAL_CREW") != "true" or (durable and not dsn):
        pytest.skip("Requires real CrewAI; durable case also requires PostgreSQL")
    from uuid import uuid4

    from test_kpi_first import fixture

    from semantic_text2sql.workflow_checkpoints import WorkflowCheckpoints

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    glossary_dir = tmp_path / "glossaries"
    glossary_dir.mkdir()
    if scenario == "metric":
        metric_dir = tmp_path / "metric"
        metric_dir.mkdir()
        registry, catalog = fixture(metric_dir)
        (catalog_dir / "shop.json").write_text(catalog.model_dump_json())
        question = "What is the net revenue?"
    elif scenario in {"mapping", "invalid_repair", "absent"}:
        import sqlite3

        with sqlite3.connect(tmp_path / "shop" / "shop.sqlite") as db:
            db.execute("UPDATE customers SET country = 'DE' WHERE country = 'Germany'")
        (glossary_dir / "shop.json").write_text(json.dumps({
            "db_id": "shop", "version": "1", "source": "test", "precedence": ["question"],
            "terms": [{"term": "country", "definition": "Residence country",
                       "columns": ["customers.country"], "value_aliases": {"Germany": "DE"}}],
        }))
        question = "List customers in " + ("Spain" if scenario == "absent" else "Germany")
    else:
        question = "Count customers"
    for key, value in {
        "TEXT2SQL_DATABASE_ROOT": str(registry.root),
        "TEXT2SQL_SEMANTIC_CATALOG_ROOT": str(catalog_dir),
        "TEXT2SQL_PROFILE_ROOT": str(tmp_path / "profiles"),
        "TEXT2SQL_GLOSSARY_ROOT": str(glossary_dir),
        "TEXT2SQL_CONVERSATIONAL_AGENT_ENABLED": "true",
        "TEXT2SQL_EMBEDDING_PRELOAD": "false", "TEXT2SQL_ASSISTANT_PROVIDER": "agentrouter",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("TEXT2SQL_CREW_RECOVERY_ENABLED", raising=False)

    async def setup() -> None:
        journal = WorkflowCheckpoints(dsn)
        await journal.open(setup=True)
        await journal.close()

    monkeypatch.delenv("TEXT2SQL_WORKFLOW_POSTGRES_DSN", raising=False)
    if durable and dsn:
        monkeypatch.setenv("TEXT2SQL_WORKFLOW_POSTGRES_DSN", dsn)
        monkeypatch.setenv("TEXT2SQL_WORKFLOW_KEY", "ab" * 32)
        asyncio.run(setup())
    generated: list[str] = []
    executed: list[str] = []
    original_execute = type(registry).execute

    def execute(self: Any, db_id: str, sql: str, **kwargs: Any) -> Any:
        executed.append(sql)
        return original_execute(self, db_id, sql, **kwargs)

    monkeypatch.setattr(type(registry), "execute", execute)

    class Generator:
        async def generate(self, **kwargs: Any) -> tuple[str, int]:
            if scenario in {"mapping", "invalid_repair", "absent"}:
                value = "Germany" if not generated else "DE"
                if generated:
                    assert "verified literal-only filter correction" in kwargs["evidence"]
                sql = f"SELECT name FROM customers WHERE country = '{value}'"
                if scenario == "absent":
                    sql = "SELECT name FROM customers WHERE country = 'Spain'"
                if scenario == "invalid_repair" and generated:
                    sql = "SELECT name FROM customers"
            elif scenario == "simple":
                sql = "SELECT COUNT(*) AS n FROM customers"
            elif not generated:
                sql = "SELECT SUM(amount) AS n FROM orders WHERE status = 'complete'"
            else:
                assert "Subtract approved refunds" in kwargs["feedback"]
                sql = ("SELECT SUM(amount) - SUM(refund_amount) AS n "
                       "FROM orders WHERE status = 'complete'")
            generated.append(sql)
            return sql, 1

    class Assistant:
        crew_calls = 0

        async def complete_structured(self, *args: Any) -> tuple[str, TokenUsage]:
            if scenario == "invalid_repair" and len(generated) == 2:
                return json.dumps({
                    "action": "ANSWER", "intent": "NEW_QUERY",
                    "answer": "The filter repair could not be verified.",
                }), TokenUsage()
            return json.dumps({
                "action": "CALL_TOOL", "intent": "NEW_QUERY", "tool": "ask_data",
                "tool_arguments": {"objective": question, "operation": "NEW_QUERY"},
                "finish_after_tool": True,
            }), TokenUsage()

        async def complete_detailed(self, model: str, prompt: str) -> tuple[str, TokenUsage]:
            self.crew_calls += 1
            if scenario == "absent":
                assert "completed_tools" in prompt
                return "Final Answer: " + json.dumps({
                    "action": "INFORM", "diagnosis_code": "ZERO_RESULT",
                    "diagnosis_summary": "No rows matched.", "confidence": 1,
                    "claims": [], "evidence_ids": [], "repair_instruction": None,
                    "requires_human_review": False,
                }), TokenUsage()
            if scenario in {"mapping", "invalid_repair"}:
                if self.crew_calls == 1:
                    return (
                        "Thought: Check the documented representation.\n"
                        "Action: Ask question to coworker\n"
                        'Action Input: {"coworker":"Data Expert","question":"Verify mapping",'
                        '"context":"customers.country Germany"}'
                    ), TokenUsage()
                if self.crew_calls == 2:
                    return (
                        "Thought: Verify live.\nAction: Resolve filter value\n"
                        'Action Input: {"table":"customers","column":"country","value":"Germany"}'
                    ), TokenUsage()
                if self.crew_calls == 3:
                    assert "canonical_value_exists" in prompt
                if self.crew_calls >= 3:
                    import re

                    ids = re.findall(r"evidence_id[^a-f0-9]+([a-f0-9]{32})", prompt)
                    if self.crew_calls == 3:
                        assert ids
                        return f"Final Answer: Mapping evidence_id: {ids[-1]}", TokenUsage()
                    assert "completed_tools" in prompt
                    assert ids
                    return "Final Answer: " + json.dumps({
                        "action": "REPAIR", "diagnosis_code": "VERIFIED_FILTER_MAPPING",
                        "diagnosis_summary": "Use the verified representation.",
                        "confidence": 1, "claims": [], "evidence_ids": [ids[-1]],
                        "repair_instruction": "Change only the verified literal.",
                        "requires_human_review": False,
                    }), TokenUsage()
                return 'Final Answer: {"checks":[]}', TokenUsage()
            if self.crew_calls == 1:
                assert "SUM(amount)" in prompt
                return (
                    "Thought: Check schema.\nAction: Ask question to coworker\n"
                    'Action Input: {"coworker":"Schema Expert","question":"Which columns exist?",'
                    '"context":"Inspect orders"}'
                ), TokenUsage()
            if self.crew_calls == 2:
                return (
                    "Thought: Inspect.\nAction: Read scoped schema\nAction Input: {}",
                    TokenUsage(),
                )
            return 'Final Answer: {"checks":["Subtract approved refunds"]}', TokenUsage()

    assistant = Assistant()
    app = create_app(TextToSQLAgent(registry, Generator()),
                     conversation_completers={"agentrouter": assistant},
                     crew_completers={"agentrouter": assistant},
                     run_history=RunHistoryStore(None))
    with TestClient(app) as client:
        response = client.post("/api/chat", json={
            "session_id": uuid4().hex,
            **({"workflow_key": uuid4().hex * 2} if durable else {}),
            "db_id": "shop", "message": question, "model": "test",
        })
    assert response.status_code == 200
    body = response.json()
    if scenario == "simple":
        assert body["generation"]["rows"] == [[2]]
        assert assistant.crew_calls == 0
        return
    if scenario == "mapping":
        assert body["generation"] and body["generation"]["rows"] == [["Anna"]], body["message"]
        assert len(generated) == 2 and generated[0] in executed
        assert body["generation"]["recovery"]["diagnosis_code"] == "VERIFIED_FILTER_MAPPING"
        assert assistant.crew_calls == 4
        return
    if scenario == "invalid_repair":
        assert body["generation"] and not body["generation"]["accepted"], body["message"]
        assert len(generated) == 2 and generated[1] not in executed
        assert body["generation"]["attempts"][-1]["validation"]["code"] == (
            "UNVERIFIED_FILTER_REPAIR"
        )
        return
    if scenario == "absent":
        assert body["generation"]["accepted"] and body["generation"]["rows"] == []
        assert assistant.crew_calls == 1 and len(generated) == 1
        assert body["generation"]["recovery"]["usage"]["database_probe_count"] == 0
        assert "Spain" in body["generation"]["sql"]
        return
    expected = original_execute(registry, "shop", generated[-1], max_rows=10)[1]
    assert body["generation"] and body["generation"]["rows"] == expected, body["message"]
    assert len(generated) == 2 and generated[0] not in executed
    assert generated[1] in executed
    assert assistant.crew_calls == 4
    assert any(item["component"] == "crew_delegation" for item in body["call_ledger"])
