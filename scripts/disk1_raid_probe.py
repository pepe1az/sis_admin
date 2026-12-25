#!/usr/bin/env python3
"""Read-only per-second Linux md RAID5 state probe for experiment #1.

Run on g2-dc3 via SSH; outputs JSONL and a final SUMMARY.
Does not invoke mdadm or change devices.
"""

import argparse
import json
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

MD = Path('/sys/block/md0/md')
DEVICES = ('vdb', 'vdc', 'vdd', 'vde')


def value(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError) as exc:
        return f'ERROR: {exc}'


def record(round_number):
    degraded = value(MD / 'degraded')
    action = value(MD / 'sync_action')
    raid_disks = value(MD / 'raid_disks')
    members = {dev: value(MD / f'dev-{dev}' / 'state') for dev in DEVICES}
    if degraded == '0' and action == 'idle' and all('in_sync' in s for s in members.values()):
        phase = 'healthy'
    elif degraded == '1':
        phase = 'one_disk_degraded'
    elif degraded.isdecimal():
        phase = 'degraded_or_recovering'
    else:
        phase = 'unknown'
    return {
        'timestamp_utc': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
        'round': round_number,
        'array': '/dev/md0',
        'raid_disks': raid_disks,
        'degraded': degraded,
        'sync_action': action,
        'members': members,
        'phase': phase,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--duration', type=float, default=240)
    parser.add_argument('--interval', type=float, default=1)
    args = parser.parse_args()
    if args.duration <= 0 or args.interval <= 0:
        parser.error('duration and interval must be positive')
    counts = Counter()
    start = time.monotonic()
    i = 0
    while True:
        pause = start + i * args.interval - time.monotonic()
        if pause > 0:
            time.sleep(pause)
        if time.monotonic() >= start + args.duration:
            break
        item = record(i)
        counts[item['phase']] += 1
        print(json.dumps(item, ensure_ascii=False), flush=True)
        i += 1
    print('SUMMARY ' + json.dumps(dict(counts), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
