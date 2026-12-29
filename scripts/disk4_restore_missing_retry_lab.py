#!/usr/bin/env python3

import argparse
import fcntl
import json
import os
import socket
import subprocess
import time
import uuid

from importlib.machinery import SourceFileLoader
from importlib.util import spec_from_loader, module_from_spec
from pathlib import Path


loader = SourceFileLoader(
    "restore_lab",
    "/usr/local/sbin/g2-disk4-restore-lab"
)

spec = spec_from_loader(loader.name, loader)
base = module_from_spec(spec)
loader.exec_module(base)

# UUID массива, созданного предыдущим откатом.
base.OLD_UUID = "ae3ae87b:b4e34d4e:9d26e032:cd5926c3"
base.BASELINE = 150000

if Path("/var/lib/itmo-g2-disk4-missing-lab/active.json").exists():
    raise SystemExit("Previous experiment is still active")


base.ROOT = Path("/var/lib/itmo-g2-disk4-missing-retest-lab")
base.ACTIVE = base.ROOT / "active.json"
base.INSTALLED = "/usr/local/sbin/g2-disk4-missing-retest-lab"


def holders(device):
    return {
        path.name
        for path in (
            Path("/sys/class/block")
            / Path(device).name
            / "holders"
        ).iterdir()
    }


def preflight():
    base.require(
        not Path(
            "/var/lib/itmo-g2-disk4-restore-lab/active.json"
        ).exists(),
        "Previous recovery still active"
    )

    base.preflight()

    base.log("TWO-MISSING-DISK PREFLIGHT OK")


def execute():
    preflight()

    new = uuid.uuid4().hex

    state = {
        "id": f"g2-disk4-missing-retest-{time.time_ns()}",
        "phase": "armed",
        "new_uuid": ":".join(
            new[i:i + 8] for i in range(0, 32, 8)
        )
    }

    base.save(state)

    base.run(
        "systemd-run",
        "--unit", state["id"],
        "--on-active=120s",
        "--timer-property=AccuracySec=1s",
        "--property=Restart=no",
        "--property=RestartSec=10s",
        "/usr/bin/python3", base.INSTALLED,
        "--rollback",
        "--expected-id", state["id"]
    )

    base.require(
        base.active(state["id"] + ".timer"),
        "Recovery timer not active"
    )

    base.log(f"RECOVERY TIMER ARMED: {state['id']}")

    base.quiesce()

    base.require(base.raw_read(), "Initial raw read failed")

    state["phase"] = "rebuild_storage"
    base.save(state)

    base.run("mdadm", "--stop", base.ARRAY)
    base.run("udevadm", "settle")

    members = base.disks()

    for suffix in "cdef":
        device = members[suffix]

        base.require(not holders(device), "Disk still attached")

        details = base.output(
            "mdadm", "--examine", "--export", device
        )

        base.require(
            f"MD_UUID={base.OLD_UUID}" in details.splitlines(),
            "Unexpected member UUID"
        )

    base.log(
        f"EXCLUDED MEMBERS: {members['c']} {members['d']}"
    )

    base.log(
        f"AVAILABLE MEMBERS: {members['e']} {members['f']}"
    )

    command = [
        "mdadm", "--assemble",
        "--readonly", "--run",
        base.ARRAY,
        f"--uuid={base.OLD_UUID}",
        members["e"], members["f"]
    ]

    base.log("COMMAND: " + " ".join(command))

    result = subprocess.run(
        command,
        timeout=30,
        stdin=subprocess.DEVNULL
    )

    base.log(f"ASSEMBLY EXIT STATUS: {result.returncode}")

    base.run("cat", "/proc/mdstat")

    for suffix in "cd":
        base.require(
            not holders(members[suffix]),
            "Excluded disk unexpectedly assembled"
        )

    read_ok = base.raw_read()

    base.log(f"READ WITH TWO MISSING DISKS: {read_ok}")

    base.require(
        result.returncode != 0 and not read_ok,
        "Expected RAID5 unavailability not confirmed"
    )

    base.log("TWO MISSING DISKS: RAID5 UNAVAILABLE")
    base.log("WAITING FOR AUTOMATIC RECOVERY")


def stop_partial_array(state):
    members = base.disks()

    expected = {members[x] for x in "cdef"}
    allowed = {base.OLD_UUID, state["new_uuid"]}

    if (
        Path(base.MOUNT).is_mount()
        or Path(base.LV).exists()
        or base.active(base.UNIT)
    ):
        base.array_root(allowed)
        base.quiesce()

    names = set()

    for device in members.values():
        names.update(holders(device))

    for name in sorted(names):

        base.require(
            name.startswith("md")
            and name[2:].isdigit()
            and name not in ("md0", "md1"),
            "Unexpected or protected array"
        )

        root = Path("/sys/block") / name / "md"

        actual = {
            "/dev/" + path.name[4:]
            for path in root.glob("dev-*")
        }

        base.require(
            actual and actual.issubset(expected),
            "Unexpected partial array members"
        )

        for device in actual:
            details = base.output(
                "mdadm", "--examine", "--export", device
            )

            base.require(
                any(
                    f"MD_UUID={value}" in details.splitlines()
                    for value in allowed
                ),
                "Unexpected partial array UUID"
            )

        base.run("mdadm", "--stop", f"/dev/{name}")

    base.run("udevadm", "settle")


def rollback(expected_id):
    base.require(base.ACTIVE.exists(), "No active experiment")

    state = json.loads(base.ACTIVE.read_text())

    base.require(
        state["id"] == expected_id,
        "Unexpected recovery ID"
    )

    if state["phase"] == "rebuild_storage":
        stop_partial_array(state)

    base.rollback(expected_id)


def main():
    parser = argparse.ArgumentParser()

    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preflight", action="store_true")
    modes.add_argument("--execute", action="store_true")
    modes.add_argument("--rollback", action="store_true")

    parser.add_argument("--team-approved", action="store_true")
    parser.add_argument("--expected-id")

    args = parser.parse_args()

    base.require(os.geteuid() == 0, "Root required")

    base.require(
        socket.gethostname().split(".")[0] == "g2-dc3",
        "Unexpected host"
    )

    os.umask(0o077)

    base.ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)

    lock = Path("/run/lock/g2-disk4-missing-retest-lab.lock")

    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)

        if args.preflight:
            preflight()

        elif args.execute:
            base.require(
                args.team_approved,
                "Team approval required"
            )
            execute()

        else:
            base.require(args.expected_id, "Expected ID required")
            rollback(args.expected_id)


if __name__ == "__main__":
    main()
