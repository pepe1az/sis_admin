#!/usr/bin/env python3
"""Bounded RAID6 two-disk fault for ITMO group 2 lab (g2-dc3 only).

Copy to /usr/local/sbin/g2-disk4 on g2-dc3. The rollback timer runs
on the guest OS disk, independent of the initiating SSH session.
This is a LOGICAL mdadm failure, not a physical disk unplug.
"""

import argparse
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

HOST = "g2-dc3"
ARRAY = "/dev/md1"
DEVICES = ("/dev/vdf", "/dev/vdg")
ALL_MEMBERS = ("vdf", "vdg", "vdh", "vdi")
ROOT = Path("/var/lib/itmo-g2-disk4")
STATE = ROOT / "active.json"
LOCK = Path("/run/lock/g2-disk4.lock")
INSTALLED_SCRIPT = "/usr/local/sbin/g2-disk4"
MD_SYS = Path("/sys/block/md1/md")


def run(*argv, check=True):
    p = subprocess.run(argv, text=True, capture_output=True)
    if p.stdout.strip():
        print(p.stdout.strip(), flush=True)
    if p.stderr.strip():
        print(p.stderr.strip(), file=sys.stderr, flush=True)
    if check and p.returncode:
        raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(argv)}")
    return p


def read(name):
    return (MD_SYS / name).read_text().strip()


def ensure_host():
    if socket.gethostname().split(".")[0] != HOST:
        raise RuntimeError(f"Only {HOST} is authorized")
    if os.geteuid() != 0:
        raise RuntimeError("Run with sudo -n (root required)")


def member_state(dev):
    f = MD_SYS / f"dev-{Path(dev).name}" / "state"
    return f.read_text().strip() if f.exists() else None


def safety_preflight():
    ensure_host()
    if read("level") != "raid6" or read("raid_disks") != "4":
        raise RuntimeError("Unexpected RAID level or device count; abort")
    members = tuple(sorted(p.name for p in Path("/sys/block/md1/slaves").iterdir()))
    if members != tuple(sorted(ALL_MEMBERS)):
        raise RuntimeError(f"Unexpected RAID members: {members}; abort")
    if read("degraded") != "0" or read("sync_action") != "idle":
        raise RuntimeError("Array is degraded or rebuilding; abort")
    for dev in DEVICES:
        if "in_sync" not in (member_state(dev) or ""):
            raise RuntimeError(f"{dev} not an in-sync member; abort")
    for svc in ("clickhouse-server@ch3r1.service", "clickhouse-keeper.service"):
        # Keeper service name can be templated on some deployments, so only
        # require ClickHouse and check Keeper separately in healthcheck.
        if svc.startswith("clickhouse-keeper"):
            continue
        p = subprocess.run(("systemctl", "is-active", "--quiet", svc))
        if p.returncode:
            raise RuntimeError(f"{svc} is not active; abort")
    if not Path("/data/ch3r1").is_dir():
        raise RuntimeError("/data/ch3r1 not present")
    fstype = subprocess.run(
        ("findmnt", "-n", "-T", "/data/ch3r1", "-o", "FSTYPE"),
        capture_output=True, text=True, check=True
    ).stdout.strip()
    if fstype != "xfs":
        raise RuntimeError(f"Unexpected filesystem: {fstype}")
    if Path("/var/lib/itmo-g2-chaos/active.json").exists():
        raise RuntimeError("Another g2-chaos experiment is active on this VM")
    if Path("/var/lib/itmo-g2-disk1/active.json").exists():
        raise RuntimeError("Another disk experiment is active")
    if STATE.exists():
        raise RuntimeError("An unfinished disk4 experiment exists")
    print("PREFLIGHT OK: g2-dc3 /dev/md1 RAID6 [UUUU]; targets vdf, vdg; XFS mounted")


def save_state(info):
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = ROOT / f"active.json.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE)


def rollback_impl():
    print("ROLLBACK: restoring RAID6 members", flush=True)
    for dev in DEVICES:
        status = member_state(dev)
        if status is not None and "faulty" in status:
            run("mdadm", "--manage", ARRAY, "--remove", dev)
            status = member_state(dev)
        if status is None:
            run("mdadm", "--manage", ARRAY, "--re-add", dev)
        elif "in_sync" in status or "spare" in status:
            print(f"{dev}: already attached ({status})", flush=True)
        else:
            raise RuntimeError(f"Unsafe/unexpected state for {dev}: {status}")

    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        degraded = read("degraded")
        sync_action = read("sync_action")
        states = {d: member_state(d) for d in DEVICES}
        if degraded == "0" and sync_action == "idle" and all(
            "in_sync" in (s or "") for s in states.values()
        ):
            print("ROLLBACK OK: RAID6 healthy [UUUU], sync_action=idle", flush=True)
            STATE.unlink(missing_ok=True)
            return
        time.sleep(3)
    raise RuntimeError("RAID not fully recovered within 15 minutes; state retained")


def do_execute(seconds):
    safety_preflight()
    if seconds < 30 or seconds > 300:
        raise RuntimeError("--seconds must be between 30 and 300")
    token = str(time.time_ns())
    unit = f"g2-disk4-rollback-{token}"
    save_state({"id": token, "unit": unit, "array": ARRAY,
                "devices": DEVICES, "seconds": seconds})
    print(f"Registering rollback timer BEFORE faults: {unit}.timer", flush=True)
    try:
        run("systemd-run", f"--unit={unit}", f"--on-active={seconds}s",
            "--timer-property=AccuracySec=1s",
            "--property=Type=oneshot", "--property=TimeoutStartSec=20min", sys.executable,
            INSTALLED_SCRIPT, "--rollback", "--expected-id", token)
        if subprocess.run(("systemctl", "is-active", "--quiet", f"{unit}.timer")).returncode:
            raise RuntimeError(f"Timer {unit}.timer is not active; no fault applied")
    except Exception:
        # Keep state if the timer exists but its verification failed, to avoid
        # starting another experiment before manual inspection.
        raise

    try:
        for dev in DEVICES:
            run("mdadm", "--manage", ARRAY, "--fail", dev)
        print(f"FAULT APPLIED: two disks faulty; rollback armed in {seconds}s", flush=True)
        run("mdadm", "--detail", ARRAY)
    except Exception:
        print("INJECTION FAILED; attempting immediate rollback", file=sys.stderr)
        rollback_impl()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--preflight", action="store_true")
    actions.add_argument("--execute", action="store_true")
    actions.add_argument("--rollback", action="store_true")
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--team-approved", action="store_true")
    parser.add_argument("--expected-id")
    args = parser.parse_args()

    ensure_host()
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.preflight:
            safety_preflight()
        elif args.execute:
            if not args.team_approved:
                raise RuntimeError("--team-approved is required for fault injection")
            do_execute(args.seconds)
        else:
            if not STATE.exists():
                print("ROLLBACK: no active experiment; nothing to do")
                return
            state = json.loads(STATE.read_text())
            if args.expected_id and state["id"] != args.expected_id:
                raise RuntimeError("Rollback ID mismatch: refusing to touch array")
            rollback_impl()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
