"""Sahifa o'qilmasa avtomatik qayta urinish va qisqa chetlatishlarni tozalash."""
import time
import unittest
from unittest import mock

import essay_checker
from handlers import checker


class OcrRetryTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        essay_checker.LAST_OCR_REASON = ""

    async def test_page_is_retried_when_the_service_is_busy(self):
        calls = []

        async def fake_ocr(data, lang="uz"):
            calls.append(1)
            if len(calls) < 2:
                essay_checker.LAST_OCR_REASON = "unavailable"
                return ""
            essay_checker.LAST_OCR_REASON = ""
            return "yozilgan matn"

        with mock.patch.object(essay_checker, "ocr_image", fake_ocr), \
                mock.patch.object(checker, "_OCR_RETRY_WAITS", (0, 0)), \
                mock.patch.object(essay_checker, "clear_soft_vision_skips", lambda: None):
            text, reason = await checker._ocr_retry(b"image", "uz")

        self.assertEqual(text, "yozilgan matn")
        self.assertEqual(len(calls), 2)

    async def test_a_page_without_text_is_not_retried(self):
        calls = []

        async def fake_ocr(data, lang="uz"):
            calls.append(1)
            essay_checker.LAST_OCR_REASON = "empty"
            return ""

        with mock.patch.object(essay_checker, "ocr_image", fake_ocr), \
                mock.patch.object(checker, "_OCR_RETRY_WAITS", (0, 0)):
            text, reason = await checker._ocr_retry(b"image", "uz")

        self.assertEqual((text, reason), ("", "empty"))
        self.assertEqual(len(calls), 1)

    async def test_retries_stop_after_the_configured_attempts(self):
        calls = []

        async def fake_ocr(data, lang="uz"):
            calls.append(1)
            essay_checker.LAST_OCR_REASON = "unavailable"
            return ""

        with mock.patch.object(essay_checker, "ocr_image", fake_ocr), \
                mock.patch.object(checker, "_OCR_RETRY_WAITS", (0, 0)), \
                mock.patch.object(essay_checker, "clear_soft_vision_skips", lambda: None):
            text, reason = await checker._ocr_retry(b"image", "uz")

        self.assertEqual((text, reason), ("", "unavailable"))
        self.assertEqual(len(calls), 3)


class SoftVisionSkipTest(unittest.TestCase):
    def tearDown(self):
        essay_checker._VISION_SKIP.clear()

    def test_short_rate_limit_skips_clear_but_key_blocks_stay(self):
        now = time.time()
        essay_checker._VISION_SKIP["Groq 1|model-a"] = (now + 90, "so'rov limiti")
        essay_checker._VISION_SKIP["Groq 1|model-b"] = (now + 6 * 3600, "hudud cheklangan")

        essay_checker.clear_soft_vision_skips()

        self.assertNotIn("Groq 1|model-a", essay_checker._VISION_SKIP)
        self.assertIn("Groq 1|model-b", essay_checker._VISION_SKIP)
