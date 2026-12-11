"""Reproduce the fixed-evidence aggregate-repair comparison; no model calls."""

from __future__ import annotations

import json
import sqlite3
from statistics import median, quantiles
from time import perf_counter

from semantic_text2sql.models import RecoveryClaim, SchemaInfo, SemanticContract
from semantic_text2sql.recovery import _approved_aggregate_repair


def main() -> None:
    schema = SchemaInfo.model_validate({
        "db_id": "benchmark", "dialect": "sqlite", "tables": [{
            "name": "orders", "create_sql": "CREATE TABLE orders (region INT, amount REAL)",
            "columns": [{"name": "region", "data_type": "INTEGER"},
                        {"name": "amount", "data_type": "REAL"}],
        }],
    })
    contract = SemanticContract.model_validate({"approved_metrics": [{
        "id": "total", "source_relation": "orders", "formula": "SUM(amount)",
    }]})
    claim = RecoveryClaim(
        claim_type="METRIC_DEFINITION", metric_id="total", table="orders",
        value="SUM(amount)", statement="Approved total.", evidence_ids=["approved-definition"],
    )
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE orders (region INT, amount REAL)")
        connection.executemany("INSERT INTO orders VALUES (?, ?)", [
            (region, amount) for region in range(25) for amount in (region, region + 2)
        ])
        for mode in ("d334714_policy", "verified_aggregate_policy"):
            latencies: list[float] = []
            correct = false_repairs = repairs = 0
            for idx in range(100):
                region = idx % 25
                op = ("AVG", "MIN", "MAX", "SUM")[idx // 25]
                allowed = {"orders": {"amount", "region"}} if op != "SUM" else {
                    "orders": {"region"}
                }
                sql = f"SELECT {op}(amount) AS total FROM orders WHERE region = {region}"
                started = perf_counter()
                # The baseline recovery policy cannot approve structural repairs.
                result = (_approved_aggregate_repair(sql, schema, contract, allowed, claim)
                          if mode == "verified_aggregate_policy" else None)
                latencies.append((perf_counter() - started) * 1000)
                if result:
                    repairs += 1
                    good = op != "SUM" and connection.execute(result).fetchall() == [
                        (2 * region + 2,)
                    ]
                    correct += good
                    false_repairs += not good
                else:
                    correct += op == "SUM"
            print(json.dumps({
                "mode": mode, "fixtures": 100, "correct_actions_and_results": correct,
                "repairs": repairs, "false_repairs": false_repairs,
                "verifier_p50_ms": round(median(latencies), 3),
                "verifier_p95_ms": round(quantiles(latencies, n=20)[18], 3),
                "model_calls": 0, "diagnostic_probes": 0,
            }))


if __name__ == "__main__":
    main()
