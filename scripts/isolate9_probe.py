#!/usr/bin/env python3

import argparse
import json
import subprocess
import time

from collections import Counter
from datetime import datetime, timezone


TABLE = "default.chaos_isolate9_probe_20261226"


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def query(sql):
    timestamp = utc_now()
    start = time.monotonic()

    try:
        result = subprocess.run(
            ["clickhouse-client", "--port", "9000", "--query", sql],
            capture_output=True,
            text=True,
            timeout=8,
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

    parser.add_argument("--duration", type=int, default=360)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--start-id", type=int, default=10000)

    args = parser.parse_args()

    if args.duration <= 0 or args.interval <= 0:
        parser.error("Duration and interval must be positive")

    if args.start_id < 1000:
        parser.error("Start ID must not overlap baseline records")

    counts = Counter()
    start = time.monotonic()
    round_number = 0

    while time.monotonic() - start < args.duration:
        round_start = time.monotonic()

        status = query("""
            SELECT is_readonly, is_session_expired, queue_size
            FROM system.replicas
            WHERE database = 'default'
              AND table = 'chaos_isolate9_probe_20261226'
        """)

        read = query(f"""
            SELECT count(), uniqExact(id), sum(id), sum(value)
            FROM {TABLE}
            WHERE id < 1000
        """)

        read["data_ok"] = (
            read["ok"]
            and read["stdout"] == "1000\t1000\t499500\t4995000"
        )

        row_id = args.start_id + round_number

        insert = query(f"""
            INSERT INTO {TABLE}
            VALUES ({row_id}, {row_id * 10})
        """)

        readonly = None

        if status["ok"] and status["stdout"]:
            readonly = status["stdout"].split("\t")[0] == "1"

        counts["rounds"] += 1
        counts["read_ok" if read["data_ok"] else "read_error"] += 1
        counts["insert_ok" if insert["ok"] else "insert_error"] += 1

        if readonly is True:
            counts["readonly_samples"] += 1

        if insert["timeout"]:
            counts["insert_timeout"] += 1

        record = {
            "timestamp_utc": utc_now(),
            "round": round_number,
            "is_readonly": readonly,
            "replica_status": status,
            "read": read,
            "insert_id": row_id,
            "insert": insert,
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
