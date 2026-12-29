#!/usr/bin/env python3
"""Read-only HTTP /ping availability probe for all six ClickHouse instances.

Designed to run on g2-load while the g2-dc3 VM is offline. Requests are
parallel, so an unavailable site does not delay probes to the healthy sites.
"""

import argparse
import concurrent.futures
import http.client
import json
import time
from datetime import datetime, timezone

TARGETS = (
    ("ch1r1", "10.22.1.10", 8123, "dc1"),
    ("ch3r2", "10.22.1.10", 8124, "dc1"),
    ("ch1r2", "10.22.2.10", 8123, "dc2"),
    ("ch2r1", "10.22.2.10", 8124, "dc2"),
    ("ch2r2", "10.22.3.10", 8123, "dc3"),
    ("ch3r1", "10.22.3.10", 8124, "dc3"),
)


def probe(target, round_number, timeout):
    name, host, port, dc = target
    started = time.monotonic()
    status = None
    error = None
    ok = False
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", "/ping")
        response = conn.getresponse()
        status = response.status
        body = response.read(64)
        ok = status == 200 and body.strip() == b"Ok."
        if not ok:
            error = f"Unexpected /ping: HTTP {status}, body={body!r}"
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()
    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "instance": name,
        "dc": dc,
        "http_status": status,
        "ok": ok,
        "latency_ms": round((time.monotonic() - started) * 1000, 2),
        "error": error,
        "round": round_number,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=int, default=300, help="Number of rounds")
    parser.add_argument("--interval", type=float, default=1.0, help="Seconds between rounds")
    parser.add_argument("--timeout", type=float, default=0.8, help="Per-request timeout in seconds")
    args = parser.parse_args()
    if args.duration < 1 or args.interval <= 0 or args.timeout <= 0:
        parser.error("duration, interval, and timeout must be positive")

    counts = {name: {"up": 0, "down": 0} for name, *_ in TARGETS}
    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(TARGETS)) as pool:
        for i in range(args.duration):
            target_time = started + i * args.interval
            delay = target_time - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            results = list(pool.map(lambda target: probe(target, i, args.timeout), TARGETS))
            for result in results:
                counts[result["instance"]]["up" if result["ok"] else "down"] += 1
                print(json.dumps(result, ensure_ascii=False), flush=True)
    print("SUMMARY " + json.dumps(counts, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
