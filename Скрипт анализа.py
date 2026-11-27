"""Анализ учебного журнала закупок. Требуется Python 3.10+, без зависимостей."""

import argparse
import csv
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median, quantiles
from uuid import UUID

ZONE = timezone(timedelta(hours=3))
CUTOFF = datetime(2026, 7, 1, tzinfo=ZONE)
REGISTER = "Регистрация заявки"
CHECK = "Проверка заявки"
APPROVE = "Согласование руководителем"
REWORK = "Доработка заявки"
BUDGET = "Согласование бюджета"
LEGAL = "Проверка договора"
EXECUTE = "Исполнение заявки"
AUDIT = "Внеплановая проверка"
ROLES = dict(zip(
    (CHECK, APPROVE, REWORK, BUDGET, LEGAL, EXECUTE, AUDIT),
    ("specialist", "manager", "requester", "finance", "legal", "procurement", "auditor"),
))
STATUSES = {
    "process_started": ("exec", {""}),
    "automatic_completed": ("completed", {""}),
    "task_created": ("in_progress", {""}),
    "task_completed": ("closed", {"accept", "return", "reject"}),
    "process_completed": ("done", {"fulfilled", "rejected"}),
}


def duration(start, end):
    """Календарные и рабочие часы между двумя событиями."""
    day = start.replace(hour=9, minute=0, second=0, microsecond=0)
    work = 0
    while day < end:
        if day.weekday() < 5:
            finish = day + timedelta(hours=9)
            work += max(0, (min(end, finish) - max(start, day)).total_seconds())
        day += timedelta(days=1)
    return (end - start).total_seconds() / 3600, work / 3600


def read_log(path):
    cases = defaultdict(list)
    event_ids, task_owners, activity_names, activity_ids = set(), {}, {}, {}
    with path.open(encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            pid, eid = row["ProcessInstanceId"], row["EventId"]
            UUID(pid)
            UUID(eid)
            assert eid not in event_ids, f"Повтор EventId {eid}"
            event_ids.add(eid)
            row["index"] = int(row["EventIndex"])
            row["time"] = datetime.fromisoformat(row["Timestamp"]).astimezone(ZONE)
            kind = row["EventType"]
            status, results = STATUSES[kind]
            assert row["Status"] == status and row["Result"] in results, eid
            activity, name = row["ActivityId"], row["ActivityName"]
            assert activity_names.setdefault(activity, name) == name, eid
            assert activity_ids.setdefault(name, activity) == activity, eid
            amount = Decimal(row["Amount"])
            assert amount.is_finite() and amount > 0, eid
            assert row["RequestType"] in {"standard", "urgent", "contract"}, eid
            if kind in {"task_created", "task_completed"}:
                task_id = row["TaskId"]
                UUID(task_id)
                assert name in ROLES, eid
                assert task_owners.setdefault(task_id, (pid, activity)) == (pid, activity), eid
            else:
                assert not row["TaskId"], eid
            if kind in {"task_created", "process_completed"}:
                assert not row["UserId"] and not row["Role"], eid
            elif kind == "automatic_completed":
                assert not row["UserId"] and row["Role"] == "system", eid
            else:
                UUID(row["UserId"])
                assert row["Role"], eid
            cases[pid].append(row)

    for pid, events in cases.items():
        events.sort(key=lambda row: row["index"])
        assert [row["index"] for row in events] == list(range(1, len(events) + 1)), pid
        times = [row["time"] for row in events]
        assert times == sorted(times), pid
        kinds = [row["EventType"] for row in events]
        assert kinds[:2] == ["process_started", "automatic_completed"], pid
        assert all(row["ActivityName"] == REGISTER for row in events[:2]), pid
        assert all(kind not in kinds[2:] for kind in kinds[:2]), pid
        assert "process_completed" not in kinds[:-1], pid
        for field in ("Amount", "TemplateVersion", "RequestType"):
            assert len({row[field] for row in events}) == 1, (pid, field)
        match_tasks(events)
    return cases


def match_tasks(events):
    created, closed = {}, {}
    for row in events:
        task = row["TaskId"]
        if row["EventType"] == "task_created":
            assert task not in created, task
            created[task] = row
        elif row["EventType"] == "task_completed":
            assert task in created and task not in closed, task
            closed[task] = row
    return [(start, closed.get(task)) for task, start in created.items()]


def task_span(start, end):
    return f"события №{start['index']}–{end['index']}"


def analyze(raw):
    out = []
    observed = {
        pid: [row for row in events if row["time"] < CUTOFF]
        for pid, events in raw.items()
    }
    observed = {pid: events for pid, events in observed.items() if events}
    tasks = {pid: match_tasks(events) for pid, events in observed.items()}
    benchmarks = defaultdict(list)
    for pairs in tasks.values():
        for start, end in pairs:
            if end is None:
                continue
            cal, work = duration(start["time"], end["time"])
            if cal * 3600 > 60:
                benchmarks[start["RequestType"], start["ActivityName"]].append((cal, work))

    stages = {}
    for key, values in benchmarks.items():
        if key[1] == AUDIT or len(values) < 20:
            continue
        q1, med, q3 = quantiles([work for _, work in values], n=4, method="inclusive")
        stages[key] = (len(values), median(cal for cal, _ in values), med, q1, q3)

    statuses, returns_by_type, cycles = Counter(), Counter(), Counter()
    typical, people, open_ages = defaultdict(list), defaultdict(set), []
    thresholds = Counter()
    for pid, events in observed.items():
        def add(category, explanation):
            out.append((pid, category, explanation))

        late = [row for row in raw[pid] if row["time"] >= CUTOFF]
        if late:
            first = late[0]
            add("События после среза",
                f"В CSV {len(late)} событий после заявленного среза. Первое — №{first['index']} "
                f"{first['EventType']} ({first['ActivityName']}) в {first['Timestamp']}. "
                "Проверьте дату или фильтр выгрузки.")

        kind = events[0]["RequestType"]
        outcome = events[-1]["Result"] if events[-1]["EventType"] == "process_completed" else "open"
        statuses[kind, outcome] += 1
        pairs = tasks[pid]
        core = [start["ActivityName"] for start, _ in pairs if start["ActivityName"] != AUDIT]
        decisions = [row for row in events if row["EventType"] == "task_completed"
                     and row["ActivityName"] == APPROVE]
        returned = [row for row in decisions if row["Result"] == "return"]
        count = len(returned)
        cycles[count] += 1
        returns_by_type[kind, count] += 1
        expected = [CHECK, APPROVE] + [REWORK, CHECK, APPROVE] * count
        if outcome == "fulfilled" or (decisions and decisions[-1]["Result"] == "accept"):
            expected += [BUDGET] + ([LEGAL] if kind == "contract" else []) + [EXECUTE]
        expected_prefix = expected if outcome != "open" else expected[:len(core)]
        structural = core != expected_prefix
        if structural:
            extra = Counter(core) - Counter(expected_prefix)
            missing = Counter(expected_prefix) - Counter(core)
            route = " → ".join(core)
            explained = False
            if outcome == "fulfilled" and APPROVE in missing and BUDGET in core:
                ix = next(start["index"] for start, _ in pairs if start["ActivityName"] == BUDGET)
                add("Пропуск согласования руководителем",
                    f"{kind}, итог fulfilled. Бюджет создан в №{ix} после проверки заявки. "
                    f"Маршрут в журнале — {route}.")
                del missing[APPROVE]
                explained = True
            if extra[CHECK] and any(a == b == CHECK for a, b in zip(core, core[1:])):
                indexes = ", ".join(str(start["index"]) for start, _ in pairs
                                    if start["ActivityName"] == CHECK)
                add("Повтор проверки без возврата",
                    f"Два последовательных задания «{CHECK}» с разными TaskId "
                    f"до решения руководителя. Создания проверок в №{indexes}. "
                    f"Ожидается {count + 1} проверок при {count} возвратах, наблюдается {core.count(CHECK)}.")
                del extra[CHECK]
                explained = True
            downstream = [BUDGET] + ([LEGAL] if kind == "contract" else [])
            if EXECUTE in core and any(step in core and core.index(EXECUTE) < core.index(step)
                                       for step in downstream):
                names = ", ".join(f"{start['ActivityName']} №{start['index']}"
                                  for start, _ in pairs if start["ActivityName"] in downstream + [EXECUTE])
                add("Исполнение до обязательных проверок",
                    f"{kind}. Порядок создания заданий: {names}. "
                    "По схеме исполнению предшествует бюджет, а для contract также проверка договора.")
                explained = True
            if extra or missing:
                differences = f"Лишние этапы — {dict(extra)}, недостающие — {dict(missing)}."
                add("Другое отклонение маршрута", f"{kind}, {route}. {differences}")
            elif not explained:
                add("Другой порядок этапов", f"{kind}. Наблюдается {route}. Ожидается {' → '.join(expected_prefix)}.")

        for (start, end), (next_start, _) in zip(pairs, pairs[1:]):
            assert end and end["index"] < next_start["index"], (pid, start["index"])
        if outcome != "open":
            closed_core = [row["ActivityName"] for row in events
                           if row["EventType"] == "task_completed" and row["ActivityName"] != AUDIT]
            assert closed_core == core, pid
            assert all(end["Result"] == "accept" for _, end in pairs
                       if end and end["ActivityName"] != APPROVE), pid
            expected_last = "accept" if outcome == "fulfilled" else "reject"
            assert [row["Result"] for row in decisions] == (
                ["return"] * count + ([expected_last] if decisions else [])
            ), pid

        if count >= 2:
            indexes = ", ".join(str(row["index"]) for row in returned)
            cal, work = duration(events[0]["time"], events[-1]["time"])
            add("Многократный возврат",
                f"Руководитель вернул заявку {count} раз (№{indexes}). "
                f"От старта до последнего события {cal:.2f} кал. ч и {work:.2f} раб. ч. "
                "У большинства заявок 0 возвратов, у обычной ветки с доработкой — 1.")

        audits = [(start, end) for start, end in pairs if start["ActivityName"] == AUDIT]
        if audits:
            indexes = ", ".join(str(start["index"]) for start, _ in audits)
            amount = Decimal(events[0]["Amount"])
            add("Внеплановая проверка",
                f"{kind}, сумма {amount:.2f}. Заданий внеплановой проверки: {len(audits)} "
                f"(создания №{indexes}). Проверьте основание назначения и необходимость повторной проверки.")

        fast = []
        time_flag = wrong_role = False
        for start, end in pairs:
            name = start["ActivityName"]
            reference = stages.get((kind, name))
            end_time = end["time"] if end else CUTOFF
            cal, work = duration(start["time"], end_time)
            if end:
                people[end["Role"]].add(end["UserId"])
                if end["Role"] != ROLES[name]:
                    same = " Совпадает с инициатором заявки." if end["UserId"] == events[0]["UserId"] else ""
                    add("Несоответствие роли",
                        f"«{name}» закрыто с результатом {end['Result']} в №{end['index']} "
                        f"пользователем {end['UserId']} с ролью {end['Role']}. "
                        f"По схеме требуется роль {ROLES[name]}.{same}")
                    wrong_role = True
                if cal * 3600 <= 60:
                    fast.append((name, round(cal * 3600), end["index"]))
                    continue
            else:
                open_ages.append((pid, kind, name, round(cal, 2), round(work, 2)))
            if not reference:
                continue
            n, _, med, q1, q3 = reference
            iqr = q3 - q1
            upper = q3 + 3 * iqr
            if end:
                for factor in (2.5, 3, 4):
                    if work > q3 + factor * iqr:
                        thresholds[factor] += 1
            if work > upper:
                if end:
                    strength = (" Выше также границы Q3 + 4×IQR." if work > q3 + 4 * iqr
                                else " Пограничный сигнал по длительности.")
                    add("Длительное закрытое задание",
                        f"«{name}», {task_span(start, end)}: {cal:.2f} кал. ч и {work:.2f} раб. ч. "
                        f"В группе {kind} медиана {med:.2f} раб. ч, верхняя граница {upper:.2f} раб. ч (n={n})."
                        f"{strength}")
                else:
                    add("Зависшее открытое задание",
                        f"«{name}» создано в №{start['index']} ({start['Timestamp']}). "
                        f"К срезу прошло не менее {cal:.2f} кал. ч и {work:.2f} раб. ч. "
                        f"Для закрытых заданий {kind} медиана {med:.2f} раб. ч, граница {upper:.2f} раб. ч (n={n}).")
                time_flag = True
        if fast:
            detail = ", ".join(f"«{name}» {seconds} с (закрытие №{ix})" for name, seconds, ix in fast)
            add("Закрытие заданий за секунды",
                f"{kind}. {detail}. Порог 60 кал. с на задание, завершение процесса — {outcome}.")
        if outcome != "open" and not any((structural, wrong_role, audits, time_flag, fast, count >= 2)):
            typical[kind, outcome, count].append(duration(events[0]["time"], events[-1]["time"]))

    print("Статусы до среза:", sorted(statuses.items()))
    print("Возвраты:", sorted(cycles.items()), "по типам:", sorted(returns_by_type.items()))
    print("Исполнители по роли:", sorted((role, len(ids)) for role, ids in people.items()))
    print("Открытых заданий:", len(open_ages))
    for age in sorted(open_ages, key=lambda item: -item[-1]):
        print("Возраст задания:", *age)
    print("Чувствительность к множителю IQR, закрытые задания:", sorted(thresholds.items()))
    for (kind, stage), s in sorted(stages.items()):
        n, cal, work, q1, q3 = s
        bound = q3 + 3 * (q3 - q1)
        print(f"Этап {kind} / {stage}: n={n}, медианы {cal:.2f}/{work:.2f}, порог {bound:.2f}")
    for key, values in sorted(typical.items()):
        cal, work = zip(*values)
        print(f"Типичный процесс {key}: n={len(values)}, медианы {median(cal):.2f}/{median(work):.2f} ч")
    return sorted(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Путь к students.csv")
    parser.add_argument("--output", type=Path, default=Path("anomalies.csv"))
    args = parser.parse_args()
    raw = read_log(args.input)
    events = [row for case in raw.values() for row in case]
    print(f"Полный файл: {len(events)} событий, {len(raw)} заявок.")
    print("Версии шаблона:", sorted({row["TemplateVersion"] for row in events}))
    print("Событий от среза:", sum(row["time"] >= CUTOFF for row in events))
    print("Типы событий до среза:", Counter(row["EventType"] for row in events if row["time"] < CUTOFF))
    print("Статусы полного файла:", Counter(case[-1]["Result"] or "open" for case in raw.values()))
    result = analyze(raw)
    assert len(result) == len(set(result)) and all(pid in raw for pid, _, _ in result)
    with args.output.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("ProcessInstanceId", "AnomalyType", "Explanation"))
        writer.writerows(result)
    business = {pid for pid, label, _ in result if label != "События после среза"}
    print("Кандидаты процесса по типам заявок:", Counter(raw[pid][0]["RequestType"] for pid in business))
    print("По типам:", sorted(Counter(label for _, label, _ in result).items()))
    print(f"Кандидаты: {len(result)} строк, {len({pid for pid, _, _ in result})} заявок. "
          f"Процесс и сроки: {len(business)} заявок.")


if __name__ == "__main__":
    main()
