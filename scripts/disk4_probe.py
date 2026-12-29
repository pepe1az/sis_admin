#!/usr/bin/env python3
"""Read-only HTTP /ping availability probe for RAID6 two-disk experiment #4.

Run on g2-load (DC1). Emits JSONL per request, followed by a SUMMARY line.
No database writes or service changes.
"""

import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

TARGETS = (
    ("ch3r1", "http://10.22.3.10:8124/ping"),  # RAID6 under test, DC3
    ("ch3r2", "http://10.22.1.10:8124/ping"),  # other replica, DC1
    ("ch2r2", "http://10.22.3.10:8123/ping"),  # same-VM control, RAID5
)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def probe(name, url, round_number):
    started = time.monotonic()
    status = None
    ok = False
    error = None
    try:
        req = urllib.request.Request(url, headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=1.5) as response:
            status = response.status
            body = response.read(64).decode("utf-8", errors="replace")
        ok = status == 200 and body.strip() == "Ok."
        if not ok:
            error = f"Unexpected response: HTTP {status}, body={body!r}"
    except (OSError, ValueError, urllib.error.URLError) as exc:
        error = str(exc)
    elapsed_ms = round((time.monotonic() - started) * 1000, 2)
    return {
        "timestamp_utc": utc_now(),
        "instance": name,
        "http_status": status,
        "ok": ok,
        "latency_ms": elapsed_ms,
        "error": error,
        "round": round_number,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=float, default=240)
    parser.add_argument("--interval", type=float, default=1)
    args = parser.parse_args()
    if args.duration <= 0 or args.interval <= 0:
        parser.error("--duration and --interval must be positive")
    start = time.monotonic()
    totals = {name: {"up": 0, "down": 0} for name, _ in TARGETS}
    i = 0
    while True:
        scheduled = start + i * args.interval
        delay = scheduled - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if time.monotonic() >= start + args.duration:
            break
        for name, url in TARGETS:
            row = probe(name, url, i)
            totals[name]["up" if row["ok"] else "down"] += 1
            print(json.dumps(row, ensure_ascii=False), flush=True)
        i += 1
    print("SUMMARY " + json.dumps(totals, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
