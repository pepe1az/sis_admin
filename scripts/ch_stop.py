#!/usr/bin/env python3
"""Bounded ClickHouse *instance* stop, using the existing g2-chaos rollback.

This is NOT the assignment's hard-VM-failure scenario #5.
Default mode is a read-only preflight (--dry-run).
The --execute mode must be reviewed and approved by the team before use.

Run inside the correct g2-dcN guest as root. The script reuses the
/var/lib/itmo-g2-chaos/active.json format and lock so the installed
/usr/local/sbin/g2-chaos rollback command can restore the service.
"""

import argparse
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

HOSTS = {
    'g2-dc1': {'ch1r1': 9000, 'ch3r2': 9001},
    'g2-dc2': {'ch1r2': 9000, 'ch2r1': 9001},
    'g2-dc3': {'ch2r2': 9000, 'ch3r1': 9001},
}
STATE_DIR = Path('/var/lib/itmo-g2-chaos')
ACTIVE_FILE = STATE_DIR / 'active.json'
CHAOS_TOOL = Path('/usr/local/sbin/g2-chaos')
LOG_FILE = Path('/var/log/itmo-g2-chaos.log')


def run(*argv, timeout=20):
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    if cp.returncode:
        msg = cp.stderr.strip() or cp.stdout.strip() or f'exit code {cp.returncode}'
        raise RuntimeError(f'{argv[0]}: {msg}')
    return cp.stdout.strip()


def log(message):
    with LOG_FILE.open('a', encoding='utf-8') as f:
        f.write(time.strftime('%Y-%m-%dT%H:%M:%S%z ') + message + '\n')


def preflight(instance):
    host = socket.gethostname().split('.')[0]
    if host not in HOSTS or instance not in HOSTS[host]:
        raise RuntimeError(f'{instance} does not belong to this guest ({host})')
    if os.geteuid() != 0:
        raise RuntimeError('Run as root using sudo -n')
    if not CHAOS_TOOL.is_file() or not os.access(CHAOS_TOOL, os.X_OK):
        raise RuntimeError(f'Missing executable rollback tool: {CHAOS_TOOL}')
    if not shutil.which('systemd-run'):
        raise RuntimeError('systemd-run is not available')
    service = f'clickhouse-server@{instance}.service'
    port = HOSTS[host][instance]
    mount = f'/data/{instance}'
    if run('systemctl', 'is-active', service) != 'active':
        raise RuntimeError(f'{service} is not active')
    if run('systemctl', 'is-active', 'clickhouse-keeper.service') != 'active':
        raise RuntimeError('Local ClickHouse Keeper is not active')
    if run('findmnt', '-n', '-o', 'FSTYPE', '--mountpoint', mount) != 'xfs':
        raise RuntimeError(f'{mount} is not an XFS mount')
    raw = run('clickhouse-client', '--port', str(port), '--query',
              'SELECT count(), countIf(is_readonly != 0), sum(queue_size) '
              'FROM system.replicas FORMAT TSV')
    parts = raw.split()
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise RuntimeError(f'Unexpected replication status: {raw!r}')
    total, readonly, queue = map(int, parts)
    if total < 1 or readonly:
        raise RuntimeError('No replicated tables or a replica is read-only')
    return {'host': host, 'instance': instance, 'service': service,
            'port': port, 'mount': mount, 'replica_tables': total,
            'readonly_tables': readonly, 'replication_queue': queue}


def save_active(plan):
    tmp = ACTIVE_FILE.with_name(f'active.{os.getpid()}.tmp')
    try:
        with tmp.open('x', encoding='utf-8') as f:
            os.chmod(tmp, 0o600)
            json.dump(plan, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ACTIVE_FILE)
    finally:
        tmp.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--instance', required=True, choices=sorted({x for v in HOSTS.values() for x in v}))
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true', help='preflight only (default)')
    modes.add_argument('--execute', action='store_true', help='stop the real ClickHouse instance')
    ap.add_argument('--team-approved', action='store_true', help='confirm an approved test window')
    ap.add_argument('--rollback-after', type=int, default=120, help='automatic recovery in 90..600 seconds')
    args = ap.parse_args()

    if not 90 <= args.rollback_after <= 600:
        ap.error('--rollback-after must be between 90 and 600 seconds')
    if args.execute and not args.team_approved:
        ap.error('--execute requires --team-approved')

    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE_DIR / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if ACTIVE_FILE.exists():
            raise RuntimeError('Another g2-chaos experiment is active on this VM')
        status = preflight(args.instance)
        if not args.execute:
            print(json.dumps({'mode': 'dry-run', 'preflight_ok': True,
                              'changes_to_services': 0, 'rollback_after_seconds': args.rollback_after,
                              'target': status,
                              'notice': 'No service stopped; no timer scheduled.'}, indent=2))
            return 0

        # NOTE: this is a per-VM lock, not a cluster-wide reservation.
        # Check with the network/virtualization owners and verify there is
        # no hypervisor/router g2-chaos experiment before actual execution.
        plan_id = f'g2-rollback-{time.time_ns()}'
        service = status['service']
        plan = {
            'id': plan_id,
            'scenario': 'ch-instance-stop',
            'target': status,
            'undo': [['systemctl', 'start', service]],
            'apply': [['systemctl', 'stop', '--no-block', service]],
        }
        save_active(plan)
        try:
            timer_text = run('systemd-run', f'--unit={plan_id}',
                             f'--on-active={args.rollback_after}s',
                             '--timer-property=AccuracySec=1s',
                             '--property=Restart=on-failure',
                             '--property=RestartSec=5s',
                             str(CHAOS_TOOL), 'rollback', '--expected-id', plan_id)
        except Exception:
            ACTIVE_FILE.unlink(missing_ok=True)
            raise
        log(f'BEGIN {plan_id} ch-instance-stop {args.instance}; timer={args.rollback_after}s')
        try:
            run('systemctl', 'stop', '--no-block', service)
        except Exception:
            # The independent timer remains armed in case immediate rollback fails.
            log(f'ERROR APPLY {plan_id}; requesting immediate rollback')
            try:
                run(str(CHAOS_TOOL), 'rollback', '--expected-id', plan_id, timeout=60)
            except Exception as exc:
                log(f'ERROR immediate rollback {plan_id}: {exc}')
            raise
        log(f'APPLY systemctl stop --no-block {service}; id={plan_id}')
        print(json.dumps({
            'mode': 'execute', 'target': status, 'experiment_id': plan_id,
            'recovery_timer': plan_id + '.timer',
            'rollback_after_seconds': args.rollback_after,
            'stop_requested': True,
            'notice': 'Stop requested; timer will issue start. Verify journal and actual SQL readiness.'
        }, indent=2))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, indent=2), file=sys.stderr)
        sys.exit(1)
