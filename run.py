"""Ai Slide Bot — asosiy ishga tushirish fayli.
Ishga tushirish: python run.py
"""
import db_firebase
import asyncio
import logging
from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession

import config
import database as db
from handlers import user, creation, admin, checker
from admin_web import start_web_thread
from fsm_storage import SQLiteStorage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")


class AccessMiddleware(BaseMiddleware):
    """Admin bloklagan foydalanuvchini hech qanday handler'ga o'tkazmaydi.

    Bloklash admin panelda bitta tugma bilan qo'yiladi; foydalanuvchi qaysi
    tugmani yoki buyruqni bosmasin, faqat blok haqidagi xabarni oladi.
    """

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user and user.id != config.ADMIN_ID:
            try:
                row = await db.get_user(user.id)
            except Exception:
                row = None
            blocked = False
            if row is not None:
                try:
                    blocked = bool(row["blocked"])
                except (IndexError, KeyError):
                    blocked = False
            if blocked:
                from texts import t
                lang = row["lang"] if row and row["lang"] in (
                    "uz", "ru", "en", "tr", "de", "fr") else "uz"
                try:
                    await event.answer(t("blocked_user", lang))
                except Exception:
                    pass
                return None
        return await handler(event, data)


async def _resolve_webapp_url(bot):
    """Mini App uchun public HTTPS manzil: WEBAPP_URL -> Render domeni -> webhook domeni.

    Telegram web_app tugmasi faqat https:// manzil bilan ko'rinadi, shuning uchun
    qo'lda sozlanmagan bo'lsa botning o'z webhook manzilidan domen olinadi.
    """
    if config.WEBAPP_URL:
        return config.WEBAPP_URL
    try:
        info = await bot.get_webhook_info()
        url = (info.url or "").strip()
    except Exception as e:
        log.warning("Webhook manzilini olib bo'lmadi: %s", e)
        return ""
    if not url.startswith("https://"):
        return ""
    origin = "/".join(url.split("/")[:3])
    config.WEBAPP_URL = origin.rstrip("/")
    log.info("Mini App manzili webhook domenidan olindi: %s", config.WEBAPP_URL)
    return config.WEBAPP_URL


async def _notify_admin(bot, text):
    try:
        if config.ADMIN_ID:
            await bot.send_message(int(config.ADMIN_ID), text)
    except Exception:
        pass


def create_dispatcher(bot):
    """Router, middleware va xato handler'i bilan Dispatcher yasaydi.

    Polling (`run.py`) ham, webhook (`asgi.py`) ham shu funksiyani ishlatadi —
    ikkala rejimda xatti-harakat bir xil bo'lishi uchun.
    """
    # Holat SQLite'da: sayt jarayoni qayta ishga tushsa ham foydalanuvchi
    # tugma bosgan bosqich yo'qolmaydi (masalan, dizayn tanlash bosqichi).
    dp = Dispatcher(storage=SQLiteStorage())
    access = AccessMiddleware()
    dp.message.middleware(access)
    dp.callback_query.middleware(access)

    @dp.errors()
    async def on_handler_error(event):
        """Har qanday handler xatosi foydalanuvchiga xabar bo'lib qaytadi.

        Ilgari generate() xato bersa "Yaratilmoqda..." xabari shundayligicha
        qolib, foydalanuvchiga hech narsa kelmasdi.
        """
        exc = event.exception
        log.exception("Handler xatosi: %s: %s", type(exc).__name__, exc)

        upd = event.update
        user = getattr(upd.message, "from_user", None) or getattr(
            getattr(upd, "callback_query", None), "from_user", None)
        target = upd.message or getattr(getattr(upd, "callback_query", None), "message", None)
        lang = "uz"
        try:
            if user:
                row = await db.get_user(user.id)
                if row and row["lang"] in ("uz", "ru", "en", "tr", "de", "fr"):
                    lang = row["lang"]
        except Exception:
            pass
        try:
            from texts import t
            from keyboards import main_kb
            text = t("gen_error", lang)
            if target is not None:
                try:
                    await target.answer(text, reply_markup=main_kb(lang))
                except Exception:
                    if user:
                        await bot.send_message(user.id, text, reply_markup=main_kb(lang))
        except Exception as send_err:
            log.warning("Xato xabarini yuborib bo'lmadi: %s", send_err)
        await _notify_admin(bot, f"⚠️ Handler xatosi ({type(exc).__name__}): {str(exc)[:400]}")
        return True

    dp.include_router(admin.router)
    dp.include_router(checker.router)
    dp.include_router(creation.router)
    dp.include_router(user.router)
    return dp


async def set_menu_button(bot, webapp_url):
    """Chat input yonidagi Mini App tugmasi va buyruqlar ro'yxati."""
    from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
        text=config.MINI_APP_TEXT,
        web_app=WebAppInfo(url=webapp_url + "/app"),
    ))
    await bot.set_my_commands([
        BotCommand(command="start", description="Boshlash — asosiy menyu"),
        BotCommand(command="app", description="📱 Mini App — barcha xizmatlar"),
        BotCommand(command="chat", description="💬 AI Chat — savol-javob"),
        BotCommand(command="price", description="💲 Narxlar va bepul limit"),
        BotCommand(command="balance", description="💰 Balans holati"),
        BotCommand(command="buy", description="💳 Balansni to'ldirish"),
        BotCommand(command="referral", description="🎁 Referal — do'st taklif qilish"),
        BotCommand(command="help", description="❓ Yordam — qanday ishlaydi"),
    ])


async def setup_telegram(bot, webapp_url):
    """Mini App tugmasi, buyruqlar va bot tavsifini Telegram'da o'rnatadi."""
    await set_menu_button(bot, webapp_url)
    try:
        from texts import t as _t
        limit = await db.get_daily_limit()
        await bot.set_my_short_description(
            short_description=_t("bot_short_description", "uz", limit=limit))
        await bot.set_my_description(
            description=_t("bot_description", "uz", limit=limit))
        try:
            await bot.set_my_short_description(
                short_description=_t("bot_short_description", "ru", limit=limit),
                language_code="ru")
            await bot.set_my_description(
                description=_t("bot_description", "ru", limit=limit),
                language_code="ru")
        except Exception as ru_exc:
            log.warning("Rus tilidagi tavsif o'rnatilmadi: %s", ru_exc)
        log.info("Bot tavsifi yangilandi (uz/ru).")
    except Exception as desc_exc:
        log.warning("Bot tavsifi o'rnatilmadi: %s", desc_exc)
    log.info("Mini App menyu tugmasi o'rnatildi: %s/app", webapp_url)


async def main():
    if not config.BOT_TOKEN:
        log.error("BOT_TOKEN muhit o'zgaruvchisi sozlanmagan. .env yoki hosting Environment Variables ichida kiriting.")
        return
    if not config.WEB_ADMIN_PASSWORD:
        log.warning("WEB_ADMIN_PASSWORD sozlanmagan: web-admin login vaqtincha yopiq bo'ladi.")
    await db.get_db()
    log.info("Database initialized: %s", config.DB_PATH)
    # Firebase-ga ulanish (agar kalit fayl bo'lsa)
    if db_firebase.db:
        log.info("Firebase ulandi: foydalanuvchilar va harakatlar saqlanadi")
    else:
        log.warning("Firebase ulanmadi — firebase_key.json yo'q")
    log.info("Database initialized: %s", config.DB_PATH)

    session = AiohttpSession(proxy=config.PROXY_URL) if config.PROXY_URL else None
    if session:
        log.info("Proxy ishlatilmoqda: %s", config.PROXY_URL)

    bot = Bot(token=config.BOT_TOKEN, session=session,
              default=DefaultBotProperties(parse_mode="HTML"))
    dp = create_dispatcher(bot)

    try:
        start_web_thread()
        log.info("Web admin server ishga tushirishga yuborildi (port=%s). Maxfiy parol logga chiqarilmaydi.", config.WEB_ADMIN_PORT)
    except Exception as e:
        log.warning("Web panel ishga tushmadi: %s", e)

    try:
        me = await bot.get_me()
    except Exception as e:
        log.error("Telegram'ga ulanib bo'lmadi: %s", e)
        log.error("YECHIM: VPN yoqing yoki config.py da PROXY_URL o'rnating.")
        return

    log.info("Bot ishga tushdi: @%s (id=%s). Admin: %s", me.username, me.id, config.ADMIN_ID)

    # Dizayn kartochkalari birinchi tanlovdayoq tayyor turishi uchun ular fon
    # oqimida oldindan chiziladi (PIL ishi — event loop'ni bloklamaydi).
    try:
        import threading
        from design_preview import prewarm_previews
        threading.Thread(target=prewarm_previews, daemon=True).start()
    except Exception as e:
        log.warning("Dizayn preview'lari oldindan tayyorlanmadi: %s", e)

    # Mini App: chat input yonidagi "Ilova" tugmasi
    await _resolve_webapp_url(bot)
    if config.WEBAPP_URL:
        try:
            await setup_telegram(bot, config.WEBAPP_URL)
        except Exception as e:
            log.warning("Mini App menyu tugmasi o'rnatilmadi: %s", e)
            await _notify_admin(bot, (
                "⚠️ Mini App tugmasi o'rnatilmadi.\n"
                f"Manzil: {config.WEBAPP_URL}/app\n"
                f"Sabab: {e}\n\n"
                "Manzil public HTTPS bo'lishi shart (Render domeni yoki o'z domeningiz)."))
    else:
        log.warning("WEBAPP_URL sozlanmagan — Mini App tugmasi ko'rinmaydi.")
        await _notify_admin(bot, (
            "⚠️ Mini App tugmasi ko'rinmaydi: public HTTPS manzil yo'q.\n"
            "Render → Environment → WEBAPP_URL = https://<domen> qo'ying "
            "va qayta deploy qiling, keyin BotFather → Menu Button ga shu "
            "manzilning /app qismini yozing."))
    try:
        from texts import t
        try:
            _u = await db.get_user(config.ADMIN_ID)
            _alang = _u["lang"] if _u and _u["lang"] in ("uz","ru","en","tr","de","fr") else "uz"
        except Exception:
            _alang = "uz"
        await bot.send_message(config.ADMIN_ID, t("bot_started", _alang, port=config.WEB_ADMIN_PORT))
    except Exception:
        pass

    # Deploy paytida ikkinchi nusxa bir xil token bilan so'rov yuborsa Telegram
    # 409 Conflict qaytaradi va tarmoq ham uzilishi mumkin. Ilgari bitta shunday
    # xato butun jarayonni o'chirib, Render uni qayta ko'targuncha bot jim
    # qolardi (Mini App esa 502 olardi). Endi polling qayta uriniladi.
    delay = 3
    while True:
        try:
            await dp.start_polling(bot)
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Polling to'xtadi (%s: %s) — %s soniyadan keyin qayta urinamiz",
                        type(exc).__name__, exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Bot to'xtatildi.")
