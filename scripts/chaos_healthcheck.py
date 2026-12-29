import datetime
import json
from pathlib import Path
import re
import socket
import subprocess

TOPOLOGY = {
    "g2-dc1": [("ch1r1", 9000, "md0", "raid10"), ("ch3r2", 9001, "md1", "raid6")],
    "g2-dc2": [("ch1r2", 9000, "md0", "raid10"), ("ch2r1", 9001, "md1", "raid5")],
    "g2-dc3": [("ch2r2", 9000, "md0", "raid5"), ("ch3r1", 9001, "md1", "raid6")],
}


def command(argv, timeout=15):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return {
            "ok": result.returncode == 0,
            "stdout": result.stdout.strip(),
            "error": result.stderr.strip(),
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "stdout": "", "error": str(exc)}


def query(port, sql):
    response = command(["clickhouse-client", "--port", str(port),
                        "--query", sql + " FORMAT JSONEachRow"])
    if not response["ok"]:
        return {"ok": False, "rows": [], "error": response["error"]}
    try:
        rows = [json.loads(line) for line in response["stdout"].splitlines() if line]
        return {"ok": True, "rows": rows, "error": ""}
    except json.JSONDecodeError as exc:
        return {"ok": False, "rows": [], "error": str(exc)}


def raid_state(mdstat, device, raid_level):
    expression = rf"(?ms)^{re.escape(device)}\s*:\s*active\s+{raid_level}\b.*?\[(\d+)/(\d+)\]\s*\[([U_]+)\]"
    match = re.search(expression, mdstat)
    if match is None:
        return {"healthy": False, "detail": "Array missing or degraded"}
    current, total, members = match.groups()
    return {"healthy": current == total and "_" not in members,
            "detail": f"[{current}/{total}] [{members}]"}


def main():
    hostname = socket.gethostname().split(".")[0]
    snapshot = {
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "host": hostname,
        "read_only": True,
        "keeper": command(["systemctl", "is-active", "clickhouse-keeper"]),
        "mdstat": (Path("/proc/mdstat").read_text()
                   if Path("/proc/mdstat").exists() else ""),
        "instances": {},
    }

    if hostname not in TOPOLOGY:
        snapshot["error"] = "Unexpected host: run on a g2-dc VM"
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 1

    for name, port, md_device, raid_level in TOPOLOGY[hostname]:
        mount = f"/data/{name}"
        unit = command(["systemctl", "is-active", f"clickhouse-server@{name}"])
        mounted = command(["findmnt", "-n", "-T", mount, "-o", "TARGET,FSTYPE"])
        mount_ok = mounted["ok"] and mounted["stdout"].split() == [mount, "xfs"]
        disks = query(port, "SELECT name, path FROM system.disks")
        replicas = query(port, "SELECT database, table, is_readonly, absolute_delay, queue_size FROM system.replicas")
        snapshot["instances"][name] = {
            "port": port,
            "service_active": unit["ok"] and unit["stdout"] == "active",
            "mount_ok": mount_ok,
            "mount_observed": mounted["stdout"],
            "raid": raid_state(snapshot["mdstat"], md_device, raid_level),
            "disks": disks,
            "replicas": replicas,
        }

    snapshot["baseline_ok"] = (
        snapshot["keeper"]["ok"] and snapshot["keeper"]["stdout"] == "active"
        and all(
            data["service_active"] and data["mount_ok"] and data["raid"]["healthy"]
            and data["disks"]["ok"]
            and bool(data["disks"]["rows"])
            and all(item["path"].startswith(f"/data/{name}/") for item in data["disks"]["rows"])
            and data["replicas"]["ok"] and bool(data["replicas"]["rows"])
            and all(
                row["is_readonly"] == 0
                and row["queue_size"] == 0
                and row["absolute_delay"] == 0
                for row in data["replicas"]["rows"]
            )
            for name, data in snapshot["instances"].items()
        )
    )
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    return 0 if snapshot["baseline_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
