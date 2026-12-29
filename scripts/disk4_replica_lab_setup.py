#!/usr/bin/env python3

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import time

from pathlib import Path


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def run(*args):
    subprocess.run(args, check=True, timeout=60)


def output(*args):
    return subprocess.check_output(
        args, text=True, timeout=15
    ).strip()


def active(unit):
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", unit]
    ).returncode == 0


def listeners(port):
    return {
        line.split()[3]
        for line in output("ss", "-H", "-ltn").splitlines()
        if line.split()[3].endswith(f":{port}")
    }


parser = argparse.ArgumentParser()
parser.add_argument("--dc", type=int, choices=[1, 3], required=True)
args = parser.parse_args()

dc = args.dc
ip = f"10.22.{dc}.10"

require(os.geteuid() == 0, "Root required")
require(
    socket.gethostname().split(".")[0] == f"g2-dc{dc}",
    "Unexpected host"
)

secret = sys.stdin.readline().strip()

require(
    re.fullmatch(r"[a-f0-9]{64}", secret) is not None,
    "Invalid interserver secret"
)

require(
    not Path("/var/lib/itmo-g2-chaos/active.json").exists(),
    "Another experiment active"
)

require(
    not Path("/var/lib/itmo-g2-disk1-rebuild-lab/active.json").exists(),
    "RAID replacement active"
)

for md in ("md0", "md1"):
    root = Path("/sys/block") / md / "md"

    require(
        (root / "degraded").read_text().strip() == "0",
        f"Production array {md} degraded"
    )

role = "source" if dc == 1 else "target"

unit = f"g2-disk4-{role}-clickhouse"
conf = Path(f"/etc/itmo-g2-disk4-{role}")

require(not conf.exists(), "Config directory already exists")
require(not active(unit), "Test service already active")
require(not listeners(19009), "Interserver port busy")

if dc == 1:
    data = Path("/var/lib/itmo-g2-disk4-source")

    require(not data.exists(), "Source directory already exists")
    require(
        shutil.disk_usage("/").free >= 2 * 1024**3,
        "Insufficient source disk space"
    )

    run(
        "install", "-d", "-o", "root",
        "-g", "clickhouse", "-m", "750", str(data)
    )

else:
    data = Path("/mnt/g2-chaos-raid-lab")

    require(data.is_mount(), "Test filesystem not mounted")

    source = output(
        "findmnt", "-rn", "-M", str(data), "-o", "SOURCE"
    )

    require(
        Path(source).resolve(strict=True)
        == Path(
            "/dev/vg_chaos_lab_20261229/lv_data"
        ).resolve(strict=True),
        "Unexpected logical volume"
    )

    details = output(
        "mdadm", "--detail", "--export",
        "/dev/md/g2-chaos-lab"
    )

    require(
        "MD_UUID=e77d275e:093a1dd2:6eda9d38:21ca83a2"
        in details.splitlines(),
        "Unexpected RAID UUID"
    )

    require(
        active("g2-chaos-lab-clickhouse.service"),
        "Previous test service inactive"
    )

    print("Stopping previous TEST ClickHouse only", flush=True)

    run("systemctl", "stop", "g2-chaos-lab-clickhouse.service")

for port in (19000, 18123, 19009):
    require(not listeners(port), f"Port {port} busy")

run(
    "install", "-d", "-o", "root",
    "-g", "clickhouse", "-m", "750", str(conf)
)

for name in (
    "clickhouse", "tmp", "user_files",
    "format_schemas", "access"
):
    run(
        "install", "-d", "-o", "clickhouse",
        "-g", "clickhouse", "-m", "750",
        str(data / name)
    )

config = f"""<clickhouse>
    <logger>
        <level>warning</level>
        <console>true</console>
    </logger>

    <listen_host>127.0.0.1</listen_host>
    <tcp_port>19000</tcp_port>
    <http_port>18123</http_port>

    <interserver_listen_host>{ip}</interserver_listen_host>
    <interserver_http_host>{ip}</interserver_http_host>
    <interserver_http_port>19009</interserver_http_port>

    <interserver_http_credentials>
        <user>chaos_replication</user>
        <password>{secret}</password>
    </interserver_http_credentials>

    <zookeeper>
        <node>
            <host>127.0.0.1</host>
            <port>2181</port>
        </node>
    </zookeeper>

    <path>{data}/clickhouse/</path>
    <tmp_path>{data}/tmp/</tmp_path>
    <user_files_path>{data}/user_files/</user_files_path>
    <format_schema_path>{data}/format_schemas/</format_schema_path>
    <access_control_path>{data}/access/</access_control_path>

    <users_config>{conf}/users.xml</users_config>
    <default_profile>default</default_profile>
    <default_database>default</default_database>

    <max_server_memory_usage>734003200</max_server_memory_usage>
    <max_thread_pool_size>256</max_thread_pool_size>
    <background_pool_size>8</background_pool_size>
    <background_merges_mutations_concurrency_ratio>4</background_merges_mutations_concurrency_ratio>
    <background_schedule_pool_size>8</background_schedule_pool_size>
    <background_fetches_pool_size>2</background_fetches_pool_size>
    <background_move_pool_size>2</background_move_pool_size>
    <background_common_pool_size>2</background_common_pool_size>
</clickhouse>
"""

users = """<clickhouse>
    <profiles>
        <default>
            <max_memory_usage>268435456</max_memory_usage>
            <max_threads>2</max_threads>
            <async_insert>0</async_insert>
        </default>
    </profiles>
    <users>
        <default>
            <password></password>
            <networks>
                <ip>127.0.0.1</ip>
            </networks>
            <profile>default</profile>
            <quota>default</quota>
        </default>
    </users>
    <quotas>
        <default>
            <interval>
                <duration>3600</duration>
                <queries>0</queries>
                <errors>0</errors>
            </interval>
        </default>
    </quotas>
</clickhouse>
"""

os.umask(0o077)

for filename, content in (
    ("config.xml", config),
    ("users.xml", users)
):
    path = conf / filename
    path.write_text(content)
    run("chown", "root:clickhouse", str(path))
    run("chmod", "640", str(path))

print(f"STARTING TEST REPLICA: {role}", flush=True)

run(
    "systemd-run",
    "--unit", unit,
    "--uid=clickhouse",
    "--gid=clickhouse",
    "--property=Restart=no",
    "--property=MemoryMax=1280M",
    "--property=CPUQuota=100%",
    "--property=LimitNOFILE=65536",
    "--property=ProtectSystem=strict",
    f"--property=ReadWritePaths={data}",
    "--property=PrivateTmp=yes",
    "--property=IPAddressDeny=any",
    "--property=IPAddressAllow=127.0.0.0/8 10.22.1.10/32 10.22.3.10/32",
    "/usr/bin/clickhouse", "server",
    f"--config-file={conf}/config.xml"
)

client = [
    "clickhouse-client",
    "--host", "127.0.0.1",
    "--port", "19000",
    "--user", "default"
]

ready = False

for attempt in range(30):
    try:
        if output(*client, "--query", "SELECT 1") == "1":
            ready = True
            break
    except (subprocess.SubprocessError, OSError):
        pass

    time.sleep(2)

require(ready, "Test replica failed to start")

expected = {
    19000: {"127.0.0.1:19000"},
    18123: {"127.0.0.1:18123"},
    19009: {f"{ip}:19009"}
}

for port, addresses in expected.items():
    if listeners(port) != addresses:
        run("systemctl", "stop", unit)
        raise SystemExit(f"Unexpected listen addresses: {port}")

print("=== STORAGE ===", flush=True)
run(*client, "--query", "SELECT name, path FROM system.disks")

print("=== KEEPER ACCESS ===", flush=True)

run(
    *client, "--query",
    "SELECT count() FROM system.zookeeper WHERE path = '/'"
)

print("=== PORTS ===", flush=True)

for port in expected:
    print(port, listeners(port))

print(f"TEST REPLICA READY: {role}", flush=True)
