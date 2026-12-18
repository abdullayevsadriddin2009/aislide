"""Telegram webhook holatini tekshirish va qo'lda o'rnatish (SSH orqali).

Ishlatish:
    .venv/bin/python webhook_set.py          # holatni ko'rsatish
    .venv/bin/python webhook_set.py fix      # BOT_OFF ni o'chirib, webhook'ni o'rnatish
    .venv/bin/python webhook_set.py delete   # polling uchun webhook'ni olib tashlash
"""
from __future__ import annotations

import asyncio
import os
import sys

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties

import config


def _bot_off_path() -> str:
    return os.path.join(config.BASE_DIR, "BOT_OFF")


def _mask(value: str) -> str:
    value = str(value or "")
    if not value:
        return "(bo'sh)"
    return value[:4] + "…" + str(len(value)) + " belgi"


async def main() -> None:
    print("=== Sozlamalar ===")
    print("PUBLIC_URL     :", config.PUBLIC_URL or "(bo'sh)")
    print("SITE_PREFIX    :", config.SITE_PREFIX or "(bo'sh)")
    print("WEBHOOK_SECRET :", _mask(config.WEBHOOK_SECRET))
    print("DATA_DIR       :", config.DATA_DIR)

    off_path = _bot_off_path()
    bot_off = os.path.exists(off_path)
    print("BOT_OFF        :", f"BOR ({off_path})" if bot_off else "yo'q")

    if not config.BOT_TOKEN:
        print("XATO: BOT_TOKEN yo'q — .env faylini to'ldiring.")
        return

    mode = sys.argv[1] if len(sys.argv) > 1 else "status"
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    try:
        if mode == "fix":
            if bot_off:
                try:
                    os.remove(off_path)
                    bot_off = False
                    print("BOT_OFF o'chirildi.")
                except OSError as exc:
                    print("BOT_OFF o'chirilmadi:", exc)
            if not config.PUBLIC_URL or not config.WEBHOOK_SECRET:
                print("PUBLIC_URL yoki WEBHOOK_SECRET yo'q — .env ni to'ldiring.")
                return
            url = f"{config.PUBLIC_URL}/webhook/{config.WEBHOOK_SECRET}"
            await bot.set_webhook(
                url,
                secret_token=config.WEBHOOK_SECRET,
                allowed_updates=["message", "callback_query", "edited_message"],
                drop_pending_updates=False,
            )
            print("Webhook o'rnatildi:", url)
        elif mode == "delete":
            await bot.delete_webhook(drop_pending_updates=False)
            print("Webhook o'chirildi.")

        try:
            me = await bot.get_me()
            print(f"Bot: @{me.username} (id={me.id}) — token ishlaydi")
        except Exception as exc:
            print(f"XATO: token tekshirilmadi: {type(exc).__name__}: {exc}")

        info = await bot.get_webhook_info()
        print("=== Webhook ===")
        print("URL           :", info.url or "(o'rnatilmagan)")
        print("Kutilayotgan  :", info.pending_update_count)
        print("Oxirgi xato   :", info.last_error_message or "-")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
