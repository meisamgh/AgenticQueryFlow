"""PostgreSQL admission control for durable workflow model and database calls."""

from __future__ import annotations

from hashlib import sha256

import psycopg
from psycopg import sql

from semantic_text2sql.runtime import RequestBudget, RequestBudgetExceeded

SETUP_SQL = """
CREATE TABLE IF NOT EXISTS queryflow_execution_budget (
    run_id text PRIMARY KEY,
    session_hash text NOT NULL,
    version integer NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL,
    deadline timestamptz NOT NULL,
    max_model integer NOT NULL,
    max_database integer NOT NULL,
    model_calls integer NOT NULL DEFAULT 0,
    database_calls integer NOT NULL DEFAULT 0,
    repair_calls integer NOT NULL DEFAULT 0,
    input_tokens bigint,
    output_tokens bigint
);
ALTER TABLE queryflow_execution_budget ADD COLUMN IF NOT EXISTS repair_calls
    integer NOT NULL DEFAULT 0;
ALTER TABLE queryflow_execution_budget ADD COLUMN IF NOT EXISTS input_tokens bigint;
ALTER TABLE queryflow_execution_budget ADD COLUMN IF NOT EXISTS output_tokens bigint;
ALTER TABLE queryflow_execution_budget ADD COLUMN IF NOT EXISTS delegation_calls
    integer NOT NULL DEFAULT 0;
ALTER TABLE queryflow_execution_budget ADD COLUMN IF NOT EXISTS collaboration_calls
    integer NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS queryflow_delegation_event (
    event_id text PRIMARY KEY,
    sequence_id bigint GENERATED ALWAYS AS IDENTITY,
    run_id text NOT NULL REFERENCES queryflow_execution_budget(run_id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    event jsonb NOT NULL
)
"""


def load_budget(
    dsn: str, run_id: str, session_id: str, initial: RequestBudget, *, allow_create: bool,
) -> RequestBudget:
    session_hash = sha256(session_id.encode()).hexdigest()

    def reserve(kind: str) -> None:
        if kind not in {"model", "database", "repair", "delegation", "collaboration"}:
            raise ValueError("Unsupported reservation kind")
        count = sql.Identifier(f"{kind}_calls")
        limit = sql.Identifier(f"max_{kind}")
        statement = sql.SQL("""
            UPDATE queryflow_execution_budget SET {count} = {count} + 1
            WHERE run_id = %s AND session_hash = %s AND version = 1
              AND deadline > clock_timestamp() {limit_clause}
            RETURNING 1
        """).format(
            count=count,
            limit_clause=sql.SQL("AND {} < {}").format(count, limit)
            if kind in {"model", "database"} else sql.SQL("AND {} < 2").format(count)
            if kind in {"delegation", "collaboration"} else sql.SQL(""),
        )
        try:
            with psycopg.connect(dsn, connect_timeout=3,
                                 options="-c statement_timeout=3000") as connection:
                if connection.execute(statement, (run_id, session_hash)).fetchone() is None:
                    raise RequestBudgetExceeded(
                        "The durable request budget is exhausted or expired."
                    )
        except psycopg.Error as exc:
            raise RequestBudgetExceeded("Durable budget storage unavailable.") from exc

    def record_tokens(input_tokens: int | None, output_tokens: int | None) -> None:
        try:
            with psycopg.connect(dsn, connect_timeout=3,
                                 options="-c statement_timeout=3000") as connection:
                cursor = connection.execute("""
                    UPDATE queryflow_execution_budget SET
                        input_tokens = CASE WHEN %s::bigint IS NULL THEN input_tokens
                                            ELSE coalesce(input_tokens, 0) + %s END,
                        output_tokens = CASE WHEN %s::bigint IS NULL THEN output_tokens
                                             ELSE coalesce(output_tokens, 0) + %s END
                    WHERE run_id = %s AND session_hash = %s AND version = 1
                """, (input_tokens, input_tokens, output_tokens, output_tokens,
                      run_id, session_hash))
                if cursor.rowcount != 1:
                    raise RequestBudgetExceeded("Durable budget row unavailable.")
        except psycopg.Error as exc:
            raise RequestBudgetExceeded("Durable budget storage unavailable.") from exc

    try:
        with psycopg.connect(dsn, connect_timeout=3,
                             options="-c statement_timeout=3000") as connection:
            if allow_create:
                connection.execute("""
                    INSERT INTO queryflow_execution_budget
                      (run_id, session_hash, created_at, deadline, max_model, max_database)
                    SELECT %s, %s, t, t + %s * interval '1 second', %s, %s
                    FROM (SELECT clock_timestamp() AS t) AS now
                    ON CONFLICT (run_id) DO NOTHING
                """, (run_id, session_hash, initial.remaining(),
                      initial.max_model_calls, initial.max_database_calls))
            row = connection.execute("""
                SELECT extract(epoch FROM deadline - clock_timestamp()),
                       max_model, max_database, model_calls, database_calls
                FROM queryflow_execution_budget
                WHERE run_id = %s AND session_hash = %s AND version = 1
            """, (run_id, session_hash)).fetchone()
    except psycopg.Error as exc:
        raise RequestBudgetExceeded("Durable budget storage unavailable.") from exc
    if row is None or row[0] <= 0:
        raise RequestBudgetExceeded("The durable request budget is missing or expired.")
    return RequestBudget(
        float(row[0]), row[1], row[2], model_calls=row[3],
        database_calls=row[4], durable_reserve=reserve, durable_record=record_tokens,
    )
