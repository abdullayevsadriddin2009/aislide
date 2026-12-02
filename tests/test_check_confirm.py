"""Esse tekshirishida tasdiqlash qadami: limit faqat tasdiqdan keyin olinadi."""
import unittest
from types import SimpleNamespace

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


if __name__ == "__main__":
    unittest.main()
