"""alwaysdata (ASGI) uchun kirish nuqtasi.

Bitta uvicorn jarayoni ikkita ishni bajaradi:
  * Telegram webhook  ->  POST /webhook/<WEBHOOK_SECRET>
  * admin panel va Mini App (Flask)  ->  qolgan barcha yo'llar

Ishga tushirish (alwaysdata sayti «User program»):
    cd /home/calories/aislide && .venv/bin/python -m uvicorn asgi:app --host $IP --port $PORT

Webhook manzili: <PUBLIC_URL>/webhook/<WEBHOOK_SECRET>
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import db_firebase
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.types import Update
from starlette.applications import Starlette
from starlette.middleware.wsgi import WSGIMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Mount, Route

import config
import database as db
from admin_web import app as flask_app
from run import create_dispatcher, _resolve_webapp_url, setup_telegram

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("webhook")

bot: Bot | None = None
dp = None
# Webhook javobi darhol 200 qaytaradi, update esa shu vazifalarda bajariladi.
# Shunday qilib 5-8 daqiqalik hujjat yaratish Telegram'ni kutdirib qo'ymaydi
# va boshqa foydalanuvchilarning xabarlari ham parallel ishlanadi.
_tasks: set[asyncio.Task] = set()


def _webhook_url() -> str:
    if not config.PUBLIC_URL or not config.WEBHOOK_SECRET:
        return ""
    return f"{config.PUBLIC_URL}/webhook/{config.WEBHOOK_SECRET}"


def _bot_off_path() -> str:
    return os.path.join(config.BASE_DIR, "BOT_OFF")


async def _process(update: Update) -> None:
    try:
        await dp.feed_update(bot, update)
    except Exception:
        log.exception("Update bajarilmadi")


async def webhook(request: Request) -> Response:
    """Telegram update'ini qabul qiladi va darhol 200 qaytaradi."""
    secret = request.path_params.get("secret", "")
    if not config.WEBHOOK_SECRET or secret != config.WEBHOOK_SECRET:
        return Response(status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return Response(status_code=400)
    try:
        update = Update.model_validate(payload, context={"bot": bot})
    except Exception as exc:
        # Buzilgan update Telegram tomonidan qayta yuborilmasin.
        log.warning("Update o'qilmadi: %s", exc)
        return Response(status_code=200)
    task = asyncio.create_task(_process(update))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return Response(status_code=200)


async def _install_webhook() -> None:
    # BOT_OFF fayli jarayonni to'xtatmasdan botni jim qiladi: webhook
    # o'rnatilmaydi, Telegram update yubormaydi.
    if os.path.exists(_bot_off_path()):
        log.warning("BOT_OFF fayli bor — webhook o'rnatilmadi, bot to'xtatilgan.")
        return
    url = _webhook_url()
    if not url:
        log.warning("PUBLIC_URL yoki WEBHOOK_SECRET yo'q — webhook o'rnatilmadi. "
                    "webhook_set.py ni qo'lda ishga tushiring.")
        return
    try:
        await bot.set_webhook(
            url,
            secret_token=config.WEBHOOK_SECRET,
            allowed_updates=dp.resolve_used_update_types(),
            drop_pending_updates=False,
        )
        log.info("Webhook o'rnatildi: %s", url)
    except Exception as exc:
        log.error("Webhook o'rnatilmadi: %s", exc)


@asynccontextmanager
async def lifespan(_: Starlette):
    global bot, dp
    if not config.BOT_TOKEN:
        log.error("BOT_TOKEN yo'q — .env ni to'ldiring.")
        yield
        return
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = create_dispatcher(bot)
    await db.get_db()
    log.info("Database tayyor: %s", config.DB_PATH)
    if db_firebase.db:
        log.info("Firebase ulandi")
    else:
        log.warning("Firebase ulanmadi — firebase_key.json yo'q")
    try:
        me = await bot.get_me()
        log.info("Bot: @%s (id=%s)", me.username, me.id)
    except Exception as exc:
        log.error("Telegram'ga ulanib bo'lmadi: %s", exc)
    await _install_webhook()
    if not os.path.exists(_bot_off_path()):
        await _resolve_webapp_url(bot)
        if config.WEBAPP_URL:
            try:
                await setup_telegram(bot, config.WEBAPP_URL)
            except Exception as exc:
                log.warning("Mini App tugmasi o'rnatilmadi: %s", exc)
        else:
            log.warning("WEBAPP_URL sozlanmagan — Mini App tugmasi ko'rinmaydi.")
    try:
        yield
    finally:
        for task in list(_tasks):
            task.cancel()
        try:
            await bot.session.close()
        except Exception:
            pass


flask_wsgi = WSGIMiddleware(flask_app)

routes = [
    Route("/webhook/{secret}", webhook, methods=["POST"]),
    Route("/health", lambda request: Response("OK", status_code=200)),
]
# Sayt domendagi yo'l ostida tursa (masalan calories.alwaysdata.net/aislide)
# prefiks bilan ham, prefikssiz ham ishlaydi.
if config.SITE_PREFIX:
    routes.append(Route(f"{config.SITE_PREFIX}/webhook/{{secret}}", webhook, methods=["POST"]))
    routes.append(Mount(config.SITE_PREFIX, app=flask_wsgi))
routes.append(Mount("/", app=flask_wsgi))

app = Starlette(routes=routes, lifespan=lifespan)
