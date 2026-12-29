#!/usr/bin/env bash

set -euo pipefail

OLD=/dev/md/g2-chaos-lab
OLD_UUID=3d1f43d3:e7054448:bf27c458:d5d9e36c
NEW=/dev/md/g2-chaos-r10
VG=vg_chaos_lab_20261229
LV=/dev/$VG/lv_data
MOUNT=/mnt/g2-chaos-raid-lab
ROOT=/var/lib/itmo-g2-disk4-raid10-lab

DISKS=(/dev/sdc /dev/sdd /dev/sde /dev/sdf)
SUFFIXES=(c d e f)

test "$(hostname -s)" = g2-dc3
test ! -e "$NEW"
test ! -e "$ROOT"

for name in \
    disk1-rebuild-lab \
    disk4-restore-lab \
    disk4-missing-lab \
    disk4-missing-retest-lab
do
    test ! -e "/var/lib/itmo-g2-$name/active.json"
done

echo "=== VERIFY TEMPORARY RAID5 ==="

mdadm --detail --export "$OLD" |
    grep -Fx "MD_UUID=$OLD_UUID"

MD=$(basename "$(readlink -f "$OLD")")

[[ "$MD" =~ ^md[0-9]+$ ]]
[[ "$MD" != md0 && "$MD" != md1 ]]

test "$(cat "/sys/class/block/$MD/md/degraded")" = 0

test "$(ls -1 "/sys/class/block/$MD/slaves")" \
    = "$(printf '%s\n' sdc sdd sde sdf)"

for i in "${!DISKS[@]}"; do
    disk=${DISKS[$i]}

    test -b "$disk"

    test "$(lsblk -dn -o SERIAL "$disk" | xargs)" \
        = "g2-chaos-raid-${SUFFIXES[$i]}"

    test "$(blockdev --getsize64 "$disk")" = 1073741824
done

test "$(readlink -f "$(findmnt -rn -M "$MOUNT" -o SOURCE)")" \
    = "$(readlink -f "$LV")"

PV=$(pvs --noheadings -o pv_name \
    --select "vg_name=$VG" | xargs)

test "$(readlink -f "$PV")" = "$(readlink -f "$OLD")"

test "$(lvs --noheadings -o lv_name "$VG" | xargs)" \
    = lv_data

echo "=== VERIFY TEST DATA ==="

clickhouse-client --host 127.0.0.1 --port 19000 --query "
SELECT throwIf(
    count() != 200000
    OR uniqExact(id) != 200000
    OR min(id) != 0
    OR max(id) != 199999
    OR countIf(
        value != id * 10
        OR payload != hex(SHA256(toString(id)))
    ) != 0
)
FROM default.chaos_disk4_restore_20261229
"

echo "=== REMOVE TARGET TEST REPLICA ==="

clickhouse-client --host 127.0.0.1 --port 19000 --query \
    "DROP TABLE default.chaos_disk4_restore_20261229 SYNC"

systemctl stop g2-disk4-target-clickhouse.service

echo "=== REMOVE TEMPORARY RAID5 STORAGE ==="

umount "$MOUNT"

lvremove --yes "$LV"
vgremove --yes "$VG"
pvremove --yes "$OLD"

mdadm --stop "$OLD"
udevadm settle

echo "=== VERIFY RELEASED TEST DISKS ==="

for disk in "${DISKS[@]}"; do
    dev=$(basename "$disk")

    test -z "$(ls -A "/sys/class/block/$dev/holders")"
    test -z "$(lsblk -nr -o MOUNTPOINTS "$disk")"
    test "$(lsblk -nr -o NAME "$disk" | wc -l)" = 1

    wipefs -a "$disk"
done

echo "=== CREATE RAID10 ==="

mdadm --create "$NEW" \
    --metadata=1.2 \
    --level=10 \
    --layout=n2 \
    --raid-devices=4 \
    --chunk=512K \
    --bitmap=internal \
    --name=g2-chaos-r10 \
    --run "${DISKS[@]}"

udevadm settle

MD=$(basename "$(readlink -f "$NEW")")

[[ "$MD" =~ ^md[0-9]+$ ]]
[[ "$MD" != md0 && "$MD" != md1 ]]

SYS="/sys/class/block/$MD/md"

echo "=== WAIT FOR RAID10 SYNCHRONIZATION ==="

for i in $(seq 1 60); do
    if test "$(cat "$SYS/sync_action")" = idle &&
       test "$(cat "$SYS/degraded")" = 0; then
        break
    fi

    cat /proc/mdstat
    sleep 5
done

test "$(cat "$SYS/sync_action")" = idle
test "$(cat "$SYS/degraded")" = 0
test "$(cat "$SYS/level")" = raid10

test "$(ls -1 "/sys/class/block/$MD/slaves")" \
    = "$(printf '%s\n' sdc sdd sde sdf)"

UUID=$(mdadm --detail --export "$NEW" |
    sed -n 's/^MD_UUID=//p')

test -n "$UUID"

echo "=== WRITE TEST DATA ==="

dd if=/dev/urandom of="$NEW" \
    bs=1M count=16 oflag=direct conv=fsync

HASH=$(dd if="$NEW" bs=1M count=16 iflag=direct |
    sha256sum | awk '{print $1}')

install -d -m 700 "$ROOT"

printf '%s\n' "$UUID" > "$ROOT/uuid"
printf '%s\n' "$HASH" > "$ROOT/sha256"

echo "=== RAID10 BASELINE ==="
echo "UUID: $UUID"
echo "SHA256: $HASH"

echo "=== RAID10 LAYOUT ==="

for disk in "${DISKS[@]}"; do
    dev=$(basename "$disk")
    echo "$disk SLOT=$(cat "$SYS/dev-$dev/slot")"
done

mdadm --detail "$NEW"
cat /proc/mdstat

echo "RAID10 LAB READY"
