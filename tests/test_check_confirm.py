"""Esse tekshirishida tasdiqlash qadami: limit faqat tasdiqdan keyin olinadi."""
import io
import unittest
from types import SimpleNamespace
from unittest import mock

import essay_checker
from handlers import checker


TEXT = ("Bugungi kunda oliy ta'lim muassasalariga qabul qilishda majburiy fanlar "
        "blokini saqlab qolish masalasi dolzarb. Mening fikrimcha, bu foydali. ") * 3


class FakeState:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def clear(self):
        self.data.clear()

    async def set_state(self, *_args, **_kwargs):
        return None


class FakeMessage:
    def __init__(self, chat_id=7, user_id=70):
        self.chat = SimpleNamespace(id=chat_id)
        self.from_user = SimpleNamespace(id=user_id)
        self.sent = []
        self.edits = []

    async def answer(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return self

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
        return self


class CheckConfirmTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        checker._PENDING.clear()
        self.calls = []
        self._orig = (checker.db.daily_status, checker.db.get_price,
                      checker.db.reserve_service, essay_checker.analyze_essay)

        async def daily_status(uid, service):
            return {"limit": 3, "used": 1, "remaining": 2, "reset_in": 0}

        async def get_price(service):
            return 0

        async def reserve_service(uid, service):
            self.calls.append((uid, service))
            return {"ok": True, "free": True, "price": 0, "reason": "",
                    "used": 0, "limit": 10, "remaining": 10,
                    "daily_used": 2, "daily_limit": 3, "daily_remaining": 1,
                    "balance": 0}

        async def analyze_essay(text, lang="uz", topic="", from_image=False,
                                cache_key=None):
            return essay_checker.normalize_report(
                {"scores": {key: 2 for key in essay_checker.CRITERIA_KEYS},
                 "errors": [],
                 "sections": {"kirish": True, "asosiy": True, "xulosa": True}},
                text, lang, topic)

        checker.db.daily_status = daily_status
        checker.db.get_price = get_price
        checker.db.reserve_service = reserve_service
        essay_checker.analyze_essay = analyze_essay

    def tearDown(self):
        checker._PENDING.clear()
        (checker.db.daily_status, checker.db.get_price,
         checker.db.reserve_service, essay_checker.analyze_essay) = self._orig

    async def test_confirm_card_shows_remaining_without_charging(self):
        message = FakeMessage()
        await checker._analyze_and_send(message, FakeState(), "uz", TEXT)

        self.assertEqual(self.calls, [])  # limit hali olinmagan
        self.assertIn(message.chat.id, checker._PENDING)
        body = message.sent[0][0]
        self.assertIn("2/3", body)
        self.assertIn("Tekshirishni tasdiqlaysizmi", body)

    async def test_confirmed_check_reserves_once(self):
        message = FakeMessage()
        state = FakeState()
        await checker._analyze_and_send(message, state, "uz", TEXT)
        self.assertEqual(self.calls, [])

        waiting = FakeMessage()
        await checker._analyze_and_send(message, state, "uz", TEXT,
                                        waiting=waiting, confirmed=True,
                                        user_id=message.from_user.id)
        self.assertEqual(self.calls, [(message.from_user.id, "check")])
        self.assertTrue(any("Jami" in text for text, _ in waiting.edits))


class ImageMessage(FakeMessage):
    """Rasmli xabar: bot.download() xotiradagi faylni qaytaradi."""

    def __init__(self, data, **kwargs):
        super().__init__(**kwargs)
        self.photo = [object()]
        self.document = None
        self._data = data
        self.bot = SimpleNamespace(download=self._download)

    async def _download(self, *_args, **_kwargs):
        return io.BytesIO(self._data)


class TopicFromImageTest(unittest.IsolatedAsyncioTestCase):
    """Mavzu faqat matn emas, rasm bilan ham qabul qilinadi."""

    async def _run(self, ocr_text):
        state = FakeState()
        message = ImageMessage(b"image-bytes")
        with mock.patch.object(essay_checker, "ocr_image",
                               new=mock.AsyncMock(return_value=ocr_text)):
            accepted = await checker._topic_from_image(message, state, "uz")
        return accepted, state, message

    async def test_short_image_text_becomes_topic(self):
        topic = "Esse. Oliy ta'lim muassasalariga kirishda test sinovlari adolatlimi?"
        accepted, state, message = await self._run(topic)
        self.assertTrue(accepted)
        self.assertEqual(state.data["check_topic"], topic)
        body = message.sent[0][0]
        self.assertIn("Mavzu rasmdan olindi", body)
        self.assertIn("adolatlimi", body)
        self.assertIn("Endi ishni yuboring", body)

    async def test_long_image_text_is_the_work_itself(self):
        accepted, state, _message = await self._run(TEXT * 12)
        self.assertFalse(accepted)
        self.assertNotIn("check_topic", state.data)

    async def test_busy_ocr_does_not_blame_the_photo(self):
        essay_checker.LAST_OCR_REASON = "unavailable"
        self.assertEqual(checker._unreadable_key(), "check_ocr_busy")
        essay_checker.LAST_OCR_REASON = "empty"
        self.assertEqual(checker._unreadable_key(), "check_image_unreadable")


class AlbumConfirmTest(unittest.IsolatedAsyncioTestCase):
    """Varaqlar tasdiqlashdan OLDIN o'qilmaydi: token bekorga ketmasin."""

    def setUp(self):
        checker._PENDING.clear()
        self.calls = []
        self._orig = (checker.db.daily_status, checker.db.get_price,
                      checker.db.reserve_service, essay_checker.analyze_essay,
                      checker._read_album)

        async def daily_status(uid, service):
            return {"limit": 3, "used": 1, "remaining": 2, "reset_in": 0}

        async def get_price(service):
            return 0

        async def reserve_service(uid, service):
            self.calls.append((uid, service))
            return {"ok": True, "free": True, "price": 0, "reason": "",
                    "used": 0, "limit": 10, "remaining": 10,
                    "daily_used": 2, "daily_limit": 3, "daily_remaining": 1,
                    "balance": 0}

        async def analyze_essay(text, lang="uz", topic="", from_image=False,
                                cache_key=None):
            return essay_checker.normalize_report(
                {"scores": {key: 2 for key in essay_checker.CRITERIA_KEYS},
                 "errors": [],
                 "sections": {"kirish": True, "asosiy": True, "xulosa": True}},
                text, lang, topic)

        checker.db.daily_status = daily_status
        checker.db.get_price = get_price
        checker.db.reserve_service = reserve_service
        essay_checker.analyze_essay = analyze_essay

    def tearDown(self):
        checker._PENDING.clear()
        (checker.db.daily_status, checker.db.get_price,
         checker.db.reserve_service, essay_checker.analyze_essay,
         checker._read_album) = self._orig

    async def test_album_confirm_card_does_not_read_pages(self):
        read = mock.AsyncMock(return_value=("", "check_ocr_busy", {}))
        checker._read_album = read
        message = FakeMessage()
        images = [b"page-1", b"page-2"]
        await checker._analyze_and_send(message, FakeState({"check_topic": ""}),
                                        "uz", "", from_image=True, keep_state=True,
                                        pages=images, cache_key="album:k",
                                        images=images)

        self.assertEqual(read.call_count, 0)   # OCR hali chaqirilmagan
        self.assertEqual(self.calls, [])       # limit ham olinmagan
        self.assertIn(message.chat.id, checker._PENDING)
        body = message.sent[0][0]
        self.assertIn("Varaqlar: 2", body)
        self.assertIn("Tekshirishni tasdiqlaysizmi", body)

    async def test_confirmed_album_reads_pages_after_confirm(self):
        read = mock.AsyncMock(return_value=(TEXT * 4, "", {}))
        checker._read_album = read
        message = FakeMessage()
        state = FakeState({"check_topic": ""})
        images = [b"page-1"]
        await checker._analyze_and_send(message, state, "uz", "", from_image=True,
                                        keep_state=True, pages=images,
                                        cache_key="album:k", images=images)
        self.assertEqual(read.call_count, 0)

        waiting = FakeMessage()
        await checker._analyze_and_send(message, state, "uz", "", from_image=True,
                                        waiting=waiting, keep_state=True,
                                        pages=images, cache_key="album:k",
                                        confirmed=True,
                                        user_id=message.from_user.id,
                                        images=images)
        self.assertEqual(read.call_count, 1)   # endi o'qildi
        self.assertEqual(self.calls, [(message.from_user.id, "check")])


class VisionOrderTest(unittest.TestCase):
    """Eng yaxshi model birinchi, o'lik kalit oxirida sinaladi."""

    def test_best_model_comes_first(self):
        models = ["gemini-2.5-flash", "gemini-3.7-flash", "gemini-3.5-flash-lite",
                  "gemini-flash-lite-latest"]
        ordered = essay_checker._vision_candidates(models)
        self.assertEqual(ordered[0], "gemini-3.7-flash")
        self.assertLess(ordered.index("gemini-3.5-flash-lite"),
                        ordered.index("gemini-flash-lite-latest"))

    def test_failed_probe_key_goes_last(self):
        essay_checker._VISION_PROBE.clear()
        essay_checker._VISION_PROBE["A"] = (99e9, True)
        essay_checker._VISION_PROBE["B"] = (99e9, False)
        essay_checker._VISION_PROBE["__time__"] = (99e9, True)
        rows = [{"name": "B"}, {"name": "A"}, {"name": "C"}]
        ordered = essay_checker._probe_ordered(rows)
        essay_checker._VISION_PROBE.clear()
        self.assertEqual([row["name"] for row in ordered], ["A", "C", "B"])

    def test_groq_and_cloudflare_come_before_google(self):
        """Google relay'i yiqilganda sahifa avval Groq/Cloudflare'da o'qiladi."""
        essay_checker._VISION_PROBE.clear()
        essay_checker.clear_vision_skips()
        fake_keys = [
            {"label": "Google AI 1", "provider": "google",
             "models": "gemini-2.5-flash"},
            {"label": "Groq", "provider": "groq"},
            {"label": "Cloudflare", "provider": "cloudflare"},
        ]
        with mock.patch.object(essay_checker.ai_pool, "keys",
                               return_value=fake_keys):
            rows = essay_checker._vision_rows()
        names = [row["name"] for row in rows]
        # Groq birinchi: uning vision modeli qo'lyozmani aniqroq o'qiydi.
        self.assertEqual(names[:2], ["Groq", "Cloudflare"])
        self.assertEqual(names[-1], "Google AI 1")


class PageDedupeTest(unittest.TestCase):
    """Bir varaq ikki marta kelganda matn ikki barobar yig'ilmasin."""

    def test_repeated_page_is_dropped(self):
        page = ("Bugungi kunda pensiyaga chiqish yoshini belgilash dolzarb "
                "masalalardan biridir. Bu borada fikrlar turlicha.")
        pages = checker._dedupe_pages([(page, ""), (page, ""), ("Boshqa sahifa matni.", "")])
        self.assertEqual(len(pages), 2)
        self.assertEqual(pages[1][0], "Boshqa sahifa matni.")

    def test_different_pages_are_kept(self):
        pages = checker._dedupe_pages([("Birinchi varaq matni.", ""),
                                       ("Ikkinchi varaq matni.", "")])
        self.assertEqual(len(pages), 2)


if __name__ == "__main__":
    unittest.main()
