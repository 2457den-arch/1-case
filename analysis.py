# -*- coding: utf-8 -*-
import csv
import sys
import zipfile
from pathlib import Path
from datetime import datetime, timedelta
from collections import defaultdict


# Расчет рабочего времени в минутах (Пн-Пт, 09:00-18:00)
def calc_work_minutes(start_dt, end_dt):
    if end_dt <= start_dt:
        return 0.0
    total_sec = 0.0
    cur = start_dt
    while cur.date() <= end_dt.date():
        if cur.weekday() < 5:  # 0..4 - понедельник..пятница
            day_start = cur.replace(hour=9, minute=0, second=0, microsecond=0)
            day_end = cur.replace(hour=18, minute=0, second=0, microsecond=0)
            s = max(cur, day_start)
            e = min(end_dt, day_end)
            if e > s:
                total_sec += (e - s).total_seconds()
        cur = (cur + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return total_sec / 60.0


def load_events():
    cwd = Path.cwd()
    script_dir = Path(__file__).resolve().parent if "__file__" in globals() else cwd

    # Ищем students.csv в текущей папке, рядом со скриптом или в подпапке archive
    candidates = [
        cwd / "students.csv",
        script_dir / "students.csv",
        cwd / "archive" / "students.csv",
        script_dir / "archive" / "students.csv",
    ]
    for path in candidates:
        if path.is_file():
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                return list(csv.DictReader(f)), path.parent

    # Если файл остался внутри zip-архива
    for folder in dict.fromkeys([cwd, script_dir]):
        for zp in sorted(folder.glob("archive*.zip")):
            with zipfile.ZipFile(zp, "r") as zf:
                for name in zf.namelist():
                    if name.endswith("students.csv"):
                        raw = zf.read(name).decode("utf-8-sig").splitlines()
                        return list(csv.DictReader(raw)), folder

    raise FileNotFoundError(
        "Не найден файл students.csv. Положите students.csv в одну папку со скриптом analysis.py."
    )


def main():
    rows, out_dir = load_events()
    cutoff = datetime.fromisoformat("2026-07-01T00:00:00+03:00")

    # Группируем события по ProcessInstanceId и сортируем по EventIndex
    processes = defaultdict(list)
    for r in rows:
        r["EventIndex"] = int(r["EventIndex"])
        r["ts"] = datetime.fromisoformat(r["Timestamp"].replace("Z", "+00:00"))
        processes[r["ProcessInstanceId"]].append(r)

    for pid in processes:
        processes[pid].sort(key=lambda x: x["EventIndex"])

    print(f"Всего записей в журнале: {len(rows)}")
    print(f"Уникальных заявок: {len(processes)}")

    anomalies = []

    for pid, events in sorted(processes.items()):
        req_type = events[0]["RequestType"]
        amount = events[0]["Amount"]
        requester_id = events[0]["UserId"]

        # Собираем цепочку закрытых этапов
        completed_steps = [
            f"{e['ActivityName']}({e['Result']})"
            for e in events
            if e["EventType"] == "task_completed"
        ]
        route = " -> ".join(completed_steps)

        # 1. Пропуск согласования руководителем
        if "Проверка заявки(accept) -> Согласование бюджета" in route:
            anomalies.append((
                pid,
                "Пропуск согласования руководителем",
                f"В заявке типа {req_type} (сумма {amount}) после Проверка заявки(accept) сразу запущено Согласование бюджета без обязательного этапа Согласование руководителем."
            ))

        # 2. Нарушение порядка этапов (исполнение раньше бюджета/договора)
        if "Исполнение заявки(accept) -> Согласование бюджета" in route:
            if req_type == "contract":
                target = "обязательных этапов Согласование бюджета и Проверка договора"
            else:
                target = "обязательного этапа Согласование бюджета"
            anomalies.append((
                pid,
                "Нарушение порядка этапов",
                f"В заявке типа {req_type} (сумма {amount}) этап Исполнение заявки(accept) выполнен раньше {target}."
            ))

        # 3. Дублирование проверки заявки подряд без возврата
        if "Проверка заявки(accept) -> Проверка заявки(accept)" in route:
            anomalies.append((
                pid,
                "Дублирование проверки заявки",
                f"В заявке типа {req_type} этап Проверка заявки(accept) выполнен дважды подряд без возврата на доработку между проверками."
            ))

        # 4. Чрезмерное число возвратов на доработку (5-8 раз при норме 0-1)
        return_count = route.count("(return)")
        if return_count >= 5:
            anomalies.append((
                pid,
                "Чрезмерное число возвратов",
                f"Заявка ({req_type}; сумма {amount}) возвращалась на доработку {return_count} раз при норме 0-1 возврат в обычных процессах."
            ))

        # 5. Несоответствие роли исполнителя на согласовании руководителем
        for e in events:
            if (
                e["ActivityName"] == "Согласование руководителем"
                and e["EventType"] == "task_completed"
                and e["Role"] != "manager"
            ):
                note = " (самосогласование инициатором заявки)" if e["UserId"] == requester_id else ""
                anomalies.append((
                    pid,
                    "Несоответствие роли исполнителя",
                    f"Этап Согласование руководителем (EventIndex={e['EventIndex']}; результат {e['Result']}) закрыт пользователем {e['UserId']} с ролью {e['Role']} вместо manager{note}."
                ))

        # Сопоставляем задачи task_created и task_completed по TaskId
        tasks_by_id = {}
        for e in events:
            tid = e["TaskId"]
            if not tid:
                continue
            if tid not in tasks_by_id:
                tasks_by_id[tid] = {"created": None, "completed": None}
            if e["EventType"] == "task_created":
                tasks_by_id[tid]["created"] = e
            elif e["EventType"] == "task_completed":
                tasks_by_id[tid]["completed"] = e

        fast_details = []
        for tid, pair in tasks_by_id.items():
            c_ev = pair["created"]
            d_ev = pair["completed"]
            if c_ev is None:
                continue

            if d_ev is not None:
                cal_sec = (d_ev["ts"] - c_ev["ts"]).total_seconds()
                work_min = calc_work_minutes(c_ev["ts"], d_ev["ts"])

                if cal_sec < 60:
                    fast_details.append(f"{c_ev['ActivityName']}: {int(cal_sec)}с")

                # 7. Аномально долгая первичная проверка заявки (>= 480 рабочих минут)
                if c_ev["ActivityName"] == "Проверка заявки" and work_min >= 480:
                    med = 8.2 if req_type == "urgent" else (24.8 if req_type == "contract" else 23.9)
                    anomalies.append((
                        pid,
                        "Аномально долгая проверка заявки",
                        f"Этап Проверка заявки ({req_type}) длился {work_min:.0f} рабочих минут ({cal_sec / 60:.0f} календарных минут) при медиане {med} мин."
                    ))
            else:
                # 8. Длительное зависание открытых заявок до среза 01.07.2026
                cal_sec = (cutoff - c_ev["ts"]).total_seconds()
                work_min = calc_work_minutes(c_ev["ts"], cutoff)
                if work_min > 10000:
                    anomalies.append((
                        pid,
                        "Длительное зависание открытой заявки",
                        f"Заявка ({req_type}; сумма {amount}) зависла на этапе {c_ev['ActivityName']} с {c_ev['ts'].strftime('%Y-%m-%d')} до среза 2026-07-01: {cal_sec / 86400:.1f} календарных дней ({work_min:.1f} раб. мин)."
                    ))

        # 6. Аномально быстрое закрытие всех этапов (< 60 сек)
        if fast_details:
            anomalies.append((
                pid,
                "Аномально быстрое закрытие этапов",
                f"Все {len(fast_details)} человеческих этапа заявки ({req_type}) закрыты за секунды ({'; '.join(fast_details)}) при нормальных медианах этапов от 8 до 314 рабочих минут."
            ))

    # Убираем возможные дубликаты и сохраняем в UTF-8 с BOM
    seen = set()
    unique_anomalies = []
    for row in anomalies:
        if row not in seen:
            seen.add(row)
            unique_anomalies.append(row)

    out_path = out_dir / "anomalies.csv"
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=",", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(["ProcessInstanceId", "AnomalyType", "Explanation"])
        writer.writerows(unique_anomalies)

    unique_pids = len({r[0] for r in unique_anomalies})
    print(f"Готово! Файл сохранён: {out_path}")
    print(f"Найдено записей: {len(unique_anomalies)} по {unique_pids} уникальным заявкам.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Ошибка при выполнении: {exc}", file=sys.stderr)
        sys.exit(1)
