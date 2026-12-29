#!/usr/bin/env python3

import argparse
import json
import re
import subprocess
import time
import uuid

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def query(port, sql, timeout):
    started = time.monotonic()
    timestamp = utc_now()
    query_id = str(uuid.uuid4())

    try:
        result = subprocess.run(
            [
                "clickhouse-client",
                "--port", str(port),
                "--query_id", query_id,
                "--async_insert=0",
                "--distributed_foreground_insert=1",
                "--insert_quorum=0",
                "--skip_unavailable_shards=0",
                "--query", sql,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

        return {
            "timestamp_utc": timestamp,
            "query_id": query_id,
            "ok": result.returncode == 0,
            "latency_ms": round(
                (time.monotonic() - started) * 1000, 2
            ),
            "stdout": result.stdout.strip(),
            "error": result.stderr.strip()[:1500],
            "timeout": False,
        }

    except subprocess.TimeoutExpired:
        return {
            "timestamp_utc": timestamp,
            "query_id": query_id,
            "ok": False,
            "latency_ms": round(
                (time.monotonic() - started) * 1000, 2
            ),
            "stdout": "",
            "error": "Client timeout; outcome uncertain",
            "timeout": True,
        }


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--mode",
        choices=["workload", "replicas"],
        required=True
    )

    parser.add_argument("--table", required=True)
    parser.add_argument("--distributed")
    parser.add_argument("--duration", type=int, default=360)
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--timeout", type=float, default=12)
    parser.add_argument("--baseline-rows", type=int, default=30000)
    parser.add_argument("--start-id", type=int, default=100000)
    parser.add_argument("--batch-size", type=int, default=300)
    parser.add_argument("--read-only", action="store_true")

    args = parser.parse_args()

    for name in (args.table, args.distributed):
        if name and not re.fullmatch(r"[a-zA-Z0-9_]+", name):
            parser.error("Invalid table name")

    if args.mode == "workload" and not args.distributed:
        parser.error("--distributed is required")

    if min(
        args.duration, args.interval, args.timeout,
        args.batch_size, args.baseline_rows
    ) <= 0:
        parser.error("Numeric parameters must be positive")

    if args.start_id < args.baseline_rows:
        parser.error("Insert IDs must not overlap baseline")

    counts = Counter()
    started = time.monotonic()
    round_number = 0

    expected_sum = (
        args.baseline_rows * (args.baseline_rows - 1) // 2
    )

    expected_read = (
        f"{args.baseline_rows}\t{args.baseline_rows}"
        f"\t{expected_sum}\t{expected_sum * 10}"
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        while time.monotonic() - started < args.duration:
            round_start = time.monotonic()
            first_id = (
                args.start_id + round_number * args.batch_size
            )

            if args.mode == "workload":
                operations = {
                    "read": (
                        9000,
                        f"""
                        SELECT count(), uniqExact(id),
                               sum(id), sum(value)
                        FROM analytics.{args.distributed}
                        WHERE id < {args.baseline_rows}
                        """
                    )
                }

                if not args.read_only:
                    operations["insert"] = (
                        9000,
                        f"""
                        INSERT INTO analytics.{args.distributed}
                        SELECT number + {first_id},
                               (number + {first_id}) * 10
                        FROM numbers({args.batch_size})
                        """
                    )

            else:
                status_sql = f"""
                    SELECT is_readonly,
                           is_session_expired,
                           absolute_delay,
                           queue_size
                    FROM system.replicas
                    WHERE database = 'analytics'
                      AND table = '{args.table}'
                    FORMAT JSONEachRow
                """

                operations = {
                    "port9000": (9000, status_sql),
                    "port9001": (9001, status_sql),
                }

            futures = {
                name: pool.submit(
                    query, port, sql, args.timeout
                )
                for name, (port, sql) in operations.items()
            }

            results = {
                name: future.result()
                for name, future in futures.items()
            }

            if "read" in results:
                results["read"]["data_ok"] = (
                    results["read"]["ok"]
                    and results["read"]["stdout"] == expected_read
                )

            if args.mode == "replicas":
                for result in results.values():
                    try:
                        result["replicas"] = [
                            json.loads(line)
                            for line in result["stdout"].splitlines()
                            if line.strip()
                        ]
                        if not result["replicas"]:
                            result["ok"] = False
                    except ValueError:
                        result["ok"] = False
                        result["replicas"] = []

            for name, result in results.items():
                suffix = "ok" if result["ok"] else "error"
                counts[f"{name}_{suffix}"] += 1

                if result["timeout"]:
                    counts[f"{name}_timeout"] += 1

                if name == "read" and not result["data_ok"]:
                    counts["read_data_error"] += 1

            record = {
                "timestamp_utc": utc_now(),
                "round": round_number,
                "mode": args.mode,
                "first_id": first_id if "insert" in results else None,
                "batch_size": args.batch_size if "insert" in results else 0,
                "operations": results,
            }

            print(
                json.dumps(record, ensure_ascii=False),
                flush=True
            )

            counts["rounds"] += 1
            round_number += 1

            remaining = args.interval - (
                time.monotonic() - round_start
            )

            if remaining > 0:
                time.sleep(remaining)

    print("SUMMARY " + json.dumps(dict(counts)), flush=True)


if __name__ == "__main__":
    main()
