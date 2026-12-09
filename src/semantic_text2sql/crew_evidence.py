"""Bounded evidence handoff from governed SQL validation to optional reviewers."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from semantic_text2sql.models import CallLedgerEntry, SemanticFinding

type EvidenceReviewer = Callable[[str], Awaitable[tuple[list[str], list[CallLedgerEntry]]]]
active_evidence_reviewer: ContextVar[EvidenceReviewer | None] = ContextVar(
    "active_evidence_reviewer", default=None,
)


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
