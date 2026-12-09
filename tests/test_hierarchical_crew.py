import asyncio
import os
from typing import Any

import pytest

from semantic_text2sql.crew_advisory import consult
from semantic_text2sql.models import TokenUsage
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
            return 'Final Answer: {"checks":["Verify grain"]}', TokenUsage()

    async def record(event: dict[str, Any]) -> None:
        events.append(event)

    model = Scripted()
    notes, _, ledger = asyncio.run(consult(
        "Compare cohorts", model, "test", "test",
        RequestBudget(60, durable_reserve=reservations.append), hierarchical=True,
        record_event=record,
    ))
    assert notes == ["Verify grain"]
    assert model.calls == 3
    assert reservations == ["collaboration", "model", "delegation", "model", "model"]
    assert [(e["sender"], e["receiver"], e["kind"]) for e in events] == [
        ("Manager", "Schema Expert", "QUESTION"),
    ]
    assert sum(entry.component == "crew_delegation" for entry in ledger) == 1
