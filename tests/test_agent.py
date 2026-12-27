from __future__ import annotations

import asyncio
from typing import Literal

import pytest

from semantic_text2sql.agent import TextToSQLAgent
from semantic_text2sql.crew_evidence import active_evidence_reviewer
from semantic_text2sql.models import (
    CheckRequest,
    GenerateRequest,
    ModelProvider,
    SchemaInfo,
    SemanticContract,
    StrategyHints,
    ValidationResult,
    VerifiedSchemaSnapshot,
)
from semantic_text2sql.validator import repair_context


class FakeModel:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.feedback: list[str | None] = []

    async def generate(
        self,
        *,
        provider: ModelProvider,
        model: str,
        question: str,
        evidence: str | None,
        schema: SchemaInfo,
        strategy: StrategyHints,
        dialect: Literal["sqlite", "postgres"],
        profile_context: str,
        previous_sql: str | None,
        feedback: str | None,
        rejected_shapes: list[str],
        generation_style: Literal["reasoning", "icl", "alternative"],
    ) -> tuple[str, int]:
        self.feedback.append(feedback)
        return self.responses.pop(0), 1


@pytest.mark.parametrize("projection", ["*", "o.*"])
def test_check_blocks_case_variant_wildcards_before_execution(  # type: ignore[no-untyped-def]
    registry, monkeypatch, projection,
) -> None:
    def must_not_execute(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("Restricted wildcard reached execution")

    monkeypatch.setattr(registry, "execute", must_not_execute)
    response = TextToSQLAgent(registry, FakeModel([])).check(
        CheckRequest(db_id="shop", sql=f"SELECT {projection} FROM ORDERS o", execute=True),
        allowed_tables={"orders"}, allowed_columns={"Orders": {"order_id"}},
    )
    assert not response.validation.valid
    assert response.validation.code == "SQL_COLUMN_NOT_AUTHORIZED"


def test_sql_only_generation_executes_read_only_query(registry) -> None:  # type: ignore[no-untyped-def]
    result = asyncio.run(
        TextToSQLAgent(registry, FakeModel(["SELECT name FROM customers ORDER BY name"])).generate(
            GenerateRequest(db_id="shop", question="List customer names", execute=True)
        )
    )

    assert result.accepted is True
    assert result.rows == [["Anna"], ["Luca"]]
    assert result.attempts[0].validation.code == "SQL_SAFETY_VALID"


def test_review_feedback_reaches_governed_repair_only_for_rejected_sql(
    registry,  # type: ignore[no-untyped-def]
) -> None:
    reviewed: list[str] = []

    async def review(packet: str) -> tuple[list[str], list]:
        reviewed.append(packet)
        return ["Preserve the expected output alias."], []

    model = FakeModel(["SELECT name FROM customers",
                       "SELECT name AS expected FROM customers ORDER BY name"])
    token = active_evidence_reviewer.set(review)
    try:
        result = asyncio.run(TextToSQLAgent(registry, model).generate(
            GenerateRequest(db_id="shop", question="List customer names",
                            semantic_contract=SemanticContract(required_output_aliases=["expected"]),
                            execute=True, max_attempts=2),
        ))
    finally:
        active_evidence_reviewer.reset(token)
    assert len(reviewed) == 1 and "SELECT name FROM customers" in reviewed[0]
    assert "Preserve the expected output alias" in (model.feedback[1] or "")
    assert not result.attempts[0].validation.valid
    assert result.accepted and result.columns == ["expected"]
    assert result.rows == [["Anna"], ["Luca"]]


def test_nonfinite_execution_is_not_accepted_and_remains_json_serializable(registry) -> None:  # type: ignore[no-untyped-def]
    from starlette.responses import JSONResponse

    result = asyncio.run(
        TextToSQLAgent(registry, FakeModel(["SELECT 1e999 AS total"])).generate(
            GenerateRequest(db_id="shop", question="Return the total", execute=True,
                            max_attempts=1)
        )
    )
    assert not result.accepted
    assert result.rows == []
    assert result.sql is None
    assert result.attempts[0].validation.code == "DATABASE_ERROR"
    assert "non-finite" in result.attempts[0].validation.message
    assert JSONResponse(result.model_dump(mode="json")).status_code == 200


def test_nonfinite_execution_uses_existing_bounded_repair(registry) -> None:  # type: ignore[no-untyped-def]
    model = FakeModel(["SELECT 1e999 AS total", "SELECT 7 AS total"])
    result = asyncio.run(
        TextToSQLAgent(registry, model).generate(
            GenerateRequest(db_id="shop", question="Return the total", execute=True,
                            max_attempts=2)
        )
    )
    assert result.accepted and result.rows == [[7]]
    assert len(result.attempts) == 2
    assert "non-finite" in (model.feedback[1] or "")


def test_request_snapshot_avoids_second_schema_inspection(registry, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    schema = registry.inspect("shop")

    def unexpected_inspection(db_id: str) -> SchemaInfo:
        raise AssertionError(f"Repeated schema inspection for {db_id}")

    monkeypatch.setattr(registry, "inspect", unexpected_inspection)
    result = asyncio.run(
        TextToSQLAgent(registry, FakeModel(["SELECT name FROM customers"])).generate(
            GenerateRequest(
                db_id="shop", question="List customer names", execute=False,
                schema_snapshot=VerifiedSchemaSnapshot(
                    db_id="shop", dialect="sqlite", live_schema=schema,
                ),
            )
        )
    )
    assert result.accepted is True


def test_database_error_is_returned_to_model_for_focused_repair(registry) -> None:  # type: ignore[no-untyped-def]
    model = FakeModel(["SELECT missing FROM orders", "SELECT amount FROM orders ORDER BY order_id"])
    result = asyncio.run(
        TextToSQLAgent(registry, model).generate(
            GenerateRequest(db_id="shop", question="List order amounts", execute=True)
        )
    )

    assert result.accepted is True
    assert result.attempts[0].validation.code == "SQL_COLUMN_NOT_AUTHORIZED"
    assert "SQL_COLUMN_NOT_AUTHORIZED" in (model.feedback[1] or "")
    assert result.rows == [[100.0], [50.0], [20.0]]


def test_sqlite_compound_order_error_gets_structural_repair_guidance() -> None:
    feedback = repair_context(
        ValidationResult(
            valid=False,
            code="DATABASE_ERROR",
            message="ORDER BY clause should come after UNION ALL not before",
        )
    )

    assert "branch-level ORDER BY/LIMIT" in feedback
    assert "subquery" in feedback
    assert "Do not repeat" in feedback


def test_write_statement_is_rejected_before_execution(registry) -> None:  # type: ignore[no-untyped-def]
    result = asyncio.run(
        TextToSQLAgent(registry, FakeModel(["DELETE FROM orders"])).generate(
            GenerateRequest(db_id="shop", question="Delete orders", max_attempts=1, execute=True)
        )
    )

    assert result.accepted is False
    assert result.attempts[0].validation.code == "SQL_NOT_READ_ONLY"


def test_check_endpoint_executes_only_safe_sql(registry) -> None:  # type: ignore[no-untyped-def]
    agent = TextToSQLAgent(registry, FakeModel([]))

    valid = agent.check(
        CheckRequest(db_id="shop", sql="SELECT name FROM customers ORDER BY name", execute=True)
    )
    invalid = agent.check(CheckRequest(db_id="shop", sql="DROP TABLE customers", execute=True))

    assert valid.rows == [["Anna"], ["Luca"]]
    assert invalid.validation.valid is False
    assert invalid.rows == []
