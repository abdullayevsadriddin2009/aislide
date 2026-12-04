"""Telegram webhook holatini tekshirish va qo'lda o'rnatish (SSH orqali).

Ishlatish:
    .venv/bin/python webhook_set.py          # holatni ko'rsatish (hech narsani o'zgartirmaydi)
    .venv/bin/python webhook_set.py fix      # BOT_OFF ni o'chirib, webhook'ni qayta o'rnatish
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


def _mask(value: str, keep: int = 4) -> str:
    value = str(value or "")
    if not value:
        return "(bo'sh)"
    if len(value) <= keep + 2:
        return "*" * len(value)
    return value[:keep] + "…" + str(len(value)) + " belgi"


async def main() -> None:
    print("=== Sozlamalar ===")
    print("BOT_TOKEN      :", _mask(config.BOT_TOKEN))
    print("PUBLIC_URL     :", config.PUBLIC_URL or "(bo'sh)")
    print("SITE_PREFIX    :", config.SITE_PREFIX or "(bo'sh)")
    print("WEBHOOK_SECRET :", _mask(config.WEBHOOK_SECRET))
    print("DATA_DIR       :", config.DATA_DIR)

    off_path = _bot_off_path()
    bot_off = os.path.exists(off_path)
    print("BOT_OFF        :", f"BOR ({off_path}) — bot jim!" if bot_off else "yo'q")

    if not config.BOT_TOKEN:
        print("\nXATO: BOT_TOKEN yo'q — .env faylini to'ldiring.")
        return

    mode = sys.argv[1] if len(sys.argv) > 1 else "status"

    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    try:
        if mode == "fix":
            if bot_off:
                try:
                    os.remove(off_path)
                    bot_off = False
                    print("\nBOT_OFF fayli o'chirildi.")
                except OSError as exc:
                    print(f"\nBOT_OFF faylini o'chirib bo'lmadi: {exc}")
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
            print("\nWebhook o'chirildi (polling rejimi uchun).")

        try:
            me = await bot.get_me()
            print(f"\nBot: @{me.username} (id={me.id}) — token ishlaydi")
        except Exception as exc:
            print(f"\nXATO: token tekshirilmadi: {type(exc).__name__}: {exc}")

        info = await bot.get_webhook_info()
        print("\n=== Webhook ===")
        print("URL           :", info.url or "(o'rnatilmagan)")
        print("Kutilayotgan  :", info.pending_update_count)
        print("Oxirgi xato   :", info.last_error_message or "-")
        print("Xato sanasi   :", info.last_error_date or "-")

        if not info.url:
            print("\nWebhook o'rnatilmagan. Tuzatish: .venv/bin/python webhook_set.py fix")
        elif bot_off:
            print("\nBOT_OFF bor: sayt webhook'ni o'rnatmaydi. "
                  "Tuzatish: .venv/bin/python webhook_set.py fix")
        elif info.last_error_message:
            print("\nTelegram webhook'ni yetkaza olmadi — yuqoridagi xato sababini tekshiring. "
                  "Site manzili to'g'rimi va sayt ishlab turibdimi?")
        else:
            print("\nHolat yaxshi ko'rinadi.")
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
