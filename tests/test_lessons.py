"""Изменение расписания не должно стирать посещаемость (и серии студентов).
Запуск из корня проекта: python -m unittest discover -s tests -v
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

os.environ["BOT_TOKEN"] = ""
os.environ["CURATOR_IDS"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bot"))

from aiohttp.test_utils import TestClient, TestServer

import features
import restore_attendance
from api import build_app
from db import DB

HEAD = -7_000_000_000_011
START = date(2026, 9, 1)


class LessonsKeepHistoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        self.db = DB(self.path)
        self.gid = self.db.create_group("Группа", "UTC", HEAD, "Староста", None)["id"]
        self.db.add_students(self.gid, ["Мухин Артём"])
        self.sid = self.db.students(self.gid)[0]["id"]
        lesson = {"weekday": 0, "t_start": "09:00", "t_end": "10:30", "subject": "Математика", "parity": 0}
        self.math = self.db.save_lesson(self.gid, lesson)
        self.phys = self.db.save_lesson(self.gid, dict(lesson, t_start="10:40", t_end="12:10", subject="Физика"))
        for i in range(20):                       # 40 пар подряд без пропусков: по две в день
            d = (START + timedelta(days=i)).isoformat()
            self.db.set_marks(self.math, d, {self.sid: "P"}, HEAD)
            self.db.set_marks(self.phys, d, {self.sid: "P"}, HEAD)
        self.token = self.db.new_app_session(HEAD, "Староста")

    async def asyncTearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def streak(self, db=None) -> int:
        recs = features.student_records(db or self.db, self.sid, "2026-01-01", "2026-12-31")
        return features.streaks(recs)[0]

    def marks_count(self) -> int:
        return self.db.q1("SELECT COUNT(*) AS n FROM attendance WHERE student_id=?", (self.sid,))["n"]

    async def test_streak_is_40_before(self):
        self.assertEqual(self.streak(), 40)

    async def test_delete_lesson_via_api_keeps_marks_and_streak(self):
        client = TestClient(TestServer(build_app(self.db, None, "", "UTC", "")))
        await client.start_server()
        try:
            r = await client.delete(f"/api/lessons/{self.math}", headers={"Authorization": "Bearer " + self.token})
            self.assertEqual(r.status, 200, await r.text())
        finally:
            await client.close()
        self.assertEqual([l["subject"] for l in self.db.lessons(self.gid)], ["Физика"])   # из расписания убрана
        self.assertEqual(self.marks_count(), 40)                                        # отметки на месте
        self.assertEqual(self.streak(), 40)
        self.assertIsNotNone(self.db.lesson(self.gid, self.math))                        # журнал дня её покажет

    async def test_schedule_reimport_keeps_marks(self):
        for old in self.db.lessons(self.gid, include_oneoff=False):    # то же, что делает импорт из Excel
            self.db.delete_lesson(self.gid, old["id"])
        self.db.save_lesson(self.gid, {"weekday": 1, "t_start": "09:00", "t_end": "10:30", "subject": "Химия", "parity": 0})
        self.assertEqual([l["subject"] for l in self.db.lessons(self.gid)], ["Химия"])
        self.assertEqual(self.streak(), 40)

    async def test_changes_of_deleted_lesson_hidden(self):
        lesson = self.db.lesson(self.gid, self.math)
        self.db.set_change(self.gid, lesson, "2026-10-05", "cancel", {"tg_id": HEAD, "full_name": "Староста"})
        self.assertEqual(len(self.db.changes_between(self.gid, "2026-10-01", "2026-10-31")), 1)
        self.db.delete_lesson(self.gid, self.math)
        self.assertEqual(self.db.changes_between(self.gid, "2026-10-01", "2026-10-31"), [])

    async def test_restore_from_backup_after_old_hard_delete(self):
        backup = os.path.join(self.tmp.name, "kurator-backup.db")
        self.db.backup_to(backup)
        # так удаляла пару старая версия — каскадом вместе со всеми отметками
        self.db.conn.execute("PRAGMA foreign_keys=ON")
        self.db.x("DELETE FROM lessons WHERE id=?", (self.math,))
        self.assertEqual(self.marks_count(), 20)
        self.assertLess(self.streak(), 40)

        dry = restore_attendance.restore(self.path, backup, apply=False)
        self.assertEqual((dry["lessons"], dry["marks"]), (1, 20))
        self.assertEqual(dict(dry["per_student"]), {"Мухин Артём": 20})
        self.assertEqual(self.marks_count(), 20)                     # проверка базу не меняет

        restore_attendance.restore(self.path, backup, apply=True)
        fresh = DB(self.path)
        try:
            self.assertEqual(self.streak(fresh), 40)
            self.assertEqual([l["subject"] for l in fresh.lessons(self.gid)], ["Физика"])   # в расписание не вернулась
            self.assertIsNotNone(fresh.lesson(self.gid, self.math)["deleted_at"])
        finally:
            fresh.conn.close()
        again = restore_attendance.restore(self.path, backup, apply=True)
        self.assertEqual(again["lessons"], 0)                       # повторный запуск ничего не дублирует

    async def test_old_database_gets_column(self):
        self.db.conn.close()
        con = sqlite3.connect(self.path)
        con.execute("ALTER TABLE lessons DROP COLUMN deleted_at")    # база с сервера до исправления
        con.commit()
        con.close()
        self.db = DB(self.path)
        self.assertEqual(len(self.db.lessons(self.gid)), 2)
        self.db.delete_lesson(self.gid, self.math)
        self.assertEqual(self.streak(), 40)


if __name__ == "__main__":
    unittest.main()
