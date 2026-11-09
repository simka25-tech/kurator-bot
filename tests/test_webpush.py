"""Тесты веб-уведомлений. Запуск из корня проекта: python -m unittest discover -s tests -v

Настоящие шифрование и подпись VAPID, настоящий HTTP-сервер приложения; подменён только
выход в интернет (requests.post), поэтому тесты ничего никуда не отправляют.
"""
import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["BOT_TOKEN"] = ""
os.environ["CURATOR_IDS"] = ""
os.environ["WEBAPP_URL"] = "https://example.com"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bot"))

import http_ece
import requests
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import webpush
from api import build_app
from db import DB

STAFF = -7_000_000_000_001
STUDENT = -8_000_000_000_001
STUDENT2 = -8_000_000_000_002


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def browser(name: str) -> dict:
    """То, что браузер присылает при подписке: настоящая пара ключей и секрет."""
    key = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    return {"private": key, "auth_raw": auth,
            "sub": {"endpoint": f"https://fcm.googleapis.com/fcm/send/{name}",
                    "keys": {"p256dh": b64(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)),
                             "auth": b64(auth)}}}


def response(status: int) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = b""
    return r


class EndpointTest(unittest.TestCase):
    def test_allowed(self):
        for url in ("https://fcm.googleapis.com/fcm/send/x", "https://updates.push.services.mozilla.com/wpush/v2/x",
                    "https://wns2-par02p.notify.windows.com/w/?token=x", "https://web.push.apple.com/x"):
            self.assertTrue(webpush.endpoint_allowed(url), url)

    def test_rejected(self):
        for url in ("http://fcm.googleapis.com/x", "https://127.0.0.1/x", "https://localhost/x", "https://169.254.169.254/latest",
                    "https://fcm.googleapis.com.evil.com/x", "https://evilpush.apple.com/x", "https://user@fcm.googleapis.com/x",
                    "https://fcm.googleapis.com:8443/x", "https://[bad/x", "file:///etc/passwd", ""):
            self.assertFalse(webpush.endpoint_allowed(url), url)


class WebPushTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        self.gid = self.db.create_group("Группа", "UTC", STAFF, "Староста", None)["id"]
        self.db.add_students(self.gid, ["Иванов Иван", "Петров Пётр"])
        for st, uid in zip(self.db.students(self.gid), (STUDENT, STUDENT2)):
            self.db.x("UPDATE students SET tg_id=? WHERE id=?", (uid, st["id"]))
            self.db.x("INSERT INTO members(tg_id, group_id, role, full_name, username) VALUES (?,?,?,?,?)",
                      (uid, self.gid, "student", st["full_name"], None))
        self.tokens = {u: self.db.new_app_session(u, "Имя") for u in (STAFF, STUDENT, STUDENT2)}
        self.client = TestClient(TestServer(build_app(self.db, None, "", "UTC", "")))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.db.conn.close()
        self.tmp.cleanup()

    def auth(self, uid: int) -> dict:
        return {"Authorization": "Bearer " + self.tokens[uid]}

    async def subscribe(self, uid: int, name: str) -> dict:
        b = browser(name)
        r = await self.client.post("/api/push/web/subscribe", json={"subscription": b["sub"]}, headers=self.auth(uid))
        self.assertEqual(r.status, 200, await r.text())
        return b

    async def test_key_needs_login_and_stays_the_same(self):
        self.assertEqual((await self.client.get("/api/push/web/key")).status, 401)
        k1 = (await (await self.client.get("/api/push/web/key", headers=self.auth(STUDENT))).json())["key"]
        k2 = (await (await self.client.get("/api/push/web/key", headers=self.auth(STAFF))).json())["key"]
        self.assertEqual(k1, k2)
        raw = base64.urlsafe_b64decode(k1 + "=" * (-len(k1) % 4))
        self.assertEqual((len(raw), raw[0]), (65, 4))    # несжатая точка P-256 — такую ждёт браузер

    async def test_subscribe_rejects_foreign_address(self):
        b = browser("x")
        b["sub"]["endpoint"] = "https://127.0.0.1/admin"
        r = await self.client.post("/api/push/web/subscribe", json={"subscription": b["sub"]}, headers=self.auth(STUDENT))
        self.assertEqual(r.status, 400)
        self.assertEqual(self.db.web_push_subs(self.gid), [])

    async def test_logout_stops_notifications(self):
        await self.subscribe(STUDENT, "a")
        self.assertEqual(len(self.db.web_push_subs(self.gid)), 1)
        self.db.app_logout(self.tokens[STUDENT])
        self.assertEqual(self.db.web_push_subs(self.gid), [])
        self.db.prune_web_push()
        self.assertEqual(self.db.q("SELECT * FROM web_push_subs"), [])

    async def test_unsubscribe_only_own(self):
        b = await self.subscribe(STUDENT, "a")
        r = await self.client.post("/api/push/web/unsubscribe", json={"endpoint": b["sub"]["endpoint"]}, headers=self.auth(STUDENT2))
        self.assertEqual(r.status, 200)
        self.assertEqual(len(self.db.web_push_subs(self.gid)), 1)
        await self.client.post("/api/push/web/unsubscribe", json={"endpoint": b["sub"]["endpoint"]}, headers=self.auth(STUDENT))
        self.assertEqual(self.db.web_push_subs(self.gid), [])

    async def test_feed_delivered_encrypted_to_right_people(self):
        student = await self.subscribe(STUDENT, "student")
        await self.subscribe(STAFF, "staff")
        await webpush.flush_feed(self.db)              # первый запуск только ставит курсор
        self.db.add_feed(self.gid, "announce", "📢 Объявление", "Пары не будет", author=STAFF)
        with mock.patch("requests.post", return_value=response(201)) as post:
            await webpush.flush_feed(self.db)
        self.assertEqual(post.call_count, 1)           # автору не отправляем
        args, kw = post.call_args
        self.assertEqual(args[0], student["sub"]["endpoint"])
        self.assertTrue(kw["headers"]["Authorization"].startswith("vapid "))
        self.assertNotIn("Пары не будет".encode(), kw["data"])
        plain = http_ece.decrypt(kw["data"], private_key=student["private"], auth_secret=student["auth_raw"], version="aes128gcm")
        got = json.loads(plain)
        self.assertEqual((got["title"], got["body"]), ("📢 Объявление", "Пары не будет"))
        with mock.patch("requests.post", return_value=response(201)) as post:
            await webpush.flush_feed(self.db)
        self.assertEqual(post.call_count, 0)           # повторно не отправляем

    async def test_targeted_feed_only_to_target(self):
        await self.subscribe(STUDENT, "s1")
        await self.subscribe(STUDENT2, "s2")
        await webpush.flush_feed(self.db)
        self.db.add_feed(self.gid, "hw_due", "Завтра сдавать", "x", target=STUDENT2)
        with mock.patch("requests.post", return_value=response(201)) as post:
            await webpush.flush_feed(self.db)
        self.assertEqual([c.args[0].rsplit("/", 1)[1] for c in post.call_args_list], ["s2"])

    async def test_dead_subscription_removed(self):
        await self.subscribe(STUDENT, "dead")
        await self.subscribe(STUDENT2, "busy")
        def reply(url, **kw):
            return response(410 if url.endswith("dead") else 500)
        with mock.patch("requests.post", side_effect=reply):
            sent = await webpush.send_many(self.db, self.db.web_push_subs(self.gid), "t", "b", "tag")
        self.assertEqual(sent, 1)                      # 500 — временный сбой: подписку оставляем
        self.assertEqual([s["tg_id"] for s in self.db.web_push_subs(self.gid)], [STUDENT2])

    async def test_poll_skips_answered(self):
        await self.subscribe(STUDENT, "s1")
        await self.subscribe(STUDENT2, "s2")
        await self.subscribe(STAFF, "staff")
        answered = self.db.student_by_tg(STUDENT)["id"]
        group, lesson = self.db.group(self.gid), {"id": 1}
        with mock.patch.object(self.db, "marks", return_value={answered: "P"}), \
                mock.patch("requests.post", return_value=response(201)) as post:
            n = await webpush.send_poll(self.db, group, lesson, "2026-11-09", "Матем в 09:00", "Будешь?", 600)
        self.assertEqual(n, 1)
        self.assertTrue(post.call_args.args[0].endswith("s2"))
        self.assertEqual(post.call_args.kwargs["headers"]["Urgency"], "high")

    async def test_service_worker_and_manifest_served(self):
        r = await self.client.get("/sw.js")
        self.assertEqual(r.status, 200)
        self.assertIn("javascript", r.headers["Content-Type"])
        self.assertEqual(r.headers["Cache-Control"], "no-cache")
        r = await self.client.get("/static/manifest.webmanifest")
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(await r.text())["display"], "standalone")

    async def test_no_library_keeps_server_working(self):
        with mock.patch.object(webpush, "_available", False):
            self.assertEqual(await webpush.send_many(self.db, [{"endpoint": "x"}], "t", "b", "tag"), 0)
            r = await self.client.get("/api/push/web/key", headers=self.auth(STUDENT))
            self.assertEqual(r.status, 503)
            await asyncio.wait_for(webpush.worker(self.db), 1)   # задача завершается сама, не падает


if __name__ == "__main__":
    unittest.main()
