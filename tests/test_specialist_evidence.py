import asyncio
from typing import Any

import pytest

from semantic_text2sql.crew_evidence import (
    CrewRecoveryDecision,
    SpecialistEvidence,
    active_evidence_reviewer,
    active_recovery_decision,
    active_specialist_tool,
)
from semantic_text2sql.glossary import BusinessGlossary
from semantic_text2sql.models import ApprovedMetricDefinition, RecoveryClaim, SemanticContract
from semantic_text2sql.recovery import (
    RecoveryCoordinator,
    RecoveryTools,
    _approved_aggregate_repair,
    _verified_specialist_fact,
)
from semantic_text2sql.runtime import RequestBudget


def test_actual_join_counts_and_authorization(registry: Any) -> None:
    budget = RequestBudget(10)
    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None, budget=budget)
    sql = ("SELECT SUM(o.amount) FROM customers c JOIN orders o "
           "ON c.customer_id = o.customer_id WHERE c.country = 'Germany'")
    findings: list[SpecialistEvidence] = []
    inspect = tools.scoped_specialist(
        question="Check customer grain", candidate=sql, glossary=None, findings=findings,
        columns={"customers": {"customer_id", "country"}, "orders": {"amount", "customer_id"}},
    )
    args = {"table": "customers", "column": "customer_id"}

    async def verify() -> None:
        evidence = await inspect("join_grain", args)
        assert evidence.finding == {"before_rows": 1, "joined_rows": 2, "retained_keys": 1}
        assert (await inspect("join_grain", args)).evidence_id == evidence.evidence_id
        assert budget.database_calls == 1
        denied = tools.scoped_specialist(
            question="Check customer grain", candidate=sql, glossary=None, findings=[],
            columns={"customers": {"customer_id", "country"}, "orders": {"customer_id"}},
        )
        with pytest.raises(ValueError, match="outside the authorized scope"):
            await denied("join_grain", args)
        assert budget.database_calls == 1

    asyncio.run(verify())


def test_approved_aggregate_repair_preserves_filter_and_alias(registry: Any) -> None:
    schema = registry.inspect("shop")
    metric = ApprovedMetricDefinition(id="total", formula="SUM(amount)", source_relation="orders")
    contract = SemanticContract(approved_metrics=[metric])
    claim = RecoveryClaim(
        claim_type="METRIC_DEFINITION", metric_id="total", table="orders", value="SUM(amount)",
        statement="Approved total.", evidence_ids=["approved-definition"],
    )
    sql = "SELECT AVG(o.amount) AS total FROM orders AS o WHERE o.customer_id = 1"
    scope = {"orders": {"amount", "customer_id"}}
    repaired = _approved_aggregate_repair(sql, schema, contract, scope, claim)
    assert repaired == "SELECT SUM(o.amount) AS total FROM orders AS o WHERE o.customer_id = 1"
    assert registry.execute("shop", repaired, max_rows=1)[1] == [[150.0]]
    assert _approved_aggregate_repair(sql, schema, contract, {"orders": {"amount"}}, claim) is None
    wrong = claim.model_copy(update={"value": "MAX(amount)"})
    assert _approved_aggregate_repair(sql, schema, contract, scope, wrong) is None


def test_filtered_aggregate_inputs_use_actual_predicates(registry: Any) -> None:
    budget = RequestBudget(10)
    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None, budget=budget)
    inspect = tools.scoped_specialist(
        question="Total for customer 999",
        candidate="SELECT SUM(amount) FROM orders WHERE customer_id = 999",
        columns={"orders": {"amount", "customer_id"}}, glossary=None, findings=[],
    )
    args = {"table": "orders", "column": "amount"}
    evidence = asyncio.run(inspect("aggregate_inputs", args))
    assert evidence.finding == {"input_rows": 0, "non_null_inputs": 0}
    claim = RecoveryClaim(
        claim_type="NULL_CAUSE", table="orders", column="amount", value="EMPTY_INPUT",
        statement="Untrusted explanation.", evidence_ids=[evidence.evidence_id],
    )
    assert _verified_specialist_fact(claim, evidence) == (
        "The query's filters left no input rows for the aggregate."
    )
    assert budget.database_calls == 1


def test_join_and_null_claims_report_only_observed_facts() -> None:
    nulls = SpecialistEvidence(
        specialist="Data Expert", tool="nulls", datasource="shop", source="live probe",
        table="orders", column="amount", finding={"aggregate": [3]},
    )
    claim = RecoveryClaim(
        claim_type="NULL_CAUSE", table="orders", column="amount", value="3",
        statement="The join caused NULLs.", evidence_ids=[nulls.evidence_id],
    )
    fact = _verified_specialist_fact(claim, nulls)
    assert fact is not None and "does not establish why" in fact
    assert _verified_specialist_fact(claim.model_copy(update={"value": "4"}), nulls) is None

    relationships = SpecialistEvidence(
        specialist="Schema Expert", tool="relationships", datasource="shop", source="catalog",
        finding={"relationships": [{
            "source": "table:orders", "target": "table:customers", "authoritative": True,
            "facts": {"child_columns": ["customer_id"], "parent_columns": ["id"]},
        }]},
    )
    join = RecoveryClaim(
        claim_type="JOIN_EFFECT", table="orders", column="customer_id", value="customers.id",
        statement="The join duplicated results.", evidence_ids=[relationships.evidence_id],
    )
    fact = _verified_specialist_fact(join, relationships)
    assert fact is not None and "does not establish the effect" in fact
    assert _verified_specialist_fact(join, nulls) is None


def test_schema_and_filter_facts_match_exact_observation(registry: Any) -> None:
    budget = RequestBudget(10)
    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None, budget=budget)
    inspect = tools.scoped_specialist(
        question="Find residents", candidate="", glossary=None, findings=[],
        columns={"customers": {"country"}},
    )

    async def verify() -> None:
        args = {"table": "customers", "column": "country"}
        schema = await inspect("column_metadata", args)
        claim = RecoveryClaim(
            claim_type="SCHEMA_FACT", statement="untrusted prose", table="customers",
            column="country", value=schema.finding["type"], evidence_ids=[schema.evidence_id],
        )
        assert _verified_specialist_fact(claim, schema) != claim.statement
        assert _verified_specialist_fact(claim, schema) is not None
        assert budget.database_calls == 0
        count = await inspect("selectivity", {**args, "value": "Spain"})
        mismatch = claim.model_copy(update={"claim_type": "FILTER_MISMATCH", "value": "Spain"})
        assert _verified_specialist_fact(mismatch, count) is not None
        wrong = mismatch.model_copy(update={"value": "Germany"})
        assert _verified_specialist_fact(wrong, count) is None
        assert budget.database_calls == 1

    asyncio.run(verify())


@pytest.mark.parametrize("invented", [False, True])
def test_inform_requires_verified_requested_entity(registry: Any, invented: bool) -> None:
    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None)

    async def reviewer(_: str) -> Any:
        inspect, decisions = active_specialist_tool.get(), active_recovery_decision.get()
        assert inspect is not None and decisions is not None
        evidence = await inspect("exists", {
            "table": "customers", "column": "customer_id", "value": "999",
        })
        citation = "invented" if invented else evidence.evidence_id
        decisions.append(CrewRecoveryDecision.model_validate({
            "action": "INFORM", "diagnosis_code": "ABSENT", "diagnosis_summary": "Not found",
            "confidence": 1, "evidence_ids": [citation], "repair_instruction": None,
            "requires_human_review": False,
            "claims": [{"claim_type": "VALUE_ABSENT", "statement": "Untrusted prose",
                        "table": "customers", "column": "customer_id", "value": "999",
                        "evidence_ids": [citation]}],
        }))
        return [], []

    token = active_evidence_reviewer.set(reviewer)
    try:
        trace = asyncio.run(RecoveryCoordinator(tools).ainvestigate(
            question="Find customer ID 999",
            failed_sql="SELECT name FROM customers WHERE customer_id = 999",
            failure_code="ZERO_RESULT", failure_message="No matching rows",
            allowed_tables=["customers"], specialist_columns={"customers": {"customer_id"}},
            mode="ZERO_RESULT",
        ))
    finally:
        active_evidence_reviewer.reset(token)
    assert trace.agent_action == ("ESCALATE" if invented else "INFORM")
    assert trace.usage.database_probe_count == 1
    assert all(claim.statement != "Untrusted prose" for claim in trace.claims)


def test_specialist_probes_are_bound_scoped_and_metered(registry: Any) -> None:
    budget = RequestBudget(10, max_database_calls=1)
    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None, budget=budget)
    inspect = tools.scoped_specialist(
        question="List customers", candidate="",
        columns={"customers": {"country"}}, glossary=None, findings=[],
    )

    async def exercise() -> None:
        with pytest.raises(ValueError, match="verified specialist scope"):
            await inspect("nulls", {"table": "customers", "column": "name"})
        with pytest.raises(ValueError, match="Unknown diagnostic template"):
            await inspect("SELECT name FROM customers", {"table": "customers", "column": "country"})
        evidence = await inspect("exists", {
            "table": "customers", "column": "country", "value": "Germany' OR 1=1 --",
        })
        assert evidence.finding == {"exists": False, "value": "Germany' OR 1=1 --"}
        assert evidence.datasource == "shop" and budget.database_calls == 1
        repeated = await inspect("exists", {
            "table": "customers", "column": "country", "value": "Germany' OR 1=1 --",
        })
        assert repeated.evidence_id == evidence.evidence_id
        assert budget.database_calls == 1

    asyncio.run(exercise())


def test_crew_receives_context_before_any_diagnostic_probe(registry: Any) -> None:
    import json

    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None)
    observed = False

    async def reviewer(payload: str) -> Any:
        nonlocal observed
        observed = True
        data = json.loads(payload)
        assert tools.database_probe_count == 0
        packet, context = data["evidence"]["diagnostics"]
        assert packet["completed_tools"] == []
        assert context == {"row_count": 0}
        return [], []

    token = active_evidence_reviewer.set(reviewer)
    try:
        trace = asyncio.run(RecoveryCoordinator(tools).ainvestigate(
            question="Find customers in Germany",
            failed_sql="SELECT name FROM customers WHERE country = 'Germany'",
            failure_code="ZERO_RESULT", failure_message="No matching rows",
            allowed_tables=["customers"], specialist_columns={"customers": {"country"}},
            mode="ZERO_RESULT", existing_context={"row_count": 0},
        ))
    finally:
        active_evidence_reviewer.reset(token)
    assert observed and trace.agent_action == "ESCALATE"
    assert trace.usage.database_probe_count == 0


def test_ambiguous_value_mapping_is_rejected_without_database_probe(registry: Any) -> None:
    budget = RequestBudget(10)
    tools = RecoveryTools(registry, "shop", registry.inspect("shop"), None, budget=budget)
    glossary = BusinessGlossary.model_validate({
        "db_id": "shop", "version": "1", "source": "fixture", "precedence": [],
        "terms": [
            {"term": "country", "definition": "country", "columns": ["customers.country"],
             "value_aliases": {"Germany": value}} for value in ("DE", "DEU")
        ],
    })
    inspect = tools.scoped_specialist(
        question="Find customers in Germany",
        candidate="SELECT name FROM customers WHERE country = 'Germany'",
        columns={"customers": {"country"}}, glossary=glossary, findings=[],
    )
    with pytest.raises(ValueError, match="No unambiguous scoped mapping"):
        asyncio.run(inspect("resolve_filter_value", {
            "table": "customers", "column": "country", "value": "Germany",
        }))
    assert budget.database_calls == 0


def test_business_lookup_reuses_approved_catalog_and_redacts_out_of_scope_columns(
    tmp_path: Any, registry: Any,
) -> None:
    from test_semantic_graph import _schema, approved_document

    from semantic_text2sql.glossary import GlossaryStore
    from semantic_text2sql.ontology import LocalOntologyAdapter
    from semantic_text2sql.semantic_catalog import SemanticCatalogStore
    from semantic_text2sql.semantic_graph import SemanticGraphStore, compile_graph

    schema, document = _schema(), approved_document()
    catalog_root = tmp_path / "catalog"
    catalog_root.mkdir()
    (catalog_root / "shop.json").write_text(document.model_dump_json())
    graphs = SemanticGraphStore(tmp_path / "graph")
    graphs.save(compile_graph(schema, document))
    ontology = LocalOntologyAdapter(
        schema, None, SemanticCatalogStore(catalog_root), graphs, GlossaryStore(),
    )
    budget = RequestBudget(10)
    tools = RecoveryTools(registry, "shop", schema, None, ontology=ontology, budget=budget)
    authorized = tools.scoped_specialist(
        question="Order total", candidate="", columns={"orders": {"amount"}},
        glossary=None, findings=[],
    )
    excluded = tools.scoped_specialist(
        question="Order total", candidate="", columns={"orders": {"order_id"}},
        glossary=None, findings=[],
    )
    found = asyncio.run(authorized("definitions", {}))
    assert found.finding["approved_metrics"][0]["formula"] == "SUM(amount)"
    assert found.finding["snapshot_id"]
    assert asyncio.run(excluded("definitions", {})).finding["approved_metrics"] == []
    assert budget.database_calls == 0
