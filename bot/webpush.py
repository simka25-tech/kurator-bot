"""Web Push: уведомления в браузер, даже когда сайт закрыт.

Подписка привязана к сессии входа: после выхода из аккаунта уведомления на этот браузер не идут.
Источники: лента событий (объявления, переносы, задания, сводки — см. flush_feed) и опросы перед парой.
Содержимое шифруется ключами браузера, почтовый сервис (Google, Apple, Mozilla) его не видит.
"""
import asyncio
import base64
import json
import logging
import os
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# Сервер сам обращается к адресу из подписки, поэтому принимаем только адреса известных сервисов:
# иначе через подписку можно было бы заставить сервер ходить во внутреннюю сеть (SSRF).
ALLOWED_HOSTS = {"fcm.googleapis.com", "android.googleapis.com"}
ALLOWED_SUFFIXES = (".push.services.mozilla.com", ".notify.windows.com", ".push.apple.com")

FEED_CURSOR = "webpush_feed_id"
FEED_TTL = 24 * 3600
FLUSH_EVERY = 10
PARALLEL = 10

_available: bool | None = None


def available() -> bool:
    """Установлен ли pywebpush. Без него сайт и бот работают, просто нет уведомлений в браузер."""
    global _available
    if _available is None:
        try:
            import pywebpush  # noqa: F401
            _available = True
        except ImportError:
            log.warning("pywebpush не установлен — уведомления в браузер отключены")
            _available = False
    return _available


def endpoint_allowed(endpoint: str) -> bool:
    try:
        u = urlsplit(endpoint)
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.username or u.password or port not in (None, 443):
        return False
    return host in ALLOWED_HOSTS or host.endswith(ALLOWED_SUFFIXES)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def vapid_keys(db) -> dict:
    """Ключи сервера создаются один раз и хранятся в базе: при их смене все подписки перестанут работать."""
    keys = db.setting("vapid")
    if keys:
        return keys
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = ec.generate_private_key(ec.SECP256R1())
    keys = {"private": _b64(key.private_numbers().private_value.to_bytes(32, "big")),
            "public": _b64(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))}
    db.set_setting("vapid", keys)
    return keys


def _contact() -> str:
    url = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    return url if url.startswith("https://") else "mailto:admin@example.com"


def _post(sub: dict, data: str, ttl: int, urgency: str, private_key: str, contact: str) -> bool:
    """Отправка одной подписке (в отдельном потоке). False — подписка больше не действует."""
    from pywebpush import WebPushException, webpush
    host = urlsplit(sub["endpoint"]).hostname
    try:
        webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                data=data, vapid_private_key=private_key, vapid_claims={"sub": contact},
                ttl=ttl, timeout=10, headers={"Urgency": urgency})
    except WebPushException as e:
        status = e.response.status_code if e.response is not None else None
        if status in (404, 410):
            return False
        log.warning("web push to %s failed: %s", host, status)
    except Exception as e:
        log.warning("web push to %s failed: %s", host, type(e).__name__)
    return True


async def send_many(db, subs: list[dict], title: str, body: str | None, tag: str,
                    ttl: int = FEED_TTL, urgency: str = "normal") -> int:
    """Рассылает уведомление, удаляет отключённые подписки. Возвращает число отправленных."""
    if not subs or not available():
        return 0
    data = json.dumps({"title": title[:120], "body": (body or "")[:300], "tag": tag, "url": "/"}, ensure_ascii=False)
    private, contact = vapid_keys(db)["private"], _contact()
    limit = asyncio.Semaphore(PARALLEL)

    async def one(sub: dict) -> bool:
        async with limit:
            return await asyncio.to_thread(_post, sub, data, ttl, urgency, private, contact)

    alive = await asyncio.gather(*(one(s) for s in subs))
    for sub, is_alive in zip(subs, alive):
        if not is_alive:
            db.delete_web_push(sub["endpoint"])
    return sum(alive)


async def send_poll(db, group: dict, lesson: dict, d: str, title: str, body: str, ttl: int) -> int:
    """Опрос перед парой — только студентам, которые ещё не ответили."""
    subs = db.web_push_subs(group["id"])
    if not subs:
        return 0
    marks = db.marks(lesson["id"], d)
    waiting = {s["tg_id"] for s in db.students(group["id"]) if s["tg_id"] and s["id"] not in marks}
    return await send_many(db, [s for s in subs if s["tg_id"] in waiting], title, body,
                           f"poll:{lesson['id']}:{d}", ttl=max(60, ttl), urgency="high")


async def flush_feed(db) -> None:
    """Новые события ленты → подписчикам. Курсор двигаем до отправки: лучше пропустить, чем прислать дважды."""
    last = db.setting(FEED_CURSOR)
    if last is None:                       # первый запуск: старые события не рассылаем
        db.set_setting(FEED_CURSOR, db.feed_last())
        return
    rows = db.q("SELECT id, group_id, target, author, title, body FROM feed WHERE id > ? ORDER BY id LIMIT 50", (last,))
    if not rows:
        return
    db.set_setting(FEED_CURSOR, rows[-1]["id"])
    if db.lock():
        return
    for r in rows:
        subs = [s for s in db.web_push_subs(r["group_id"])
                if (r["target"] is None or r["target"] == s["tg_id"]) and r["author"] != s["tg_id"]]
        await send_many(db, subs, r["title"], r["body"], f"feed:{r['id']}")


async def worker(db) -> None:
    if not available():
        return
    while True:
        try:
            await flush_feed(db)
        except Exception:
            log.exception("web push worker failed")
        await asyncio.sleep(FLUSH_EVERY)
