"""Optional CrewAI reasoning without database tools or SQL execution authority."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from semantic_text2sql.models import CallLedgerEntry, TokenUsage
from semantic_text2sql.runtime import RequestBudget, model_call_cap


class AdvisoryNotes(BaseModel):
    checks: list[str] = Field(max_length=5)


class DelegationEvent(BaseModel):
    message_id: str = Field(default_factory=lambda: uuid4().hex)
    sender: str = "Manager"
    receiver: str
    kind: Literal["QUESTION", "TASK_DELEGATION"]
    duration_ms: int
    outcome: Literal["SUCCEEDED", "FAILED"]


async def consult(
    question: str, completer: Any, provider: str, model: str, budget: RequestBudget,
    *, hierarchical: bool = False,
    record_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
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
            await budget.record_tokens(usage.input_tokens, usage.output_tokens)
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
        from crewai.tools.agent_tools.ask_question_tool import (  # type: ignore[import-not-found]
            AskQuestionTool,
        )
        from crewai.tools.agent_tools.delegate_work_tool import (  # type: ignore[import-not-found]
            DelegateWorkTool,
        )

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
        if hierarchical:
            seen: set[tuple[str, str]] = set()

            def invoke(
                kind: Literal["QUESTION", "TASK_DELEGATION"], receiver: str,
                objective: str, callback: Any,
            ) -> str:
                key = (receiver.casefold(), " ".join(objective.casefold().split()))
                if key in seen or closed:
                    return "Duplicate or closed delegation."
                if receiver not in roles or len(objective) > 4000:
                    return "Unauthorized role or oversized objective."
                budget.claim("delegation")
                seen.add(key)
                started = perf_counter()
                outcome: Literal["SUCCEEDED", "FAILED"] = "FAILED"
                try:
                    response = str(callback())
                    outcome = "SUCCEEDED"
                    return response[:2000]
                finally:
                    event = DelegationEvent(
                        receiver=receiver, kind=kind, outcome=outcome,
                        duration_ms=round((perf_counter() - started) * 1000),
                    )
                    entries.append(CallLedgerEntry(
                        component="crew_delegation", kind="TOOL", status=event.outcome,
                        task=f"{event.sender}:{event.kind}:{event.receiver}",
                        latency_ms=event.duration_ms,
                    ))
                    if record_event:
                        async def persist() -> None:
                            await record_event(event.model_dump())

                        future = asyncio.run_coroutine_threadsafe(persist(), loop)
                        try:
                            future.result(timeout=min(2, deadline))
                        except BaseException:
                            future.cancel()
                            raise

            class Delegate(DelegateWorkTool):  # type: ignore[misc]
                def _run(self, task: str, context: str, coworker: str = "", **kw: Any) -> str:
                    parent = super()._run
                    return invoke("TASK_DELEGATION", coworker, task,
                                  lambda: parent(task, context[:4000], coworker, **kw))

            class Ask(AskQuestionTool):  # type: ignore[misc]
                def _run(self, question: str, context: str, coworker: str = "", **kw: Any) -> str:
                    parent = super()._run
                    return invoke("QUESTION", coworker, question,
                                  lambda: parent(question, context[:4000], coworker, **kw))

            class Manager(Agent):  # type: ignore[misc]
                def get_delegation_tools(self, agents: Any) -> list[Any]:
                    return [Delegate(agents=agents, description=f"Delegate to {sorted(roles)}"),
                            Ask(agents=agents, description=f"Ask one of {sorted(roles)}")]

            specialists = [
                analyst, critic,
                Agent(role="Schema Expert", goal="Identify required schema evidence",
                      backstory="Report gaps; never infer a verified relationship.", llm=llm,
                      max_iter=1, max_retry_limit=0, allow_delegation=False),
                Agent(role="SQL Generator", goal="Advise on a grounded SQL strategy",
                      backstory="Describe a strategy only; governed SQL owns generation.", llm=llm,
                      max_iter=1, max_retry_limit=0, allow_delegation=False),
            ]
            roles = {agent.role for agent in specialists}
            manager = Manager(
                role="Manager", goal="Resolve analytical uncertainty through selective delegation",
                backstory="Use verified evidence only. Identify gaps rather than invent facts.",
                llm=llm, max_iter=4, max_retry_limit=0, allow_delegation=True,
            )
            task = Task(
                description="Investigate {question}. Delegate only to relevant specialists.",
                expected_output='JSON object with "checks": at most five advisory strings.',
                output_pydantic=AdvisoryNotes,
            )
            result = Crew(
                agents=specialists, tasks=[task], manager_agent=manager,
                process=Process.hierarchical, memory=False, share_crew=False, cache=False,
            ).kickoff(inputs={"question": question[:4000]})
            return [item[:300] for item in AdvisoryNotes.model_validate(result.pydantic).checks]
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
            if hierarchical:
                if budget.durable_reserve is None:
                    raise RuntimeError("Hierarchical collaboration requires a durable budget")
                await budget.reserve("collaboration")
            with model_call_cap(budget, 5 if hierarchical else 3):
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
