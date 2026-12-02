"""Mini App backend testlari: initData imzosi va asosiy endpointlar."""
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import time
import unittest
from urllib.parse import urlencode

import asyncio

import config
import mini_app
from admin_web import app


def make_init_data(user, token, auth_date=None, extra=None):
    fields = {
        "auth_date": str(int(auth_date if auth_date is not None else time.time())),
        "query_id": "AAH-test",
        "user": json.dumps(user, separators=(",", ":")),
    }
    for key, value in (extra or {}).items():
        fields[key] = value
    check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class MiniAppTests(unittest.TestCase):
    def setUp(self):
        self._token = config.BOT_TOKEN
        self._db_path = config.DB_PATH
        config.BOT_TOKEN = "123456:TEST-TOKEN"
        self.tmpdir = tempfile.TemporaryDirectory()
        config.DB_PATH = os.path.join(self.tmpdir.name, "mini.db")
        con = sqlite3.connect(config.DB_PATH)
        con.executescript("""
        CREATE TABLE users (telegram_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            lang TEXT DEFAULT 'uz', balance INTEGER DEFAULT 0, bonus_balance INTEGER DEFAULT 0,
            referred_by INTEGER, default_pages INTEGER DEFAULT 10, premium INTEGER DEFAULT 0,
            bonus_awarded INTEGER DEFAULT 0, created_at INTEGER, lang_set INTEGER DEFAULT 0);
        CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, service TEXT,
            topic TEXT, options TEXT, price INTEGER DEFAULT 0, status TEXT DEFAULT 'done',
            result TEXT, created_at INTEGER, file_path TEXT, file_name TEXT);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
            role TEXT, content TEXT, created_at INTEGER);
        """)
        con.commit()
        con.close()
        mini_app.TOKENS.clear()
        self.client = app.test_client()

    def tearDown(self):
        config.BOT_TOKEN = self._token
        config.DB_PATH = self._db_path
        self.tmpdir.cleanup()

    def test_valid_signature_is_accepted(self):
        data = make_init_data({"id": 777, "first_name": "Test"}, config.BOT_TOKEN)
        user = mini_app.verify_init_data(data)
        self.assertIsNotNone(user)
        self.assertEqual(user["id"], 777)

    def test_signature_field_included_in_hash_is_accepted(self):
        # Rasmiy HMAC: hash barcha maydonlar (hashdan tashqari) bo'yicha hisoblanadi.
        data = make_init_data({"id": 778}, config.BOT_TOKEN, extra={"signature": "ed25519-a"})
        user = mini_app.verify_init_data(data)
        self.assertIsNotNone(user)
        self.assertEqual(user["id"], 778)

    def test_signature_field_excluded_from_hash_is_accepted(self):
        # Ba'zi mijozlar signature'ni hash hisobiga qo'shmaydi.
        fields = {
            "auth_date": str(int(time.time())),
            "query_id": "AAH-test",
            "user": json.dumps({"id": 779}, separators=(",", ":")),
        }
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
        fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        fields["signature"] = "ed25519-b"
        user = mini_app.verify_init_data(urlencode(fields))
        self.assertIsNotNone(user)
        self.assertEqual(user["id"], 779)

    def test_tampered_signature_is_rejected(self):
        data = make_init_data({"id": 777}, config.BOT_TOKEN).replace("777", "888")
        self.assertIsNone(mini_app.verify_init_data(data))

    def test_expired_init_data_is_rejected(self):
        data = make_init_data({"id": 777}, config.BOT_TOKEN, auth_date=time.time() - 90000)
        self.assertIsNone(mini_app.verify_init_data(data))

    def test_init_endpoint_returns_services_and_token(self):
        data = make_init_data({"id": 555, "first_name": "Ali", "username": "ali"}, config.BOT_TOKEN)
        response = self.client.post("/api/mini/init", json={"initData": data, "lang": "uz"})
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["token"])
        codes = [item["code"] for item in payload["services"]]
        self.assertIn("referat", codes)
        self.assertIn("slide", codes)
        self.assertEqual(payload["user"]["id"], 555)

    def test_init_endpoint_rejects_missing_init_data(self):
        response = self.client.post("/api/mini/init", json={})
        self.assertEqual(response.status_code, 401)

    def test_generate_requires_token(self):
        response = self.client.post("/api/mini/generate", json={"service": "referat", "topic": "Test"})
        self.assertEqual(response.status_code, 401)

    def test_generate_validates_topic(self):
        data = make_init_data({"id": 556}, config.BOT_TOKEN)
        token = self.client.post("/api/mini/init", json={"initData": data}).get_json()["token"]
        response = self.client.post("/api/mini/generate",
                                    json={"token": token, "service": "referat", "topic": "ab"})
        self.assertEqual(response.status_code, 400)

    def _token_for(self, user_id):
        data = make_init_data({"id": user_id}, config.BOT_TOKEN)
        return self.client.post("/api/mini/init", json={"initData": data}).get_json()["token"]

    def test_check_endpoint_returns_report(self):
        import essay_checker
        token = self._token_for(560)
        original = essay_checker.analyze_essay

        async def fake_analyze(text, lang="uz", topic="", from_image=False,
                               cache_key=None):
            return essay_checker.normalize_report(
                {"scores": {key: 2 for key in essay_checker.CRITERIA_KEYS},
                 "sections": {"kirish": True, "asosiy": True, "xulosa": True}},
                text, lang, topic)

        essay_checker.analyze_essay = fake_analyze
        try:
            response = self.client.post(
                "/api/mini/check",
                data={"lang": "uz", "topic": "Ta'lim",
                      "text": "Bugungi kunda ta'lim tizimi jamiyat taraqqiyotining omili. " * 20},
                headers={"X-Mini-Token": token}, content_type="multipart/form-data")
        finally:
            essay_checker.analyze_essay = original
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["report"]["total"], 24)
        self.assertEqual(payload["report"]["scale_75"], 75)
        self.assertEqual(len(payload["report"]["criteria"]), 12)

    def test_check_endpoint_requires_token_and_text(self):
        self.assertEqual(self.client.post("/api/mini/check", data={}).status_code, 401)
        token = self._token_for(561)
        response = self.client.post("/api/mini/check", data={"text": ""},
                                    headers={"X-Mini-Token": token},
                                    content_type="multipart/form-data")
        self.assertEqual(response.status_code, 400)

    def test_slide_count_is_limited_to_bot_options(self):
        self.assertEqual(mini_app._payload_options("slide", {"options": {"count": 16}}), {"count": 15})
        self.assertEqual(mini_app._payload_options("slide", {"options": {"count": 4}}), {"count": 10})
        self.assertEqual(mini_app._payload_options("slide", {"options": {"count": 20}}), {"count": 20})

    def _generate_payload(self, token, service, options, payload_extra):
        captured = {}
        original = mini_app._start_job
        def fake_start(uid, payload):
            captured.update(payload)
            return "job-test"
        mini_app._start_job = fake_start
        try:
            body = {"token": token, "service": service,
                    "topic": "Biologiya hujayra tuzilishi", "options": dict(options)}
            body.update(payload_extra)
            response = self.client.post("/api/mini/generate", json=body)
        finally:
            mini_app._start_job = original
        self.assertEqual(response.status_code, 200)
        return captured

    def test_slide_subject_follows_the_choice(self):
        """Mini App'da tanlangan fan qabul qilinadi, tanlanmasa mavzu bo'yicha qoladi."""
        token = self._token_for(560)
        pick = lambda extra: self._generate_payload(token, "slide", {"count": 10}, extra)

        self.assertEqual(pick({"subject_key": "biologiya"})["subject_key"], "biologiya")
        # Fan belgilanmasa slaydlar mavzuning o'zi bo'yicha yoziladi.
        self.assertEqual(pick({})["subject_key"], "")
        # Noma'lum qiymat ham umumiy mavzuga tushadi.
        self.assertEqual(pick({"subject_key": "nomalum"})["subject_key"], "")

    def test_every_service_uses_the_chosen_subject(self):
        """Fan tanlash slayddan tashqari hujjatlarda ham mazmunga uzatiladi."""
        token = self._token_for(561)
        for service, options in (("referat", {"pages": 9}), ("test", {"questions": 15}),
                                 ("esse", {"words": 250}), ("insho", {"pages": 4})):
            payload = self._generate_payload(token, service, options, {"subject_key": "biologiya"})
            self.assertEqual(payload["options"]["subject"], "Biologiya",
                             f"{service} fanini mazmunga uzatmadi")
            self.assertEqual(payload["extra"]["ref_subject"], "Biologiya",
                             f"{service} titulida fan ko'rinmadi")

            skipped = self._generate_payload(token, service, options, {"subject_key": ""})
            self.assertEqual(skipped["options"]["subject"], "")
            self.assertEqual(skipped["extra"]["ref_subject"], "")

    def test_order_detail_is_private(self):
        con = sqlite3.connect(config.DB_PATH)
        con.execute("INSERT INTO orders(user_id,service,topic,options,price,status,created_at) "
                    "VALUES(555,'referat','Test mavzu',?,0,'done',?)",
                    ('{"pages": 7}', int(time.time())))
        con.commit()
        order_id = con.execute("SELECT id FROM orders").fetchone()[0]
        con.close()
        token = self._token_for(555)
        response = self.client.get(f"/api/mini/order?id={order_id}&token={token}")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["order"]["topic"], "Test mavzu")
        self.assertEqual(payload["order"]["options"], {"pages": 7})
        self.assertIsNone(payload["job"])
        other_token = self._token_for(556)
        self.assertEqual(self.client.get(f"/api/mini/order?id={order_id}&token={other_token}").status_code, 404)

    def test_chat_returns_answer_and_stores_history(self):
        token = self._token_for(570)

        async def fake_answer(question, user_lang="uz", history=None):
            return "Javob: " + question

        import ai_api
        original = ai_api.chat_answer
        ai_api.chat_answer = fake_answer
        try:
            response = self.client.post("/api/mini/chat", json={
                "token": token, "message": "Referat nima?", "lang": "uz"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("Referat nima?", response.get_json()["answer"])
            history = self.client.get(f"/api/mini/chat?token={token}").get_json()["messages"]
        finally:
            ai_api.chat_answer = original
        self.assertEqual([m["role"] for m in history], ["user", "assistant"])

    def test_chat_rejects_empty_message(self):
        token = self._token_for(571)
        self.assertEqual(self.client.post("/api/mini/chat", json={"token": token, "message": "  "}).status_code, 400)
        self.assertEqual(self.client.get("/api/mini/chat").status_code, 401)

    def test_saved_order_file_can_be_downloaded_later(self):
        token = self._token_for(580)
        con = sqlite3.connect(config.DB_PATH)
        con.execute("INSERT INTO orders(user_id,service,topic,options,price,status,created_at) "
                    "VALUES(580,'referat','Saqlangan',?,0,'done',?)", ('{"pages": 7}', int(time.time())))
        con.commit()
        order_id = con.execute("SELECT id FROM orders WHERE user_id=580").fetchone()[0]
        con.close()

        original_dir = mini_app.FILES_DIR
        with tempfile.TemporaryDirectory() as files_dir:
            mini_app.FILES_DIR = files_dir
            try:
                stored = mini_app._store_file(order_id, b"FILE-BYTES", "docx", "Referat.docx")
                self.assertTrue(stored and os.path.isfile(stored))
                detail = self.client.get(f"/api/mini/order?id={order_id}&token={token}").get_json()
                self.assertTrue(detail["download"])
                self.assertEqual(detail["filename"], "Referat.docx")
                response = self.client.get(f"/api/mini/download?order={order_id}&token={token}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, b"FILE-BYTES")
                other = self._token_for(581)
                self.assertEqual(
                    self.client.get(f"/api/mini/download?order={order_id}&token={other}").status_code, 404)
            finally:
                mini_app.FILES_DIR = original_dir

    def test_page_is_served(self):
        response = self.client.get("/app")
        self.assertEqual(response.status_code, 200)
        self.assertIn("telegram-web-app.js", response.get_data(as_text=True))


class OrderFilePersistenceTests(unittest.TestCase):
    def test_bot_file_helper_writes_into_data_dir(self):
        import handlers.creation as creation

        original = config.DATA_DIR
        with tempfile.TemporaryDirectory() as folder:
            config.DATA_DIR = folder
            try:
                path = creation._persist_file(42, b"DOCX-BYTES", "Referat.docx")
                self.assertTrue(path and path.endswith("42.docx"))
                with open(path, "rb") as handle:
                    self.assertEqual(handle.read(), b"DOCX-BYTES")
            finally:
                config.DATA_DIR = original


class WebAppUrlTests(unittest.TestCase):
    def setUp(self):
        self._url = config.WEBAPP_URL
        config.WEBAPP_URL = ""

    def tearDown(self):
        config.WEBAPP_URL = self._url

    def test_webhook_origin_is_used_when_nothing_is_configured(self):
        import run

        class Info:
            url = "https://bot.example.com/hook/abc"

        class FakeBot:
            async def get_webhook_info(self):
                return Info()

        resolved = asyncio.run(run._resolve_webapp_url(FakeBot()))
        self.assertEqual(resolved, "https://bot.example.com")

    def test_http_webhook_is_ignored(self):
        import run

        class Info:
            url = "http://192.168.1.5:8080/hook"

        class FakeBot:
            async def get_webhook_info(self):
                return Info()

        self.assertEqual(asyncio.run(run._resolve_webapp_url(FakeBot())), "")
        self.assertEqual(config.WEBAPP_URL, "")

    def test_explicit_url_wins(self):
        import run
        config.WEBAPP_URL = "https://my.domain"
        self.assertEqual(asyncio.run(run._resolve_webapp_url(None)), "https://my.domain")


if __name__ == "__main__":
    unittest.main()


class GenerateTimeoutTests(unittest.TestCase):
    def test_slow_generation_raises_timeout(self):
        import asyncio as _asyncio

        import ai_api

        async def slow(*args, **kwargs):
            await _asyncio.sleep(30)
            return "never", True

        original_impl = ai_api._generate_impl
        original_timeout = ai_api.GEN_TIMEOUT
        ai_api._generate_impl = slow
        ai_api.GEN_TIMEOUT = 1
        try:
            with self.assertRaises(TimeoutError):
                _asyncio.run(ai_api.generate("referat", "Mavzu", {"pages": 7}, "uz"))
        finally:
            ai_api._generate_impl = original_impl
            ai_api.GEN_TIMEOUT = original_timeout
