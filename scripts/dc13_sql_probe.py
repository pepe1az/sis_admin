#!/usr/bin/env python3

import argparse
import json
import subprocess
import time

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


LOCAL = "analytics.chaos_dc13_probe_20261226"
DIST = "analytics.chaos_dc13_dist_20261226"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def query(port, sql):
    timestamp = utc_now()
    start = time.monotonic()

    try:
        result = subprocess.run(
            [
                "clickhouse-client",
                "--port", str(port),
                "--multiquery",
                "--query", sql,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

        return {
            "timestamp_utc": timestamp,
            "ok": result.returncode == 0,
            "latency_ms": round(
                (time.monotonic() - start) * 1000, 2
            ),
            "stdout": result.stdout.strip(),
            "error": result.stderr.strip()[:1000],
            "timeout": False,
        }

    except subprocess.TimeoutExpired:
        return {
            "timestamp_utc": timestamp,
            "ok": False,
            "latency_ms": round(
                (time.monotonic() - start) * 1000, 2
            ),
            "stdout": "",
            "error": "Client timeout; write outcome may be uncertain",
            "timeout": True,
        }


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--duration", type=int, default=420)
    parser.add_argument("--interval", type=float, default=5)

    args = parser.parse_args()

    if args.duration <= 0 or args.interval <= 0:
        parser.error("Duration and interval must be positive")

    counts = Counter()
    start = time.monotonic()
    round_number = 0

    read_local = f"""
        SELECT count(), uniqExact(id), sum(id), sum(value)
        FROM {LOCAL}
        WHERE id < 3000
    """

    read_dist = f"""
        SELECT count(), uniqExact(id), sum(id), sum(value)
        FROM {DIST}
        WHERE id < 3000
    """

    status_sql = """
        SELECT is_readonly, is_session_expired, queue_size
        FROM system.replicas
        WHERE database = 'analytics'
          AND table = 'chaos_dc13_probe_20261226'
    """

    with ThreadPoolExecutor(max_workers=7) as pool:
        while time.monotonic() - start < args.duration:
            round_start = time.monotonic()
            row_id = 30000 + round_number

            operations = {
                "local_shard1": (9000, read_local),
                "local_shard3": (9001, read_local),

                "distributed_strict": (
                    9000,
                    read_dist + " SETTINGS skip_unavailable_shards = 0"
                ),

                "distributed_partial": (
                    9000,
                    read_dist + " SETTINGS skip_unavailable_shards = 1"
                ),

                "distributed_insert": (
                    9000,
                    f"""
                    SET distributed_foreground_insert = 1;
                    INSERT INTO {DIST}
                    VALUES ({row_id}, {row_id * 10});
                    """
                ),

                "replica_shard1": (9000, status_sql),
                "replica_shard3": (9001, status_sql),
            }

            futures = {
                name: pool.submit(query, port, sql)
                for name, (port, sql) in operations.items()
            }

            results = {
                name: future.result()
                for name, future in futures.items()
            }

            counts["rounds"] += 1

            for name, result in results.items():
                suffix = "ok" if result["ok"] else "error"
                counts[f"{name}_{suffix}"] += 1

                if result["timeout"]:
                    counts[f"{name}_timeout"] += 1

            for shard in (1, 3):
                result = results[f"replica_shard{shard}"]

                if (
                    result["ok"]
                    and result["stdout"].split("\t")[0] == "1"
                ):
                    counts[f"shard{shard}_readonly"] += 1

            record = {
                "timestamp_utc": utc_now(),
                "round": round_number,
                "insert_id": row_id,
                "expected_insert_shard": row_id % 3 + 1,
                "operations": results,
            }

            print(json.dumps(record, ensure_ascii=False), flush=True)

            round_number += 1

            remaining = args.interval - (
                time.monotonic() - round_start
            )

            if remaining > 0:
                time.sleep(remaining)

    print("SUMMARY " + json.dumps(dict(counts)), flush=True)


if __name__ == "__main__":
    main()