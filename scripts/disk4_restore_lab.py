#!/usr/bin/env python3

import argparse
import fcntl
import json
import os
import socket
import stat
import subprocess
import time
import uuid

from datetime import datetime, timezone
from pathlib import Path


ARRAY = "/dev/md/g2-chaos-lab"
OLD_UUID = "e77d275e:093a1dd2:6eda9d38:21ca83a2"
BASELINE = 100000

MOUNT = "/mnt/g2-chaos-raid-lab"
VG = "vg_chaos_lab_20261229"
LV = f"/dev/{VG}/lv_data"

UNIT = "g2-disk4-target-clickhouse"
CONF = "/etc/itmo-g2-disk4-target/config.xml"

TABLE = "default.chaos_disk4_restore_20261229"
ZK = "/clickhouse/chaos/disk4-restore-20261229/shard1"

ROOT = Path("/var/lib/itmo-g2-disk4-restore-lab")
ACTIVE = ROOT / "active.json"

INSTALLED = "/usr/local/sbin/g2-disk4-restore-lab"

CLIENT = [
    "clickhouse-client",
    "--host", "127.0.0.1",
    "--port", "19000",
    "--user", "default"
]


def log(message):
    print(
        datetime.now(timezone.utc).isoformat(),
        message,
        flush=True
    )


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def run(*args, timeout=60):
    log("COMMAND: " + " ".join(args))
    subprocess.run(
        args, check=True, timeout=timeout,
        stdin=subprocess.DEVNULL
    )


def output(*args, timeout=15):
    return subprocess.check_output(
        args, text=True, timeout=timeout
    ).strip()


def sql(query, timeout=90):
    return output(*CLIENT, "--query", query, timeout=timeout)


def active(unit):
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", unit]
    ).returncode == 0


def save(state):
    temporary = ROOT / "active.tmp"
    temporary.write_text(json.dumps(state))
    temporary.replace(ACTIVE)


def disks():
    result = {}

    for suffix in "abcdef":
        path = Path(
            "/dev/disk/by-id/"
            "scsi-0QEMU_QEMU_HARDDISK_g2-chaos-raid-"
            + suffix
        ).resolve(strict=True)

        require(stat.S_ISBLK(path.stat().st_mode),
                "Not a block device")

        require(
            output("lsblk", "-dn", "-o", "SERIAL", str(path))
            == f"g2-chaos-raid-{suffix}",
            "Unexpected serial"
        )

        require(
            output("blockdev", "--getsize64", str(path))
            == "1073741824",
            "Unexpected disk size"
        )

        result[suffix] = str(path)

    require(len(set(result.values())) == 6,
            "Duplicate disk paths")

    return result


def array_root(allowed_uuids):
    name = Path(ARRAY).resolve(strict=True).name

    require(name not in ("md0", "md1"),
            "Protected production array")

    details = output("mdadm", "--detail", "--export", ARRAY)

    observed = next(
        line.split("=", 1)[1]
        for line in details.splitlines()
        if line.startswith("MD_UUID=")
    )

    require(observed in allowed_uuids, "Unknown array UUID")

    root = Path("/sys/block") / name / "md"

    require((root / "level").read_text().strip() == "raid5",
            "Unexpected RAID level")

    require((root / "raid_disks").read_text().strip() == "4",
            "Unexpected number of RAID devices")

    expected = {disks()[suffix] for suffix in "cdef"}

    actual = {
        "/dev/" + path.name[4:]
        for path in root.glob("dev-*")
    }

    require(actual.issubset(expected),
            "Unexpected array members")

    return root


def healthy(root):
    return (
        (root / "degraded").read_text().strip() == "0"
        and (root / "sync_action").read_text().strip() == "idle"
        and len(list(root.glob("dev-*"))) == 4
    )


def verify_mount():
    require(Path(MOUNT).is_mount(), "Test mount missing")

    source = output(
        "findmnt", "-rn", "-M", MOUNT, "-o", "SOURCE"
    )

    require(
        Path(source).resolve(strict=True)
        == Path(LV).resolve(strict=True),
        "Unexpected mounted device"
    )


def verify_vg():
    pvs = output(
        "pvs", "--noheadings", "-o", "pv_name",
        "--select", f"vg_name={VG}"
    ).splitlines()

    require(len(pvs) == 1, "Unexpected PV count")

    require(
        Path(pvs[0].strip()).resolve(strict=True)
        == Path(ARRAY).resolve(strict=True),
        "Volume group is not on test array"
    )


def source_reachable():
    with socket.create_connection(
        ("10.22.1.10", 19009), timeout=3
    ):
        pass


def preflight():
    require(not ACTIVE.exists(), "Experiment already active")

    for path in (
        "/var/lib/itmo-g2-chaos/active.json",
        "/var/lib/itmo-g2-disk1-rebuild-lab/active.json"
    ):
        require(not Path(path).exists(), "Another active fault")

    for md in ("md0", "md1"):
        root = Path("/sys/block") / md / "md"

        require(
            (root / "degraded").read_text().strip() == "0",
            f"Production array {md} degraded"
        )

    root = array_root({OLD_UUID})
    require(healthy(root), "Test array not healthy")

    verify_mount()
    verify_vg()

    require(active(UNIT), "Test ClickHouse inactive")
    require(Path(CONF).is_file(), "Test configuration missing")

    require(
        sql("SELECT path FROM system.disks WHERE name='default'")
        == MOUNT + "/clickhouse/",
        "Unexpected ClickHouse data path"
    )

    require(
        sql(f"SELECT count() FROM {TABLE}") == str(BASELINE),
        "Unexpected baseline count"
    )

    replica = sql(f"""
        SELECT
            replica_name,
            zookeeper_path,
            is_readonly,
            total_replicas,
            active_replicas,
            queue_size
        FROM system.replicas
        WHERE database = 'default'
          AND table = 'chaos_disk4_restore_20261229'
    """)

    require(
        replica == f"disk4_lab_dc3\t{ZK}\t0\t2\t2\t0",
        "Unexpected replica state"
    )

    source_reachable()

    log("PREFLIGHT OK")
    log(f"ARRAY: {ARRAY}")
    log(f"MEMBERS: {disks()}")
    log(f"Baseline: {BASELINE} replicated records")


def quiesce():
    if active(UNIT):
        run("systemctl", "stop", UNIT)

    if Path(MOUNT).is_mount():
        verify_mount()
        run("umount", MOUNT)

    if Path(LV).exists():
        verify_vg()
        run("vgchange", "-an", VG)

    require(not Path(MOUNT).is_mount(),
            "Test filesystem still mounted")

    log("TEST STORAGE QUIESCED")


def raw_read():
    try:
        result = subprocess.run(
            [
                "dd", f"if={ARRAY}", "of=/dev/null",
                "bs=1M", "count=16",
                "iflag=direct,fullblock"
            ],
            timeout=15
        )

        log(f"RAW READ EXIT STATUS: {result.returncode}")

        return result.returncode == 0

    except subprocess.TimeoutExpired:
        log("RAW READ TIMEOUT")
        return False


def execute():
    preflight()

    new = uuid.uuid4().hex
    new_uuid = ":".join(
        new[i:i + 8] for i in range(0, 32, 8)
    )

    experiment_id = f"g2-disk4-restore-{time.time_ns()}"

    state = {
        "id": experiment_id,
        "phase": "armed",
        "new_uuid": new_uuid
    }

    save(state)

    run(
        "systemd-run",
        "--unit", experiment_id,
        "--on-active=120s",
        "--timer-property=AccuracySec=1s",
        "--property=Restart=on-failure",
        "--property=RestartSec=10s",
        "/usr/bin/python3", INSTALLED,
        "--rollback",
        "--expected-id", experiment_id
    )

    require(active(experiment_id + ".timer"),
            "Recovery timer not active")

    log(f"RECOVERY TIMER ARMED: {experiment_id}")

    quiesce()

    require(raw_read(), "Baseline RAID read failed")

    state["phase"] = "rebuild_storage"
    save(state)

    members = disks()

    run("mdadm", "--manage", ARRAY, "--fail", members["c"])

    log("FIRST DISK FAILED")

    require(raw_read(), "Read failed after first disk")

    run("mdadm", "--manage", ARRAY, "--fail", members["d"])

    log("SECOND DISK FAILED")

    run("cat", "/proc/mdstat")

    read_ok = raw_read()

    log(f"READ AFTER TWO FAILURES: {read_ok}")
    log("WAITING FOR AUTOMATIC RECONSTRUCTION")


def recreate_storage(state):
    source_reachable()

    allowed = {OLD_UUID, state["new_uuid"]}

    if Path(ARRAY).exists():
        array_root(allowed)

        quiesce()

        run("mdadm", "--stop", ARRAY)

    require(not Path(MOUNT).is_mount(), "Test mount still active")
    require(not active(UNIT), "Test server still active")

    run("udevadm", "settle")

    members = disks()

    # Все шесть дисков относятся исключительно
    # к временной лаборатории.
    for device in members.values():
        name = Path(device).name

        require(
            not list(
                (Path("/sys/class/block") / name / "holders").iterdir()
            ),
            f"Disk has holders: {device}"
        )

        require(
            not output("lsblk", "-nr", "-o", "MOUNTPOINTS", device),
            f"Disk mounted: {device}"
        )

        require(
            len(output(
                "lsblk", "-nr", "-o", "NAME", device
            ).splitlines()) == 1,
            f"Disk has child devices: {device}"
        )

    for device in members.values():
        run("wipefs", "-a", device)

    log("CREATING NEW RAID5")

    run(
        "mdadm", "--create", ARRAY,
        "--level=5",
        "--raid-devices=4",
        "--metadata=1.2",
        "--chunk=512K",
        "--bitmap=internal",
        f"--uuid={state['new_uuid']}",
        "--name=g2-chaos-lab",
        "--run",
        *[members[x] for x in "cdef"]
    )

    run("udevadm", "settle")

    root = array_root({state["new_uuid"]})

    deadline = time.monotonic() + 300

    while not healthy(root):
        require(time.monotonic() < deadline,
                "New RAID synchronization timeout")

        log(
            "NEW RAID SYNC: "
            + (root / "sync_completed").read_text().strip()
        )

        time.sleep(2)

    log("NEW RAID HEALTHY")

    array_root({state["new_uuid"]})

    run("wipefs", "-a", ARRAY)
    run("pvcreate", "--yes", ARRAY)
    run("vgcreate", VG, ARRAY)
    run("lvcreate", "--yes", "--wipesignatures", "y", "-L", "1536M", "-n", "lv_data", VG)

    verify_vg()

    run("mkfs.xfs", "-f", LV)
    run("mount", "-t", "xfs", LV, MOUNT)

    verify_mount()

    for name in (
        "clickhouse", "tmp", "user_files",
        "format_schemas", "access"
    ):
        run(
            "install", "-d",
            "-o", "clickhouse",
            "-g", "clickhouse",
            "-m", "750",
            f"{MOUNT}/{name}"
        )

    state["phase"] = "restore_replica"
    save(state)

    log("NEW STORAGE READY")


def start_target():
    verify_mount()
    verify_vg()

    if not active(UNIT):
        subprocess.run(
            ["systemctl", "reset-failed", UNIT],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

        run(
            "systemd-run",
            "--unit", UNIT,
            "--uid=clickhouse",
            "--gid=clickhouse",
            "--property=Restart=no",
            "--property=MemoryMax=1280M",
            "--property=CPUQuota=100%",
            "--property=LimitNOFILE=65536",
            "--property=ProtectSystem=strict",
            f"--property=ReadWritePaths={MOUNT}",
            "--property=PrivateTmp=yes",
            "--property=IPAddressDeny=any",
            "--property=IPAddressAllow=127.0.0.0/8 10.22.1.10/32 10.22.3.10/32",
            "/usr/bin/clickhouse", "server",
            f"--config-file={CONF}"
        )

    for attempt in range(30):
        try:
            if sql("SELECT 1", timeout=3) == "1":
                require(
                    sql(
                        "SELECT path FROM system.disks "
                        "WHERE name='default'"
                    ) == MOUNT + "/clickhouse/",
                    "Unexpected ClickHouse data path"
                )

                log("TARGET CLICKHOUSE READY")
                return

        except subprocess.SubprocessError:
            pass

        time.sleep(2)

    raise SystemExit("Target ClickHouse startup timeout")


def restore_replica(state):
    array_root({state["new_uuid"]})
    start_target()

    names = set(sql(f"""
        SELECT name
        FROM system.zookeeper
        WHERE path = '{ZK}/replicas'
    """).splitlines())

    require("disk4_lab_dc1" in names,
            "Source replica metadata missing")

    require(
        names.issubset({"disk4_lab_dc1", "disk4_lab_dc3"}),
        "Unexpected replica metadata"
    )

    if sql(f"EXISTS TABLE {TABLE}") == "0":

        if "disk4_lab_dc3" in names:
            log("Removing inactive target replica metadata")

            sql(
                f"SYSTEM DROP REPLICA 'disk4_lab_dc3' "
                f"FROM ZKPATH '{ZK}'"
            )

        log("CREATING REPLICA ON NEW STORAGE")

        sql(f"""
            CREATE TABLE {TABLE}
            (
                id UInt64,
                value UInt64,
                payload String
            )
            ENGINE = ReplicatedMergeTree(
                '{ZK}', 'disk4_lab_dc3'
            )
            ORDER BY id
        """)

    log("SYNC REPLICA START")

    sql(f"SYSTEM SYNC REPLICA {TABLE}", timeout=120)

    log("SYNC REPLICA COMPLETE")

    result = sql(f"""
        SELECT
            count(),
            uniqExact(id),
            min(id),
            max(id),
            countIf(
                value != id * 10
                OR payload != hex(SHA256(toString(id)))
            )
        FROM {TABLE}
    """)

    log("DATA CHECK: " + result)

    count, unique, minimum, maximum, invalid = map(
        int, result.split()
    )

    require(
        count >= BASELINE
        and count == unique
        and minimum == 0
        and maximum == count - 1
        and invalid == 0,
        "Recovered data verification failed"
    )

    log("DATA CHECK OK")


def rollback(expected_id):
    require(ACTIVE.exists(), "No active experiment")

    state = json.loads(ACTIVE.read_text())

    require(state["id"] == expected_id,
            "Unexpected experiment ID")

    if state["phase"] == "armed":
        root = array_root({OLD_UUID})

        require(healthy(root), "Original array not healthy")

        if not Path(MOUNT).is_mount():
            run("vgchange", "-ay", VG)
            verify_vg()
            run("mount", "-t", "xfs", LV, MOUNT)

        start_target()

    else:
        if state["phase"] == "rebuild_storage":
            recreate_storage(state)

        require(state["phase"] == "restore_replica",
                "Unexpected recovery phase")

        restore_replica(state)

    ACTIVE.unlink()

    log(f"ROLLBACK OK: {expected_id}")


def main():
    parser = argparse.ArgumentParser()

    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--preflight", action="store_true")
    modes.add_argument("--execute", action="store_true")
    modes.add_argument("--rollback", action="store_true")

    parser.add_argument("--team-approved", action="store_true")
    parser.add_argument("--expected-id")

    args = parser.parse_args()

    require(os.geteuid() == 0, "Root required")
    require(
        socket.gethostname().split(".")[0] == "g2-dc3",
        "Unexpected host"
    )

    os.umask(0o077)
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)

    lock_path = Path("/run/lock/g2-disk4-restore-lab.lock")

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        if args.preflight:
            preflight()

        elif args.execute:
            require(args.team_approved, "Team approval required")
            execute()

        else:
            require(args.expected_id, "Expected ID required")
            rollback(args.expected_id)


if __name__ == "__main__":
    main()
