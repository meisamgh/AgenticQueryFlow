"""Loopback HTTP/1.1 + optional PostgreSQL transport benchmark (not LLM latency)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import time
import tracemalloc
from contextlib import nullcontext
from typing import Any

from semantic_text2sql.llm import GroqSQLModel
from semantic_text2sql.postgres import PostgresRegistry
from semantic_text2sql.resources import AppResources, ResourceSettings, use_resources


async def benchmark(concurrency: int, waves: int, pooled: bool) -> dict[str, Any]:
    http_connections = 0
    connections: set[asyncio.StreamWriter] = set()
    body = b'{"choices":[{"message":{"content":"SELECT 7 AS value"}}]}'

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal http_connections
        http_connections += 1
        connections.add(writer)
        try:
            while True:
                header = await reader.readuntil(b"\r\n\r\n")
                lines = header.lower().split(b"\r\n")
                length = next(int(line.split(b":", 1)[1]) for line in lines
                              if line.startswith(b"content-length:"))
                await reader.readexactly(length)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
        except (OSError, EOFError):
            pass
        finally:
            connections.discard(writer)
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    model = GroqSQLModel("synthetic-key", f"http://127.0.0.1:{port}/v1")
    resources = AppResources(ResourceSettings(
        provider_concurrency=concurrency, http_keepalive=concurrency,
        http_connections=concurrency, workers=min(12, concurrency),
    ))
    dsn = os.getenv("TEXT2SQL_TEST_POSTGRES_DSN")
    db = PostgresRegistry({"bench": dsn}) if dsn else None
    durations: list[float] = []
    lag: list[float] = []
    errors = 0
    timeouts = 0
    db_calls = 0

    async def ticker() -> None:
        while True:
            at = time.perf_counter()
            await asyncio.sleep(.005)
            lag.append(max(0, time.perf_counter() - at - .005))

    async def measure() -> None:
        nonlocal errors, timeouts, db_calls
        start = time.perf_counter()
        try:
            sql, _ = await model.complete_detailed("fixture", "Return the verified value 7")
            assert sql == "SELECT 7 AS value"
            if db is not None:
                db_calls += 1
                result = await asyncio.to_thread(db.execute, "bench", sql, max_rows=1)
                assert result == (["value"], [[7]], False)
        except Exception as exc:
            errors += 1
            timeouts += "timeout" in type(exc).__name__.casefold()
        durations.append(time.perf_counter() - start)

    if pooled:
        resources.open()
        if db is not None:
            db.open(maximum=min(12, concurrency), timeout=5)
    tick = asyncio.create_task(ticker())
    tracemalloc.start()
    cpu = time.process_time()
    try:
        with use_resources(resources) if pooled else nullcontext():
            cold_start = time.perf_counter()
            await asyncio.gather(*(measure() for _ in range(concurrency)))
            cold_ms = (time.perf_counter() - cold_start) * 1000
            cold_connections = http_connections
            durations.clear()
            start = time.perf_counter()
            for _ in range(waves):
                await asyncio.gather(*(measure() for _ in range(concurrency)))
            elapsed = time.perf_counter() - start
        stats = db.pool_stats().get("bench", {}) if db else {}
        q = statistics.quantiles(durations, n=100, method="inclusive") if len(durations) > 1 else (
            durations * 99
        )
        return {
            "mode": "pooled" if pooled else "fresh",
            "concurrency": concurrency,
            "cold_wave_ms": round(cold_ms, 2),
            "warm_rps": round(len(durations) / elapsed, 2),
            "warm_p50_ms": round(statistics.median(durations) * 1000, 2),
            "warm_p95_ms": round(q[94] * 1000, 2),
            "warm_p99_ms": round(q[98] * 1000, 2),
            "http_connections_cold": cold_connections,
            "http_connections_total": http_connections,
            "postgres_connections_total": (
                stats.get("connections_num") if pooled else db_calls
            ) if db else None,
            "postgres_pool_wait_ms": stats.get("requests_wait_ms"),
            "event_loop_lag_max_ms": round(max(lag, default=0) * 1000, 2),
            "process_cpu_ms": round((time.process_time() - cpu) * 1000, 2),
            "python_peak_kib": round(tracemalloc.get_traced_memory()[1] / 1024, 2),
            "errors": errors,
            "timeouts": timeouts,
        }
    finally:
        tracemalloc.stop()
        tick.cancel()
        await asyncio.gather(tick, return_exceptions=True)
        await resources.close_http()
        resources.close_workers()
        if db is not None:
            await asyncio.to_thread(db.close)
        server.close()
        for writer in connections.copy():
            writer.close()
        await server.wait_closed()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", nargs="+", type=int, default=[1, 5, 10, 20])
    parser.add_argument("--waves", type=int, default=5)
    args = parser.parse_args()
    for level in args.concurrency:
        for pooled in (False, True):
            print(json.dumps(await benchmark(level, args.waves, pooled)), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
