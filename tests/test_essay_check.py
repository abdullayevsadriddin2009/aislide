import asyncio
import io
import json
import time
import unittest
from unittest import mock

import ai_api
import essay_checker as ec

LONG_TEXT = " ".join(["Bugungi kunda ta'lim tizimi jamiyat taraqqiyotining asosiy omili"] * 15)
CYRILLIC_TEXT = " ".join(["Бугунги кунда таълим тизими жамият тараққиётининг асосий омили"] * 15)


class EssayCheckerTest(unittest.TestCase):
    def setUp(self):
        # Hisobot endi matn bo'yicha ham keshlanadi (bir xil esse — bir xil
        # ball). Testlar ketma-ket bir xil matnni ishlatadi, shuning uchun
        # har bir test toza kesh bilan boshlanadi.
        ec._REPORT_CACHE.clear()

    def _docx(self, paragraphs):
        from docx import Document
        document = Document()
        for text in paragraphs:
            document.add_paragraph(text)
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    def _report(self, data=None, text=None, topic=""):
        payload = {"scores": {key: 2 for key in ec.CRITERIA_KEYS}}
        payload.update(data or {})
        return ec.normalize_report(payload, text if text is not None else LONG_TEXT, "uz", topic)

    def test_extract_docx_text(self):
        data = self._docx(["Esse mavzusi", "", "Birinchi xat bosh."])
        text = ec.extract_docx_text(data)
        self.assertIn("Esse mavzusi", text)
        self.assertIn("Birinchi xat bosh.", text)

    def test_decode_text_handles_cp1251(self):
        self.assertEqual(ec.decode_text("Salom dunyo".encode("cp1251")), "Salom dunyo")
        self.assertEqual(ec.decode_text("Şahar".encode("utf-8")), "Şahar")

    def test_ocr_candidates_prefer_bigger_models(self):
        keys = [{"label": "Cloudflare", "provider": "cloudflare"},
                {"label": "Groq", "provider": "groq"}]
        with mock.patch.object(ec.ai_pool, "keys", return_value=keys):
            rows = ec._vision_rows()
        pairs = asyncio.run(ec._ocr_candidates(rows))
        models = [model for _row, model, _kind in pairs]
        # Kichik model 160 so'z yig'ib, kattasi sinalmay qolmasin.
        self.assertEqual(models[0], "qwen/qwen3.8-27b")
        self.assertGreater(ec._model_strength(models[0]),
                           ec._model_strength("@cf/llava-hf/llava-1.5-7b-hf"))

    def test_twelve_bands_with_two_points_each(self):
        report = self._report()
        self.assertEqual(len(ec.CRITERIA), 12)
        self.assertEqual(report["total"], 24)
        self.assertEqual(report["max_total"], 24)

    def test_scores_written_as_text_are_parsed(self):
        scores = ec.band_scores({"imlo": "2/2", "tinish": "1 ball", "soz": None,
                                 "mantiq": "1,5 ball", "izchillik": "0.5/2"})
        self.assertEqual(scores["imlo"], 2)
        self.assertEqual(scores["tinish"], 1)
        # Rasmiy mezonda yarim ball bor.
        self.assertEqual(scores["mantiq"], 1.5)
        self.assertEqual(scores["izchillik"], 0.5)
        # Baholanmagan band 0 emas, o'rtacha 1 ball oladi.
        self.assertEqual(scores["soz"], 1)

    def test_criteria_with_other_names_are_counted(self):
        # AI bandni «qo'shimchalar», «punktuatsiya», «adabiy til» deb yozsa ham
        # hisobotda o'sha band baholangan bo'lishi kerak — 0 ga tushmasin.
        scores = ec.band_scores({"Uslub": 2, "qo'shimchalar": 1, "so'z qo'llash": 2,
                                 "punktuatsiya": 1, "orfografiya": 2, "adabiy til": 2,
                                 "tuzilma": 2, "mazmuniy izchillik": 2})
        self.assertEqual(scores["uslub"], 2)
        self.assertEqual(scores["qoshimchalar"], 1)
        self.assertEqual(scores["soz"], 2)
        self.assertEqual(scores["tinish"], 1)
        self.assertEqual(scores["imlo"], 2)
        self.assertEqual(scores["adabiy"], 2)
        self.assertEqual(scores["qismlar"], 2)
        self.assertEqual(scores["izchillik"], 2)
        self.assertEqual(scores["dalillar"], 1)

    def test_notes_with_other_names_are_kept(self):
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "notes": {"qo'shimchalar": "«bormoqda» so'zida qo'shimcha noto'g'ri."}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertIn("bormoqda", report["notes"]["qoshimchalar"])

    def test_missing_criteria_are_filled_not_scored_zero(self):
        data = {"scores": {"uslub": 2, "qarashlar": 2}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(len(report["scores"]), 12)
        for key in ec.CRITERIA_KEYS:
            self.assertGreaterEqual(report["scores"][key], 1)
        self.assertEqual(report["missing_criteria"],
                         [key for key in ec.CRITERIA_KEYS if key not in ("uslub", "qarashlar")])
        self.assertIn("estimated", report["flags"])
        self.assertEqual(len(ec.criteria_payload(report, "uz")), 12)

    def test_report_lists_all_twelve_criteria(self):
        body = ec.format_report(self._report(), "uz")
        crit = ec.labels("uz")["crit"]
        for band, key in enumerate(ec.CRITERIA_KEYS, 1):
            self.assertIn(f"{band}. {crit[key]} — 2/2", body)

    def test_claimed_error_count_reads_notes_in_three_languages(self):
        self.assertEqual(ec.claimed_error_count("7 dan ortiq imlo xatosi bor"), 7)
        self.assertEqual(ec.claimed_error_count("3-4 ta tinish xatosi"), 3)
        self.assertEqual(ec.claimed_error_count("более 7 ошибок"), 7)
        self.assertEqual(ec.claimed_error_count("more than 7 errors"), 7)
        # Xatoga aloqasi yo'q sonlar hisobga olinmaydi.
        self.assertEqual(ec.claimed_error_count("100 so'zdan kam"), 0)
        self.assertEqual(ec.claimed_error_count("12 mezon bo'yicha"), 0)

    def test_note_claiming_more_errors_lowers_the_band(self):
        """«7 dan ortiq xato» izohli band 2 ball bo'lib qolmasligi kerak."""
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        data = {"scores": scores, "errors": [],
                "notes": {"imlo": "3-4 ta imlo xatosi aniqlandi.",
                          "tinish": "Tinish belgilari noto'g'ri, 7 dan ortiq xato.",
                          "soz": "So'z qo'llashda 7 dan ortiq xato bor."}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["scores"]["imlo"], 1)
        self.assertEqual(report["scores"]["tinish"], 0)
        self.assertEqual(report["scores"]["soz"], 0)

    def test_band_scores_are_clamped_to_official_range(self):
        report = ec.normalize_report({"scores": {"imlo": 7, "tinish": -3}}, LONG_TEXT, "uz")
        self.assertEqual(report["scores"]["imlo"], 2)
        self.assertEqual(report["scores"]["tinish"], 0)

    def test_word_count_does_not_change_the_score(self):
        # So'zlar soni baholanmaydi: ball faqat 12 mezon yig'indisidan olinadi.
        for text in ("Qisqa matn.", LONG_TEXT):
            report = self._report(text=text)
            self.assertNotIn("short", report["flags"])
            self.assertNotIn("ocr_short", report["flags"])
            self.assertEqual(report["total"], 24)

    def test_partial_ocr_text_is_graded_by_criteria_only(self):
        # Qo'lyozmadan kam matn chiqsa ham qisqa hajm uchun jazo qo'llanmaydi.
        text = " ".join(["Bugungi kunda ta'lim tizimi jamiyat taraqqiyotining omili"] * 6)
        report = ec.normalize_report({"scores": {key: 2 for key in ec.CRITERIA_KEYS}},
                                     text, "uz", "", from_image=True)
        self.assertNotIn("ocr_short", report["flags"])
        self.assertNotIn("short", report["flags"])
        self.assertEqual(report["total"], 24)

    def test_report_does_not_show_word_count(self):
        body = ec.format_report(self._report(), "uz")
        self.assertNotIn("So'zlar", body)
        self.assertNotIn("100 so'z", body)

    def test_style_only_corrections_are_not_counted_as_imlo(self):
        """«men» takrori va «lar» qo'shimchasi imlo xatosi emas.

        Foydalanuvchi hisobotida shu to'rt «imlo xatosi» bandni 1/2 ga
        tushirgan, holbuki matnda imlo xatosi yo'q edi.
        """
        text = ("Bu islohotlar mamlakatimizning iqtisodiy rivojlanishiga, "
                "fuqarolarining hayot darajasini oshirishga yordam berdi. "
                "Men o'z-o'zimni bilishim bilan men o'z hayotimni yaxshilashim "
                "mumkin edi.")
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [
                    {"quote": "Men o'z-o'zimni bilishim bilan men o'z hayotimni",
                     "fix": "Men o'z-o'zini bilishim bilan hayotimni",
                     "type": "imlo", "rule": "ortiqcha «men» olib tashlandi"},
                    {"quote": "fuqarolarining hayot darajasini oshirishga",
                     "fix": "fuqarolar hayot darajasini oshirishga",
                     "type": "imlo", "rule": "ortiqcha «lar» olib tashlandi"},
                ]}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["scores"]["imlo"], 2)

    def test_real_spelling_error_is_still_counted(self):
        text = "Bu masala tobiiyki har bir oilada muhim o'rin tutadi."
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "tobiiyki", "fix": "tabiiyki",
                            "type": "imlo", "rule": "imlo xatosi"}]}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(len(report["errors"]), 1)

    def test_advice_does_not_ask_for_a_section_that_exists(self):
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "sections": {"xulosa": True},
                "advice": ["Xulosa bo'limini qo'shing, asosiy fikrlarni yakunlang.",
                           "Dalillarni statistik ma'lumot bilan boyiting."]}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertTrue(all("qo'shing" not in item for item in report["advice"]))
        self.assertIn("Dalillarni", " ".join(report["advice"]))

    def test_garbled_ocr_text_is_detected(self):
        self.assertTrue(ec._looks_garbled(
            "ƃuıʇɹɐʇs ɯǝlqoɹd ʇxǝʇ ɹo ʇɐɥʇ ʇı ˙ʇxǝʇ lɐuƃıs"))
        self.assertFalse(ec._looks_garbled(LONG_TEXT))

    def test_short_ocr_text_keeps_no_unexplained_zero_bands(self):
        """Rasmdan 100 so'zdan kam o'qilsa ham bandlar izohsiz 0 bo'lmaydi.

        Foydalanuvchi hisobotida tuzilma «Kirish ✅ · Asosiy ✅ · Xulosa ✅»
        bo'lsa-da 1–4 bandlar izohsiz 0, tinish va so'z qo'llash 1/2 chiqib,
        yonida «xato topilmadi» yozuvi turardi.
        """
        text = (
            "Bugungi kunda o'smir yoshdagi bolalarning telefon vositalaridan "
            "foydalanish masalasi jamiyatimizda dolzarb masalalardan biriga "
            "aylanmoqda. Bu borada insonlarning fikrlari turlicha.\n\n"
            "Ayrimlar telefondan foydalanishni foydali deb hisoblasa, boshqalar "
            "uning salbiy tomonlarini ta'kidlaydi.\n\n"
            "Shaxsiy fikrimga ko'ra, men telefondan foydalanish tarafdoriman. "
            "Sababi, o'quvchilar va ota-onalar kunlik baholarni ko'rishi mumkin.\n\n"
            "Xulosa qilib aytganda, har ikki fikrning ham o'ziga yarasha joyi bor."
        )
        self.assertLess(ec.word_count(text), ec.MIN_WORDS)
        data = {"scores": {"imlo": 2, "tinish": 1, "qoshimchalar": 1, "soz": 1},
                "notes": {}, "errors": [],
                "sections": {"kirish": True, "asosiy": True, "xulosa": True}}
        report = ec.normalize_report(data, text, "uz", "", from_image=True)
        for key in ("uslub", "qarashlar", "dalillar", "qismlar"):
            self.assertGreater(report["scores"][key], 0, key)
        self.assertEqual(report["scores"]["qismlar"], 2)
        # Ro'yxatda ham, izohda ham xato yo'q — tinish rasmiy jadval bo'yicha 2.
        self.assertEqual(report["scores"]["tinish"], 2)
        # So'z qo'llashdagi past baho saqlanadi, lekin hisobot «xato topilmadi»
        # deb da'vo qilmaydi — yumshoq izoh chiqadi.
        self.assertEqual(report["scores"]["soz"], 1)
        body = ec.format_report(report, "uz")
        self.assertNotIn("xato topilmadi", body)
        self.assertIn("Ro'yxatga olingan aniq xato yo'q", body)

    def test_strengths_and_advice_are_always_present(self):
        """Model yozmasa ham «Kuchli tomonlar» va «Maslahatlar» bo'sh qolmaydi."""
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores.update({"mantiq": 1, "izchillik": 1.5})
        report = ec.normalize_report({"scores": scores, "errors": [],
                                      "strengths": ["..."], "advice": ["—"]},
                                     LONG_TEXT, "uz")
        self.assertTrue(report["strengths"])
        self.assertTrue(report["advice"])
        self.assertNotIn("...", " ".join(report["strengths"]))
        self.assertIn("Mantiqiy qurilish", " ".join(report["advice"]))
        body = ec.format_report(report, "uz")
        self.assertIn("Kuchli tomonlar", body)
        self.assertIn("Maslahatlar", body)
        payload = ec.report_payload(report, "uz")
        self.assertTrue(payload["strengths"])
        self.assertTrue(payload["advice"])

    def test_missing_notes_are_filled_by_a_second_request(self):
        """Izohsiz past bandlar uchun modeldan alohida so'raladi."""
        calls = []
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores.update({"mantiq": 1, "soz": 1})
        main = json.dumps({"scores": scores, "errors": []})
        detail = json.dumps({
            "notes": {"mantiq": "Xatboshilar orasida bog'lanish yo'q.",
                      "soz": "«katta» o'rniga «ulkan» mos keladi."},
            "errors": [],
            "strengths": ["Kirish va xulosa joyida."],
            "advice": ["Xatboshilarni bog'lovchi so'zlar qo'shing."],
        })

        async def fake_complete(prompt, **kwargs):
            calls.append(prompt)
            return detail if "qayta baholamang" in prompt else main

        original = ai_api._chat_complete
        ai_api._chat_complete = fake_complete
        try:
            report = asyncio.run(ec.analyze_essay(LONG_TEXT, "uz", ""))
        finally:
            ai_api._chat_complete = original
        self.assertEqual(len(calls), 2)
        self.assertIn("bog'lanish", report["notes"]["mantiq"])
        self.assertIn("ulkan", report["notes"]["soz"])
        self.assertEqual(report["strengths"], ["Kirish va xulosa joyida."])
        # Qo'shimcha so'rov ballarni o'zgartirmaydi.
        self.assertEqual(report["scores"]["mantiq"], 1)

    def test_complete_report_does_not_ask_again(self):
        calls = []
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["mantiq"] = 1
        main = json.dumps({"scores": scores, "errors": [],
                           "notes": {"mantiq": "Ikki xatbosh orasida bog'lanish yo'q."},
                           "strengths": ["Imlo toza."], "advice": ["Bog'lanishni tuzating."]})

        async def fake_complete(prompt, **kwargs):
            calls.append(prompt)
            return main

        original = ai_api._chat_complete
        ai_api._chat_complete = fake_complete
        try:
            report = asyncio.run(ec.analyze_essay(LONG_TEXT, "uz", ""))
        finally:
            ai_api._chat_complete = original
        self.assertEqual(len(calls), 1)
        self.assertIn("Ikki xatbosh orasida bog'lanish yo'q", report["notes"]["mantiq"])

    def test_placeholder_note_does_not_justify_a_zero(self):
        """Namunadagi «qisqa asos» izoh emas: u 0 ballni oqlamaydi."""
        data = {"scores": {"uslub": 0}, "notes": {"uslub": "qisqa asos"}, "errors": []}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["notes"]["uslub"], "")
        self.assertEqual(report["scores"]["uslub"], 2)
        self.assertNotIn("qisqa asos", ec.format_report(report, "uz"))

    def test_personal_view_phrases_from_handwriting_are_recognised(self):
        for phrase in ("Shaxsiy fikrimga ko'ra, men telefondan foydalanish tarafdoriman.",
                       "Men bu fikrga qo'shilaman.",
                       "Mening fikrimcha, musiqa muhim.",
                       "Fikrimcha, bu masala dolzarb."):
            self.assertTrue(ec._has_personal_view(phrase), phrase)
        self.assertFalse(ec._has_personal_view("Bugungi kunda telefon masalasi dolzarb."))

    def test_no_errors_line_requires_full_error_bands(self):
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["qoshimchalar"] = 1
        data = {"scores": scores, "errors": [],
                "notes": {"qoshimchalar": "Qo'shimchalar noo'rin tanlangan."}}
        body = ec.format_report(ec.normalize_report(data, LONG_TEXT, "uz"), "uz")
        self.assertNotIn("xato topilmadi", body)
        self.assertIn("noo'rin", body)
        clean = ec.format_report(self._report({"errors": []}), "uz")
        self.assertIn("xato topilmadi", clean)

    def test_fake_errors_are_dropped(self):
        # AI to'g'ri so'zni «xato» deb, tuzatish o'rniga o'sha so'zni qaytargan.
        text = ("Insho mavzusida ta'lim tizimi haqida yozildi. "
                "Universitetlari bugun keng imkoniyat yaratmoqda. Tobiiyki. ") * 8
        report = self._report({"errors": [
            {"quote": "Insho", "fix": "Insho", "type": "imlo"},
            {"quote": "universitetlari", "fix": "universitetlari → universitetlari",
             "type": "imlo"},
            {"quote": "ta'lim", "fix": "to'g'ri yozilishi kerak", "type": "imlo"},
            {"quote": "Tobiiyki", "fix": "Tabiiyki", "type": "imlo"},
        ]}, text=text)
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["errors"][0]["fix"], "Tabiiyki")

    def test_ocr_continuation_does_not_repeat_text(self):
        head = "Birinchi xatbosh. Ikkinchi jumla shu yerda boshlanadi"
        tail = "boshlanadi va davom etadi."
        self.assertEqual(ec._join_continuation(head, tail),
                         "Birinchi xatbosh. Ikkinchi jumla shu yerda boshlanadi va davom etadi.")
        self.assertEqual(ec._join_continuation("Salom", "dunyo"), "Salom\ndunyo")

    def test_vision_config_disables_thinking_for_new_models(self):
        config = ec._vision_config("gemini-2.5-flash", 4096)
        self.assertEqual(config["thinkingConfig"], {"thinkingBudget": 0})
        self.assertNotIn("thinkingConfig", ec._vision_config("gemini-2.0-flash", 4096))

    def test_google_answer_joins_text_parts_without_thoughts(self):
        body = json.dumps({"candidates": [{"content": {"parts": [
            {"text": "o'ylash", "thought": True}, {"text": "{\"a\": "},
            {"text": "1}"}]}, "finishReason": "STOP"}]})
        self.assertEqual(ai_api._google_text(body), '{"a": 1}')
        self.assertTrue(ai_api._google_thinks("gemini-2.5-flash"))
        self.assertTrue(ai_api._google_thinks("gemini-flash-lite-latest"))
        self.assertFalse(ai_api._google_thinks("gemini-2.0-flash"))
        self.assertFalse(ai_api._google_thinks("gemma-3-27b-it"))

    def test_vision_text_reports_truncation(self):
        body = json.dumps({"candidates": [{"content": {"parts": [{"text": "matn"}]},
                                           "finishReason": "MAX_TOKENS"}]})
        self.assertEqual(ec._vision_text(body), ("matn", True))
        done = json.dumps({"candidates": [{"content": {"parts": [{"text": "matn"}]},
                                           "finishReason": "STOP"}]})
        self.assertEqual(ec._vision_text(done), ("matn", False))

    def test_truncated_ai_json_still_gives_a_report(self):
        # Gemini o'ylash byudjetini sarflab javobni yarmida to'xtatishi mumkin.
        cut = '{"scores": {"uslub": 2, "qarashlar": 1, "dalillar":'
        data = ec._parse_json_object(cut)
        self.assertIsNotNone(data)
        self.assertEqual(data["scores"]["uslub"], 2)

    def test_template_json_in_reply_is_not_taken_as_report(self):
        # Model topshiriqdagi namuna JSON'ni ham javobiga ko'chiradi: namuna
        # (barcha bandlari 0) hisobot sifatida olinib, esse «baholanmadi»
        # bo'lib qolmasligi kerak.
        answer = ('Namuna: {"scores": {"uslub": 0, "qarashlar": 0}, "notes": {}}\n'
                  'Natija: {"scores": {"uslub": 2, "qarashlar": 1.5}, "notes": {}}')
        data = ec._parse_json_object(answer)
        self.assertEqual(data["scores"]["uslub"], 2)
        self.assertEqual(data["scores"]["qarashlar"], 1.5)
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertGreater(report["total"], 0)

    def test_report_is_requested_again_when_answer_is_not_json(self):
        answers = ["⚠️ AI serverga ulanib bo'lmadi.",
                   json.dumps({"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                               "sections": {"kirish": True, "asosiy": True, "xulosa": True}})]
        calls = []

        async def fake_complete(prompt, **kwargs):
            calls.append(kwargs.get("max_tokens"))
            return answers[min(len(calls), len(answers)) - 1]

        original = ai_api._chat_complete
        ai_api._chat_complete = fake_complete
        try:
            report = asyncio.run(ec.analyze_essay(LONG_TEXT, "uz", ""))
        finally:
            ai_api._chat_complete = original
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], 4000)
        self.assertEqual(report["total"], 24)

    def test_off_topic_essay_gets_two_points(self):
        report = self._report({"topic_match": False}, topic="Ta'limdagi islohotlar")
        self.assertIn("offtopic", report["flags"])
        self.assertEqual(report["total"], 2)

    def test_copied_essay_gets_two_points(self):
        report = self._report({"plagiarism_suspected": True})
        self.assertIn("copied", report["flags"])
        self.assertEqual(report["total"], 2)

    def test_handwritten_photo_is_not_marked_as_copied(self):
        # Qo'lyozma suratini manba bilan solishtirib bo'lmaydi: model bu
        # ayblovni matn tushunarsiz bo'lganda aytadi va yaxshi esse 2 ball olib
        # qolardi.
        data = {"plagiarism_suspected": True}
        report = ec.normalize_report(
            dict(data, scores={key: 2 for key in ec.CRITERIA_KEYS}),
            LONG_TEXT, "uz", "", from_image=True)
        self.assertNotIn("copied", report["flags"])
        self.assertEqual(report["total"], 24)

    def test_all_zero_answer_with_copied_flag_is_retried(self):
        # Logda: 554 so'zli matnga 12 bandning hammasi 0 va «ko'chirilgan»
        # bayrog'i — bunday javob ishonchsiz, qayta so'ralishi kerak.
        report = ec.normalize_report(
            {"scores": {key: 0 for key in ec.CRITERIA_KEYS},
             "plagiarism_suspected": True}, LONG_TEXT, "uz", "")
        self.assertIn("copied", report["flags"])
        self.assertTrue(ec._unscored(report))
        # Rasmiy «0/2 ball» qoidalarida bandlar haqiqatan 0 bo'ladi.
        settled = self._report(text="")
        self.assertIn("blank", settled["flags"])
        self.assertFalse(ec._unscored(settled))

    def test_only_introduction_gets_zero(self):
        report = self._report({"sections": {"kirish": True, "asosiy": False, "xulosa": False}})
        self.assertIn("notask", report["flags"])
        self.assertEqual(report["total"], 0)

    def test_blank_work_gets_zero(self):
        report = self._report(text="")
        self.assertIn("blank", report["flags"])
        self.assertEqual(report["total"], 0)
        self.assertEqual(report["scale_75"], 0)

    def test_full_cyrillic_essay_gets_zero(self):
        # Rasmiy qoida: to'liq kirill alifbosidagi ish tekshirilmaydi — 0 ball.
        report = self._report(text=CYRILLIC_TEXT)
        self.assertIn("cyrillic", report["flags"])
        self.assertEqual(report["script"], "cyrillic")
        self.assertEqual(report["total"], 0)
        self.assertEqual(report["scale_75"], 0)
        self.assertIn("0 ball", ec.format_report(report, "uz"))
        prompt = ec.build_prompt(CYRILLIC_TEXT, "Mavzu")
        self.assertIn("to'liq kirill alifbosida", prompt)
        self.assertIn("0 ball", prompt)

    def test_latin_essay_keeps_latin_rules(self):
        report = self._report()
        self.assertEqual(report["script"], "latin")
        self.assertIn("lotin yozuvidagi o'zbek alifbosida", ec.build_prompt(LONG_TEXT, "Mavzu"))

    def test_cyrillic_word_in_latin_text_is_a_spelling_error(self):
        # Rasmiy qoida: lotin matni ichidagi kirill so'z — imloviy xato.
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "мактаб", "fix": "maktab", "type": "imlo"}]}
        text = LONG_TEXT + " Мактаб таълими жуда муҳим."
        report = ec.normalize_report(data, text, "uz", "", from_image=True)
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["scores"]["imlo"], 1.5)

    def test_alphabet_swap_inside_latin_text_is_not_double_counted(self):
        # Lotin matnida «maktab» → «мактаб» — alifbo almashtirish emas, balki
        # o'sha kirill so'zning o'zi xato sifatida bir marta sanaladi.
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "maktab", "fix": "мактаб", "type": "imlo"},
                           {"quote": "maktab", "fix": "maktab", "type": "imlo"}]}
        text = LONG_TEXT + " maktab ta'limi muhim."
        report = ec.normalize_report(data, text, "uz", "", from_image=True)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["scores"]["imlo"], 2)

    def test_prompt_asks_for_a_full_spelling_check(self):
        prompt = ec.build_prompt(LONG_TEXT, "Mavzu")
        self.assertIn("IMLO TEKSHIRUVI", prompt)
        self.assertIn("har bir so'zning yozilishini tekshiring", prompt)
        self.assertIn("to'g'ri yozilgan so'zni «xato» deb yozmang", prompt)
        self.assertIn(str(ec.MAX_ERRORS), prompt)

    def test_scale_75_conversion(self):
        # Rasmiy jadval: 24→75, 23,5→74, 18→63, 12→51, 0,5→28, 0→0.
        self.assertEqual(ec.to_scale_75(24), 75)
        self.assertEqual(ec.to_scale_75(23.5), 74)
        self.assertEqual(ec.to_scale_75(18), 63)
        self.assertEqual(ec.to_scale_75(12), 51)
        self.assertEqual(ec.to_scale_75(0.5), 28)
        self.assertEqual(ec.to_scale_75(0), 0)
        self.assertEqual(self._report()["scale_75"], 75)

    def test_plan_and_epigraph_are_reported(self):
        report = self._report({"has_plan": True, "has_epigraph": True})
        self.assertTrue(report["plan_written"])
        self.assertTrue(report["epigraph_written"])
        body = ec.format_report(report, "uz")
        self.assertIn("reja yozilgan", body)
        self.assertIn("epigraf yozilgan", body)

    def test_report_lists_every_band_and_total(self):
        # Haqiqiy imlo xatosi: o'zak harflari o'zgargan (asosiy → assosiy).
        report = self._report({"errors": [{"quote": "asosiy", "fix": "assosiy",
                                            "type": "imlo", "rule": "imlo qoidasi"}],
                               "review": "Yaxshi ish."})
        text = ec.format_report(report, "uz")
        # Bitta imlo xatosi — rasmiy jadval bo'yicha 1,5 ball.
        self.assertIn("23,5/24 ball (98%)", text)
        self.assertIn("7. Imlo — 1,5/2", text)
        self.assertIn("12. Adabiy til me'yorlari — 2/2", text)
        self.assertIn("assosiy", text)
        self.assertNotIn("<", text)

    def test_report_shows_scale_and_structure(self):
        report = self._report({"sections": {"kirish": True, "asosiy": True, "xulosa": False}})
        body = ec.format_report(report, "uz")
        self.assertIn("75 ballik shkala: 75/75", body)
        self.assertIn("Tuzilma", body)
        self.assertIn("Xulosa ❌", body)

    def test_errors_are_capped(self):
        total = ec.MAX_ERRORS + 10
        errors = [{"quote": f"xato {i}", "fix": "to'g'ri", "type": "imlo"}
                  for i in range(total)]
        report = self._report({"errors": errors},
                              text=" ".join(f"xato {i}" for i in range(total)))
        self.assertEqual(len(report["errors"]), ec.MAX_ERRORS)

    def test_payload_for_mini_app(self):
        report = self._report({"notes": {"imlo": "Ikki imlo xatosi bor."},
                               "sections": {"kirish": True, "asosiy": True, "xulosa": True}})
        payload = ec.report_payload(report, "uz")
        self.assertEqual(payload["total"], 24)
        self.assertEqual(payload["scale_75"], 75)
        self.assertEqual(payload["percent"], 100)
        self.assertEqual(len(payload["criteria"]), 12)
        self.assertEqual(payload["criteria"][0]["band"], 1)
        self.assertEqual(payload["criteria"][0]["name"], "Publitsistik uslub")
        self.assertEqual(payload["labels"]["total"], "Jami")
        self.assertTrue(payload["sections"]["asosiy"])
        # Mini App bot bilan bir xil yakuniy hisobni ko'rsatadi.
        self.assertEqual(payload["bands_sum"], 24)
        self.assertFalse(payload["rule"])
        self.assertEqual(payload["labels"]["final"], "Yakuniy natija")
        self.assertEqual(payload["labels"]["final_sum"], "12 band yig'indisi")

    def test_prompt_contains_official_bands_and_topic(self):
        prompt = ec.build_prompt("Matn.", "Mavzu matni")
        self.assertIn("12 ta band", prompt)
        self.assertIn("Mavzu matni", prompt)
        self.assertIn("FAQAT 0, 0,5, 1, 1,5 yoki 2 ball", prompt)
        self.assertIn("reja va epigraf yozilmaydi", prompt)

    def test_word_count_keeps_apostrophe_words(self):
        self.assertEqual(ec.word_count("Bir ikki uch, to'rt!"), 4)

    def test_cyrillic_ratio(self):
        self.assertGreater(ec.cyrillic_ratio(CYRILLIC_TEXT), 0.9)
        self.assertEqual(ec.cyrillic_ratio("Salom dunyo"), 0)

    def test_labels_fallback_for_unknown_language(self):
        self.assertEqual(ec.labels("de")["total"], "Total")

    def test_explanation_as_fix_is_not_an_error(self):
        """«asrash (to'g'ri: ...)» kabi izoh tuzatish emas — so'z xato emas."""
        self.assertTrue(ec._explanation_fix("asrashi (to'g'ri: asrash)"))
        self.assertTrue(ec._explanation_fix("inshootlar (kontekstga mos emas, ehtimol 'ishlar')"))
        self.assertFalse(ec._explanation_fix("Tabiiyki"))

    def test_suffix_only_change_is_not_a_spelling_error(self):
        """To'g'ri so'zning boshqa shakli imlo xatosi sifatida sanalmaydi."""
        self.assertTrue(ec._suffix_only_change("ko'kalamzorlar", "ko'kalamzorliklar"))
        self.assertTrue(ec._suffix_only_change("asrashi", "asrash"))
        self.assertFalse(ec._suffix_only_change("Tobiiyki", "Tabiiyki"))
        self.assertFalse(ec._suffix_only_change("Xoriy", "Xorijiy"))

    def test_report_drops_explained_and_suffix_only_corrections(self):
        text = ("Ekologiya juda muhim. Ko'kalamzorlar va inshootlar bor. "
                "Tobiiyki, asrashi kerak. " * 20)
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS}, "errors": [
            {"quote": "asrashi", "fix": "asrashi (to'g'ri: asrash)", "type": "imlo"},
            {"quote": "ko'kalamzorlar", "fix": "ko'kalamzorliklar", "type": "imlo"},
            {"quote": "inshootlar", "fix": "inshootlar (kontekstga mos emas)", "type": "soz"},
            {"quote": "Tobiiyki", "fix": "Tabiiyki", "type": "imlo"},
        ]}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual([item["quote"] for item in report["errors"]], ["Tobiiyki"])
        self.assertEqual(report["scores"]["imlo"], 1.5)

    def test_struck_out_fragment_is_not_part_of_the_text(self):
        """Ustidan chizilgan so'z — o'chirilgan: xato sifatida baholanmaydi."""
        self.assertEqual(ec._strip_struck("Salom ~~xato so'z~~ dunyo"), "Salom dunyo")
        self.assertEqual(ec._strip_struck("Bir ~~eski gap\nkeyingi qator~~ ikki"), "Bir ikki")

    def test_docx_struck_run_is_skipped(self):
        from docx import Document
        document = Document()
        paragraph = document.add_paragraph()
        paragraph.add_run("To'g'ri ")
        struck = paragraph.add_run("xato")
        struck.font.strike = True
        paragraph.add_run(" matn")
        buffer = io.BytesIO()
        document.save(buffer)
        text = ec.extract_docx_text(buffer.getvalue())
        self.assertEqual(text.strip(), "To'g'ri  matn")
        self.assertNotIn("xato", text)

    def test_sideways_photo_is_read_after_rotation(self):
        """Yon yotgan suratda matn kam chiqsa, rasm burib qayta o'qiladi."""
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (300, 200), "white").save(buffer, format="JPEG")
        jpeg = buffer.getvalue()
        long_text = " ".join(["ekologiya muhim masala"] * 40)
        seen = []

        async def fake_read(row, model, data, mime, prompt, kind="google", alternates=()):
            seen.append(data)
            return ("Qisqa matn", True) if len(seen) == 1 else (long_text, True)

        row = {"name": "g", "provider": "google", "api_key": "k",
               "base_url": "https://generativelanguage.googleapis.com/v1beta",
               "models": "gemini-2.5-flash"}
        with mock.patch.object(ec.ai_pool, "keys", return_value=[row]), \
                mock.patch.object(ec, "_live_vision_models",
                                  mock.AsyncMock(return_value=[])), \
                mock.patch.object(ec, "_order_models", return_value=["gemini-2.5-flash"]), \
                mock.patch.object(ec, "prepare_image", return_value=(jpeg, "image/jpeg")), \
                mock.patch.object(ec, "_read_full_page", fake_read):
            text = asyncio.run(ec.ocr_image(b"rotation-test-" + bytes(str(time.time()), "ascii")))

        self.assertIn("ekologiya", text)
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1])

    def test_ocr_uses_groq_vision_when_google_is_blocked(self):
        """Google hudud cheklovi bilan yopilgan bo'lsa, Groq vision o'qiydi."""
        from PIL import Image
        google = {"name": "g", "provider": "google", "api_key": "k1",
                  "base_url": "https://generativelanguage.googleapis.com/v1beta",
                  "models": "gemini-2.5-flash"}
        groq = {"name": "groq", "provider": "groq", "api_key": "k2",
                "base_url": "https://api.groq.com/openai/v1",
                "models": "qwen/qwen3.8-27b, allam-2-7b"}
        buffer = io.BytesIO()
        Image.new("RGB", (400, 500), "white").save(buffer, format="JPEG")
        long_text = " ".join(["ekologiya muhim masala"] * 40)

        async def google_fail(*_args, **_kwargs):
            return "", False, False

        async def chat_ok(*_args, **_kwargs):
            return long_text, False, True

        ec._VISION_SKIP.clear()
        with mock.patch.object(ec.ai_pool, "keys", return_value=[google, groq]), \
                mock.patch.object(ec, "_live_vision_models",
                                  mock.AsyncMock(return_value=[])), \
                mock.patch.object(ec, "prepare_image",
                                  return_value=(buffer.getvalue(), "image/jpeg")), \
                mock.patch.object(ec, "_vision_call", google_fail), \
                mock.patch.object(ec, "_chat_vision_call", chat_ok):
            text = asyncio.run(ec.ocr_image(b"groq-vision-" +
                                            bytes(str(time.time()), "ascii")))
        ec._VISION_SKIP.clear()
        self.assertIn("ekologiya", text)

    def test_continuation_switches_model_when_limit_is_hit(self):
        """Model limitga ursa, sahifaning davomi boshqa modelda o'qiladi."""
        head = "birinchi qism matni " * 12
        tail = "davomi boshqa modelda " * 10
        row_a = {"name": "a", "provider": "google", "api_key": "k1",
                 "base_url": "", "models": ""}
        row_b = {"name": "b", "provider": "groq", "api_key": "k2",
                 "base_url": "", "models": ""}
        calls = []

        async def fake_call(row, model, kind, data, mime, prompt, total=90):
            calls.append(row["name"])
            if prompt == ec.OCR_PROMPT:
                return head, True, True
            if row["name"] == "a":
                return "", False, False      # model limitga uchradi
            return tail, False, True

        ec._VISION_SKIP.clear()
        with mock.patch.object(ec, "_page_call", fake_call):
            text, served = asyncio.run(ec._read_full_page(
                row_a, "m1", b"img", "image/jpeg", ec.OCR_PROMPT,
                alternates=[(row_b, "m2", "chat")]))
        ec._VISION_SKIP.clear()
        self.assertIn("birinchi", text)
        self.assertIn("davomi", text)
        self.assertTrue(served)
        self.assertEqual(calls, ["a", "a", "b"])

    def test_unavailable_vision_is_not_called_unreadable_photo(self):
        """Rasm o'qish kaliti bo'lmasa, sabab «xizmat javob bermadi» bo'ladi."""
        with mock.patch.object(ec.ai_pool, "keys", return_value=[]):
            text = asyncio.run(ec.ocr_image(b"no-key-image"))
        self.assertEqual(text, "")
        self.assertEqual(ec.LAST_OCR_REASON, "unavailable")

    def test_tall_handwriting_page_is_split_into_halves(self):
        """Uzun daftar sahifasi ikki yarimga bo'lib o'qiladi, takror qo'shilmaydi."""
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (800, 1600), "white").save(buffer, format="JPEG")
        self.assertEqual(len(ec.split_page(buffer.getvalue())), 2)
        self.assertEqual(ec.split_page(b"not-an-image"), [])
        self.assertEqual(ec._join_halves(["bir ikki uch to'rt", "ikki uch to'rt besh"]),
                         "bir ikki uch to'rt besh")
        self.assertEqual(ec._join_halves(["bir ikki", "uch to'rt"]),
                         "bir ikki\nuch to'rt")

    def test_open_notebook_spread_is_read_as_two_pages(self):
        """Ochilgan daftar surati chap/o'ng sahifaga bo'linadi (qatorlar aralashmasin)."""
        from PIL import Image
        wide = io.BytesIO()
        Image.new("RGB", (1200, 800), "white").save(wide, format="JPEG")
        self.assertEqual(len(ec.split_spread(wide.getvalue())), 2)
        tall = io.BytesIO()
        Image.new("RGB", (800, 1200), "white").save(tall, format="JPEG")
        self.assertEqual(ec.split_spread(tall.getvalue()), [])
        self.assertEqual(ec.split_spread(b"not-an-image"), [])

    def test_location_block_skips_the_whole_google_key(self):
        """«location is not supported» — butun kalit chetlatiladi, faqat bitta model emas."""
        row = {"name": "Google AI 1", "provider": "google",
               "models": "gemini-2.5-flash,gemini-2.0-flash"}
        ec._VISION_SKIP.clear()
        ec._VISION_ROW_SKIP.clear()
        ec._vision_fail(row, "gemini-2.5-flash", 400,
                        'User location is not supported for the API use.')
        self.assertTrue(ec._vision_row_skipped(row))
        self.assertTrue(ec._vision_skipped(row, "gemini-2.0-flash"))
        ec._VISION_SKIP.clear()
        ec._VISION_ROW_SKIP.clear()

    def test_ocr_line_breaks_are_joined(self):
        raw = "Yangi Oʻzbe-\nkiston nashri, maʼlumot-\nlariga ko'ra"
        self.assertEqual(ec.clean_ocr_text(raw),
                         "Yangi Oʻzbekiston nashri, maʼlumotlariga ko'ra")
        # Raqamlar orasidagi chiziqcha (yil oralig'i) tegilmaydi.
        self.assertEqual(ec.clean_ocr_text("2020-\n2021 yil"), "2020-\n2021 yil")

    def test_handwriting_report_does_not_zero_bands_without_errors(self):
        """Qo'lyozmada AI xato ko'rsatmasa, imlo/tinish kabi bandlar 0 bo'lmasin."""
        scores = {"uslub": 1, "qarashlar": 2, "dalillar": 1, "qismlar": 1,
                  "mantiq": 0, "izchillik": 0, "imlo": 0, "tinish": 0,
                  "qoshimchalar": 0, "soz": 0, "paremiya": 0, "adabiy": 0}
        data = {"scores": scores,
                "sections": {"kirish": True, "asosiy": True, "xulosa": True},
                "errors": [{"quote": "Tobiiyki", "fix": "Tabiiyki", "type": "imlo"}]}
        text = LONG_TEXT + " Tobiiyki"
        image = ec.normalize_report(data, text, "uz", "AI", from_image=True)
        # Bitta xato — rasmiy jadval bo'yicha 1,5 ball.
        self.assertEqual(image["scores"]["imlo"], 1.5)
        self.assertEqual(image["scores"]["tinish"], 2)    # xato ko'rsatilmagan
        self.assertEqual(image["scores"]["paremiya"], 2)  # dalilsiz tushirilmaydi
        self.assertGreater(image["total"], 5)
        # Matn faylida ham ball xatolar sonidan hisoblanadi: tinish xatosi
        # ko'rsatilmagan — 2, imlo esa bitta xato bilan 1,5.
        plain = ec.normalize_report(data, text, "uz", "AI")
        self.assertEqual(plain["scores"]["tinish"], 2)
        self.assertEqual(plain["scores"]["imlo"], 1.5)

    def test_structure_is_detected_from_the_text_not_from_ai(self):
        """Uch xatboshli esse «kirish/asosiy/xulosa yo'q» bo'lib qolmasin."""
        body = ("Bugungi kunda avtomobil importi masalasi dolzarb bo'lib qoldi va "
                "bu haqda ko'p yozilmoqda. Chet el mashinalari sifat va "
                "texnologiya bilan ajralib turadi. ")
        last = ("Xulosa qilib aytganda, ikkala yondashuv ham muhim va muvozanat "
                "kerak. Shu bois mahalliy sanoatni qo'llab-quvvatlash lozim. ")
        text = body * 2 + "\n\n" + body * 2 + "\n\n" + last * 2
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "sections": {"kirish": False, "asosiy": False, "xulosa": False}}
        report = ec.normalize_report(data, text, "uz")
        self.assertTrue(all(report["sections"].values()))
        self.assertEqual(report["scores"]["qismlar"], 2)
        self.assertNotIn("notask", report["flags"])

    def test_error_quote_missing_from_text_is_dropped(self):
        """OCR xatosi/to'qib chiqarilgan so'z «xato» sifatida hisoblanmasin."""
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "xamonaviy", "fix": "zamonaviy", "type": "imlo"},
                           {"quote": "Tobiiyki", "fix": "Tabiiyki", "type": "imlo"}]}
        report = ec.normalize_report(data, LONG_TEXT + " Tobiiyki", "uz")
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["errors"][0]["quote"], "Tobiiyki")

    def test_line_break_hyphen_is_not_a_punctuation_error(self):
        """«standart--larga» — qator oxiridagi ko'chirish chizig'i, tinish xatosi emas."""
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "standart--larga", "fix": "standartlarga",
                            "type": "tinish"}]}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["scores"]["tinish"], 2)

    def test_generic_note_lowering_is_not_forced_up(self):
        """Umumiy gap bilan qo'yilgan 1 ball 2 ga ko'tarilmaydi (oshirib yuborilmasin)."""
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores.update({"uslub": 1, "izchillik": 1})
        data = {"scores": scores,
                "notes": {"uslub": "Matn uslubga yaqin, lekin ba'zi joylarda "
                                   "chetga chiqadi",
                          "izchillik": "Mavzular takrorlanadi, izchil oqim yo'q"}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["scores"]["uslub"], 1)
        self.assertEqual(report["scores"]["izchillik"], 1)

    def test_repetition_claim_with_a_single_occurrence_is_ignored(self):
        # AI «takrorlanadi» deb bir marta uchraydigan jumlani keltirsa, bu
        # tasdiqlangan kamchilik emas.
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["mantiq"] = 1
        text = LONG_TEXT + " Mening fikrimcha, bu masala jiddiy o'rganishni talab qiladi."
        data = {"scores": scores,
                "notes": {"mantiq": "Ba'zi jumlalar takrorlanadi "
                                    "(«Mening fikrimcha, bu masala jiddiy»)"}}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(report["scores"]["mantiq"], 2)

    def test_quoted_defect_still_lowers_the_band(self):
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["izchillik"] = 1
        data = {"scores": scores,
                "notes": {"izchillik": "«Bugungi kunda ta'lim tizimi» fikri har "
                                       "gapda takrorlangan"}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["scores"]["izchillik"], 1)

    def test_paremiya_and_dalillar_are_not_lowered_for_missing_extras(self):
        """Maqol va statistika talab qilinmaydi: shu sabab bilan ball tushmaydi."""
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores.update({"paremiya": 1, "dalillar": 1})
        data = {"scores": scores,
                "notes": {"paremiya": "Atamalar bor, lekin aniq maqol yoki paremiya yo'q",
                          "dalillar": "Misollar bor, lekin aniq statistik ma'lumot yetarli emas"}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["scores"]["paremiya"], 2)
        self.assertEqual(report["scores"]["dalillar"], 2)

    def test_missing_plan_is_not_reported_as_a_defect(self):
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "notes": {"qismlar": "Kirish va xulosa yetarli emas; reja yoki "
                                     "epigraf ham yo'q."}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertNotIn("reja", report["notes"]["qismlar"].lower())
        self.assertIn("Kirish", report["notes"]["qismlar"])

    def test_quota_window_separates_minute_and_daily_limits(self):
        row = {"name": "Google AI 1"}
        ec._VISION_SKIP.clear()
        ec._vision_fail(row, "m1", 429, "quota exceeded ... requests per minute")
        ec._vision_fail(row, "m2", 429, "quota exceeded ... requests per day")
        minute = ec._VISION_SKIP[ec._vision_key(row, "m1")][0] - time.time()
        daily = ec._VISION_SKIP[ec._vision_key(row, "m2")][0] - time.time()
        self.assertLess(minute, 300)
        self.assertGreater(daily, 1500)
        ec._VISION_SKIP.clear()

    def test_prompt_forbids_copying_the_zero_example(self):
        prompt = ec.build_prompt("Matn.", "Mavzu")
        self.assertIn("nusxa ko'chirmang", prompt)
        self.assertNotIn("QAYTA BAHOLASH", prompt)
        self.assertIn("QAYTA BAHOLASH", ec.build_prompt("Matn.", "Mavzu", retry=True))

    def test_all_zero_answer_is_retried_then_not_graded(self):
        calls = []
        zeros = json.dumps({"scores": {key: 0 for key in ec.CRITERIA_KEYS},
                            "sections": {"kirish": False, "asosiy": False, "xulosa": False}})

        async def fake_complete(prompt, **kwargs):
            calls.append(prompt)
            return zeros

        original = ai_api._chat_complete
        ai_api._chat_complete = fake_complete
        try:
            report = asyncio.run(ec.analyze_essay(LONG_TEXT, "uz", "Ta'lim"))
        finally:
            ai_api._chat_complete = original
        # 1 — to'liq hisobot, 2–3 — qisqa (faqat ballar) so'rovi ikki marta,
        # 4 — QAYTA BAHOLASH: sxemadagi nollarni nusxa ko'chirgan javob
        # hisobotga o'tmasligi kerak. Arzon qisqa so'rov birinchi ketadi, shunda
        # uzun topshiriq daqiqalik token limitiga urilmaydi.
        self.assertEqual(len(calls), 4)
        self.assertIn("Faqat JSON qaytaring", calls[1])
        self.assertIn("avvalgi javobda barcha bandlar 0", calls[2])
        self.assertIn("QAYTA BAHOLASH", calls[3])
        self.assertIn("nusxa ko'chirmang", calls[1])
        self.assertTrue(report["not_graded"])
        self.assertEqual(report["reason"], "no_scores")
        # Yaroqli essega yolg'on ball qo'yilmaydi.
        self.assertNotIn("total", report)
        message = ec.format_report(report, "uz")
        self.assertIn("Baholab bo'lmadi", message)
        self.assertNotIn("/24", message)

    def test_ai_outage_returns_honest_not_graded_message(self):
        async def fake_complete(prompt, **kwargs):
            return ""

        original = ai_api._chat_complete
        ai_api._chat_complete = fake_complete
        try:
            report = asyncio.run(ec.analyze_essay(LONG_TEXT, "uz", "Ta'lim"))
        finally:
            ai_api._chat_complete = original
        self.assertTrue(report["not_graded"])
        self.assertEqual(report["reason"], "unavailable")
        self.assertEqual(report["word_count"], ec.word_count(LONG_TEXT))
        self.assertIn("Qayta tekshirish", ec.format_report(report, "uz"))
        self.assertEqual(ec.report_payload(report, "uz")["not_graded"], True)

    def test_incomplete_answer_is_asked_again(self):
        calls = []
        partial = json.dumps({"scores": {"uslub": 2, "qarashlar": 2},
                              "sections": {"kirish": True, "asosiy": True, "xulosa": True}})
        full = json.dumps({"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                           "sections": {"kirish": True, "asosiy": True, "xulosa": True}})

        async def fake_complete(prompt, **kwargs):
            calls.append(prompt)
            return partial if len(calls) == 1 else full

        original = ai_api._chat_complete
        ai_api._chat_complete = fake_complete
        try:
            report = asyncio.run(ec.analyze_essay(LONG_TEXT, "uz", ""))
        finally:
            ai_api._chat_complete = original
        self.assertEqual(len(calls), 2)
        # Yetishmagan bandlar alohida, kichik so'rov bilan so'raladi: uzun
        # hisobot qaytadan so'ralmaydi, shuning uchun javob o'tadi.
        self.assertIn("FAQAT shu bandlarni baholang", calls[1])
        self.assertIn('"adabiy": 0', calls[1])
        self.assertNotIn('"uslub": 0', calls[1])
        self.assertEqual(report["missing_criteria"], [])
        self.assertEqual(report["total"], 24)

    def test_correction_with_foreign_letters_is_not_a_spelling_error(self):
        # «enagalar» to'g'ri yozilgan; AI uni «enağalar» ga «tuzatgan». O'zbek
        # lotin alifbosida ğ yo'q — bu imlo xatosi emas.
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "enagalar", "fix": "enağalar", "type": "imlo"},
                           {"quote": "enapalar", "fix": "enağalar", "type": "imlo"}]}
        report = ec.normalize_report(data, LONG_TEXT + " enagalar", "uz", "",
                                     from_image=True)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["scores"]["imlo"], 2)

    def test_self_cancelling_spelling_claim_is_removed_from_the_note(self):
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "notes": {"qoshimchalar": "Qo'shimcha xatolari: «azosi» o'rniga «azosi», "
                                          "«tazieyqqa» → «tazyiqqa»."}}
        report = ec.normalize_report(data, "azosi tazieyqqa", "uz")
        self.assertNotIn("azosi", report["notes"]["qoshimchalar"])
        self.assertIn("tazyiqqa", report["notes"]["qoshimchalar"])

    def test_apostrophe_only_correction_is_not_an_error(self):
        # «zoye» o'zbek imlosida to'g'ri yoziladi: model unga apostrof qo'shib
        # «zo'ye» qilgan bo'lsa, bu xato emas va banddan ball yechilmaydi.
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "zoye", "fix": "zo'ye", "type": "imlo"}]}
        report = ec.normalize_report(data, LONG_TEXT + " zoye", "uz")
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["scores"]["imlo"], 2)

    def test_synonym_replacement_is_not_a_spelling_error(self):
        # «tahsil» to'g'ri so'z; uni «ta'lim» ga almashtirish imlo tuzatishi emas.
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "tahsil", "fix": "ta'lim", "type": "imlo"}]}
        report = ec.normalize_report(data, LONG_TEXT + " tahsil", "uz", from_image=True)
        self.assertEqual(report["errors"], [])

    def test_review_does_not_contradict_the_criteria_table(self):
        # Tuzilma 2/2 va uch qism ham ✅ bo'lsa, taqriz «tuzilishi buzilgan»
        # deb yozmasligi kerak.
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "sections": {"kirish": True, "asosiy": True, "xulosa": True},
                "review": "Matn mavzuga mos, lekin tuzilishi jiddiy buzilgan. "
                          "Xulosa boshida, kirish va asosiy qism oxirida joylashgan.",
                "advice": ["Imloni tekshiring."]}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertNotIn("buzilgan", report["review"])
        self.assertIn("24/24", report["review"])

    def test_full_score_band_does_not_keep_a_many_errors_note(self):
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "notes": {"imlo": "Ko'plab imlo xatolari mavjud",
                          "soz": "Leksik birliklar to'g'ri tanlangan"},
                "sections": {"kirish": True, "asosiy": True, "xulosa": True}}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["notes"]["imlo"], "")
        self.assertIn("to'g'ri", report["notes"]["soz"])

    def test_pasted_paragraphs_with_indentation_are_detected(self):
        # Telegramdan ko'chirilganda xatboshilar bo'sh qator bilan emas, faqat
        # chekinish bilan boshlanadi — esse bitta xatbosh bo'lib qolmasin.
        body = ("Bugungi kunda oila tinchligi jamiyat taraqqiyotining asosidir va bu "
                "haqda ko'p yozilmoqda, biroq ba'zi xonadonlarda o'zaro "
                "kelishmovchiliklar hamon kuzatilmoqda. Ayrimlar turmush o'rtog'i "
                "bilan kelishmovchilik chiqsa davlat organlariga murojaat qilish "
                "tarafdori, boshqalar esa masalani o'zlari hal qilishni ma'qul "
                "ko'radilar. ")
        second = ("     Avvalo, juft halol bilan tortishuvlar bo'lganida mahalla va "
                  "ichki ishlarga murojaat qilish tarafdorlari fikriga to'xtalsak, "
                  "chunki kichik urushlar jiddiylashib ketishi mumkin. Masalan, "
                  "jismoniy zo'ravonlikka uchragan ayollar ham afsuski bor. ")
        third = ("     Endi oilaviy muammolarni uyda hal qilish tarafdorlari "
                 "qarashiga e'tibor qaratsak, har bir a'zoning xavfsizligini "
                 "o'zlari himoya qilishi kerak, deb hisoblaydilar. Uydagi gap "
                 "ko'chaga chiqsa, na uyning fayzi qoladi, na insonning qadri. ")
        last = ("     Xulosa qilib aytganda, oilaning tinchligi muhim, shuning "
                "uchun ham bir-birini tushunib yashash lozim, shundagina tinch va "
                "bunyodkor oila hosil bo'ladi. ")
        text = body + "\n" + second + "\n" + third + "\n" + last
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "sections": {"kirish": True, "asosiy": False, "xulosa": True}}
        report = ec.normalize_report(data, text, "uz")
        self.assertGreaterEqual(ec.word_count(text), ec.MIN_WORDS)
        self.assertTrue(report["sections"]["asosiy"])
        self.assertEqual(report["scores"]["qismlar"], 2)

    def test_two_sided_views_with_personal_opinion_get_two_points(self):
        text = LONG_TEXT + " Mening fikrimcha, bu masala jiddiy o'rganishni talab qiladi."
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["qarashlar"] = 1
        data = {"scores": scores,
                "notes": {"qarashlar": "Ikkala qarash keltirilgan, lekin shaxsiy fikr "
                                       "aniq ajratilmagan"}}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(report["scores"]["qarashlar"], 2)
        self.assertEqual(report["notes"]["qarashlar"], "")

    def test_missing_sources_is_not_a_reason_to_lower_evidence(self):
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["dalillar"] = 1
        data = {"scores": scores,
                "notes": {"dalillar": "Statistik ma'lumotlar «2024-yilda ajrashgan "
                                      "oilalar soni ortgan» keltirilgan, lekin manbalar "
                                      "ko'rsatilmagan"}}
        text = LONG_TEXT + " 2024-yilda ajrashgan oilalar soni ortgan."
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(report["scores"]["dalillar"], 2)

    def test_partly_quoted_proverb_still_earns_the_band(self):
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["paremiya"] = 1
        data = {"scores": scores,
                "notes": {"paremiya": "Matnda maqol mavjud: «Oila bu muqaddas dargoh» "
                                      "lekin u to'liq va aniq ifodalangan emas"}}
        text = LONG_TEXT + " Oila bu muqaddas dargoh."
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(report["scores"]["paremiya"], 2)

    def test_good_first_answer_is_not_retried(self):
        calls = []

        async def fake_complete(prompt, **kwargs):
            calls.append(prompt)
            return json.dumps({"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                               "sections": {"kirish": True, "asosiy": True, "xulosa": True}})

        original = ai_api._chat_complete
        ai_api._chat_complete = fake_complete
        try:
            report = asyncio.run(ec.analyze_essay(LONG_TEXT, "uz", ""))
        finally:
            ai_api._chat_complete = original
        self.assertEqual(len(calls), 1)
        self.assertEqual(report["total"], 24)
        self.assertNotIn("estimated", report["flags"])
        self.assertFalse(report.get("not_graded"))

    def test_ocr_merged_and_split_words_are_not_spelling_errors(self):
        """«saBirinchi», «so - halarda», «nazarim ni» — OCR artefakti, imlo xatosi emas."""
        text = ("Bugungi kunda sun'iy intellekt hayotimizning turli sohalarida keng "
                "qo'llanilmoqda va bu borada har xil fikrlar mavjud. "
                "saBirinchi tomon fikrini bildirganda, bu jarayon boshqa so - halarda "
                "ham davom etishini aytadi. Shaxsiy nuqtai nazarim ni bildirsam, "
                "men bu fikrga qo'shilaman va bu yondashuvni to'g'ri deb hisoblayman. "
                "Bunday fikrlar jamiyatda ko'p uchraydi.") * 3
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "saBirinchi tomon fikrini", "type": "imlo",
                            "fix": "Birinchi tomon fikrini"},
                           {"quote": "so - halarda", "type": "imlo", "fix": "sohalarda"},
                           {"quote": "nazarim ni", "type": "imlo", "fix": "nazarimni"}]}
        report = ec.normalize_report(data, text, "uz", "", from_image=True)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["scores"]["imlo"], 2)

    def test_distant_rewrite_is_not_a_spelling_error(self):
        """«emish» → «e'tibor qilgan» — imlo tuzatishi emas, model taxmini."""
        text = " ".join(["Bugungi kunda ta'lim tizimi jamiyat taraqqiyotining omili"] * 14)
        text += " U bu masalaga emish qilmagan."
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "emish", "type": "imlo",
                            "fix": "e'tibor qilgan"}]}
        data["scores"]["imlo"] = 1
        report = ec.normalize_report(data, text, "uz", "", from_image=True)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["scores"]["imlo"], 2)

    def test_a_few_real_errors_do_not_zero_the_band(self):
        """Qo'lyozmada 2–3 xato butun imlo bandini 0 qilmaydi."""
        text = " ".join(["Bugungi kunda yoshlar xorijda tahsil olishga intilmoqda"] * 14)
        text += " U qay holatda o'qishini hohlaganini aytdi."
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "qay holatda", "type": "imlo", "fix": "qanday holatda"},
                           {"quote": "hohlaganini", "type": "imlo", "fix": "xohlaganini"}]}
        data["scores"]["imlo"] = 0
        report = ec.normalize_report(data, text, "uz", "", from_image=True)
        self.assertEqual(len(report["errors"]), 2)
        self.assertEqual(report["scores"]["imlo"], 1.5)

    def test_personal_opinion_note_about_qarash_is_rejected(self):
        """«Shaxsiy qarashi ifodalanmagan» izohi «Menimcha» bo'lsa asossiz."""
        text = LONG_TEXT + " Menimcha, bu masala jiddiy o'rganishni talab qiladi."
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores["qarashlar"] = 1
        data = {"scores": scores,
                "notes": {"qarashlar": "Ikkala tomonning fikrlari keltirilgan, lekin "
                                       "muallifning shaxsiy qarashi aniq ifodalangan emas"}}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(report["scores"]["qarashlar"], 2)
        self.assertEqual(report["notes"]["qarashlar"], "")

    def test_short_conclusion_paragraph_is_detected(self):
        """Ikki xatboshli ishda «Xullas» bilan boshlangan xulosa topilsin."""
        body = ("Bugungi kunda avtomobil importi masalasi dolzarb bo'lib qoldi va bu "
                "haqda ko'p yozilmoqda. Chet el mashinalari sifat va texnologiya bilan "
                "ajralib turadi, mahalliy ishlab chiqarish esa arzonligi bilan. ")
        last = ("Xullas, ikkala yondashuv ham muhim va muvozanat kerak. Shu bois "
                "mahalliy sanoatni qo'llab-quvvatlash lozim.")
        text = body * 4 + "\n\n" + last
        data = {"scores": {key: 1 for key in ec.CRITERIA_KEYS},
                "sections": {"kirish": True, "asosiy": True, "xulosa": False}}
        report = ec.normalize_report(data, text, "uz")
        self.assertTrue(report["sections"]["xulosa"])
        self.assertEqual(report["scores"]["qismlar"], 2)

    def test_official_error_score_table(self):
        """Rasmiy jadval: 0→2; 1-2→1,5; 3-4→1; 5-6→0,5; 7+→0."""
        expected = {0: 2, 1: 1.5, 2: 1.5, 3: 1, 4: 1, 5: 0.5, 6: 0.5, 7: 0, 9: 0}
        for count, score in expected.items():
            self.assertEqual(ec.official_error_score(count), score, count)

    def test_spelling_band_follows_the_official_error_count(self):
        """Etiborsiz qoldirilgan xatolar 2 ballga olib kelmasin, son bo'yicha baholansin."""
        misspelled = [("shaxar", "shahar"), ("kitop", "kitob"), ("maktap", "maktab"),
                      ("dastir", "dastur"), ("muammmo", "muammo"), ("qarror", "qaror"),
                      ("davlot", "davlat")]
        text = LONG_TEXT + " " + " ".join(quote for quote, _ in misspelled)
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": quote, "fix": fix, "type": "imlo"}
                           for quote, fix in misspelled]}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(len(report["errors"]), len(misspelled))
        self.assertEqual(report["scores"]["imlo"], 0)

    def test_unconfirmed_errors_are_not_counted_in_the_band(self):
        """Matnda bo'lmagan «xato»lar songa qo'shilmaydi."""
        text = LONG_TEXT + " shaxar kitop maktap dastir muammmo"
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "shaxar", "fix": "shahar", "type": "imlo"},
                           {"quote": "kitop", "fix": "kitob", "type": "imlo"},
                           {"quote": "maktap", "fix": "maktab", "type": "imlo"},
                           {"quote": "dastir", "fix": "dastur", "type": "imlo"},
                           {"quote": "muammmo", "fix": "muammo", "type": "imlo"},
                           {"quote": "umumanmatnda yoq", "fix": "umuman yo'q",
                            "type": "imlo"},
                           {"quote": "yana bir toqima", "fix": "to'qima", "type": "imlo"}]}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(len(report["errors"]), 5)
        self.assertEqual(report["scores"]["imlo"], 0.5)

    def test_repeated_error_is_counted_once(self):
        """Bir xil xato bir necha o'rinda — bitta xato (rasmiy qoida)."""
        text = LONG_TEXT + " shaxar shaxar shaxar"
        data = {"scores": {key: 2 for key in ec.CRITERIA_KEYS},
                "errors": [{"quote": "shaxar", "fix": "shahar", "type": "imlo"}] * 3}
        report = ec.normalize_report(data, text, "uz")
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["scores"]["imlo"], 1.5)

    def test_word_choice_keeps_a_lower_expert_score(self):
        """Xato ro'yxatida yo'q bo'lsa ham, so'z qo'llashdagi past baho saqlanadi."""
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores.update({"soz": 1, "qoshimchalar": 1, "imlo": 0})
        data = {"scores": scores, "errors": []}
        report = ec.normalize_report(data, LONG_TEXT, "uz")
        self.assertEqual(report["scores"]["soz"], 1)
        self.assertEqual(report["scores"]["qoshimchalar"], 1)
        # Imlo esa xatolar soniga tayanadi: xato yo'q — 2.
        self.assertEqual(report["scores"]["imlo"], 2)

    def test_final_total_is_the_sum_of_the_twelve_bands(self):
        """Hisobot oxirida jami — 12 bandning aniq yig'indisi bo'lsin."""
        scores = {key: 2 for key in ec.CRITERIA_KEYS}
        scores.update({"imlo": 1.5, "tinish": 1, "mantiq": 1.5})
        report = ec.normalize_report({"scores": scores}, LONG_TEXT, "uz")
        self.assertEqual(report["total"], 22)
        body = ec.format_report(report, "uz")
        self.assertIn("12 band yig'indisi 22 → 22/24 ball (92%)", body)
        self.assertIn("75 ballik shkala: 71/75", body)
        self.assertTrue(body.rstrip().split("\n")[-1].startswith("🧮 Yakuniy natija"))

    def test_final_total_follows_the_official_rule(self):
        # Jami ballni hajm emas, rasmiy qoida (ko'chirilgan ish → 2 ball) belgilaydi.
        report = self._report({"plagiarism_suspected": True})
        body = ec.format_report(report, "uz")
        self.assertIn("🧮 Yakuniy natija: 2/24 ball (rasmiy qoida bo'yicha baholandi)", body)


if __name__ == "__main__":
    unittest.main()
