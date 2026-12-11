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


@pytest.mark.parametrize("invented", [False, True])
def test_real_crew_repairs_required_join(registry: Any, invented: bool) -> None:
    if os.getenv("TEXT2SQL_TEST_REAL_CREW") != "true":
        pytest.skip("Requires the real CrewAI runtime")
    import re

    from semantic_text2sql.crew_evidence import active_evidence_reviewer
    from semantic_text2sql.models import GenerateRequest, SemanticContract

    wrong = ("SELECT SUM(o.amount) AS total FROM orders AS o JOIN customers AS c "
             "ON o.order_id = c.customer_id WHERE c.country = 'Germany'")
    corrected = wrong.replace("o.order_id =", "o.customer_id =")
    contract = SemanticContract.model_validate({"kpi_grounding": {
        "resolution": {"status": "RESOLVED", "selected_ids": ["total"]},
        "catalog_version": 1, "join_status": "CONNECTED",
        "required_relationships": [{
            "child_table": "orders", "child_columns": ["customer_id"],
            "parent_table": "customers", "parent_columns": ["customer_id"],
            "cardinality": "many_to_one", "provenance": "approved_catalog",
        }],
    }})

    class Catalog:
        def lookup(self, query: str, *, allowed_tables: set[str]) -> dict[str, Any]:
            assert allowed_tables == {"customers", "orders"}
            return {"relationship_definitions": [{
                "source": "table:orders", "target": "table:customers", "authoritative": True,
                "facts": {"child_columns": ["customer_id"], "parent_columns": ["customer_id"]},
            }]}

    class Scripted:
        calls = 0
        generated = 0

        async def generate(self, **kwargs: Any) -> tuple[str, int, TokenUsage]:
            self.generated += 1
            if self.generated == 2:
                assert "verified join predicate" in kwargs["feedback"]
            return (wrong if self.generated == 1 else corrected), 0, TokenUsage()

        async def complete_detailed(self, model: str, prompt: str) -> tuple[str, TokenUsage]:
            self.calls += 1
            if self.calls == 1:
                assert "required_relationships" in prompt
                return (
                    "Thought: Check the required key mapping.\nAction: Ask question to coworker\n"
                    'Action Input: {"coworker":"Schema Expert","question":"Verify keys",'
                    '"context":"orders and customers"}'
                ), TokenUsage()
            if self.calls == 2:
                return (
                    "Thought: Look up approved keys.\nAction: Find authorized relationships\n"
                    "Action Input: {}"
                ), TokenUsage()
            ids = re.findall(r"evidence_id[^a-f0-9]+([a-f0-9]{32})", prompt)
            assert ids
            if self.calls == 3:
                return f"Final Answer: Relationship evidence_id: {ids[-1]}", TokenUsage()
            identity = "invented" if invented else ids[-1]
            return "Final Answer: " + json.dumps({
                "action": "REPAIR", "diagnosis_code": "WRONG_KEYS",
                "diagnosis_summary": "Use the required keys.", "confidence": 1,
                "evidence_ids": [identity], "repair_instruction": "Change the join predicate.",
                "requires_human_review": False,
                "claims": [{"claim_type": "JOIN_EFFECT", "value": "customers.customer_id",
                            "table": "orders", "column": "customer_id",
                            "statement": "Approved relationship.", "evidence_ids": [identity]}],
            }), TokenUsage()

    scripted = Scripted()
    budget = RequestBudget(60)

    async def review(packet: str) -> Any:
        notes, _, ledger = await consult(
            packet, scripted, "test", "test", budget, hierarchical=True,
            evidence=packet, require_durable=False,
        )
        return notes, ledger

    request = GenerateRequest(
        db_id="shop", question="Sum order amounts for German customers", execute=True,
        max_attempts=2, semantic_contract=contract, approved_tables=["customers", "orders"],
    )
    request._ontology_adapter = Catalog()
    token = active_evidence_reviewer.set(review)
    try:
        result = asyncio.run(TextToSQLAgent(registry, scripted).generate(request, budget=budget))
    finally:
        active_evidence_reviewer.reset(token)
    assert result.recovery and scripted.calls == 4
    assert not result.attempts[0].validation.valid
    if invented:
        assert not result.accepted and scripted.generated == 1
        assert result.recovery.agent_action == "ESCALATE"
    else:
        assert result.accepted and result.rows == [[150.0]]
        assert result.recovery.diagnosis_code == "VERIFIED_JOIN_REPAIR"


@pytest.mark.parametrize("invented", [False, True])
def test_real_crew_investigates_join_grain(registry: Any, invented: bool) -> None:
    if os.getenv("TEXT2SQL_TEST_REAL_CREW") != "true":
        pytest.skip("Requires the real CrewAI runtime")
    import re

    from semantic_text2sql.crew_evidence import active_evidence_reviewer
    from semantic_text2sql.recovery import RecoveryCoordinator, RecoveryTools

    budget = RequestBudget(60)
    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None, budget=budget)

    class Scripted:
        calls = 0

        async def complete_detailed(self, model: str, prompt: str) -> tuple[str, TokenUsage]:
            self.calls += 1
            if self.calls == 1:
                return (
                    "Thought: Check how the join affects customer grain.\n"
                    "Action: Ask question to coworker\n"
                    'Action Input: {"coworker":"Data Expert","question":"Measure customer grain",'
                    '"context":"Compare counts for the actual join"}'
                ), TokenUsage()
            if self.calls == 2:
                return (
                    "Thought: Count the joined records.\nAction: Inspect actual join grain\n"
                    'Action Input: {"table":"customers","column":"customer_id"}'
                ), TokenUsage()
            ids = re.findall(r"evidence_id[^a-f0-9]+([a-f0-9]{32})", prompt)
            assert ids
            if self.calls == 3:
                assert "joined_rows" in prompt
                return f"Final Answer: Join counts evidence_id: {ids[-1]}", TokenUsage()
            identity = "invented" if invented else ids[-1]
            return "Final Answer: " + json.dumps({
                "action": "INFORM", "diagnosis_code": "JOIN",
                "diagnosis_summary": "The aggregate is inflated.",
                "confidence": 1, "evidence_ids": [identity], "repair_instruction": None,
                "requires_human_review": False,
                "claims": [{"claim_type": "JOIN_EFFECT", "value": "ROW_MULTIPLICATION",
                            "table": "customers", "column": "customer_id",
                            "statement": "The aggregate is inflated.", "evidence_ids": [identity]}],
            }), TokenUsage()

    scripted = Scripted()

    async def review(packet: str) -> Any:
        assert tools.database_probe_count == 0
        notes, _, ledger = await consult(
            packet, scripted, "test", "test", budget, hierarchical=True,
            evidence=packet, require_durable=False,
        )
        return notes, ledger

    token = active_evidence_reviewer.set(review)
    try:
        trace = asyncio.run(RecoveryCoordinator(tools).ainvestigate(
            question="Check customer-level join multiplication",
            failed_sql=("SELECT SUM(o.amount) FROM customers c JOIN orders o "
                        "ON c.customer_id = o.customer_id WHERE c.country = 'Germany'"),
            failure_code="CORRECTNESS_REVIEW_SCHEMA", failure_message="Check join grain",
            mode="CORRECTNESS", allowed_tables=["customers", "orders"],
            specialist_columns={"customers": {"customer_id", "country"},
                                "orders": {"amount", "customer_id"}},
            budget=budget,
        ))
    finally:
        active_evidence_reviewer.reset(token)
    assert trace.agent_action == ("ESCALATE" if invented else "INFORM")
    assert trace.usage.database_probe_count == 1 and scripted.calls == 4
    if not invented:
        assert trace.diagnosis_summary and "2 rows for 1 distinct" in trace.diagnosis_summary
        assert "not aggregate inflation" in trace.diagnosis_summary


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
@pytest.mark.parametrize("scenario", [
    "metric", "mapping", "invalid_repair", "absent", "simple",
    "aggregate", "aggregate_fabricated", "aggregate_altered", "aggregate_wrong_formula",
    "aggregate_unauthorized",
    "aggregate_missing_filter",
])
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
    if scenario == "metric" or scenario.startswith("aggregate"):
        metric_dir = tmp_path / "metric"
        metric_dir.mkdir()
        registry, catalog = fixture(metric_dir)
        if scenario.startswith("aggregate"):
            gross = next(item for item in catalog.metrics if item.id == "gross_sales")
            gross.mandatory_filters = catalog.metrics[0].mandatory_filters
            catalog.metrics = [gross]
        (catalog_dir / "shop.json").write_text(catalog.model_dump_json())
        question = ("What are gross sales for complete orders?" if scenario.startswith("aggregate")
                    else "What is the net revenue?")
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
            elif scenario.startswith("aggregate"):
                if not generated:
                    sql = "SELECT AVG(o.amount) AS n FROM orders AS o WHERE o.status = 'complete'"
                    if scenario == "aggregate_missing_filter":
                        sql = "SELECT SUM(o.amount) AS n FROM orders AS o"
                    if scenario == "aggregate_unauthorized":
                        sql += " AND o.not_authorized > 0"
                elif len(generated) > 1:
                    assert scenario == "aggregate_altered"
                    sql = "SELECT SUM(o.amount) AS n FROM orders AS o"
                else:
                    expected = ("Apply the verified mandatory filter"
                                if scenario == "aggregate_missing_filter"
                                else "Apply the verified aggregate")
                    assert expected in kwargs["feedback"]
                    sql = "SELECT SUM(o.amount) AS n FROM orders AS o"
                    if scenario != "aggregate_altered":
                        sql += " WHERE o.status = 'complete'"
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
            if (scenario == "invalid_repair" and len(generated) == 2) or (
                scenario.startswith("aggregate") and generated
            ):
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
            if scenario.startswith("aggregate"):
                import re

                if self.crew_calls == 1:
                    assert "approved_metrics" in prompt and "SUM(amount)" in prompt
                    assert "direct scalar aggregate repair" in prompt
                    return (
                        "Thought: Verify the approved definition.\n"
                        "Action: Ask question to coworker\n"
                        'Action Input: {"coworker":"Business Analyst","question":"Verify metric",'
                        '"context":"Gross sales on orders"}'
                    ), TokenUsage()
                if self.crew_calls == 2:
                    return (
                        "Thought: Retrieve the definition.\n"
                        "Action: Find approved business definitions\nAction Input: {}"
                    ), TokenUsage()
                ids = re.findall(r"evidence_id[^a-f0-9]+([a-f0-9]{32})", prompt)
                assert ids
                if self.crew_calls == 3:
                    assert "gross_sales" in prompt
                    return f"Final Answer: Definition evidence_id: {ids[-1]}", TokenUsage()
                identity = "fabricated" if scenario == "aggregate_fabricated" else ids[-1]
                claim_value = "SUM(refund_amount)" if scenario == "aggregate_wrong_formula" else (
                    "SUM(amount)"
                )
                return "Final Answer: " + json.dumps({
                    "action": "REPAIR", "diagnosis_code": "WRONG_AGGREGATE",
                    "diagnosis_summary": "Use the approved aggregate.", "confidence": 1,
                    "claims": [{"claim_type": "METRIC_DEFINITION", "table": "orders",
                                "metric_id": "gross_sales", "value": claim_value,
                                "statement": "Approved definition.", "evidence_ids": [identity]}],
                    "evidence_ids": [identity], "repair_instruction": "Use the approved formula.",
                    "requires_human_review": False,
                }), TokenUsage()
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
    if scenario.startswith("aggregate"):
        assert body["generation"], body["message"]
        response_generation = body["generation"]
        assert assistant.crew_calls == 4
        assert generated[0] not in executed
        if scenario in {"aggregate", "aggregate_missing_filter"}:
            assert len(generated) == 2, json.dumps(response_generation["recovery"])
            assert response_generation["rows"] == original_execute(
                registry, "shop", generated[1], max_rows=10,
            )[1]
            expected_code = ("VERIFIED_MANDATORY_FILTER_REPAIR"
                             if scenario == "aggregate_missing_filter"
                             else "VERIFIED_AGGREGATE_REPAIR")
            assert response_generation["recovery"]["diagnosis_code"] == expected_code
            assert len(generated) == 2 and generated[1] in executed
        else:
            assert not response_generation["accepted"]
            assert not executed
            assert len(generated) >= 2 if scenario == "aggregate_altered" else len(generated) == 1
        return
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
