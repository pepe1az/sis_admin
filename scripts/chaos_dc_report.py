#!/usr/bin/env python3

import argparse
import json
import math
import statistics

from collections import Counter
from datetime import datetime
from pathlib import Path


parser = argparse.ArgumentParser()
parser.add_argument("--prefix", required=True)
parser.add_argument("--start", required=True)
parser.add_argument("--end", required=True)
parser.add_argument("--target", type=int, choices=[1, 2, 3], required=True)
args = parser.parse_args()

root = Path("reports/chaos")
start = datetime.fromisoformat(args.start)
end = datetime.fromisoformat(args.end)

phases = ("До", "Во время", "После")


def load(suffix):
    path = root / f"{args.prefix}-{suffix}.jsonl"

    return [
        json.loads(line)
        for line in path.read_text().splitlines()
        if line.startswith("{")
    ]


def ts(value):
    return datetime.fromisoformat(value)


def phase(value):
    t = ts(value)

    if t < start:
        return "До"
    if t < end:
        return "Во время"
    return "После"


def p95(values):
    if not values:
        return "—"

    ordered = sorted(values)

    return f"{ordered[math.ceil(len(ordered) * 0.95) - 1]:.2f}"


def metrics(samples):
    good = [s for s in samples if s["ok"]]
    errors = len(samples) - len(good)
    values = [s["latency_ms"] for s in good]

    error_rate = (
        f"{errors / len(samples) * 100:.2f}%"
        if samples else "—"
    )

    median = f"{statistics.median(values):.2f}" if values else "—"

    return (
        f"{len(good)}/{len(samples)} | "
        f"{errors} | {error_rate} | {median} | {p95(values)} |"
    )


workload = load("experiment")
http = load("http-experiment")
watch = load("watch-experiment")

mapping = {
    1: {"port9000": "ch1r1", "port9001": "ch3r2"},
    2: {"port9000": "ch1r2", "port9001": "ch2r1"},
    3: {"port9000": "ch2r2", "port9001": "ch3r1"},
}

print(f"# Анализ отказа DC{args.target}")
print()
print(f"- BEGIN (UTC): {start.isoformat()}")
print(f"- ROLLBACK OK (UTC): {end.isoformat()}")
print(f"- Интервал: {(end-start).total_seconds():.0f} с")
print()

print("## SQL-чтение и вставки")
print()
print("| Операция | Этап | Успех / всего | Ошибки | Доля ошибок | Медиана, мс | p95, мс |")
print("|---|---|---:|---:|---:|---:|---:|")

for name in ("read", "insert"):
    for stage in phases:
        samples = []

        for row in workload:
            op = dict(row["operations"][name])

            if phase(op["timestamp_utc"]) != stage:
                continue

            if name == "read":
                op["ok"] = op["ok"] and op.get("data_ok", False)

            samples.append(op)

        print(f"| {name} | {stage} | {metrics(samples)}")

print()
print("## HTTP-доступность")
print()
print("| Экземпляр | Этап | Успех / всего | Ошибки | Доля ошибок | Медиана, мс | p95, мс |")
print("|---|---|---:|---:|---:|---:|---:|")

for instance in sorted({r["instance"] for r in http}):
    for stage in phases:
        samples = [
            r for r in http
            if r["instance"] == instance
            and phase(r["timestamp_utc"]) == stage
        ]

        print(f"| {instance} | {stage} | {metrics(samples)}")

print()
print("## Keeper")
print()
print("| ДЦ | Этап | SSH доступен / всего | Keeper OK | Роли | Синхронизированные followers min/max |")
print("|---|---|---:|---:|---|---|")

for dc in (1, 2, 3):
    for stage in phases:
        samples = [
            r for r in watch
            if r["dc"] == dc
            and phase(r["timestamp_utc"]) == stage
        ]

        reachable = [r for r in samples if r["reachable"]]

        keeper = [
            r["snapshot"]["keeper"]
            for r in reachable
        ]

        good = [k for k in keeper if k["ok"]]

        roles = Counter(k["state"] for k in good)

        synced = [
            int(k["metrics"]["zk_synced_followers"])
            for k in good
            if k["state"] == "leader"
            and "zk_synced_followers" in k.get("metrics", {})
        ]

        follower_range = (
            f"{min(synced)}/{max(synced)}"
            if synced else "—"
        )

        print(
            f"| DC{dc} | {stage} | "
            f"{len(reachable)}/{len(samples)} | "
            f"{len(good)} | "
            f"{dict(roles)} | {follower_range} |"
        )

print()
print("## Репликация")
print()
print("| Экземпляр | Этап | Успешные измерения / всего | Max delay, с | Max queue | Read-only | Session expired |")
print("|---|---|---:|---:|---:|---:|---:|")

for dc, ports in mapping.items():
    for port, instance in ports.items():
        for stage in phases:
            samples = [
                r for r in watch
                if r["dc"] == dc
                and phase(r["timestamp_utc"]) == stage
            ]

            valid = []

            for row in samples:
                if not row["reachable"]:
                    continue

                op = row["snapshot"]["operations"][port]

                if op["ok"] and len(op.get("replicas", [])) == 1:
                    valid.append(op["replicas"][0])

            delay = max(
                (r["absolute_delay"] for r in valid),
                default="—"
            )

            queue = max(
                (r["queue_size"] for r in valid),
                default="—"
            )

            readonly = (
                sum(r["is_readonly"] for r in valid)
                if valid else "—"
            )

            expired = (
                sum(r["is_session_expired"] for r in valid)
                if valid else "—"
            )

            print(
                f"| {instance} | {stage} | "
                f"{len(valid)}/{len(samples)} | "
                f"{delay} | {queue} | {readonly} | {expired} |"
            )

print()
print("## Время обнаружения и восстановления HTTP")
print()

for instance in sorted({r["instance"] for r in http}):
    samples = sorted(
        [r for r in http if r["instance"] == instance],
        key=lambda r: ts(r["timestamp_utc"])
    )

    failed = [
        r for r in samples
        if not r["ok"] and ts(r["timestamp_utc"]) >= start
    ]

    if not failed:
        print(f"- {instance}: ошибок не обнаружено.")
        continue

    first = ts(failed[0]["timestamp_utc"])
    last = ts(failed[-1]["timestamp_utc"])

    recovered = next(
        (
            ts(r["timestamp_utc"])
            for r in samples
            if r["ok"] and ts(r["timestamp_utc"]) > last
        ),
        None
    )

    print(f"- {instance}:")
    print(f"  - Первая ошибка: {first.isoformat()}")
    print(f"  - Время обнаружения: {(first-start).total_seconds():.2f} с")

    if recovered:
        print(f"  - Восстановление HTTP: {recovered.isoformat()}")
        print(f"  - Наблюдаемое окно: {(recovered-first).total_seconds():.2f} с")
        print(f"  - Время от ROLLBACK OK: {(recovered-end).total_seconds():.2f} с")

print()
print("## Восстановление реплик целевого ДЦ")
print()

target = sorted(
    [
        r for r in watch
        if r["dc"] == args.target
        and r["reachable"]
        and ts(r["snapshot"]["timestamp_utc"]) >= end
    ],
    key=lambda r: ts(r["snapshot"]["timestamp_utc"])
)

for port, instance in mapping[args.target].items():
    first_available = None
    first_synced = None

    for row in target:
        snapshot = row["snapshot"]
        op = snapshot["operations"][port]

        if not op["ok"] or len(op.get("replicas", [])) != 1:
            continue

        t = ts(snapshot["timestamp_utc"])
        replica = op["replicas"][0]

        if first_available is None:
            first_available = t

        if all(
            replica[k] == 0
            for k in (
                "is_readonly",
                "is_session_expired",
                "absolute_delay",
                "queue_size"
            )
        ):
            first_synced = t
            break

    print(f"- {instance}:")

    if first_available:
        print(f"  - Первый успешный замер после отката: {(first_available-end).total_seconds():.2f} с")

    if first_synced:
        print(f"  - Первый замер полностью исправной реплики: {(first_synced-end).total_seconds():.2f} с")
    else:
        print("  - Полностью исправное состояние внутри окна не зафиксировано.")

print()
print("## Ограничения")
print()
print("- p95 рассчитан методом ближайшего ранга по успешным операциям.")
print("- Этап SQL и мониторинга ДЦ определяется по началу измерения.")
print("- Этап HTTP определяется по завершению проверки.")
print("- Недоступность SSH не равнозначна недоступности ClickHouse.")
print("- Отсутствие измерения не приравнивается к нулевой задержке репликации.")
print("- Время восстановления оценивается по дискретным измерениям.")
print("- Первый исправный замер не гарантирует дальнейшую стабильность.")
print("- SQL-нагрузка генерируется с DC1, HTTP-проверки — с g2-load.")
