"""Rasmlar mavzuga mosligi: AI vision tekshiruvi, entitet qidiruvi, joylashuv.

Run with: PYTHONPATH=. python -m unittest tests.test_image_verify -v
"""
import asyncio
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

import image_verify
import ai_api

try:
    from handlers import creation
    from pptx_generator import generate_pptx
    HAS_BOT_RUNTIME = True
except ModuleNotFoundError:  # pragma: no cover - generator-only environment
    creation = None
    HAS_BOT_RUNTIME = False


def _write_jpeg(path, size=(800, 450), color=(30, 90, 140)):
    Image.new("RGB", size, color).save(path, "JPEG")
    return str(path)


class VerdictParseTests(unittest.TestCase):
    def test_json_yes_and_no(self):
        self.assertTrue(image_verify._parse('{"match": "yes", "what": "portrait"}'))
        self.assertFalse(image_verify._parse('{"match": "no", "what": "street"}'))

    def test_plain_text_and_garbage(self):
        self.assertFalse(image_verify._parse("No, this is a coat of arms."))
        self.assertTrue(image_verify._parse("YES - it shows the subject"))
        self.assertIsNone(image_verify._parse(""))

    def test_prompt_names_topic_and_heading(self):
        prompt = image_verify._prompt("Kritik fikrlash", "Tahlil va natijalar", "uz")
        self.assertIn("Kritik fikrlash", prompt)
        self.assertIn("Tahlil va natijalar", prompt)
        self.assertIn("JSON", prompt)


class VerifyCallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = _write_jpeg(Path(self.tmp) / "photo.jpg")
        image_verify._CACHE.clear()
        image_verify._NO_VISION_UNTIL = 0.0

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        image_verify._CACHE.clear()
        image_verify._NO_VISION_UNTIL = 0.0

    def test_no_vision_key_means_no_verdict(self):
        with patch.object(image_verify, "_google_rows", return_value=[]):
            verdict = asyncio.run(image_verify.verify(self.path, "Kritik fikrlash", "Kirish", "uz"))
        self.assertIsNone(verdict)

    def test_model_answer_becomes_the_verdict_and_is_cached(self):
        row = {"name": "Google", "base_url": "", "api_key": "k", "provider": "google"}
        answer = AsyncMock(return_value=('{"match": "no", "what": "street"}', False, True))
        with patch.object(image_verify, "_google_rows", return_value=[row]), \
                patch.object(image_verify, "_models_for", new=AsyncMock(return_value=["gemini-2.5-flash"])), \
                patch("essay_checker._vision_call", new=answer):
            first = asyncio.run(image_verify.verify(self.path, "Amir Temur", "Kirish", "uz"))
            second = asyncio.run(image_verify.verify(self.path, "Amir Temur", "Kirish", "uz"))
        self.assertFalse(first)
        self.assertFalse(second)
        self.assertEqual(answer.await_count, 1)


@unittest.skipUnless(HAS_BOT_RUNTIME, "Install requirements.txt to test handler runtime")
class CollectImagesTests(unittest.TestCase):
    def setUp(self):
        image_verify._CACHE.clear()
        image_verify._NO_VISION_UNTIL = 0.0

    def tearDown(self):
        image_verify._CACHE.clear()
        image_verify._NO_VISION_UNTIL = 0.0

    def _run(self, verifier, urls=None):
        urls = urls or ["https://example.org/a.jpg", "https://example.org/b.jpg",
                        "https://example.org/c.jpg"]
        folder = tempfile.mkdtemp()

        async def fake_download(url, save_path):
            _write_jpeg(save_path)
            return True

        async def fake_search(query, count=5, keywords=None, use_wiki=True, lang="en"):
            return list(urls)

        async def fake_related(text, lang="uz", limit=10):
            return ["Kritik fikrlash"]

        asked = []

        async def recording_search(query, count=5, keywords=None, use_wiki=True, lang="en"):
            asked.append(query)
            return list(urls)

        slides = [{"title": "Tahlil va natijalar", "content": ["a", "b", "c"]},
                  {"title": "Amaliy ahamiyati", "content": ["a", "b", "c"]}]
        with patch.object(creation, "search_images", new=recording_search), \
                patch.object(creation, "download_image", new=fake_download), \
                patch.object(creation, "related_keywords", new=fake_related), \
                patch.object(creation, "image_grade", return_value="A"), \
                patch("image_verify.verify", new=verifier):
            paths = asyncio.run(creation._collect_images("Kritik fikrlash", slides, total=3, lang="uz"))
        return paths, asked, folder

    def test_heading_entities_are_searched_too(self):
        async def accept(path, topic, label="", lang="uz", timeout=25):
            return True
        paths, asked, _ = self._run(accept)
        self.assertIn("Kritik fikrlash", asked)
        self.assertTrue(any("Tahlil" in query for query in asked))

    def test_vision_is_not_called_for_images(self):
        """Rasm bosqichi AI'siz ishlaydi: manbalar o'z teglari bo'yicha ishonchli.

        Har bir foto uchun vision so'rovi bosqichni daqiqalab cho'zardi va
        bepul limitni yeb qo'yardi; qidiruv endi avvalgi tez holatda.
        """
        calls = []

        async def record(path, topic, label="", lang="uz", timeout=25):
            calls.append(path)
            return True

        paths, _asked, _ = self._run(record)
        self.assertEqual(calls, [])
        self.assertTrue(paths)
        self.assertTrue(os.path.isfile(paths[0]))

    def test_positions_are_kept_by_the_generator(self):
        folder = tempfile.mkdtemp()
        first = _write_jpeg(Path(folder) / "one.jpg")
        third = _write_jpeg(Path(folder) / "three.jpg", color=(200, 60, 40))
        slides = [{"title": f"Bo'lim {i}", "content": ["a", "b", "c", "d", "e"]}
                  for i in range(4)]
        stream = generate_pptx("Kritik fikrlash", "Falsafa", "uz", "modern", 7, slides,
                               images=[first, None, third])
        deck = Presentation(io.BytesIO(stream.getvalue()))
        def has_picture(slide):
            return any(shape.shape_type == MSO_SHAPE_TYPE.PICTURE for shape in slide.shapes)
        # 3-slayd (birinchi mazmun slaydi) rasmsiz qoladi, keyingilari rasmli.
        self.assertFalse(has_picture(deck.slides[2]))
        self.assertTrue(has_picture(deck.slides[3]))
        shutil.rmtree(folder, ignore_errors=True)


class CommonsThrottleTests(unittest.TestCase):
    def test_commons_helper_retries_after_429(self):
        calls = {"count": 0}

        class Response:
            status = 200
            headers = {}

            async def json(self, content_type=None):
                return {"query": {}}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Session:
            def __init__(self, *args, **kwargs):
                pass

            def get(self, url, params=None):
                calls["count"] += 1
                if calls["count"] == 1:
                    resp = Response()
                    resp.status = 429
                    resp.headers = {"Retry-After": "0"}
                    return resp
                return Response()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        with patch.object(ai_api.aiohttp, "ClientSession", Session):
            data = asyncio.run(ai_api._commons_json({"action": "query"}, attempts=3))
        self.assertEqual(data, {"query": {}})
        self.assertEqual(calls["count"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
