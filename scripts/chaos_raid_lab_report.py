#!/usr/bin/env python3

import json
import math
import re
import statistics

from datetime import datetime
from pathlib import Path


ROOT = Path("reports/chaos")
BASELINE = 30000

PHASES = (
    "До отказа",
    "Деградация до замены",
    "Перестройка",
    "После восстановления"
)


def load(path):
    return [
        json.loads(line)
        for line in path.read_text().splitlines()
        if line.startswith("{")
    ]


def event(path, label):
    pattern = (
        r"(\d{4}-\d{2}-\d{2}T"
        r"\d{2}:\d{2}:\d{2}(?:\.\d+)?"
        r"(?:Z|[+-]\d{2}:\d{2})) "
        + re.escape(label)
    )

    match = re.search(pattern, path.read_text())

    if not match:
        raise RuntimeError(f"Event not found: {label}")

    return datetime.fromisoformat(
        match.group(1).replace("Z", "+00:00")
    )


def phase(timestamp, fail, added, complete):
    if timestamp < fail:
        return PHASES[0]
    if timestamp < added:
        return PHASES[1]
    if timestamp < complete:
        return PHASES[2]
    return PHASES[3]


def p95(values):
    if not values:
        return "—"

    values = sorted(values)

    return f"{values[math.ceil(0.95 * len(values)) - 1]:.2f}"


def analyze(profile):
    prefix = ROOT / f"disk1-rebuild-{profile}"

    def file(suffix):
        return Path(str(prefix) + suffix)

    rows = load(file("-experiment.jsonl"))

    fail = event(file("-execute.log"), "FAULT APPLIED")
    added = event(file("-rollback.txt"), "NEW DISK ADDED")
    complete = event(file("-rollback.txt"), "REBUILD COMPLETE")

    rebuild = (complete - added).total_seconds()
    degraded = (complete - fail).total_seconds()

    print(f"\n## Профиль {profile}\n")
    print(f"- Начало отказа: {fail.isoformat()}")
    print(f"- Добавление диска: {added.isoformat()}")
    print(f"- Завершение восстановления: {complete.isoformat()}")
    print(f"- Время перестройки: {rebuild:.2f} с")
    print(f"- Время деградации: {degraded:.2f} с")
    print(f"- Раундов нагрузки: {len(rows)}")

    text = file("-experiment.jsonl").read_text()

    summary_present = any(
        line.startswith("SUMMARY")
        for line in text.splitlines()
    )

    print(f"- Итоговый SUMMARY присутствует: {summary_present}")

    stderr = file("-stderr.txt").read_text().strip()

    if stderr:
        print("\nПричина/сообщение остановки:\n")
        print("```text")
        print(stderr)
        print("```")

    print("\n### Задержки SQL\n")

    print(
        "| Операция | Этап | Успех / всего | Ошибки | "
        "Доля ошибок | Медиана, мс | p95, мс |"
    )
    print("|---|---|---:|---:|---:|---:|---:|")

    for operation in ("read", "insert"):
        for stage in PHASES:
            samples = []

            for row in rows:
                op = row["operations"][operation]

                timestamp = datetime.fromisoformat(
                    op["timestamp_utc"]
                )

                if phase(timestamp, fail, added, complete) == stage:
                    samples.append(op)

            successful = [
                x["latency_ms"] for x in samples if x["ok"]
            ]

            errors = len(samples) - len(successful)

            rate = (
                100 * errors / len(samples)
                if samples else 0
            )

            median = (
                f"{statistics.median(successful):.2f}"
                if successful else "—"
            )

            print(
                f"| {operation} | {stage} | "
                f"{len(successful)}/{len(samples)} | "
                f"{errors} | {rate:.2f}% | "
                f"{median} | {p95(successful)} |"
            )

    verified = load(file("-data-after.jsonl"))[-1]

    if not verified["ok"]:
        raise RuntimeError("Data verification failed")

    count, unique, minimum, maximum, invalid = map(
        int, verified["stdout"].split()
    )

    # При совпадении count и uniqExact и заполненном
    # диапазоне min..max отсутствие пропусков доказано.
    contiguous = (
        minimum == 0
        and count == unique
        and count == maximum + 1
    )

    attempted = 0
    confirmed = 0
    missing_confirmed = 0
    applied_unconfirmed = 0
    ranges_ok = True
    expected_first = BASELINE

    for row in rows:
        first = row["first_id"]
        amount = row["batch_size"]

        if first != expected_first:
            ranges_ok = False

        expected_first = first + amount
        attempted += amount

        present = max(
            0, min(amount, maximum + 1 - first)
        )

        if row["operations"]["insert"]["ok"]:
            confirmed += amount
            missing_confirmed += amount - present
        else:
            applied_unconfirmed += present

    unexpected = max(0, count - BASELINE - attempted)

    missing_baseline = max(0, BASELINE - count)

    bad_reads = sum(
        row["operations"]["read"]["ok"]
        and not row["operations"]["read"]["data_ok"]
        for row in rows
    )

    data_ok = (
        contiguous
        and ranges_ok
        and missing_baseline == 0
        and missing_confirmed == 0
        and unexpected == 0
        and invalid == 0
        and bad_reads == 0
    )

    print("\n### Целостность данных\n")
    print(f"- Исходных записей: {BASELINE}")
    print(f"- Попыток вставки записей: {attempted}")
    print(f"- Подтверждённых записей: {confirmed}")
    print(f"- Фактических записей: {count}")
    print(f"- Уникальных ID: {unique}")
    print(f"- ID образуют непрерывный диапазон: {contiguous}")
    print(f"- Дубликатов: {count - unique}")
    print(f"- Повреждённых записей: {invalid}")
    print(f"- Отсутствующих исходных записей: {missing_baseline}")
    print(f"- Отсутствующих подтверждённых: {missing_confirmed}")
    print(f"- Применённых неподтверждённых: {applied_unconfirmed}")
    print(f"- Неожиданных записей: {unexpected}")
    print(f"- Некорректных успешных чтений: {bad_reads}")
    print(f"- DATA CHECK OK: {data_ok}")

    return rebuild, degraded, len(rows), data_ok


def main():
    print("# Эксперимент №1 — сравнение перестройки RAID5")

    slow = analyze("slow")
    fast = analyze("fast")

    print("\n## Сравнение профилей\n")

    print("| Показатель | Slow | Fast |")
    print("|---|---:|---:|")
    print("| sync_speed_min, КиБ/с | 1000 | 5000 |")
    print("| sync_speed_max, КиБ/с | 5000 | 50000 |")
    print(f"| Перестройка, с | {slow[0]:.2f} | {fast[0]:.2f} |")
    print(f"| Деградация, с | {slow[1]:.2f} | {fast[1]:.2f} |")
    print(f"| Раунды | {slow[2]} | {fast[2]} |")
    print(f"| Целостность данных | {slow[3]} | {fast[3]} |")

    print(f"\nУскорение перестройки: {slow[0] / fast[0]:.2f} раза.")

    print("\n## Методика и ограничения\n")
    print("- p95 рассчитан методом ближайшего ранга.")
    print("- Задержки учитывают только успешные операции.")
    print("- Этап определяется временем начала SQL-запроса.")
    print("- Время восстановления определяется дискретными замерами.")
    print("- Используется отдельный RAID5 с дисками по 1 ГиБ.")
    print("- SQL-нагрузка синтетическая, профиль одинаковый.")
    print("- Эксперименты проведены последовательно на одном массиве.")
    print("- Первый набор данных сохранялся во время второго прогона.")
    print("- Продолжительность и количество замеров могут различаться.")
    print("- Каждый профиль проверен одним экспериментом.")

    raise SystemExit(0 if slow[3] and fast[3] else 1)


if __name__ == "__main__":
    main()
