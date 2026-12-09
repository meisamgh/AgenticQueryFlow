# Workflow persistence and optional collaboration

The existing conversational LangGraph owns routing and exchanges typed decisions
and tool observations. Governed SQL and recovery remain separate tools, not
independently authoritative agents. Accepted conversation state uses memory or
the configured SQLite store; recent result rows are process-local; run history
and dashboard persistence are separate. No Redis or CrewAI runtime is assumed.

The conversational graph now compiles once per assistant instance instead of
once per request. Request runners and budgets remain task-local. In 30 scripted
runs per case, median local orchestration went from 20.369 to 0.812 ms for
greetings and 21.476 to 1.570 ms for new queries. Calls were unchanged. This
measures neither model inference nor production latency.

## Dedicated PostgreSQL milestone history

Install with `uv sync --extra workflow-postgres`. Set
`TEXT2SQL_WORKFLOW_POSTGRES_DSN` to a dedicated state database, never to the
analytical database. Use an appropriately scoped database role and protect the
DSN as a secret. Run the migrations explicitly before starting the API:

```sh
uv run --extra workflow-postgres python -m semantic_text2sql.workflow_checkpoints setup
uv run --extra workflow-postgres python -m semantic_text2sql.workflow_checkpoints smoke
```

FastAPI opens and closes an async Psycopg pool. With no DSN, behavior remains
unchanged. When enabled, the official AsyncPostgresSaver records versioned
STARTED, FINISHED, FAILED or CANCELLED milestones under a server-generated run
ID. The journal stores no user identity, question, SQL, result rows or
credentials. Programmatic history inspection is bounded and not HTTP-exposed.
Failed writes are best effort and logged by run ID and exception type only;
startup requires a reachable configured database.

## Resume a fresh analysis before tool execution

Rerun the explicit `setup` command when upgrading; it creates the execution
budget table. Durable runs now restore their original deadline and model/DB
limits and counts. PostgreSQL commits each reservation before the external
call starts, including reservations from worker threads. A reserved but
interrupted call counts conservatively. Older checkpoints without a budget
row cannot resume. Ordinary non-durable requests keep their in-memory budget.

Set `TEXT2SQL_WORKFLOW_KEY` to a persistent random 32-byte secret encoded as
64 hex characters. On a fresh session, send a random 64-hex-character
`workflow_key` in the chat request. To recover, resend the identical request
including the key. PostgreSQL stores the first validated `ask_data` decision
encrypted; after a crash at READY, the orchestration skips the completed routing
call and invokes the existing governed SQL handler. A per-run PostgreSQL lock
prevents overlapping execution of the same request. The workflow key is a
local retry capability, not authenticated user identity or tenant authorization.

Once IN_FLIGHT is recorded, automatic replay is refused: the tool may have run
before the process stopped. Check accepted history and start a fresh turn if
needed. Subsequent tool steps, history branches and dashboard edits are not
resumable. No full response, result rows or credentials are checkpointed.
Configure retention operationally before enabling this in a long-lived service.

## Unified recovery collaboration

`uv sync` installs CrewAI. The latest recovery rollout keeps collaboration off
pending comparative evaluation. Set `TEXT2SQL_CREW_RECOVERY_ENABLED=true`
for controlled testing; remove it to roll back without migrating data.
The assistant initializes CrewAI lazily for eligible evidence gaps,
disables CrewAI tracing before import, and uses the configured model provider.
Normal requests use in-memory limits; durable requests use the same PostgreSQL
reservations as SQL generation and recovery. No database execution tool is
exposed to the crew.

Pre-generation, candidate validation and inconclusive execution diagnostics
share `recovery.review_unresolved_recovery`. The Data Expert can read existing
scoped diagnostic references. It does not run diagnostic SQL itself or infer
that a missing value should be replaced. Existing validators, repair loop and
diagnostic outcomes remain authoritative.

## Evaluation boundary and remaining work

`../queryflow_eval/results/suite100_live/summary.json` confirms the historical
graph-off synthetic result: 94/100 strict matches, 100% grounded column recall,
102 model calls, 341 DB calls, 10.49 s p50 and 43.12 s p95. The test used a
five-order synthetic warehouse, shared endpoint concurrency, fixed ordering,
and no independent LLM judge. It does not measure PostgreSQL checkpoints or
CrewAI. Use identical frozen fixtures and providers with interleaved runs for
the requested A–E comparison.

Post-tool workflow replay, automatic retention, authenticated tenant
authorization, trace exports and comparative evaluation remain unimplemented.

## Experimental hierarchical review

For optional PostgreSQL-backed auditing, rerun `setup` to add collaboration
counters and the event table. Ordinary chat does not require PostgreSQL or a
workflow key. The candidate hook reviews the first non-optimization
candidate on a FAIL or UNRESOLVED finding. Pre-generation advice is limited to
unresolved KPI or join grounding already present on the contract. The recovery
fallback may request advice after inconclusive diagnostics; established
diagnoses and provider or safety failures bypass it. Advice cannot change
recovery decisions or authorize new tables. Previous CrewAI enable flags
are no longer used.

```text
LangGraph Reason -> SQL tool -> candidate -> deterministic validation
                                      | semantic finding
                                      v
                         budget admission -> CrewAI Manager
                                         | ask or delegate (depth 1)
                                         v
                            Selected specialist -> advisory response
                                         |
                      redacted event -> PostgreSQL
                                         v
Existing repair loop (if validation rejected candidate) -> revalidate -> execute
```

The manager can select Business Analyst, Schema Expert, SQL Generator (strategy
advice only), or SQL Critic. Workers cannot delegate onward, and exact normalized
duplicate objectives for the same recipient are rejected. PostgreSQL caps
collaboration starts and delegations at two each per durable run; the crew has
a five-model-call cap and a wall-clock timeout. Only event IDs, roles, interaction
type, outcome and duration are stored, not prompt or response content.

| Capability | Evidence | Remaining limitation |
| --- | --- | --- |
| Actual CrewAI hierarchy | Real optional package, scripted manager selected and asked Schema Expert; one tool interaction, three model calls | No live-provider test |
| Shared budget | Hierarchy refuses an in-memory-only budget; integration verifies reservation order | No dollar cap or complete token limits |
| Collaboration timeline | Redacted delegation metadata in call ledger and PostgreSQL | No public timeline, no external trace export |
| Candidate repair | Real HTTP integration with scripted models, actual CrewAI, SQLite and PostgreSQL: approved net revenue rejected a gross-only candidate; the manager asked a specialist, the scoped tool ran, and SQLite executed only the revalidated revision. | Live provider not tested. |
| Pre-generation and recovery | Advisory hooks reuse the scoped evidence and preserve existing outcomes. | No additional catalog/graph retrieval; missing-relationship, empty-result and future-period trajectories are not verified end to end. |
| Evaluation | No A–F benchmark run | No correctness, cost or latency advantage established |

## Verification matrix — cumulative budget increment

| Requirement | Evidence or limitation |
| --- | --- |
| Durable model and DB call reservations | PostgreSQL conditional UPDATE commits before external admission. Tests cover a committed model reservation followed by abrupt subprocess exit, and concurrent contenders for the last model slot. |
| Original deadline and limits | Integration test supplies larger retry limits, confirms the original limits are restored, then expires the stored deadline and verifies both reservation and reload are denied. |
| Storage failure | Regression test verifies an unavailable reservation does not start the external coroutine. |
| Budget telemetry beyond calls | Known tokens from completed assistant, SQL, recovery and CrewAI responses and started SQL repair attempts are recorded. Usage unavailable after an interrupted provider call is not inferred. Delegation, iteration and cost counters are not yet persisted. |
| Multi-stage recovery | Unchanged: pre-tool decision only. Application process crash-to-resume across SQL stages is not verified. |
| Hierarchical CrewAI and authenticated tenancy | Not implemented. Session-hash budget scoping is not authentication. |
| Comparative benchmark | Not run. |
