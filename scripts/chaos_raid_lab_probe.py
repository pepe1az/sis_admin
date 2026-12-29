#!/usr/bin/env python3

import argparse
import json
import shutil
import socket
import subprocess
import time
import uuid

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


MOUNT = "/mnt/g2-chaos-raid-lab"
ARRAY = "/dev/md/g2-chaos-lab"
BASELINE = 30000

PAYLOAD = "concat(" + ", ".join(
    f"hex(SHA256(concat(toString(id), ':{suffix}')))"
    for suffix in ("a", "b", "c", "d")
) + ")"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def emit(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def query(sql):
    timestamp = utc_now()
    start = time.monotonic()
    query_id = str(uuid.uuid4())

    try:
        result = subprocess.run(
            [
                "clickhouse-client",
                "--host", "127.0.0.1",
                "--port", "19000",
                "--user", "default",
                "--query_id", query_id,
                "--query", sql
            ],
            capture_output=True,
            text=True,
            timeout=10
        )

        return {
            "timestamp_utc": timestamp,
            "query_id": query_id,
            "ok": result.returncode == 0,
            "latency_ms": round(
                (time.monotonic() - start) * 1000, 2
            ),
            "stdout": result.stdout.strip(),
            "error": result.stderr.strip(),
            "timeout": False
        }

    except subprocess.TimeoutExpired:
        return {
            "timestamp_utc": timestamp,
            "query_id": query_id,
            "ok": False,
            "latency_ms": round(
                (time.monotonic() - start) * 1000, 2
            ),
            "stdout": "",
            "error": "Client timeout; write outcome uncertain",
            "timeout": True
        }


def require_query(sql):
    result = query(sql)
    emit(result)

    if not result["ok"]:
        raise SystemExit("SQL operation failed")

    return result


def raid_state():
    md = Path(ARRAY).resolve(strict=True).name
    root = Path("/sys/block") / md / "md"

    result = {}

    for name in (
        "degraded",
        "sync_action",
        "sync_completed",
        "sync_speed",
        "sync_speed_min",
        "sync_speed_max"
    ):
        result[name] = (root / name).read_text().strip()

    return result


def insert_sql(table, first, amount):
    return f"""
        INSERT INTO {table}
        SETTINGS async_insert = 0
        SELECT
            number + {first} AS id,
            id * 10,
            {PAYLOAD}
        FROM numbers({amount})
    """


def baseline_sql(table):
    return f"""
        SELECT count(), uniqExact(id), sum(id), sum(value)
        FROM {table}
        WHERE id < {BASELINE}
    """


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--mode",
        choices=["prepare", "workload", "verify"],
        required=True
    )

    parser.add_argument(
        "--table",
        choices=[
            "chaos_rebuild_smoke",
            "chaos_rebuild_slow",
            "chaos_rebuild_fast"
        ],
        required=True
    )

    parser.add_argument("--duration", type=int, default=420)
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--batch-size", type=int, default=5000)

    args = parser.parse_args()

    if not 1 <= args.duration <= 480:
        parser.error("Duration must be between 1 and 480 seconds")

    if args.interval < 2:
        parser.error("Minimum interval is 2 seconds")

    if not 1 <= args.batch_size <= 5000:
        parser.error("Batch size must be between 1 and 5000")

    if socket.gethostname().split(".")[0] != "g2-dc3":
        raise SystemExit("Unexpected host")

    if not Path(MOUNT).is_mount():
        raise SystemExit("Test storage is not mounted")

    disk = query("SELECT path FROM system.disks WHERE name = 'default'")

    if (
        not disk["ok"]
        or disk["stdout"] != MOUNT + "/clickhouse/"
    ):
        raise SystemExit("Unexpected ClickHouse storage path")

    table = "default." + args.table

    if args.mode == "prepare":
        require_query(f"""
            CREATE TABLE {table}
            (
                id UInt64,
                value UInt64,
                payload String
            )
            ENGINE = MergeTree
            ORDER BY id
        """)

        require_query(insert_sql(table, 0, BASELINE))
        require_query(baseline_sql(table))
        return

    if args.mode == "verify":
        require_query(f"""
            SELECT
                count(),
                uniqExact(id),
                min(id),
                max(id),
                countIf(
                    value != id * 10
                    OR payload != {PAYLOAD}
                )
            FROM {table}
        """)

        return

    expected = (
        "30000\t30000\t449985000\t4499850000"
    )

    counters = Counter()
    started = time.monotonic()

    round_number = 0

    while time.monotonic() - started < args.duration:

        if shutil.disk_usage(MOUNT).free < 384 * 1024**2:
            raise SystemExit("Safety stop: insufficient free space")

        first_id = BASELINE + round_number * args.batch_size

        state_before = raid_state()

        read = query(baseline_sql(table))

        read["data_ok"] = (
            read["ok"] and read["stdout"] == expected
        )

        insert = query(
            insert_sql(table, first_id, args.batch_size)
        )

        emit({
            "timestamp_utc": utc_now(),
            "round": round_number,
            "first_id": first_id,
            "batch_size": args.batch_size,
            "raid_before": state_before,
            "raid_after": raid_state(),
            "operations": {
                "read": read,
                "insert": insert
            }
        })

        counters["rounds"] += 1

        for name, result in (
            ("read", read),
            ("insert", insert)
        ):
            status = "ok" if result["ok"] else "error"
            counters[f"{name}_{status}"] += 1

            if result["timeout"]:
                counters[f"{name}_timeout"] += 1

        if not read["data_ok"]:
            counters["invalid_baseline_reads"] += 1

        round_number += 1

        next_round = started + round_number * args.interval

        time.sleep(max(0, next_round - time.monotonic()))

    print("SUMMARY " + json.dumps(dict(counters)), flush=True)


if __name__ == "__main__":
    main()
