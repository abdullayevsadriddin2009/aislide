"""Mini App kunlik bepul limit: kvota, to'lov va xato javoblari.

Run with: PYTHONPATH=. python -m unittest tests.test_daily_mini -v
"""
import os
import sqlite3
import tempfile
import unittest

import config
import mini_app

SCHEMA = """
CREATE TABLE users (
    telegram_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
    lang TEXT DEFAULT 'uz', balance INTEGER DEFAULT 0, bonus_balance INTEGER DEFAULT 0,
    referred_by INTEGER, default_pages INTEGER DEFAULT 10, premium INTEGER DEFAULT 0,
    bonus_awarded INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0,
    gen_limit INTEGER DEFAULT -1, gen_used INTEGER DEFAULT 0, created_at INTEGER,
    lang_set INTEGER DEFAULT 0);
CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, service TEXT,
    topic TEXT, options TEXT, price INTEGER DEFAULT 0, status TEXT DEFAULT 'done',
    result TEXT, created_at INTEGER, file_path TEXT, file_name TEXT, file_url TEXT);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE daily_usage (user_id INTEGER, service TEXT, used INTEGER DEFAULT 0,
    window_start INTEGER DEFAULT 0, PRIMARY KEY(user_id, service));
CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
    role TEXT, content TEXT, created_at INTEGER);
"""


class MiniDailyLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._path = config.DB_PATH
        config.DB_PATH = os.path.join(self.tmp.name, "mini_daily.db")
        con = sqlite3.connect(config.DB_PATH)
        con.executescript(SCHEMA)
        con.commit()
        con.close()

    def tearDown(self):
        config.DB_PATH = self._path
        self.tmp.cleanup()

    def _user(self, uid=900, balance=0, blocked=0):
        con = sqlite3.connect(config.DB_PATH)
        con.execute("INSERT INTO users(telegram_id,username,first_name,balance,blocked)"
                    " VALUES(?,?,?,?,?)", (uid, "u", "U", balance, blocked))
        con.commit()
        con.close()

    def _setting(self, key, value):
        con = sqlite3.connect(config.DB_PATH)
        con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))
        con.commit()
        con.close()

    def test_payload_reports_every_service(self):
        self._user()
        payload = mini_app._daily_payload(900)
        self.assertEqual(payload["limit"], 3)
        for code in ("slide", "referat", "esse", "check"):
            self.assertEqual(payload["services"][code]["remaining"], 3, code)
            self.assertEqual(payload["services"][code]["limit"], 3, code)

    def test_free_quota_then_paid_from_balance(self):
        self._user(balance=10000)
        self._setting("price_referat", 4000)
        for _ in range(3):
            quota = mini_app._reserve_service(900, "referat")
            self.assertTrue(quota["ok"])
            self.assertTrue(quota["free"])
        paid = mini_app._reserve_service(900, "referat")
        self.assertTrue(paid["ok"])
        self.assertFalse(paid["free"])
        self.assertEqual(paid["price"], 4000)
        con = sqlite3.connect(config.DB_PATH)
        balance = con.execute("SELECT balance FROM users WHERE telegram_id=900").fetchone()[0]
        con.close()
        self.assertEqual(balance, 6000)

    def test_no_money_returns_402_with_topup(self):
        self._user()
        self._setting("price_referat", 4000)
        for _ in range(3):
            mini_app._reserve_service(900, "referat")
        quota = mini_app._reserve_service(900, "referat")
        self.assertFalse(quota["ok"])
        self.assertEqual(quota["reason"], "balance")
        body, status = mini_app._quota_error(quota)
        self.assertEqual(status, 402)
        self.assertTrue(body["topup"])
        self.assertEqual(body["price"], 4000)

    def test_price_not_set_reports_limit(self):
        self._user()
        for _ in range(3):
            mini_app._reserve_service(900, "esse")
        quota = mini_app._reserve_service(900, "esse")
        self.assertEqual(quota["reason"], "daily_limit")
        body, status = mini_app._quota_error(quota)
        self.assertEqual(status, 429)
        self.assertTrue(body["topup"])

    def test_blocked_user_gets_403(self):
        self._user(blocked=1)
        quota = mini_app._reserve_service(900, "esse")
        body, status = mini_app._quota_error(quota)
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "blocked")

    def test_refund_returns_the_unit(self):
        self._user()
        for _ in range(3):
            mini_app._reserve_service(900, "check")
        self.assertFalse(mini_app._reserve_service(900, "check")["ok"])
        mini_app._refund_service(900, "check", 0)
        self.assertTrue(mini_app._reserve_service(900, "check")["ok"])

    def test_failed_job_refunds_the_unit_once(self):
        self._user()
        mini_app._reserve_service(900, "slide")
        job = {"user_id": 900,
               "payload": {"service": "slide", "_quota": {"free": True, "price": 0}}}
        mini_app._refund_job_quota(job)
        self.assertEqual(mini_app._daily_status(900, "slide")["used"], 0)
        self.assertTrue(job["quota_refunded"])
        # Ikkinchi chaqiriq yana bitta birlikni qaytarmaydi.
        mini_app._refund_job_quota(job)
        self.assertEqual(mini_app._daily_status(900, "slide")["used"], 0)

    def test_welcome_and_prices_mention_the_daily_limit(self):
        from texts import t
        for lang in ("uz", "ru", "en", "tr", "de", "fr"):
            self.assertIn("3", t("welcome", lang, limit=3), lang)
            self.assertIn("3", t("prices", lang, price_list="x", limit=3), lang)
            self.assertNotIn("{limit}", t("welcome", lang, limit=3), lang)


if __name__ == "__main__":
    unittest.main(verbosity=2)
