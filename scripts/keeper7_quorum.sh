#!/usr/bin/env bash
set -Eeuo pipefail

MODE="${1:---dry-run}"
SECONDS_FAULT="${2:-180}"

KEY="${G2_SSH_KEY:-$HOME/.ssh/g2_team}"
HOST="${G2_HOST:-178.237.199.16}"

SERVICE="clickhouse-keeper.service"
TARGETS=(2 3)

if [[ "$MODE" != "--dry-run" ]]; then
    [[ "$MODE" == "--execute" &&
       "${3:-}" == "--team-approved" ]] || {
        echo "Usage: $0 --execute 180 --team-approved"
        exit 1
    }
fi

[[ "$SECONDS_FAULT" =~ ^[1-9][0-9]{2}$ ]]
(( SECONDS_FAULT >= 180 && SECONDS_FAULT <= 300 ))

TOKEN="$(date -u +%s)-$$"
FAULT_STARTED=0

guest() {
    local dc="$1"
    shift

    timeout 20s ssh \
        -i "$KEY" \
        -o IdentitiesOnly=yes \
        -o BatchMode=yes \
        -o ConnectTimeout=5 \
        -o "ProxyCommand=ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -W %h:%p root@$HOST" \
        "ansible@10.22.${dc}.10" "$@"
}

log() {
    printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"
}

on_exit() {
    local rc=$?
    trap - EXIT

    if (( rc != 0 && FAULT_STARTED == 1 )); then
        log "ERROR: attempting emergency recovery"

        for dc in "${TARGETS[@]}"; do
            guest "$dc" \
                "sudo -n systemctl start $SERVICE" || true
        done
    fi

    exit "$rc"
}

trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

log "Checking hypervisor"

ssh -i "$KEY" -o IdentitiesOnly=yes \
    -o BatchMode=yes "root@$HOST" \
    'test ! -e /var/lib/itmo-g2-chaos/active.json'

for dc in 1 2 3; do
    log "Checking DC${dc}"

    guest "$dc" "
        set -eu
        test \"\$(hostname -s)\" = 'g2-dc${dc}'
        systemctl is-active $SERVICE
    "
done

for dc in "${TARGETS[@]}"; do
    guest "$dc" '
        set -eu
        sudo -n true
        sudo -n test ! -e /var/lib/itmo-g2-chaos/active.json
        sudo -n test ! -e /var/lib/itmo-g2-disk1/active.json
        sudo -n test ! -e /var/lib/itmo-g2-disk4/active.json
    '
done

log "PREFLIGHT OK"

if [[ "$MODE" == "--dry-run" ]]; then
    log "DRY RUN: no services stopped"
    log "Targets: DC2 DC3"
    exit 0
fi

ARM_START=$SECONDS

# Register both independent rollback timers.
for dc in "${TARGETS[@]}"; do
    UNIT="g2-keeper7-${TOKEN}-dc${dc}"

    log "ARM DC${dc}: ${UNIT}.timer"

    guest "$dc" "
        set -eu

        sudo -n systemd-run \
            --unit='$UNIT' \
            --on-active=${SECONDS_FAULT}s \
            --timer-property=AccuracySec=1s \
            --property=Type=oneshot \
            --property=Restart=on-failure \
            --property=RestartSec=5s \
            /usr/bin/systemctl start $SERVICE

        systemctl is-active '${UNIT}.timer'
    "
done

# Abort if timer preparation took too long.
(( SECONDS - ARM_START < 40 ))

log "BOTH ROLLBACK TIMERS ARMED"

FAULT_STARTED=1

# Stop Keeper only after both timers are armed.
for dc in "${TARGETS[@]}"; do
    UNIT="g2-keeper7-${TOKEN}-dc${dc}"

    log "STOP KEEPER DC${dc}"

    guest "$dc" "
        set -eu

        systemctl is-active --quiet '${UNIT}.timer'
        sudo -n systemctl stop $SERVICE

        test \"\$(systemctl is-active $SERVICE || true)\" = inactive
    "
done

log "FAULT APPLIED: two Keeper nodes stopped"
log "Automatic recovery timers remain active"
