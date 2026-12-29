#!/usr/bin/env python3
"""Safe preflight and independent recovery-timer test for one ClickHouse instance.

This version NEVER stops ClickHouse. `--arm-only` schedules an idempotent
`systemctl start` on the correct guest VM. Real failure injection is not
implemented here; use only after team approval and a tested recovery path.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time

HOSTS = {
    "g2-dc1": {"ch1r1": 9000, "ch3r2": 9001},
    "g2-dc2": {"ch1r2": 9000, "ch2r1": 9001},
    "g2-dc3": {"ch2r2": 9000, "ch3r1": 9001},
}
ACTIVE_G2_CHAOS = "/var/lib/itmo-g2-chaos/active.json"


def command(argv, timeout=15):
    try:
        result = subprocess.run(argv, text=True, capture_output=True,
                                timeout=timeout, check=False)
        return {
            "ok": result.returncode == 0,
            "exit_code": result.returncode,
            "stdout": result.stdout.strip(),
            "error": result.stderr.strip(),
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "exit_code": None, "stdout": "", "error": str(exc)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, help="e.g. ch1r1")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="read-only health check")
    mode.add_argument("--dry-run", action="store_true", help="read-only preflight and plan (default)")
    mode.add_argument("--arm-only", action="store_true", help="schedule only a future idempotent start; do NOT stop service")
    parser.add_argument("--rollback-after", type=int, default=90,
                        help="timer delay in seconds (30..600, --arm-only only)")
    args = parser.parse_args()

    host = socket.gethostname().split(".")[0]
    if host not in HOSTS:
        parser.error(f"Unknown VM {host!r}; do not run on the hypervisor or local WSL")
    if args.instance not in HOSTS[host]:
        parser.error(f"{args.instance!r} is not configured on {host}; choose from {list(HOSTS[host])}")
    if args.arm_only and not 30 <= args.rollback_after <= 600:
        parser.error("--rollback-after must be from 30 to 600 seconds")
    if not args.arm_only and args.rollback_after != 90:
        parser.error("--rollback-after is only relevant with --arm-only")

    port = HOSTS[host][args.instance]
    service = f"clickhouse-server@{args.instance}.service"
    mount = f"/data/{args.instance}"

    service_state = command([
        "systemctl", "show", service,
        "--property=ActiveState", "--property=SubState",
        "--property=Restart", "--property=FragmentPath",
    ])
    properties = dict(item.split("=", 1) for item in service_state["stdout"].splitlines() if "=" in item)

    filesystem = command([
        "findmnt", "--mountpoint", mount, "--noheadings", "--output", "TARGET,FSTYPE"
    ])
    mount_ok = filesystem["ok"] and filesystem["stdout"].split() == [mount, "xfs"]
    keeper = command(["systemctl", "is-active", "clickhouse-keeper.service"])
    replicas = command([
        "clickhouse-client", "--port", str(port),
        "--query", "SELECT database, table, is_readonly, absolute_delay, queue_size "
                   "FROM system.replicas FORMAT JSONEachRow",
    ])
    try:
        replica_rows = [json.loads(line) for line in replicas["stdout"].splitlines() if line.strip()]
    except json.JSONDecodeError:
        replica_rows = []
        replicas["ok"] = False
        replicas["error"] = "Invalid JSON from ClickHouse"
    replicas_ok = replicas["ok"] and bool(replica_rows) and all(
        row.get("is_readonly") == 0 and row.get("queue_size") == 0 for row in replica_rows
    )

    ready = (
        service_state["ok"] and properties.get("ActiveState") == "active"
        and properties.get("SubState") == "running"
        and mount_ok and keeper["ok"] and keeper["stdout"] == "active" and replicas_ok
    )

    mode_name = "arm-only" if args.arm_only else ("check" if args.check else "dry-run")
    output = {
        "mode": mode_name,
        "host": host,
        "instance": args.instance,
        "service": service,
        "port": port,
        "service_properties": properties,
        "mount": {"path": mount, "healthy": mount_ok, "observed": filesystem["stdout"], "error": filesystem["error"]},
        "keeper_active": keeper["ok"] and keeper["stdout"] == "active",
        "replicas": {"healthy": replicas_ok, "rows": replica_rows, "error": replicas["error"]},
        "preflight_ok": bool(ready),
        "changes_made": 0,
    }

    if args.arm_only:
        # Do not silently schedule an operation while the team's chaos tool has an active plan.
        if os.path.exists(ACTIVE_G2_CHAOS):
            output["error"] = "Team g2-chaos experiment is active; refusing to schedule"
        elif not ready:
            output["error"] = "Preflight failed; refusing to schedule"
        elif not command(["sudo", "-n", "true"])["ok"]:
            output["error"] = "Passwordless sudo unavailable"
        else:
            unit = f"g2-ch-start-{args.instance}-{int(time.time())}-{os.getpid()}"
            scheduled = command([
                "sudo", "-n", "systemd-run",
                f"--unit={unit}",
                f"--on-active={args.rollback_after}s",
                "--timer-property=AccuracySec=1s",
                "/usr/bin/systemctl", "start", service,
            ])
            output["recovery_timer"] = f"{unit}.timer"
            output["timer_registration"] = scheduled
            output["timer_registered"] = scheduled["ok"]
            output["changes_made"] = 1 if scheduled["ok"] else 0
            output["note"] = "The timer will issue an idempotent start. No service is stopped by this script."
    elif not args.check:
        output["plan_only"] = [
            "Obtain team approval and confirm hypervisor console access",
            "Register independent on-VM recovery timer before any service stop",
            f"Stop only {service} during an approved experiment (NOT IMPLEMENTED)",
            "Collect queries, error rate and recovery time with an active workload",
            "Confirm service recovery and replica consistency before ending the experiment",
        ]

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if ready and (not args.arm_only or output.get("timer_registered", False)) else 1


if __name__ == "__main__":
    sys.exit(main())
