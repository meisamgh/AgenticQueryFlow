"""Bounded evidence handoff from governed SQL validation to optional reviewers."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from semantic_text2sql.models import (
    CallLedgerEntry,
    RecoveryClaim,
    RecoveryToolCall,
    SemanticFinding,
)

type EvidenceReviewer = Callable[[str], Awaitable[tuple[list[str], list[CallLedgerEntry]]]]
active_evidence_reviewer: ContextVar[EvidenceReviewer | None] = ContextVar(
    "active_evidence_reviewer", default=None,
)


class SpecialistEvidence(BaseModel):
    evidence_id: str = Field(default_factory=lambda: uuid4().hex)
    specialist: str
    tool: str
    datasource: str
    source: str
    table: str | None = None
    column: str | None = None
    finding: dict[str, Any]


class RecoveryEvidencePacket(BaseModel):
    database_id: str
    schema_fingerprint: str
    catalog_version: str | None
    failure_code: str
    category: str
    failure_message: str
    diagnosis_code: str | None
    diagnosis_summary: str | None
    completed_tools: list[RecoveryToolCall]
    observations: list[dict[str, Any]]
    authorized_columns: dict[str, list[str]]
    remaining_seconds: float
    remaining_probes: int
    remaining_model_calls: int | None = None
    remaining_database_calls: int | None = None
    glossary_mappings: list[dict[str, Any]] = Field(default_factory=list)


class CrewRecoveryDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["REPAIR", "INFORM", "ESCALATE"]
    diagnosis_code: str = Field(min_length=1, max_length=80)
    diagnosis_summary: str = Field(min_length=1, max_length=500)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    claims: list[RecoveryClaim] = Field(max_length=6)
    evidence_ids: list[str] = Field(max_length=12)
    repair_instruction: str | None = Field(max_length=500)
    requires_human_review: bool


active_recovery_decision: ContextVar[list[CrewRecoveryDecision] | None] = ContextVar(
    "active_recovery_decision", default=None,
)


type SpecialistTool = Callable[[str, dict[str, str]], Awaitable[SpecialistEvidence]]
active_specialist_tool: ContextVar[SpecialistTool | None] = ContextVar(
    "active_specialist_tool", default=None,
)


def candidate_shape(sql: str, dialect: str) -> dict[str, Any]:
    """Return bounded structural observations, not a second validation verdict."""
    try:
        tree = parse_one(sql, read=dialect)
    except SqlglotError:
        return {}
    return {
        "root": type(tree).__name__,
        "joins": len(list(tree.find_all(exp.Join))),
        "where_clauses": len(list(tree.find_all(exp.Where))),
        "groupings": len(list(tree.find_all(exp.Group))),
        "aggregates": sorted({type(node).__name__ for node in tree.find_all(exp.AggFunc)})[:12],
    }


def build_review_packet(
    *, question: str, candidate: str, dialect: str,
    columns: dict[str, set[str]], context: dict[str, Any],
    contract: dict[str, Any], findings: list[SemanticFinding],
    stage: str = "candidate_validation",
    diagnostics: list[dict[str, Any]] | None = None,
) -> str | None:
    """Only reuse evidence that the governed pipeline already scoped and loaded."""
    unresolved = [item for item in findings if item.status in {"FAIL", "UNRESOLVED"}]
    if not unresolved or len(candidate) > 4000:
        return None
    packet = {
        "request": question[:2000], "candidate_sql": candidate, "dialect": dialect,
        "stage": stage,
        "evidence": {
            "schema": {key: sorted(value) for key, value in columns.items()},
            "contract": contract,
            "relationships": context.get("relationships", []),
            "findings": [item.model_dump() for item in unresolved[:8]],
            "diagnostics": diagnostics or [],
        },
    }
    encoded = json.dumps(packet, ensure_ascii=False, default=str)
    return encoded if len(encoded) <= 12000 else None
