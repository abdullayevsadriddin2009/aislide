"""Yaratish chegarasi: «Yaratilmoqda...»da qolib ketmaydi, limit qaytariladi."""
import unittest
from types import SimpleNamespace
from unittest import mock

from handlers import creation


class FakeMessage:
    def __init__(self):
        self.edits = []
        self.answers = []

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
        return self

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))
        return self


class FakeState:
    def __init__(self):
        self.cleared = False

    async def clear(self):
        self.cleared = True


class CreationGuardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.msg = FakeMessage()
        self.call = SimpleNamespace(from_user=SimpleNamespace(id=11), message=self.msg)
        self.state = FakeState()
        self.refunded = []

        async def refund(uid, service, price=0):
            self.refunded.append((uid, service, price))

        self._patches = [
            mock.patch.object(creation, "_eid", lambda event: (11, self.msg)),
            mock.patch.object(creation, "_lang", mock.AsyncMock(return_value="uz")),
            mock.patch.object(creation.db, "refund_service", refund),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self):
        for patcher in self._patches:
            patcher.stop()

    async def test_timeout_reports_reason_and_refunds(self):
        ctx = {"stage": "images", "sent": False, "service": "slide", "price": 5000}
        await creation._creation_failed(self.msg, self.state, "uz", ctx, 11, limit=480)

        self.assertEqual(self.refunded, [(11, "slide", 5000)])
        text = self.msg.edits[-1][0]
        self.assertIn("480", text)
        self.assertTrue(self.state.cleared)

    async def test_no_refund_after_the_file_was_sent(self):
        ctx = {"stage": "file", "sent": True, "service": "slide", "price": 5000}
        await creation._creation_failed(self.msg, self.state, "uz", ctx, 11, limit=480)
        self.assertEqual(self.refunded, [])

    async def test_handler_exception_becomes_a_clear_message(self):
        async def work(call, state, ctx):
            ctx["service"] = "referat"
            ctx["price"] = 0
            raise RuntimeError("AI javob bermadi")

        await creation._guarded_creation(self.call, self.state, work)

        self.assertEqual(self.refunded, [(11, "referat", 0)])
        text = self.msg.edits[-1][0]
        self.assertIn("RuntimeError", text)
        self.assertTrue(self.state.cleared)
