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


if __name__ == "__main__":
    unittest.main(verbosity=2)
