"""Admin panel: foydalanuvchini bloklash va yaratish limiti.

Run with: PYTHONPATH=. python -m unittest tests.test_admin_access -v
"""
import asyncio
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import database as db
from texts import t

try:
    from keyboards import admin_user_kb
    from run import AccessMiddleware
    HAS_BOT_RUNTIME = True
except ModuleNotFoundError:  # pragma: no cover
    HAS_BOT_RUNTIME = False


class AccessDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._path = db.DB_PATH
        self._conn = db._db
        db.DB_PATH = os.path.join(self.tmp.name, "access.db")
        db._db = None
        db._GEN_READY.clear()

    def tearDown(self):
        global_conn = db._db
        if global_conn is not None:
            try:
                asyncio.run(global_conn.close())
            except Exception:
                pass
        db._db = self._conn
        db.DB_PATH = self._path
        db._GEN_READY.clear()
        self.tmp.cleanup()

    def _user(self):
        async def run():
            await db.ensure_user(42, username="u", first_name="User")
            return await db.get_user(42)
        return asyncio.run(run())

    def test_new_user_is_active_and_unlimited(self):
        self._user()
        state = asyncio.run(db.user_access(42))
        self.assertEqual(state["blocked"], 0)
        self.assertEqual(state["limit"], -1)
        self.assertEqual(state["remaining"], -1)
        self.assertFalse(asyncio.run(db.is_blocked(42)))

    def test_block_and_unblock(self):
        self._user()
        asyncio.run(db.set_blocked(42, True))
        self.assertTrue(asyncio.run(db.is_blocked(42)))
        asyncio.run(db.set_blocked(42, False))
        self.assertFalse(asyncio.run(db.is_blocked(42)))

    def test_limit_stops_further_generation(self):
        self._user()
        asyncio.run(db.set_gen_limit(42, 2))

        async def run():
            first = await db.use_generation(42)
            second = await db.use_generation(42)
            third = await db.use_generation(42)
            return first, second, third
        first, second, third = asyncio.run(run())
        self.assertTrue(first[0])
        self.assertTrue(second[0])
        self.assertFalse(third[0])
        self.assertEqual(third[1]["used"], 2)
        self.assertEqual(third[1]["remaining"], 0)

    def test_removing_limit_restores_unlimited_creation(self):
        self._user()
        asyncio.run(db.set_gen_limit(42, 1))
        asyncio.run(db.use_generation(42))
        self.assertFalse(asyncio.run(db.use_generation(42))[0])
        asyncio.run(db.set_gen_limit(42, 0))
        allowed, state = asyncio.run(db.use_generation(42))
        self.assertTrue(allowed)
        self.assertEqual(state["limit"], -1)

    def test_reset_usage_keeps_the_limit(self):
        self._user()
        asyncio.run(db.set_gen_limit(42, 1))
        asyncio.run(db.use_generation(42))
        state = asyncio.run(db.reset_generation_usage(42))
        self.assertEqual(state["used"], 0)
        self.assertEqual(state["limit"], 1)
        self.assertTrue(asyncio.run(db.use_generation(42))[0])

    def test_missing_columns_do_not_break_the_bot(self):
        # Eski baza: users jadvalida blok/limit ustunlari yo'q.
        path = os.path.join(self.tmp.name, "old.db")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE users (telegram_id INTEGER PRIMARY KEY, lang TEXT DEFAULT 'uz')")
        con.execute("INSERT INTO users(telegram_id) VALUES(7)")
        con.commit()
        con.close()
        db.DB_PATH = path
        db._db = None
        db._GEN_READY.clear()
        allowed, state = asyncio.run(db.use_generation(7))
        self.assertTrue(allowed)
        self.assertEqual(state["limit"], -1)


@unittest.skipUnless(HAS_BOT_RUNTIME, "Install requirements.txt to test bot runtime")
class AccessRuntimeTests(unittest.TestCase):
    def test_admin_keyboard_has_block_and_limit_buttons(self):
        markup = admin_user_kb(42, blocked=False, lang="uz")
        data = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertIn("admblk:42:1", data)
        self.assertIn("admlim:42", data)
        self.assertIn("admlimclr:42", data)
        blocked_markup = admin_user_kb(42, blocked=True, lang="uz")
        blocked_data = [button.callback_data for row in blocked_markup.inline_keyboard for button in row]
        self.assertIn("admblk:42:0", blocked_data)

    def test_block_messages_exist_in_every_language(self):
        for lang in ("uz", "ru", "en", "tr", "de", "fr"):
            self.assertNotEqual(t("blocked_user", lang), "blocked_user", lang)
            self.assertIn("{limit}", t("gen_limit_reached", lang), lang)

    def test_admin_menu_buttons_map_to_handlers_in_every_state(self):
        # Admin kiritish holatida bo'lsa ham menyu tugmalari o'z bo'limini ochadi.
        from handlers.admin import _admin_menu_target
        cases = {
            "📊 Statistika": "adm_stats", "📢 Broadcast": "adm_broadcast",
            "📢 Majburiy obuna": "adm_channel", "✅ Cheklar": "adm_checks",
            "👤 Foydalanuvchi": "adm_users", "💲 Narxlar": "adm_prices",
            "🎁 Referal bonus": "adm_ref", "💳 To'lov rekvizitlari": "adm_payment",
            "🎚 Kunlik limit": "adm_daily_limit", "⬅️ Orqaga": "adm_back",
        }
        for label, expected in cases.items():
            self.assertEqual(_admin_menu_target(label), expected, label)
        self.assertIsNone(_admin_menu_target("5000"))

    def test_middleware_stops_a_blocked_user(self):
        event = SimpleNamespace(answer=AsyncMock())
        handler = AsyncMock(return_value="handled")
        data = {"event_from_user": SimpleNamespace(id=99)}
        with patch("run.db.get_user", new=AsyncMock(return_value={"blocked": 1, "lang": "uz"})):
            result = asyncio.run(AccessMiddleware()(handler, event, data))
        self.assertIsNone(result)
        handler.assert_not_awaited()
        event.answer.assert_awaited()
        self.assertIn("bloklangan", event.answer.await_args.args[0])

    def test_middleware_lets_active_user_through(self):
        event = SimpleNamespace(answer=AsyncMock())
        handler = AsyncMock(return_value="handled")
        data = {"event_from_user": SimpleNamespace(id=99)}
        with patch("run.db.get_user", new=AsyncMock(return_value={"blocked": 0, "lang": "uz"})):
            result = asyncio.run(AccessMiddleware()(handler, event, data))
        self.assertEqual(result, "handled")
        event.answer.assert_not_awaited()


class DailyLimitTests(unittest.TestCase):
    """Kunlik bepul limit: 3 ta bepul, keyin pulli, 24 soatda yangilanish."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._path = db.DB_PATH
        self._conn = db._db
        db.DB_PATH = os.path.join(self.tmp.name, "daily.db")
        db._db = None
        db._GEN_READY.clear()

    def tearDown(self):
        if db._db is not None:
            try:
                asyncio.run(db._db.close())
            except Exception:
                pass
        db._db = self._conn
        db.DB_PATH = self._path
        db._GEN_READY.clear()
        self.tmp.cleanup()

    def _user(self, uid=7, balance=0):
        async def run():
            await db.ensure_user(uid, username="u", first_name="U")
            if balance:
                await db.add_balance(uid, balance)
        asyncio.run(run())

    def test_three_free_creations_then_limit(self):
        self._user()

        async def run():
            return [await db.reserve_service(7, "referat") for _ in range(4)]

        results = asyncio.run(run())
        self.assertTrue(all(r["ok"] and r["free"] for r in results[:3]))
        self.assertEqual([r["daily_used"] for r in results[:3]], [1, 2, 3])
        self.assertFalse(results[3]["ok"])
        self.assertEqual(results[3]["reason"], "daily_limit")
        self.assertEqual(results[3]["daily_limit"], 3)

    def test_every_service_has_its_own_daily_quota(self):
        self._user()

        async def run():
            for _ in range(3):
                await db.reserve_service(7, "referat")
            essay = await db.reserve_service(7, "referat")
            slide = await db.reserve_service(7, "slide")
            check = await db.reserve_service(7, "check")
            return essay, slide, check

        essay, slide, check = asyncio.run(run())
        self.assertFalse(essay["ok"])
        self.assertTrue(slide["ok"] and slide["free"])
        self.assertTrue(check["ok"] and check["free"])

    def test_quota_renews_after_24_hours(self):
        self._user()
        start = 1_800_000_000

        async def use_all():
            for _ in range(3):
                await db.reserve_service(7, "kurs")
            return await db.reserve_service(7, "kurs")

        with patch("database.time.time", return_value=start):
            blocked = asyncio.run(use_all())
        self.assertFalse(blocked["ok"])
        self.assertGreater(blocked["reset_in"], 0)
        with patch("database.time.time", return_value=start + db.DAILY_WINDOW + 1):
            renewed = asyncio.run(db.reserve_service(7, "kurs"))
        self.assertTrue(renewed["ok"])
        self.assertEqual(renewed["daily_used"], 1)

    def test_paid_continuation_charges_the_admin_price(self):
        self._user(balance=9000)
        asyncio.run(db.set_price("referat", 5000))

        async def run():
            for _ in range(3):
                await db.reserve_service(7, "referat")
            return await db.reserve_service(7, "referat")

        paid = asyncio.run(run())
        self.assertTrue(paid["ok"])
        self.assertFalse(paid["free"])
        self.assertEqual(paid["price"], 5000)
        self.assertEqual(asyncio.run(db.get_user(7))["balance"], 4000)

    def test_no_money_means_no_generation(self):
        self._user()
        asyncio.run(db.set_price("referat", 5000))

        async def run():
            for _ in range(3):
                await db.reserve_service(7, "referat")
            return await db.reserve_service(7, "referat")

        denied = asyncio.run(run())
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "balance")
        self.assertEqual(denied["price"], 5000)

    def test_admin_can_change_the_daily_limit(self):
        self._user()
        self.assertEqual(asyncio.run(db.set_daily_limit(1)), 1)

        async def run():
            first = await db.reserve_service(7, "maqola")
            second = await db.reserve_service(7, "maqola")
            return first, second

        first, second = asyncio.run(run())
        self.assertTrue(first["ok"])
        self.assertFalse(second["ok"])
        asyncio.run(db.set_daily_limit(0))
        self.assertEqual(asyncio.run(db.daily_status(7, "maqola"))["remaining"], 0)
        self.assertFalse(asyncio.run(db.reserve_service(7, "maqola"))["ok"])

    def test_admin_reset_restores_the_free_quota(self):
        self._user()

        async def run():
            for _ in range(3):
                await db.reserve_service(7, "diplom")
            return await db.reserve_service(7, "diplom")

        self.assertFalse(asyncio.run(run())["ok"])
        asyncio.run(db.reset_daily_usage(7))
        self.assertTrue(asyncio.run(db.reserve_service(7, "diplom"))["ok"])

    def test_limit_message_is_ready_in_all_languages(self):
        from texts import daily_limit_message
        quota = {"daily_used": 3, "daily_limit": 3, "reset_in": 3 * 3600,
                 "price": 5000, "balance": 1000, "reason": "balance"}
        for lang in ("uz", "ru", "en", "tr", "de", "fr"):
            text = daily_limit_message(quota, "referat", lang)
            self.assertNotIn("{", text, lang)
            self.assertTrue(text.strip(), lang)


if __name__ == "__main__":
    unittest.main(verbosity=2)
