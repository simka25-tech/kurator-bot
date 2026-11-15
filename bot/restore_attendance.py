"""Возвращает отметки посещаемости, стёртые при удалении пар из расписания (до исправления удаление пары
удаляло и все отметки по ней), из резервной копии базы. Ничего существующего не меняет: только добавляет
недостающие пары (сразу как «удалённые из расписания») и их отметки.

Сначала посмотреть, что вернётся (база не меняется):
    sudo -u kurator /opt/kurator/.venv/bin/python /opt/kurator/bot/restore_attendance.py /opt/kurator/backups/kurator-20261114-030000.db
Затем вернуть:
    sudo -u kurator /opt/kurator/.venv/bin/python /opt/kurator/bot/restore_attendance.py /opt/kurator/backups/kurator-20261114-030000.db --apply

Берите самую свежую копию, сделанную ДО изменения расписания.
"""
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

LESSON_COLS = ("id", "group_id", "weekday", "t_start", "t_end", "subject", "kind", "room", "teacher", "parity", "note", "date")
MARK_COLS = ("lesson_id", "date", "student_id", "status", "source", "reason", "file_id", "marked_by", "marked_at")


def restore(db_path: str, backup_path: str, apply: bool) -> dict:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("ATTACH DATABASE ? AS bak", (backup_path,))
    bak_cols = {r["name"] for r in con.execute("PRAGMA bak.table_info(lessons)")}
    cols = [c for c in LESSON_COLS if c in bak_cols]
    bak_mark_cols = {r["name"] for r in con.execute("PRAGMA bak.table_info(attendance)")}
    mark_cols = [c for c in MARK_COLS + ("file_path",) if c in bak_mark_cols]
    lessons = con.execute(
        f"SELECT {', '.join(cols)} FROM bak.lessons b WHERE b.id NOT IN (SELECT id FROM main.lessons) "
        "AND b.group_id IN (SELECT id FROM main.groups)").fetchall()
    lids = [l["id"] for l in lessons]
    marks = []
    if lids:
        q = ",".join("?" * len(lids))
        marks = con.execute(
            f"SELECT {', '.join(mark_cols)} FROM bak.attendance a WHERE a.lesson_id IN ({q}) "
            "AND a.student_id IN (SELECT id FROM main.students)", lids).fetchall()
    names = {r["id"]: r["full_name"] for r in con.execute("SELECT id, full_name FROM main.students")}
    per_student = Counter(names.get(m["student_id"], "?") for m in marks)
    if apply and lessons:
        now = int(time.time())
        con.execute("BEGIN")
        for l in lessons:
            con.execute(f"INSERT INTO main.lessons({', '.join(cols)}, deleted_at) VALUES ({','.join('?' * len(cols))}, ?)",
                        (*[l[c] for c in cols], now))
        con.executemany(f"INSERT OR IGNORE INTO main.attendance({', '.join(mark_cols)}) VALUES ({','.join('?' * len(mark_cols))})",
                        [tuple(m) for m in marks])
        con.execute("COMMIT")
    con.execute("DETACH DATABASE bak")
    con.close()
    return {"lessons": len(lessons), "marks": len(marks), "per_student": per_student}


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--apply"]
    if len(args) != 1 or not Path(args[0]).is_file():
        print(__doc__)
        return 2
    from config import load_config
    from db import DB
    db_path = load_config().db_path
    DB(db_path).conn.close()                       # добавит колонку deleted_at, если база ещё старая
    apply = "--apply" in sys.argv
    res = restore(db_path, args[0], apply)
    print(f"Пар, которых нет в текущей базе: {res['lessons']}, отметок по ним: {res['marks']}")
    for name, n in sorted(res["per_student"].items()):
        print(f"   {name}: {n}")
    if not res["lessons"]:
        print("Возвращать нечего — в этой копии нет удалённых пар.")
    elif apply:
        print("Готово: отметки возвращены, в расписании эти пары не появятся. Серии и статистика пересчитаются сами.")
    else:
        print("Это проверка — база не изменена. Чтобы вернуть, добавьте --apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
