#!/usr/bin/env python3
"""Read-only HTTP availability sampling for the ITMO group-2 ClickHouse lab.

Run from g2-load (it can reach the private DC IPs). Prints JSONL samples to
stdout, and a compact summary to stderr. Uses only Python's standard library.
No database credentials or writes are needed: checks /ping only.
"""

import argparse
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.request

TARGETS = {
    "ch1r1": "http://10.22.1.10:8123/ping",  # test target
    "ch3r2": "http://10.22.1.10:8124/ping",  # another instance on the same VM
    "ch1r2": "http://10.22.2.10:8123/ping",  # sibling replica on another VM
}


def sample(name: str, url: str, timeout: float) -> dict:
    started = time.monotonic()
    status = None
    err = None
    body = ""
    try:
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": "itmo-g2-chaos-probe/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = response.status
            body = response.read(64).decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as ex:
        status = ex.code
        err = str(ex)
    except (urllib.error.URLError, TimeoutError, OSError) as ex:
        err = str(ex)
    elapsed_ms = round((time.monotonic() - started) * 1000, 2)
    return {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds"),
        "instance": name,
        "http_status": status,
        "ok": status == 200 and body == "Ok.",
        "latency_ms": elapsed_ms,
        "error": err,
    }


def main() -> int:
    p = argparse.ArgumentParser(description="Read-only ClickHouse /ping availability probe")
    p.add_argument("--duration", type=int, default=15, help="sampling time in seconds (1..600)")
    p.add_argument("--interval", type=float, default=1.0, help="seconds between sample rounds (0.2..10)")
    p.add_argument("--timeout", type=float, default=1.5, help="HTTP timeout seconds (0.25..5)")
    args = p.parse_args()
    if not 1 <= args.duration <= 600 or not .2 <= args.interval <= 10 or not .25 <= args.timeout <= 5:
        p.error("duration: 1..600; interval: 0.2..10; timeout: 0.25..5")

    counts = {name: {"up": 0, "down": 0} for name in TARGETS}
    end = time.monotonic() + args.duration
    round_num = 0
    try:
        while time.monotonic() < end:
            round_started = time.monotonic()
            for name, url in TARGETS.items():
                point = sample(name, url, args.timeout)
                point["round"] = round_num
                counts[name]["up" if point["ok"] else "down"] += 1
                print(json.dumps(point, ensure_ascii=False), flush=True)
            round_num += 1
            delay = args.interval - (time.monotonic() - round_started)
            if delay > 0:
                time.sleep(min(delay, max(0, end - time.monotonic())))
    except KeyboardInterrupt:
        print("Probe interrupted by user", file=sys.stderr)
        return 130
    finally:
        print("SUMMARY " + json.dumps(counts, ensure_ascii=False), file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
