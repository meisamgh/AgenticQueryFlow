"""Optional CrewAI reasoning without database tools or SQL execution authority."""

from __future__ import annotations

import asyncio
import os
from time import perf_counter
from typing import Any, Literal

from pydantic import BaseModel, Field

from semantic_text2sql.models import CallLedgerEntry, TokenUsage
from semantic_text2sql.runtime import RequestBudget, model_call_cap


class AdvisoryNotes(BaseModel):
    checks: list[str] = Field(max_length=5)


async def consult(
    question: str, completer: Any, provider: str, model: str, budget: RequestBudget,
) -> tuple[list[str], TokenUsage, list[CallLedgerEntry]]:
    entries: list[CallLedgerEntry] = []
    usages: list[TokenUsage] = []
    loop = asyncio.get_running_loop()
    deadline = min(12.0, budget.remaining() / 3)
    closed = False

    async def complete(prompt: str) -> str:
        if closed:
            raise RuntimeError("Collaboration ended")
        started = perf_counter()
        status: Literal["FAILED", "SUCCEEDED", "CANCELLED"] = "FAILED"
        usage = TokenUsage()
        try:
            raw, usage = await budget.wait(
                completer.complete_detailed(model, prompt[:18000]), kind="model",
            )
            usages.append(usage)
            status = "SUCCEEDED"
            return str(raw)
        except asyncio.CancelledError:
            status = "CANCELLED"
            raise
        finally:
            entries.append(CallLedgerEntry(
                component="crew_advisory", kind="MODEL", status=status,
                provider=provider, requested_model=model,
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                latency_ms=round((perf_counter() - started) * 1000),
            ))

    def run() -> list[str]:
        if (os.getenv("OTEL_SDK_DISABLED", "").lower() != "true"
                or os.getenv("CREWAI_TRACING_ENABLED", "").lower() != "false"):
            raise RuntimeError("Disable external telemetry before using CrewAI")
        from crewai import Agent, BaseLLM, Crew, Process, Task  # type: ignore[import-not-found]

        class Adapter(BaseLLM):  # type: ignore[misc]
            def call(self, messages: Any, **kwargs: Any) -> str:
                future = asyncio.run_coroutine_threadsafe(complete(str(messages)), loop)
                try:
                    return future.result(timeout=deadline)
                except BaseException:
                    future.cancel()
                    raise

        llm = Adapter(model=model)
        analyst = Agent(role="Business Analyst", goal="Identify ambiguity and grain",
                        backstory="Suggest checks, never invent schema.", llm=llm,
                        max_iter=1, max_retry_limit=0, allow_delegation=False)
        critic = Agent(role="SQL Critic", goal="Identify join, period and aggregation risks",
                       backstory="Return advisory checks only.", llm=llm,
                       max_iter=1, max_retry_limit=0, allow_delegation=False)
        first = Task(description="List analytical requirements for this question: {question}",
                     expected_output="Concise requirements and uncertainties.", agent=analyst)
        review = Task(description="Review the requirements; output at most five checks.",
                      expected_output="JSON with a checks list; no SQL or answers.",
                      agent=critic, context=[first], output_pydantic=AdvisoryNotes)
        result = Crew(agents=[analyst, critic], tasks=[first, review], memory=False,
                      process=Process.sequential, share_crew=False).kickoff(
                          inputs={"question": question[:4000]},
                      )
        return [item[:300] for item in AdvisoryNotes.model_validate(result.pydantic).checks]

    notes: list[str] = []
    if deadline > 0:
        try:
            with model_call_cap(budget, 3):
                notes = await asyncio.wait_for(asyncio.to_thread(run), timeout=deadline)
        except Exception as exc:
            entries.append(CallLedgerEntry(
                component="crew_advisory", kind="TOOL", status="FAILED",
                validation_issues=[type(exc).__name__],
            ))
        finally:
            closed = True
    usage = TokenUsage(
        input_tokens=sum(item.input_tokens or 0 for item in usages)
        if any(item.input_tokens is not None for item in usages) else None,
        output_tokens=sum(item.output_tokens or 0 for item in usages)
        if any(item.output_tokens is not None for item in usages) else None,
        provider_retries=sum(item.provider_retries for item in usages),
    )
    return notes, usage, entries.copy()
