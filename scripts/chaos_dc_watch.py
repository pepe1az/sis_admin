#!/usr/bin/env python3

import argparse
import json
import re
import shlex
import subprocess
import threading
import time

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path


REMOTE = r'''
import json
import socket
import subprocess
import sys

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

table = sys.argv[1]


def replica(port):
    try:
        result = subprocess.run(
            [
                "clickhouse-client",
                "--port", str(port),
                "--query",
                "SELECT is_readonly, is_session_expired, "
                "absolute_delay, queue_size FROM system.replicas "
                "WHERE database = 'analytics' "
                f"AND table = '{table}' FORMAT JSONEachRow"
            ],
            capture_output=True,
            text=True,
            timeout=5
        )

        rows = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.strip()
        ]

        return {
            "ok": result.returncode == 0 and len(rows) == 1,
            "replicas": rows,
            "error": result.stderr.strip()
        }

    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def keeper():
    try:
        with socket.create_connection(
            ("127.0.0.1", 2181), timeout=3
        ) as sock:
            sock.sendall(b"mntr")
            data = b""

            try:
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            except socket.timeout:
                pass

        raw = data.decode(errors="replace")

        metrics = {}

        for line in raw.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[0].startswith("zk_"):
                metrics[parts[0]] = parts[1]

        state = metrics.get("zk_server_state", "unknown")

        return {
            "ok": state in ("leader", "follower"),
            "state": state,
            "metrics": metrics,
            "raw": raw
        }

    except Exception as exc:
        return {"ok": False, "error": str(exc)}


with ThreadPoolExecutor(max_workers=3) as pool:
    p9000 = pool.submit(replica, 9000)
    p9001 = pool.submit(replica, 9001)
    zk = pool.submit(keeper)

    result = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "operations": {
            "port9000": p9000.result(),
            "port9001": p9001.result()
        },
        "keeper": zk.result()
    }

print(json.dumps(result))
'''


def utc_now():
    return datetime.now(timezone.utc).isoformat()


parser = argparse.ArgumentParser()
parser.add_argument("--table", required=True)
parser.add_argument("--duration", type=int, default=420)
parser.add_argument("--interval", type=float, default=5)
args = parser.parse_args()

if not re.fullmatch(r"[a-zA-Z0-9_]+", args.table):
    parser.error("Invalid table name")

if args.duration <= 0 or args.interval <= 0:
    parser.error("Invalid duration or interval")

key = Path.home() / ".ssh" / "g2_team"

proxy = (
    f"ssh -i {shlex.quote(str(key))} "
    "-o IdentitiesOnly=yes "
    "-o BatchMode=yes "
    "-o ConnectTimeout=4 "
    "-W %h:%p root@178.237.199.16"
)

lock = threading.Lock()
deadline = time.monotonic() + args.duration


def watch(dc):
    counts = Counter()
    round_no = 0

    while time.monotonic() < deadline:
        started = time.monotonic()

        row = {
            "timestamp_utc": utc_now(),
            "dc": dc,
            "round": round_no
        }

        try:
            result = subprocess.run(
                [
                    "ssh",
                    "-i", str(key),
                    "-o", "IdentitiesOnly=yes",
                    "-o", "BatchMode=yes",
                    "-o", "ConnectTimeout=4",
                    "-o", "ServerAliveInterval=3",
                    "-o", "ServerAliveCountMax=1",
                    "-o", f"ProxyCommand={proxy}",
                    f"ansible@10.22.{dc}.10",
                    f"python3 - {args.table}"
                ],
                input=REMOTE,
                text=True,
                capture_output=True,
                timeout=12
            )

            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip())

            row["snapshot"] = json.loads(result.stdout)
            row["reachable"] = True

            counts["reachable"] += 1

            for port, op in row["snapshot"]["operations"].items():
                if op["ok"]:
                    counts[f"{port}_ok"] += 1

            if row["snapshot"]["keeper"]["ok"]:
                counts["keeper_ok"] += 1

        except Exception as exc:
            row["reachable"] = False
            row["error"] = str(exc)
            counts["unreachable"] += 1

        row["completed_at_utc"] = utc_now()

        with lock:
            print(json.dumps(row), flush=True)

        round_no += 1

        remaining = args.interval - (time.monotonic() - started)
        time.sleep(max(0, min(remaining, deadline-time.monotonic())))

    counts["rounds"] = round_no
    return dict(counts)


with ThreadPoolExecutor(max_workers=3) as pool:
    results = dict(zip((1, 2, 3), pool.map(watch, (1, 2, 3))))

print("SUMMARY " + json.dumps(results), flush=True)
