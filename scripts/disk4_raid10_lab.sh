#!/usr/bin/env bash

set -euo pipefail
shopt -s nullglob

ARRAY=/dev/md/g2-chaos-r10
ROOT=/var/lib/itmo-g2-disk4-raid10-lab
STATE=$ROOT/active
INSTALLED=/usr/local/sbin/g2-disk4-raid10-lab

DISKS=(/dev/sdc /dev/sdd /dev/sde /dev/sdf)
SUFFIXES=(c d e f)

log() {
    printf '%s %s\n' "$(date -u +%FT%T.%NZ)" "$*"
}

test "$(id -u)" = 0
test "$(hostname -s)" = g2-dc3

UUID=$(cat "$ROOT/uuid")
EXPECTED_HASH=$(cat "$ROOT/sha256")

test "$UUID" = 67916b6e:e4d4644b:606da1f3:72b8e19e

[[ "$EXPECTED_HASH" =~ ^[0-9a-f]{64}$ ]]

exec 9>/run/lock/g2-disk4-raid10-lab.lock
flock -w 120 9

verify_disks() {
    for i in "${!DISKS[@]}"; do
        disk=${DISKS[$i]}

        test -b "$disk"

        test "$(lsblk -dn -o SERIAL "$disk" | xargs)" \
            = "g2-chaos-raid-${SUFFIXES[$i]}"

        test "$(blockdev --getsize64 "$disk")" = 1073741824

        mdadm --examine --export "$disk" |
            grep -Fxq "MD_UUID=$UUID"
    done
}

read_hash() {
    timeout 20s dd if="$ARRAY" \
        bs=1M count=16 iflag=direct |
        sha256sum | awk '{print $1}'
}

verify_array() {
    test -b "$ARRAY"

    mdadm --detail --export "$ARRAY" |
        grep -Fxq "MD_UUID=$UUID"

    MD=$(basename "$(readlink -f "$ARRAY")")

    [[ "$MD" =~ ^md[0-9]+$ ]]
    [[ "$MD" != md0 && "$MD" != md1 ]]

    SYS="/sys/class/block/$MD/md"

    test "$(cat "$SYS/level")" = raid10
    test -z "$(lsblk -nr -o MOUNTPOINTS "$ARRAY")"
    test -z "$(ls -A "/sys/class/block/$MD/holders")"
}

preflight() {
    test ! -e "$STATE"

    verify_disks
    verify_array

    test "$(cat "$SYS/degraded")" = 0
    test "$(cat "$SYS/sync_action")" = idle

    for i in "${!DISKS[@]}"; do
        dev=$(basename "${DISKS[$i]}")
        test "$(cat "$SYS/dev-$dev/slot")" = "$i"
    done

    test "$(read_hash)" = "$EXPECTED_HASH"

    log "PREFLIGHT OK"
    log "UUID: $UUID"
    log "BASELINE SHA256: $EXPECTED_HASH"
}

stop_lab_array() {
    local disk holder md
    local -a nodes=()
    local -a unique=()

    verify_disks

    for disk in "${DISKS[@]}"; do
        for holder in "/sys/class/block/${disk##*/}/holders/"*; do
            nodes+=("${holder##*/}")
        done
    done

    if ((${#nodes[@]} == 0)); then
        test ! -b "$ARRAY"
        return
    fi

    mapfile -t unique < <(
        printf '%s\n' "${nodes[@]}" | sort -u
    )

    test "${#unique[@]}" = 1

    md=${unique[0]}

    [[ "$md" =~ ^md[0-9]+$ ]]
    [[ "$md" != md0 && "$md" != md1 ]]

    for holder in "/sys/class/block/$md/slaves/"*; do
        case "${holder##*/}" in
            sdc|sdd|sde|sdf) ;;
            *) exit 1 ;;
        esac
    done

    test -z "$(ls -A "/sys/class/block/$md/holders")"
    test -z "$(lsblk -nr -o MOUNTPOINTS "/dev/$md")"

    log "STOP TEST ARRAY: /dev/$md"

    mdadm --stop "/dev/$md"
    udevadm settle

    for disk in "${DISKS[@]}"; do
        test -z "$(ls -A "/sys/class/block/${disk##*/}/holders")"
    done
}

execute() {
    local profile=$1
    local id status hash
    local -a available

    case "$profile" in
        survive)
            available=(/dev/sdc /dev/sde)
            ;;
        fail)
            available=(/dev/sdc /dev/sdd)
            ;;
        *)
            exit 1
            ;;
    esac

    preflight

    id="g2-disk4-raid10-$(date +%s%N)"

    printf '%s\n' "$id" > "$STATE"

    if ! systemd-run \
        --unit "$id" \
        --on-active=60s \
        --timer-property=AccuracySec=1s \
        --property=Restart=no \
        "$INSTALLED" --rollback "$id"; then

        rm -f -- "$STATE"
        exit 1
    fi

    if ! systemctl is-active --quiet "$id.timer"; then
        log "RECOVERY TIMER NOT ACTIVE; no fault applied"
        exit 1
    fi

    log "RECOVERY TIMER ARMED: $id"
    log "BEGIN PROFILE: $profile"

    stop_lab_array

    log "AVAILABLE MEMBERS: ${available[*]}"

    status=0

    timeout 25s mdadm --assemble \
        --readonly \
        --run "$ARRAY" \
        --uuid="$UUID" \
        "${available[@]}" || status=$?

    log "ASSEMBLY EXIT STATUS: $status"

    udevadm settle
    cat /proc/mdstat

    if [[ "$profile" = survive ]]; then

        test "$status" = 0

        verify_array

        test "$(cat "$SYS/degraded")" = 2

        hash=$(read_hash)

        log "DEGRADED SHA256: $hash"

        test "$hash" = "$EXPECTED_HASH"

        log "RAID10 SURVIVED: DATA CHECK OK"

    else

        test "$status" != 0
        test "$status" != 124

        if hash=$(read_hash); then
            log "UNEXPECTED READ SUCCESS: $hash"
            exit 1
        fi

        log "RAID10 UNAVAILABLE: EXPECTED FAILURE"

    fi

    log "WAITING FOR AUTOMATIC RECOVERY"
}

rollback() {
    local expected_id=$1

    test -f "$STATE"
    test "$(cat "$STATE")" = "$expected_id"

    log "ROLLBACK BEGIN: $expected_id"

    stop_lab_array

    mdadm --assemble --run "$ARRAY" \
        --uuid="$UUID" "${DISKS[@]}"

    udevadm settle

    verify_array

    for i in $(seq 1 60); do
        if test "$(cat "$SYS/degraded")" = 0 &&
           test "$(cat "$SYS/sync_action")" = idle; then
            break
        fi

        sleep 2
    done

    test "$(cat "$SYS/degraded")" = 0
    test "$(cat "$SYS/sync_action")" = idle

    HASH=$(read_hash)

    log "RESTORED SHA256: $HASH"

    test "$HASH" = "$EXPECTED_HASH"

    mdadm --detail "$ARRAY"
    cat /proc/mdstat

    rm -f -- "$STATE"

    log "DATA CHECK OK"
    log "ROLLBACK OK: $expected_id"
}

case "${1:-}" in
    --preflight)
        preflight
        ;;
    --execute)
        test "$#" = 3
        test "$3" = --team-approved
        execute "$2"
        ;;
    --rollback)
        test "$#" = 2
        rollback "$2"
        ;;
    *)
        echo "Usage:"
        echo "  $0 --preflight"
        echo "  $0 --execute survive|fail --team-approved"
        exit 1
        ;;
esac
