"""Telegram webhook'ini qo'lda o'rnatish/o'chirish (SSH orqali).

Ishlatish:
    .venv/bin/python webhook_set.py           # o'rnatish va holatni ko'rsatish
    .venv/bin/python webhook_set.py delete    # polling uchun webhook'ni olib tashlash
"""
from __future__ import annotations

import asyncio
import sys

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties

import config


async def main() -> None:
    if not config.BOT_TOKEN:
        print("BOT_TOKEN yo'q")
        return
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "delete":
            await bot.delete_webhook(drop_pending_updates=False)
            print("Webhook o'chirildi")
        else:
            if not config.PUBLIC_URL or not config.WEBHOOK_SECRET:
                print("PUBLIC_URL yoki WEBHOOK_SECRET yo'q — .env ni to'ldiring")
                return
            url = f"{config.PUBLIC_URL}/webhook/{config.WEBHOOK_SECRET}"
            await bot.set_webhook(
                url,
                secret_token=config.WEBHOOK_SECRET,
                allowed_updates=["message", "callback_query", "edited_message"],
                drop_pending_updates=False,
            )
            print("Webhook o'rnatildi:", url)
        info = await bot.get_webhook_info()
        print("URL:", info.url)
        print("Kutilayotgan update:", info.pending_update_count)
        print("Oxirgi xato:", info.last_error_message or "-")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
