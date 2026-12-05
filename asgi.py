"""alwaysdata (ASGI) uchun kirish nuqtasi.

Bitta uvicorn jarayoni ikkita ishni bajaradi:
  * Telegram webhook  ->  POST /webhook/<WEBHOOK_SECRET>
  * admin panel va Mini App (Flask)  ->  qolgan barcha yo'llar

Ishga tushirish (SSH):
    cd /home/calories/aislide && .venv/bin/uvicorn asgi:app --host $IP --port $PORT

alwaysdata panelida (Web > Sites > Add a site):
    Type      : User program
    Command   : cd /home/calories/aislide && .venv/bin/uvicorn asgi:app --host $IP --port $PORT
    Address   : aislide.calories.alwaysdata.net

Webhook manzili: https://<address>/webhook/<WEBHOOK_SECRET>
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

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
from run import create_dispatcher, set_menu_button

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
    if bot is None or dp is None:
        # Jarayon hali ishga tushmagan (restart payti). Update'ni 200 bilan
        # «qabul qilindi» deb yo'qotmaymiz: 503 bilan javob berilsa Telegram
        # uni qayta yuboradi va foydalanuvchi bosgan /start yo'qolmaydi.
        return Response(status_code=503)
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
    # o'rnatilmaydi, Telegram update yubormaydi. Boshqa serverda (masalan
    # Render) bot ishlab turganda bu sayt uning webhook'ini o'g'irlamasligi
    # uchun kerak. Qaytarish: faylni o'chirish va saytni qayta ishga tushirish.
    if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "BOT_OFF")):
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
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = create_dispatcher(bot)
    await db.get_db()
    log.info("Database tayyor: %s", config.DB_PATH)
    try:
        me = await bot.get_me()
        log.info("Bot: @%s (id=%s)", me.username, me.id)
    except Exception as exc:
        log.error("Telegram'ga ulanib bo'lmadi: %s", exc)
    await _install_webhook()
    if config.WEBAPP_URL:
        try:
            await set_menu_button(bot, config.WEBAPP_URL)
            log.info("Mini App tugmasi: %s/app", config.WEBAPP_URL)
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
]
# alwaysdata sayti manzilga yo'l qo'shib beriladi (masalan
# calories.alwaysdata.net/aislide). Prefiks bilan ham, prefikssiz ham ishlashi
# uchun ikkala variant ro'yxatga olinadi: hosting prefiksni olib tashlasa ham,
# tashlamasa ham bot va Mini App ishlayveradi.
if config.SITE_PREFIX:
    routes.append(Route(f"{config.SITE_PREFIX}/webhook/{{secret}}", webhook, methods=["POST"]))
    routes.append(Mount(config.SITE_PREFIX, app=flask_wsgi))
routes.append(Mount("/", app=flask_wsgi))

app = Starlette(routes=routes, lifespan=lifespan)
