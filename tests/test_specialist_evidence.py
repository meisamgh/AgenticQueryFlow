import asyncio
from typing import Any

import pytest

from semantic_text2sql.glossary import BusinessGlossary
from semantic_text2sql.recovery import RecoveryTools
from semantic_text2sql.runtime import RequestBudget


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
        assert evidence.finding == {"exists": False}
        assert evidence.datasource == "shop" and budget.database_calls == 1

    asyncio.run(exercise())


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
