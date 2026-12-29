#!/usr/bin/env python3

import argparse
import fcntl
import json
import os
import socket
import stat
import subprocess
import time

from datetime import datetime, timezone
from pathlib import Path


ARRAY = "/dev/md/g2-chaos-lab"
UUID = "e77d275e:093a1dd2:6eda9d38:21ca83a2"
MOUNT = "/mnt/g2-chaos-raid-lab"

ROOT = Path("/var/lib/itmo-g2-disk1-rebuild-lab")
ACTIVE = ROOT / "active.json"
LOCK = Path("/run/lock/g2-disk1-rebuild-lab.lock")
INSTALLED = "/usr/local/sbin/g2-disk1-rebuild-lab"

PROFILES = {
    "slow": {
        "before": "abcd",
        "old": "a",
        "new": "e",
        "minimum": 1000,
        "maximum": 5000
    },
    "fast": {
        "before": "bcde",
        "old": "b",
        "new": "f",
        "minimum": 5000,
        "maximum": 50000
    }
}


def log(message):
    timestamp = datetime.now(timezone.utc).isoformat()
    print(f"{timestamp} {message}", flush=True)


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def read_command(*args):
    return subprocess.check_output(
        args, text=True, timeout=15
    ).strip()


def run(*args):
    log("COMMAND: " + " ".join(args))
    subprocess.run(args, check=True, timeout=30)


def sysfs():
    require(os.geteuid() == 0, "Root required")
    require(
        socket.gethostname().split(".")[0] == "g2-dc3",
        "Unexpected host"
    )

    name = Path(ARRAY).resolve(strict=True).name

    require(name not in ("md0", "md1"), "Protected array")

    details = read_command("mdadm", "--detail", "--export", ARRAY)

    require(
        f"MD_UUID={UUID}" in details.splitlines(),
        "Unexpected array UUID"
    )

    root = Path("/sys/block") / name / "md"

    require(
        (root / "level").read_text().strip() == "raid5",
        "Unexpected RAID level"
    )

    require(
        (root / "raid_disks").read_text().strip() == "4",
        "Unexpected member count"
    )

    return root


def devices():
    result = {}

    for suffix in "abcdef":
        link = Path(
            "/dev/disk/by-id/"
            "scsi-0QEMU_QEMU_HARDDISK_g2-chaos-raid-"
            + suffix
        )

        device = link.resolve(strict=True)

        require(stat.S_ISBLK(device.stat().st_mode),
                "Not a block device")

        serial = read_command(
            "lsblk", "-dn", "-o", "SERIAL", str(device)
        )

        require(
            serial == f"g2-chaos-raid-{suffix}",
            "Unexpected disk serial"
        )

        require(
            read_command(
                "blockdev", "--getsize64", str(device)
            ) == "1073741824",
            "Unexpected disk size"
        )

        result[suffix] = str(device)

    require(len(set(result.values())) == 6,
            "Duplicate block devices")

    return result


def members(root):
    return {
        "/dev/" + path.name[4:]:
        (path / "state").read_text().strip().split(",")
        for path in root.glob("dev-*")
    }


def healthy(root, expected):
    current = members(root)

    return (
        set(current) == expected
        and all("in_sync" in state for state in current.values())
        and (root / "degraded").read_text().strip() == "0"
        and (root / "sync_action").read_text().strip() == "idle"
    )


def check_unused(device):
    name = Path(device).name

    require(
        not read_command("wipefs", "-n", device),
        f"Disk has filesystem or RAID signatures: {device}"
    )

    require(
        not list(
            (Path("/sys/class/block") / name / "holders").iterdir()
        ),
        f"Disk has holders: {device}"
    )

    require(
        not read_command("lsblk", "-nr", "-o", "MOUNTPOINTS", device),
        f"Disk is mounted: {device}"
    )

    require(
        len(read_command(
            "lsblk", "-nr", "-o", "NAME", device
        ).splitlines()) == 1,
        f"Disk has child devices: {device}"
    )


def preflight(profile):
    root = sysfs()
    disks = devices()
    config = PROFILES[profile]

    require(not ACTIVE.exists(), "Experiment already active")

    for path in (
        "/var/lib/itmo-g2-chaos/active.json",
        "/var/lib/itmo-g2-disk1/active.json",
        "/var/lib/itmo-g2-disk4/active.json"
    ):
        require(not Path(path).exists(), "Another active fault")

    for md in ("md0", "md1"):
        base = Path("/sys/block") / md / "md"

        require(
            (base / "degraded").read_text().strip() == "0"
            and (base / "sync_action").read_text().strip() == "idle",
            f"Production array {md} is not healthy"
        )

    require(
        read_command("findmnt", "-rn", "-M", MOUNT, "-o", "FSTYPE")
        == "xfs",
        "Unexpected test filesystem"
    )

    source = read_command(
        "findmnt", "-rn", "-M", MOUNT, "-o", "SOURCE"
    )

    require(
        Path(source).resolve(strict=True) ==
        Path("/dev/vg_chaos_lab_20261229/lv_data").resolve(strict=True),
        "Unexpected logical volume"
    )

    expected = {disks[x] for x in config["before"]}

    require(healthy(root, expected), "Unexpected RAID members")
    check_unused(disks[config["new"]])

    for field in ("sync_speed_min", "sync_speed_max"):
        require(
            "(system)" in (root / field).read_text(),
            "Unexpected local speed limits"
        )

    require(
        read_command(
            "systemctl", "is-active",
            "g2-chaos-lab-clickhouse.service"
        ) == "active",
        "Test ClickHouse inactive"
    )

    log(f"PREFLIGHT OK: profile={profile}")
    log(f"ARRAY: {ARRAY}, UUID={UUID}")
    log(f"MEMBERS: {sorted(expected)}")
    log(f"OLD: {disks[config['old']]}")
    log(f"NEW: {disks[config['new']]}")
    log(
        f"SPEED MIN/MAX: "
        f"{config['minimum']}/{config['maximum']} KiB/s"
    )

    return root, disks, config


def execute(profile):
    root, disks, config = preflight(profile)

    experiment_id = f"g2-disk1-rebuild-{profile}-{time.time_ns()}"

    state = {
        "id": experiment_id,
        "profile": profile,
        "uuid": UUID
    }

    temporary = ROOT / "active.json.tmp"
    temporary.write_text(json.dumps(state))
    temporary.replace(ACTIVE)

    log(f"ARM RECOVERY: {experiment_id}.timer")

    run(
        "systemd-run",
        "--unit", experiment_id,
        "--on-active=20s",
        "--timer-property=AccuracySec=1s",
        "--property=Restart=on-failure",
        "--property=RestartSec=5s",
        "/usr/bin/python3", INSTALLED,
        "--rollback",
        "--expected-id", experiment_id
    )

    run(
        "systemctl", "is-active", "--quiet",
        experiment_id + ".timer"
    )

    log("RECOVERY TIMER ARMED")

    (root / "sync_speed_max").write_text(
        str(config["maximum"]) + "\n"
    )

    (root / "sync_speed_min").write_text(
        str(config["minimum"]) + "\n"
    )

    old = disks[config["old"]]

    run("mdadm", "--manage", ARRAY, "--fail", old)
    log("FAULT APPLIED")

    run("mdadm", "--manage", ARRAY, "--remove", old)
    log(f"OLD DISK REMOVED: {old}")

    require(
        (root / "degraded").read_text().strip() == "1",
        "Unexpected degraded count"
    )

    log("WAITING FOR AUTOMATIC REPLACEMENT")


def rollback(expected_id):
    if not ACTIVE.exists():
        log("NO ACTIVE EXPERIMENT")
        return

    state = json.loads(ACTIVE.read_text())

    require(state["id"] == expected_id, "Experiment ID mismatch")
    require(state["uuid"] == UUID, "State UUID mismatch")

    root = sysfs()
    disks = devices()
    config = PROFILES[state["profile"]]

    old = disks[config["old"]]
    new = disks[config["new"]]

    before = {disks[x] for x in config["before"]}
    common = before - {old}
    after = common | {new}

    current = members(root)

    if healthy(root, before):
        log("Fault was not applied; restoring settings only")

    else:
        require(
            common.issubset(current)
            and all("in_sync" in current[x] for x in common),
            "Unexpected surviving members"
        )

        require(
            set(current).issubset(before | after),
            "Unknown array members"
        )

        if old in current:
            require(
                "faulty" in current[old] and new not in current,
                "Unexpected old disk state"
            )

            run("mdadm", "--manage", ARRAY, "--remove", old)

        current = members(root)

        if new not in current:
            require(set(current) == common,
                    "Unexpected degraded array membership")

            require(
                (root / "degraded").read_text().strip() == "1",
                "Unexpected degraded count"
            )

            check_unused(new)

            log(f"ADD NEW DISK: {new}")

            run("mdadm", "--manage", ARRAY, "--add", new)

            log("NEW DISK ADDED")
        else:
            log("Replacement already added; continuing recovery")

        deadline = time.monotonic() + 600

        while not healthy(root, after):
            require(
                time.monotonic() < deadline,
                "Recovery timeout; state retained"
            )

            require(
                set(members(root)) == after,
                "Unexpected recovery members"
            )

            log(
                "REBUILD "
                + " action=" + (root / "sync_action").read_text().strip()
                + " completed=" + (root / "sync_completed").read_text().strip()
                + " speed=" + (root / "sync_speed").read_text().strip()
            )

            time.sleep(2)

        log("REBUILD COMPLETE: RAID HEALTHY [UUUU]")

    (root / "sync_speed_min").write_text("system\n")
    (root / "sync_speed_max").write_text("system\n")

    log("SYSTEM SPEED SETTINGS RESTORED")

    ACTIVE.unlink()

    log(f"ROLLBACK OK: {expected_id}")


def main():
    parser = argparse.ArgumentParser()

    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preflight", action="store_true")
    modes.add_argument("--execute", action="store_true")
    modes.add_argument("--rollback", action="store_true")

    parser.add_argument("--profile", choices=["slow", "fast"])
    parser.add_argument("--team-approved", action="store_true")
    parser.add_argument("--expected-id")

    args = parser.parse_args()

    require(os.geteuid() == 0, "Root required")

    if args.rollback:
        require(args.expected_id, "Expected experiment ID required")
    else:
        require(args.profile, "Profile required")

    if args.execute:
        require(args.team_approved, "Team approval required")

    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)

    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        if args.preflight:
            preflight(args.profile)
        elif args.execute:
            execute(args.profile)
        else:
            rollback(args.expected_id)


if __name__ == "__main__":
    main()
