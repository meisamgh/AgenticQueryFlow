"""Scripted recovery-handler comparison, not live inference or a full chat benchmark."""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from recovery_holdout import DOMAINS, scenarios

from semantic_text2sql import recovery
from semantic_text2sql.database import DatabaseRegistry
from semantic_text2sql.models import TokenUsage
from semantic_text2sql.runtime import RequestBudget
from semantic_text2sql.validator import validate_sql


class Scripted:
    async def complete_detailed(self, *args: Any) -> tuple[str, TokenUsage]:
        prompt = str(args[-1])
        empty = "ZERO_RESULT" in prompt
        decision = {
            "action": "INFORM" if empty else "ESCALATE",
            "diagnosis_code": "UNRESOLVED",
            "diagnosis_summary": "No cause was independently verified.",
            "confidence": 0.0,
            "claims": [],
            "evidence_ids": [],
            "repair_instruction": None,
            "requires_human_review": not empty,
        }
        rendered = json.dumps(decision)
        if "You are Manager" in prompt:
            rendered = "Final Answer: " + rendered
        return rendered, TokenUsage()


async def main() -> None:
    print(json.dumps({"imported_source": str(Path(recovery.__file__).resolve())}), flush=True)
    with TemporaryDirectory(prefix="recovery-holdout-") as directory:
        root = Path(directory)
        for domain, (fact, dim, a, b) in DOMAINS.items():
            path = root / domain
            path.mkdir()
            with sqlite3.connect(path / f"{domain}.sqlite") as conn:
                conn.execute(f"CREATE TABLE {dim} (id INTEGER PRIMARY KEY, label TEXT)")
                conn.execute(
                    f"CREATE TABLE {fact} (id INTEGER PRIMARY KEY, entity_id INTEGER, "
                    "amount REAL, adjustment REAL, state TEXT, day TEXT)"
                )
                conn.executemany(f"INSERT INTO {dim} VALUES (?,?)", [(1, "A"), (2, "B")])
                conn.executemany(
                    f"INSERT INTO {fact} VALUES (?,?,?,?,?,?)",
                    [
                        (1, 1, a, None, "closed", "2024-01-02"),
                        (2, 1, b, None, "closed", "2024-02-02"),
                        (3, 2, a + b, 0, "open", "2024-03-02"),
                    ],
                )
        registry = DatabaseRegistry(root)
        for case in scenarios():
            started = perf_counter()
            row: dict[str, Any] = asdict(case)
            schema = registry.inspect(case.snapshot)
            columns = {t.name: {c.name for c in t.columns} for t in schema.tables}
            if case.category == "authorization":
                for names in columns.values():
                    names.discard("adjustment")
            model = Scripted()
            budget = RequestBudget(30, max_model_calls=8, max_database_calls=6)
            try:
                if case.mode == "SUCCESS":
                    check = validate_sql(
                        case.sql, schema, allowed_tables=set(columns), allowed_columns=columns
                    )
                    if not check.valid:
                        raise RuntimeError(check.code)
                    _, result, _ = registry.execute(case.snapshot, case.sql, max_rows=10)
                    row.update(
                        action="BYPASS", rows=result, rows_match=result == case.expected_rows
                    )
                else:
                    check = validate_sql(case.sql, schema, allowed_tables=set(columns),
                                         allowed_columns=columns)
                    row["initial_validation"] = check.code
                    if case.mode in {"NULL_RESULT", "ZERO_RESULT"}:
                        if not check.valid:
                            raise RuntimeError(check.code)
                        _, result, truncated = registry.execute(
                            case.snapshot, case.sql, max_rows=10,
                        )
                        if truncated or result != case.expected_rows:
                            raise RuntimeError("Initial execution did not reproduce the anomaly.")
                        row["initial_rows"] = result
                    if case.category == "authorization" and check.valid:
                        raise RuntimeError("Authorization fixture was not rejected.")
                    coord = recovery.RecoveryCoordinator(
                        recovery.RecoveryTools(
                            registry,
                            case.snapshot,
                            schema,
                            None,
                            budget=budget,
                        )
                    )
                    fields = {
                        "question": case.question,
                        "failed_sql": case.sql,
                        "failure_code": case.failure,
                        "failure_message": {
                            "ZERO_RESULT": "Executed with zero rows.",
                            "NULL_RESULT": "Execution returned NULL.",
                            "FAILURE": "The candidate could not be accepted.",
                            "CORRECTNESS": "Review the analytical correctness of this candidate.",
                        }[case.mode],
                        "mode": case.mode,
                        "allowed_tables": list(columns),
                        "specialist_columns": columns,
                        "budget": budget,
                        "model": "scripted",
                        "provider": "scripted",
                        "completer": model,
                    }
                    parameters = inspect.signature(coord.ainvestigate).parameters
                    reviewer = getattr(recovery, "active_evidence_reviewer", None)
                    token = None
                    if reviewer is not None:
                        from semantic_text2sql.crew_advisory import consult

                        async def review(
                            packet: str, model: Scripted = model, budget: RequestBudget = budget,
                        ) -> Any:
                            notes, _, ledger = await consult(
                                packet,
                                model,
                                "scripted",
                                "scripted",
                                budget,
                                hierarchical=True,
                                evidence=packet,
                                require_durable=False,
                            )
                            return notes, ledger

                        token = reviewer.set(review)
                    try:
                        trace = await coord.ainvestigate(
                            **{name: value for name, value in fields.items() if name in parameters}
                        )
                    finally:
                        if token is not None:
                            reviewer.reset(token)
                    row.update(
                        action=trace.agent_action,
                        diagnosis_code=trace.diagnosis_code,
                        recovery_ms=trace.usage.latency_ms,
                        claims=len(trace.claims),
                        input_tokens=trace.usage.token_usage.input_tokens,
                        output_tokens=trace.usage.token_usage.output_tokens,
                    )
                row["status"] = "completed"
            except Exception as exc:
                row.update(status="error", error_type=type(exc).__name__)
            row.update(
                elapsed_ms=round((perf_counter() - started) * 1000, 3),
                model_calls=budget.model_calls,
                database_probes=budget.database_calls,
            )
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
