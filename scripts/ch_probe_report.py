#!/usr/bin/env python3
"""Summarize g2-load ClickHouse /ping probe JSONL into a Markdown report.

Read-only local analysis. Does not connect to servers or change infrastructure.
Example:
  python3 scripts/ch_probe_report.py reports/chaos/ch-availability-baseline.jsonl \
    --output reports/chaos/ch-availability-baseline.md
"""

import argparse
import datetime as dt
import json
import math
from collections import defaultdict
from pathlib import Path


def percentile(values, percentile_rank):
    if not values:
        return None
    sorted_values = sorted(values)
    index = max(0, math.ceil(percentile_rank / 100 * len(sorted_values)) - 1)
    return sorted_values[index]


def load(path):
    by_instance = defaultdict(list)
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("SUMMARY "):
            continue
        try:
            entry = json.loads(line)
            if not isinstance(entry, dict) or "instance" not in entry or "ok" not in entry or "timestamp_utc" not in entry:
                raise ValueError("required fields missing")
            timestamp = dt.datetime.fromisoformat(entry["timestamp_utc"].replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                raise ValueError("timestamp lacks timezone")
            entry["_time"] = timestamp
            by_instance[entry["instance"]].append(entry)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{path}:{number}: invalid JSONL probe entry: {exc}") from exc
    if not by_instance:
        raise ValueError("No probe entries found")
    for samples in by_instance.values():
        samples.sort(key=lambda e: e["_time"])
    return by_instance


def outages(samples):
    """Approximate sampled outage windows; recovery is first subsequent successful ping."""
    windows = []
    start = None
    for sample in samples:
        if not sample["ok"] and start is None:
            start = sample["_time"]
        elif sample["ok"] and start is not None:
            windows.append((start, sample["_time"]))
            start = None
    if start is not None:
        windows.append((start, None))
    return windows


def stamp(value):
    return value.isoformat(timespec="seconds") if value else "не зафиксировано"


def report(data, source):
    entries = [e for v in data.values() for e in v]
    first = min(e["_time"] for e in entries)
    last = max(e["_time"] for e in entries)
    lines = [
        "# Проверка доступности ClickHouse по HTTP /ping",
        "",
        f"Источник: `{source.name}`",
        f"Период (UTC): {stamp(first)} — {stamp(last)}",
        "",
        "| Экземпляр | Успешные | Ошибки | Доступность | p95 успешного /ping |",
        "|---|---:|---:|---:|---:|",
    ]
    for name in sorted(data):
        samples = data[name]
        ok = [s for s in samples if s["ok"]]
        failed = len(samples) - len(ok)
        latency = percentile([float(s["latency_ms"]) for s in ok if isinstance(s.get("latency_ms"), (int, float))], 95)
        latency_label = f"{latency:.2f} мс" if latency is not None else "—"
        lines.append(f"| `{name}` | {len(ok)} | {failed} | {100 * len(ok) / len(samples):.1f}% | {latency_label} |")
    lines += ["", "## Окна недоступности (приближённые)", ""]
    found = False
    for name in sorted(data):
        for start, end in outages(data[name]):
            found = True
            duration = f"{(end - start).total_seconds():.1f} с" if end else "не восстановился в пределах наблюдения"
            lines.append(f"- `{name}`: первый неуспешный ответ {stamp(start)}, первый последующий успешный {stamp(end)}; наблюдаемое окно: {duration}.")
    if not found:
        lines.append("В ходе мониторинга ошибок /ping не обнаружено.")
    lines += [
        "",
        "## Ограничения",
        "",
        "Окна недоступности определяются дискретными проверками и не равны точному времени простоя службы. "
        "p95 вычислен только по успешным HTTP /ping, а не по SQL-запросам. "
        "Для проверки потерь данных и влияния отказа на вставки нужны отдельные измерения ClickHouse под нагрузкой.",
        "",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="JSONL output of ch_availability_probe.py")
    parser.add_argument("--output", type=Path, help="Markdown report file (optional)")
    args = parser.parse_args()
    result = report(load(args.input), args.input)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(result, encoding="utf-8")
        print(f"Отчёт сохранён: {args.output}")
    else:
        print(result)


if __name__ == "__main__":
    main()
