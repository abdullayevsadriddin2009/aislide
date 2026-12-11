"""Yozma ishni (esse) Milliy sertifikat mezoni bo'yicha tekshirish.

Asos: Bilim va malakalarni baholash agentligining «Ona tili va adabiyot fanidan
yozma ishni baholashga qo'yiladigan talablar» hujjati va 2025-yildagi rasmiy
mezon (uzbmb.uz). Esseda 12 ta band bor, har biri 0 / 0,5 / 1 / 1,5 / 2 ball —
jami 24 ball. Rasmiy qoidalar:

* mavzuga mos bo'lmagan ish — 2 ball;
* boshqa manbadan ko'chirilgan ish — 2 ball;

 So'zlar soni baholanmaydi va hisobotda ko'rsatilmaydi: ball faqat 12 mezon
 bo'yicha qo'yiladi (qo'lyozmada so'z sanash ishonchsiz o'lchov).
* faqat kirish qismi yozilgani — 0 ball;
* to'liq kirill alifbosida yozilgan ish tekshirilmaydi — 0 ball;
* lotin matni ichidagi kirill so'z/harflar — imloviy xato.

Imlo, tinish, qo'shimcha va so'z qo'llash bandlari xatolar SONI bo'yicha
baholanadi: 0 xato — 2; 1–2 — 1,5; 3–4 — 1; 5–6 — 0,5; 7 va undan ko'p — 0.
Matn 75 ballik shkalaga rasmiy jadval bo'yicha o'tkaziladi (24→75, 12→51).

Foydalanuvchi DOCX/TXT fayl, rasm yoki matn yuboradi; rasm Gemini vision orqali
o'qiladi. Hisobotda har bir band bo'yicha ball, aniq xatolar va taqriz qaytadi.
"""
import asyncio
import base64
import copy
import difflib
import hashlib
import io
import json
import re
import threading
import time

import aiohttp

import ai_pool
from config import AI_PROXY, GOOGLE_BASE_URL

# 6-10 varaqli qo'lyozma 15 000 belgidan uzun bo'lishi mumkin: o'shanda
# matnning oxiri (xulosa) kesilib, «qismlar» va «izchillik» bandlari
# noto'g'ri baholanardi. Chegara oshirildi — butun ish tahlilga tushadi.
MAX_CHARS = 22000          # bir marta tekshiriladigan matn hajmi
MAX_ERRORS = 30            # imlo to'liq ko'rib chiqilsin: har bir xato alohida
MAX_IMAGE_SIDE = 2600      # qo'lyozma ingichka: kichik rasmda harflar yo'qoladi
MIN_IMAGE_SIDE = 1700      # bundan kichik suratni kattalashtiramiz (ingichka harflar)
MAX_PER_BAND = 2
MAX_TOTAL = 24
SCORE_STEP = 0.5          # rasmiy mezon: 0 / 0,5 / 1 / 1,5 / 2
MIN_WORDS = 100
FULL_CYRILLIC_RATIO = 0.9  # «to'liq kirill alifbosida» — tekshirilmaydi, 0 ball
# Bu qoidalarda ish 12 band bo'yicha emas, to'g'ridan-to'g'ri 0 yoki 2 ball oladi.
RULE_FLAGS = ("blank", "notask", "cyrillic", "short", "offtopic", "copied")
MIN_OCR_WORDS = 25         # bundan kam o'qilgan rasm — to'liq o'qilmagan bo'lishi mumkin
# Bir vaqtda 6-7 foydalanuvchi albom yuborsa, o'nlab so'rov birdaniga ketib
# bepul limitlarni «portlatadi». Navbat bilan yuborilsa, ko'proq so'rov muvaffaqiyatli
# o'tadi va hech kim xato ko'rmaydi.
OCR_CONCURRENCY = 3
ANALYZE_CONCURRENCY = 4
OCR_ENOUGH_WORDS = 160     # shu hajmdan keyin boshqa modelni sinash shart emas
# Bitta varaqqa sig'adigan matn chegarasi. Model davom so'rovida o'zini
# takrorlab yuborsa, bitta sahifa 3000+ so'z bo'lib, esse matni va 12 mezon
# bo'yicha baho buzilardi (logda 3352 so'z holati bor).
MAX_PAGE_WORDS = 1200
# Bir sahifa o'qish uchun umumiy vaqt chegarasi. Bevosita 429 olgan kalitning
# modellari navbat bilan sinalganda sahifa daqiqalab osilib qolardi: har bir
# model javob bermasa to'liq timeout'gacha kutilardi.
OCR_PAGE_DEADLINE = 75
VISION_MAX_TOKENS = 8192
SCALE_MAX = 75             # rasmiy: 24 ballik natija 75 ballik shkalaga o'tkaziladi
# Bir xil ish qayta yuborilganda ball 6-7 punktga o'zgarib ketmasligi uchun
# natija manba (fayl/rasm) bo'yicha eslab qolinadi. Kalit faqat chaqiruvchi
# tomondan beriladi — matnli so'rovlarda kesh ishlatilmaydi.
# Baholash mantiqi o'zgarganda eski kesh qaytmasligi uchun versiya kalitga qo'shiladi.
REPORT_CACHE_VERSION = 2
REPORT_CACHE_TTL = 12 * 3600
REPORT_CACHE_MAX = 500
_REPORT_CACHE = {}


def _cache_get(key):
    item = _REPORT_CACHE.get(key)
    if not item:
        return None
    if time.time() - float(item[0]) > REPORT_CACHE_TTL:
        _REPORT_CACHE.pop(key, None)
        return None
    return copy.deepcopy(item[1])


async def _fb_cache_get(cache_id):
    """Firestore'dagi saqlangan hisobot (xizmat qayta ishga tushsa ham qoladi)."""
    try:
        import db_firebase
        if not db_firebase.is_enabled():
            return None
        return await db_firebase.fb_load_report(cache_id, REPORT_CACHE_TTL)
    except Exception as exc:
        print(f"[check] Firebase kesh o'qilmadi: {type(exc).__name__}", flush=True)
        return None


async def _fb_cache_put(cache_id, report):
    """Hisobotni Firestore'ga saqlaydi (xato botni to'xtatmaydi)."""
    try:
        import db_firebase
        if not db_firebase.is_enabled():
            return
        await db_firebase.fb_save_report(cache_id, report)
    except Exception as exc:
        print(f"[check] Firebase kesh yozilmadi: {type(exc).__name__}", flush=True)


def _cache_put(key, report):
    if len(_REPORT_CACHE) >= REPORT_CACHE_MAX:
        # Eng eski yozuvlar tashlanadi: kesh cheksiz o'smasin.
        oldest = sorted(_REPORT_CACHE.items(), key=lambda pair: pair[1][0])
        for old_key, _ in oldest[:max(1, REPORT_CACHE_MAX // 10)]:
            _REPORT_CACHE.pop(old_key, None)
    _REPORT_CACHE[key] = (time.time(), copy.deepcopy(report))

# Rasmiy mezon: 12 band, har biri 0..2. Kalit — hisobot va JSON uchun.
CRITERIA = (
    ("uslub", "Publitsistik (ilmiy-ommabop) uslubda yozilganlik"),
    ("qarashlar", "Vaziyat yuzasidan ikkala qarash va shaxsiy qarash yoritilgani"),
    ("dalillar", "Qarashlarning dalillar bilan asoslangani"),
    ("qismlar", "Matn uch qismdan iboratligi: kirish, asosiy qism, xulosa"),
    ("mantiq", "Mantiqiy qurilish: gap bo'laklari, sintaktik birliklar, xatboshilar"),
    ("izchillik", "Mazmuniy-mantiqiy izchillik, fikr takrorlanmasligi"),
    ("imlo", "Imlo qoidalariga rioya (ishning o'z alifbosida)"),
    ("tinish", "Tinish belgilarining to'g'ri qo'llanishi"),
    ("qoshimchalar", "So'z va shakl yasovchi qo'shimchalarning o'rinli qo'llanishi"),
    ("soz", "So'z qo'llash: leksik birliklarning o'rinli tanlanishi"),
    ("paremiya", "Paremiologizmlar va vaziyatga mos atamalardan o'rinli foydalanish"),
    ("adabiy", "Adabiy til me'yorlari: sheva, vulgarizm, varvarizm yo'qligi"),
)

CRITERIA_KEYS = tuple(key for key, _ in CRITERIA)

# Rasmiy mezon jadvalidagi ta'riflar (2025-yil, uzbmb.uz). Har bir band
# 2 / 1,5 / 1 / 0,5 / 0 ball bilan baholanadi.
BAND_GUIDE = (
    "1. uslub — 2: to'liq publitsistik; 1,5: ayrim o'rinlarda chekinilgan; "
    "1: qisman publitsistik; 0,5: to'liq badiiy; 0: to'liq so'zlashuv.\n"
    "2. qarashlar — 2: ikkala qarash va shaxsiy qarash to'la; 1,5: ikkala qarash "
    "bor, shaxsiy fikr yo'q; 1: bitta qarash to'la; 0,5: bitta qarash qisman; "
    "0: qarashlar yoritilmagan.\n"
    "3. dalillar — 2: ikkala qarash dalillangan; 1,5: faqat bittasi; 1: ayrim "
    "dalillar vaziyatga mos emas; 0,5: dalillar vaziyatga mos emas; "
    "0: dalillanmagan.\n"
    "4. qismlar — 2: kirish, asosiy qism, xulosa to'la; 1,5: faqat ikkitasi "
    "to'la; 1: ikkitasi yuza; 0,5: faqat bittasi to'la; 0: faqat bittasi yuza.\n"
    "5. mantiq — 2: xato yo'q, xatboshilar to'g'ri; 1,5: 1-2 xato; 1: 3-4 xato; "
    "0,5: 5-6 xato; 0: 7+ xato yoki xatbosh yo'q.\n"
    "6. izchillik — 2: takror yo'q; 1,5: 1-2 takror (izchillik buzilmagan); "
    "1: 3-4 takror; 0,5: 5-6 takror; 0: 7+ takror.\n"
    "7. imlo — 2: xato yo'q; 1,5: 1-2 xato; 1: 3-4 xato; 0,5: 5-6 xato; 0: 7+.\n"
    "8. tinish — 7-band bilan bir xil sonlar (0→2; 1-2→1,5; 3-4→1; 5-6→0,5; 7+→0).\n"
    "9. qoshimchalar — 7-band bilan bir xil sonlar.\n"
    "10. soz — 7-band bilan bir xil sonlar.\n"
    "11. paremiya — 2: tasviriy ifoda va atamalar unumli; 1,5: ayrim o'rinlarda; "
    "1: ayrim o'rinlarda noo'rin; 0,5: noo'rin qo'llangan; 0: umuman "
    "foydalanilmagan.\n"
    "12. adabiy — 2: sheva/vulgarizm/varvarizm/parazit so'z yo'q; 1,5: 1-2 "
    "holat (g'alizliksiz); 1: 3-4 holat; 0,5: 5-6 holat; 0: 7+ holat."
)

# Tekshirilgan, tez javob beradigan vision modellari (tartib muhim).
VISION_MODELS = ("gemini-2.5-flash", "gemini-flash-lite-latest",
                 "gemini-3-flash-preview", "gemini-3.5-flash-lite",
                 "gemini-2.0-flash")

# Google kaliti bu serverdan ishlamasa (masalan, «User location is not
# supported» yoki kvota tugagan), qo'lyozma boshqa provayderdagi vision model
# bilan o'qiladi. Bu modellar OpenAI-mos `/chat/completions` orqali rasm qabul
# qiladi, shuning uchun bitta so'rov formati yetarli.
CHAT_VISION_MODELS = {
    # Groq llama-4 modellarini 2026-yil iyulda butunlay o'chirdi (logda
    # «model ... does not exist» — HTTP 404). Hozir rasmni `qwen/qwen3.8-27b`
    # ko'radi (Groq hujjatlari: vision/OCR); `gpt-oss` va `allam` — matn
    # modellari, ularni rasm uchun sinash bekorga so'rov.
    "groq": ("qwen/qwen3.8-27b",),
    # Tartib sifat bo'yicha: katta model qo'lyozmani aniqroq o'qiydi. Kichik
    # (11B/7B) modellar serverda birinchi sinalganda «garatib», «aytishmogdo»
    # kabi buzilgan matn qaytargan va AI o'sha matnga 0 ball qo'ygan.
    "cloudflare": ("@cf/mistralai/mistral-small-3.1-24b-instruct",
                   "@cf/meta/llama-3.2-11b-vision-instruct",
                   "@cf/llava-hf/llava-1.5-7b-hf"),
    "mistral": ("pixtral-12b-2409", "pixtral-large-latest"),
    "openrouter": ("google/gemini-2.5-flash", "qwen/qwen2.5-vl-72b-instruct"),
    "huggingface": ("Qwen/Qwen2.5-VL-7B-Instruct",),
    "openai": ("gpt-4o-mini",),
    # Router o'zi model tanlaydi; kalitda ko'rsatilgan modellar ustuvor.
    # `auto` routerning o'zida rasmni ko'radigan modelga yo'naltiriladi
    # (tekshirildi: qo'lyozma o'rniga oddiy matn rasmini to'g'ri o'qidi).
    "freellmapi": ("auto",),
}
# Bir sahifa uchun jami urinish byudjeti (barcha provayderlar bo'yicha).
# 8 ta so'rov bitta sahifada bepul kvotani yeb qo'yardi; natijada keyingi
# sahifalar o'qilmay «so'z soni noto'g'ri» bo'lardi.
OCR_BUDGET = 4
OCR_PAGE_TIMEOUT = 50      # bitta model so'rovi (ilgari 90s edi)

_LABELS = {
    "uz": {
        "title": "📝 Esse tekshiruvi — Milliy sertifikat mezoni",
        "total": "Jami",
        "words": "So'zlar",
        "required": "talab: kamida 100 so'z",
        "criteria": "12 band bo'yicha",
        "errors": "Xatolar",
        "no_errors": "✅ Imlo, tinish va so'z qo'llashda xato topilmadi.",
        "no_errors_note": "ℹ️ Ro'yxatga olingan aniq xato yo'q; bu bandlar izoh bo'yicha baholandi.",
        "strengths": "Kuchli tomonlar",
        "advice": "Maslahatlar",
        "derived_strengths": "Talab to'liq bajarilgan bandlar: {names} (2/2).",
        "derived_strengths_best": "Nisbatan kuchli bandlar: {names}.",
        "derived_advice": "Bu bandlarni kuchaytirish kerak: {items}.",
        "review": "Taqriz",
        "band": "band",
        "scale": "75 ballik shkala",
        "structure": "Tuzilma",
        "sections": {"kirish": "Kirish", "asosiy": "Asosiy qism", "xulosa": "Xulosa"},
        "plan_written": "Matnda reja yozilgan — rasmiy talabda reja yozilmaydi.",
        "epigraph_written": "Matnda epigraf yozilgan — rasmiy talabda epigraf yozilmaydi.",
        "final": "Yakuniy natija",
        "final_sum": "12 band yig'indisi",
        "final_rule": "rasmiy qoida bo'yicha baholandi",
        "ball": "ball",
        "flags": {
            "blank": "Varaq bo'sh — ish yozilmagan, 0 ball.",
            "ocr_short": "Rasmdan matn to'liq o'qilmadi shekilli — jami 100 so'zdan kam chiqdi. Yorug'roq, to'liq sahifa rasmini yuboring yoki matnni yozib yuboring (hozirgi ballar to'liq matnga mos kelmasligi mumkin).",
            "short": "Ish hajmi 100 so'zdan kam — rasmiy qoidaga ko'ra 2 ball qo'yiladi.",
            "offtopic": "Ish mavzuga mos emas — rasmiy qoidaga ko'ra 2 ball qo'yiladi.",
            "copied": "Ish boshqa manbadan ko'chirilgan deb baholandi — 2 ball.",
            "notask": "Faqat kirish qismi yozilgan — topshiriq bajarilmagan, 0 ball.",
            "cyrillic": "Esse to'liq kirill alifbosida yozilgan. Rasmiy qoidaga ko'ra bunday ish tekshirilmaydi va 0 ball bilan baholanadi — lotin yozuviga asoslangan o'zbek alifbosida yozish talab qilinadi.",
            "estimated": "AI to'liq baholay olmadi; ballar matn tahlili asosida taxminiy qo'yildi. Qayta tekshirib ko'ring.",
            "not_graded": "Hozircha AI baholab bo'lmadi — bepul limitlar vaqtincha band. Ballar o'ylab topilmaydi: bir daqiqadan so'ng «Qayta tekshirish»ni bosing.",
        },
        "not_graded_title": "Baholab bo'lmadi",
        "not_graded_retry": "Matn saqlandi — pastdagi «Qayta tekshirish» tugmasini bir daqiqadan so'ng bosing.",
        "crit": {
            "uslub": "Publitsistik uslub",
            "qarashlar": "Ikkala qarash + shaxsiy fikr",
            "dalillar": "Dalillanganlik",
            "qismlar": "Kirish–asosiy–xulosa",
            "mantiq": "Mantiqiy qurilish va xatboshilar",
            "izchillik": "Mazmuniy izchillik",
            "imlo": "Imlo",
            "tinish": "Tinish belgilari",
            "qoshimchalar": "Qo'shimchalar uslubiyati",
            "soz": "So'z qo'llash",
            "paremiya": "Tasviriy ifoda va atamalar",
            "adabiy": "Adabiy til me'yorlari",
        },
    },
    "ru": {
        "title": "📝 Проверка эссе — критерии Milliy sertifikat",
        "total": "Итого",
        "words": "Слов",
        "required": "требование: не менее 100 слов",
        "criteria": "По 12 критериям",
        "errors": "Ошибки",
        "no_errors": "✅ Орфографических, пунктуационных и лексических ошибок не найдено.",
        "no_errors_note": "ℹ️ Конкретных ошибок не зафиксировано; эти критерии оценены по пояснению.",
        "strengths": "Сильные стороны",
        "advice": "Рекомендации",
        "derived_strengths": "Критерии, выполненные полностью: {names} (2/2).",
        "derived_strengths_best": "Относительно сильные критерии: {names}.",
        "derived_advice": "Эти критерии нужно усилить: {items}.",
        "review": "Рецензия",
        "band": "критерий",
        "scale": "Шкала 75 баллов",
        "structure": "Структура",
        "sections": {"kirish": "Вступление", "asosiy": "Основная часть", "xulosa": "Заключение"},
        "plan_written": "В работе есть план — по официальным требованиям план не пишется.",
        "epigraph_written": "В работе есть эпиграф — по официальным требованиям эпиграф не пишется.",
        "final": "Итоговый результат",
        "final_sum": "Сумма 12 критериев",
        "final_rule": "оценено по официальному правилу",
        "ball": "балл",
        "flags": {
            "blank": "Лист пуст — работа не написана, 0 баллов.",
            "ocr_short": "Текст с фото прочитан не полностью — вышло меньше 100 слов. Отправьте более чёткое фото всей страницы или пришлите текст (текущие баллы могут не соответствовать полному тексту).",
            "short": "Объём меньше 100 слов — по официальному правилу ставится 2 балла.",
            "offtopic": "Работа не соответствует теме — по официальному правилу 2 балла.",
            "copied": "Работа оценена как списанная — 2 балла.",
            "notask": "Написано только вступление — задание не выполнено, 0 баллов.",
            "cyrillic": "Эссе полностью написано кириллицей. По официальному правилу такая работа не проверяется и получает 0 баллов — требуется узбекская письменность на латинице.",
            "estimated": "AI не смог полностью оценить работу; баллы выставлены приблизительно. Проверьте ещё раз.",
            "not_graded": "Сейчас AI не смог оценить работу — бесплатные лимиты временно заняты. Баллы не выдумываются: нажмите «Проверить ещё раз» через минуту.",
        },
        "not_graded_title": "Оценить не удалось",
        "not_graded_retry": "Текст сохранён — нажмите «Проверить ещё раз» через минуту.",
        "crit": {
            "uslub": "Публицистический стиль",
            "qarashlar": "Две точки зрения + своё мнение",
            "dalillar": "Аргументация",
            "qismlar": "Вступление–основная–заключение",
            "mantiq": "Логика и абзацы",
            "izchillik": "Смысловая связность",
            "imlo": "Орфография",
            "tinish": "Пунктуация",
            "qoshimchalar": "Употребление аффиксов",
            "soz": "Словоупотребление",
            "paremiya": "Образные средства и термины",
            "adabiy": "Нормы литературного языка",
        },
    },
    "en": {
        "title": "📝 Essay review — Milliy sertifikat criteria",
        "total": "Total",
        "words": "Words",
        "required": "requirement: at least 100 words",
        "criteria": "Across 12 criteria",
        "errors": "Errors",
        "no_errors": "✅ No spelling, punctuation or vocabulary issues found.",
        "no_errors_note": "ℹ️ No concrete errors were listed; these bands were graded from the note.",
        "strengths": "Strengths",
        "advice": "Recommendations",
        "derived_strengths": "Criteria fully met: {names} (2/2).",
        "derived_strengths_best": "Relatively strong criteria: {names}.",
        "derived_advice": "These criteria need work: {items}.",
        "review": "Reviewer note",
        "band": "criterion",
        "scale": "75-point scale",
        "structure": "Structure",
        "sections": {"kirish": "Introduction", "asosiy": "Body", "xulosa": "Conclusion"},
        "plan_written": "The work contains an outline — the official rules do not allow one.",
        "epigraph_written": "The work contains an epigraph — the official rules do not allow one.",
        "final": "Final result",
        "final_sum": "Sum of 12 criteria",
        "final_rule": "graded by the official rule",
        "ball": "points",
        "flags": {
            "blank": "The page is blank — nothing was written, 0 points.",
            "ocr_short": "The photo was probably not read in full — fewer than 100 words came through. Send a sharper photo of the whole page or paste the text (these scores may not match the full essay).",
            "short": "Fewer than 100 words — the official rule gives 2 points.",
            "offtopic": "The work is off topic — the official rule gives 2 points.",
            "copied": "The work was judged copied — 2 points.",
            "notask": "Only the introduction is written — task not done, 0 points.",
            "cyrillic": "The essay is written entirely in Cyrillic. Under the official rules it is not checked and scores 0 — the Latin-based Uzbek alphabet is required.",
            "estimated": "The AI could not grade the whole work; the scores are approximate. Please check it again.",
            "not_graded": "The AI could not grade the work right now — free limits are temporarily used up. No scores are invented: press “Check again” in a minute.",
        },
        "not_graded_title": "Could not grade",
        "not_graded_retry": "The text is kept — press “Check again” in a minute.",
        "crit": {
            "uslub": "Publicistic style",
            "qarashlar": "Both views + own opinion",
            "dalillar": "Argumentation",
            "qismlar": "Intro–body–conclusion",
            "mantiq": "Logic and paragraphs",
            "izchillik": "Coherence",
            "imlo": "Spelling",
            "tinish": "Punctuation",
            "qoshimchalar": "Affix usage",
            "soz": "Word usage",
            "paremiya": "Figurative language and terms",
            "adabiy": "Literary language norms",
        },
    },
}


def labels(lang="uz"):
    return _LABELS.get(str(lang or "uz").lower(), _LABELS["en"])


def _fmt(value):
    """Ballni ko'rsatish: 2, 1,5, 0,5 (o'zbekcha kasr belgisi bilan)."""
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f"{number:.1f}".replace(".", ",")


# ===== Matn ajratish =====
def _docx_paragraph_text(paragraph):
    """Paragraf matni, ustidan chizilgan (o'chirilgan) bo'laklarsiz.

    Word'da chizilgan so'z — muallifning tuzatishi; u matnda qolmagan
    hisoblanadi va imlo xatosi sifatida baholanmaydi.
    """
    runs = list(getattr(paragraph, "runs", []) or [])
    if not runs:
        return paragraph.text
    parts = []
    for run in runs:
        font = run.font
        if font is not None and (font.strike or font.double_strike):
            continue
        if run.text:
            parts.append(run.text)
    return "".join(parts)


def extract_docx_text(data):
    """DOCX fayldan matn: paragraflar va jadvallar (chizilganlarsiz)."""
    from docx import Document
    document = Document(io.BytesIO(data))
    parts = [_docx_paragraph_text(p) for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    parts.append(_docx_paragraph_text(paragraph))
    return "\n".join(part for part in parts if part and part.strip())


def decode_text(data):
    """TXT faylni kodlashni taxmin qilib o'qish (UTF-8, keyin cp1251)."""
    if not data:
        return ""
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


# Apostrof bilan yozilgan o'zbek so'zlari (to'rt, bo'lib) bitta so'z sanaladi.
# Raqamlar ham so'z sifatida sanaladi («2026», «100»): ilgari ular tushib
# qolib, so'zlar soni har doim kam chiqardi.
_WORD_RE = re.compile(r"[^\W_]+(?:['\u2018\u2019\u02bb\u02bc][^\W_]+)*", re.UNICODE)
_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_LATIN_RE = re.compile(r"[A-Za-z\u00C0-\u024F]")


def word_count(text):
    return len(_WORD_RE.findall(str(text or "")))


# Qo'lyozmada so'z qator oxirida bo'g'inlarga bo'linadi: OCR buni «dar-\nggoh»
# ko'rinishida qaytaradi. AI buni imlo xatosi deb sanab, butun bandni 0 qilardi.
_OCR_LINE_BREAK_RE = re.compile(r"(?<=[^\W\d_])-\s*\n\s*(?=[^\W\d_])", re.UNICODE)


# Blank/shakl yozuvlari va suratga tushgan begona yozuvlar esse matni emas,
# lekin OCR ularni o'qib yuborsa so'z soni shishadi va baho buziladi.
_FORM_LINE_RE = re.compile(
    r"^\s*(?:es+[sse]*\s+namunasi|esse|insho|ism\s*[-\u2013\u2014]?\s*familiya\w*|"
    r"familiya|ball|baho|variant|\d+\s*[-\u2013\u2014]?\s*variant|sana|sinf|guruh|"
    r"o[\u2018'\u02bb]quv\s+yili|maktab|o[\u2018'\u02bb]qituvchi)\s*[:.\-\u2013\u2014]?\s*$",
    re.IGNORECASE)
_CAMERA_MARK_RE = re.compile(r"^\s*[a-z]?\s*x\s*\d+[a-z]?\s*$", re.IGNORECASE)
# Davom so'rovi (_CONTINUE_PROMPT) matniga model ba'zan o'z ko'rsatmasini
# qaytarib yozadi: «Yuqoridagi matnni davom ettirish uchun...», «SHU JOYDAN
# davom etib...». Bunday qator esse matni emas — u so'z sonini shishirib,
# «izchillik» va «mantiq» bandlarini buzardi.
_ECHO_LINE_RE = re.compile(
    r"^\s*(yuqoridagi\s+matnni|sahifadagi\s+matn\s+to|shu\s+joydan\s+davom|"
    r"hozir\s+yozilgan\s+matnning\s+oxiri|faqat\s+davomini\s+yozing|"
    r"qolgan\s+barcha\s+matnni|avval\s+yozilganini\s+takrorlamang|"
    r"rasmda\s+qolgan\s+matnni|quyida\s+hozir\s+yozilgan)",
    re.IGNORECASE)


def strip_form_artifacts(text):
    """OCR o'qigan blank sarlavhalari va begona yozuvlarni olib tashlaydi.

    «ESSE NAMUNASI», «ISM-FAMILIYA», «BALL», «9-variant» va kamera suv belgisi
    kabi qatorlar esse matniga kirmaydi: ular so'z sonini shishirib, hajm
    bandini noto'g'ri baholardi.
    """
    kept = []
    for line in str(text or "").split("\n"):
        stripped = line.strip()
        if stripped and (_FORM_LINE_RE.match(stripped) or _CAMERA_MARK_RE.match(stripped)):
            continue
        kept.append(line)
    return "\n".join(kept)


def clean_ocr_text(text):
    """OCR natijasidagi qator oxiri chiziqchalarini birlashtiradi.

    «maʼlumot-\nga» → «maʼlumotga». Faqat harf-harf orasidagi chiziqcha
    olib tashlanadi, shuning uchun «2020-2021» kabi yozuvlar tegilmaydi.
    """
    value = str(text or "")
    for _ in range(3):
        updated = _OCR_LINE_BREAK_RE.sub("", value)
        if updated == value:
            break
        value = updated
    lines = [line for line in value.split("\n")
             if not _ECHO_LINE_RE.match(line.strip())]
    return "\n".join(lines)


# AI «sections» ni ko'p hollarda false qilib qo'yardi: yaxshi yozilgan esse
# «Kirish ❌ · Asosiy ❌ · Xulosa ❌» bo'lib, «qismlar» bandi 0 olardi. Tuzilma
# matnning o'zidan aniqlanadi — bu bepul va model xatosiga bog'liq emas.
_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_XULOSA_MARKERS = re.compile(
    r"(xulosa|xullas|shunday\s+qilib|shu\s+asosda|umuman\s+aytganda|"
    r"umumiy\s+qilib|yakunlab|yakunida|yakuniy|demak|shu\s+bois|"
    r"bu\s+fikrlarga\s+asoslanib)", re.IGNORECASE)


# Matn Telegram yoki Word'dan ko'chirilganda xatboshilar bo'sh qator bilan
# ajratilmaydi — har bir xatbosh faqat chekinish (bo'sh joy) bilan boshlanadi.
# Shunda butun esse bitta xatbosh bo'lib ko'rinib, «asosiy qism yo'q» deb
# baholanardi.
_INDENT_RE = re.compile(r"^[ \t\u00a0]")


def _indented_blocks(raw):
    """Chekinish bilan boshlangan qatorlarni xatbosh deb ajratadi."""
    lines = [line.rstrip() for line in str(raw or "").split("\n")]
    starts = [line for line in lines
              if _INDENT_RE.match(line) and word_count(line) >= 4]
    if len(starts) < 2:
        return []
    blocks, current = [], []
    for line in lines:
        if _INDENT_RE.match(line) and current:
            blocks.append(" ".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append(" ".join(current))
    blocks = [re.sub(r"\s+", " ", part).strip() for part in blocks]
    return [part for part in blocks if word_count(part) >= 4]


def paragraphs_of(text, loose=False):
    """Matn xatboshilari.

    ``loose`` — qo'lyozma (OCR) matni uchun: OCR ba'zan bo'sh qatorlarni
    tushirib qoldiradi, shunda xatboshilar gaplar bo'yicha ajratiladi.
    """
    raw = str(text or "")
    blocks = [re.sub(r"[ \t]+", " ", part).strip()
              for part in _PARAGRAPH_SPLIT_RE.split(raw)]
    blocks = [part for part in blocks if word_count(part) >= 4]
    if len(blocks) <= 1:
        # Bo'sh qator yo'q, lekin xatboshilar chekinish bilan boshlangan.
        blocks = _indented_blocks(raw) or blocks
    if loose and len(blocks) <= 1 and word_count(raw) >= 90:
        sentences = [s for s in _SENTENCE_SPLIT_RE.split(re.sub(r"\s+", " ", raw).strip()) if s]
        blocks, chunk = [], []
        for sentence in sentences:
            chunk.append(sentence)
            if word_count(" ".join(chunk)) >= 40:
                blocks.append(" ".join(chunk))
                chunk = []
        if chunk:
            blocks.append(" ".join(chunk))
    return blocks


def detect_sections(text, loose=False):
    """Kirish / asosiy qism / xulosa borligini matndan aniqlaydi.

    Qaytaradi: ({'kirish': bool, 'asosiy': bool, 'xulosa': bool}, xatboshilar soni).
    """
    blocks = paragraphs_of(text, loose=loose)
    count = len(blocks)
    if count == 0:
        return {"kirish": False, "asosiy": False, "xulosa": False}, 0
    words = re.sub(r"\s+", " ", str(text or "")).split()
    # Xulosa belgisi oxirgi xatboshda ham, undan oldingi xatbosh oxirida ham
    # bo'lishi mumkin (qo'lyozmada xulosa alohida xatboshga chiqmagan).
    tail = " ".join(blocks[-2:]) if count >= 2 else blocks[-1]
    if words:
        tail += " " + " ".join(words[int(len(words) * 0.7):])
    has_conclusion = bool(_XULOSA_MARKERS.search(tail))
    if count >= 3:
        return {"kirish": True, "asosiy": True, "xulosa": True}, count
    if count == 2:
        return {"kirish": True, "asosiy": True, "xulosa": has_conclusion}, count
    # Bitta xatbosh — asosiy qism alohida ajratilmagan; xulosa belgisi bo'lsa, bor.
    return {"kirish": True, "asosiy": False, "xulosa": has_conclusion}, count


# AI keltirgan «xato» matnda umuman bo'lmasligi mumkin (OCR xatosi yoki
# to'qib chiqarilgan so'z). Bunday yozuv ballni asossiz tushirardi.
_QUOTE_STRIP_RE = re.compile(r"[^0-9a-z\u00c0-\u024f\u0400-\u04ff]+")
_APOSTROPHE_MAP = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bb": "'",
                                 "\u02bc": "'", "`": "'", "\u00b4": "'"})
# Qo'lyozmada «oʻ» harfi ko'pincha «õ» ko'rinishida chiqadi (OCR ham shunday
# o'qiydi). «bõlgan» → «bo'lgan» — bu imlo xatosi emas, shuning uchun
# taqqoslashda bunday belgi oddiy harfga keltiriladi.
_OCR_LETTER_FOLD = str.maketrans({"\u00f5": "o", "\u014d": "o", "\u00f3": "o",
                                  "\u00f2": "o"})


def _flat_text(value):
    return _QUOTE_STRIP_RE.sub("", str(value or "").translate(_APOSTROPHE_MAP).casefold())


def _quote_in_text(quote, text):
    """Keltirilgan parcha haqiqatan matnda bormi (tinish/apostrof farqi bilan)."""
    needle = _flat_text(quote)
    if len(needle) < 3:
        return True
    return needle in _flat_text(text)


def _is_copied_review(review, text):
    """Taqriz o'rniga essening o'zidan ko'chirilgan parcha kelganmi."""
    flat = _flat_text(review)
    if len(flat) < 60:
        return False
    return flat in _flat_text(text)


# Model xato turini turlicha yozadi: «qo'shimcha», «leksika», «punktuatsiya».
_TYPE_ALIASES = {
    "qoshimcha": "qoshimchalar", "qo'shimcha": "qoshimchalar",
    "qosimcha": "qoshimchalar", "affiks": "qoshimchalar",
    "so'z": "soz", "soz qo'llash": "soz", "leksika": "soz", "leksik": "soz",
    "orfografiya": "imlo", "imlo xatosi": "imlo",
    "punktuatsiya": "tinish", "tinish belgisi": "tinish",
}


# AI ba'zan bandni boshqacha nom bilan qaytaradi: «qo'shimchalar», «punktuatsiya»,
# «so'z qo'llash», «adabiy til». Kalit mos kelmasa, band o'tkazib yuborilgan
# bo'lib, 0 ball olardi — holbuki 0 faqat ish bajarilmagan holat uchun.
_CRITERIA_ALIASES = {
    "uslub": "uslub", "uslubiyat": "uslub", "publitsistikuslub": "uslub",
    "style": "uslub",
    "qarash": "qarashlar", "qarashlar": "qarashlar", "ikkalaqarash": "qarashlar",
    "shaxsiyqarash": "qarashlar", "ikkalaqarashvashaxsiyqarash": "qarashlar",
    "views": "qarashlar",
    "dalil": "dalillar", "dalillar": "dalillar", "argumentatsiya": "dalillar",
    "dalillanganlik": "dalillar", "arguments": "dalillar",
    "qismlar": "qismlar", "tuzilma": "qismlar", "kompozitsiya": "qismlar",
    "matntuzilishi": "qismlar", "structure": "qismlar",
    "mantiq": "mantiq", "mantiqiylik": "mantiq", "mantiqiyqurilish": "mantiq",
    "logic": "mantiq",
    "izchillik": "izchillik", "mazmuniyizchillik": "izchillik",
    "mazmuniymantiqiyizchillik": "izchillik", "izchillikvayaxlitlik": "izchillik",
    "coherence": "izchillik",
    "imlo": "imlo", "orfografiya": "imlo", "imloqoidalari": "imlo",
    "spelling": "imlo",
    "tinish": "tinish", "punktuatsiya": "tinish", "tinishbelgilari": "tinish",
    "punctuation": "tinish",
    "qoshimchalar": "qoshimchalar", "qoshimcha": "qoshimchalar",
    "sozvashaklyasovchiqoshimchalar": "qoshimchalar", "affixes": "qoshimchalar",
    "soz": "soz", "sozqollash": "soz", "soztanlash": "soz",
    "leksika": "soz", "leksikbirliklar": "soz", "vocabulary": "soz",
    "paremiya": "paremiya", "paremiologizmlar": "paremiya",
    "tasviriyifoda": "paremiya", "atamalar": "paremiya",
    "adabiy": "adabiy", "adabiytil": "adabiy", "adabiytilmeyorlari": "adabiy",
    "adabiytilmeyori": "adabiy", "literarynorms": "adabiy",
}


def _criterion_key(raw):
    """AI qaytargan band nomini rasmiy kalitga aylantiradi (topilmasa None)."""
    key = _QUOTE_STRIP_RE.sub("", str(raw or "").translate(_APOSTROPHE_MAP).casefold())
    key = re.sub(r"^\d+", "", key)
    if key in CRITERIA_KEYS:
        return key
    alias = _CRITERIA_ALIASES.get(key)
    if alias:
        return alias
    # «mazmuniy-mantiqiy izchillik» kabi to'liq nomlar: avval izchillik.
    if "izchillik" in key:
        return "izchillik"
    for name in CRITERIA_KEYS:
        if name in key:
            return name
    return None


def detect_script(text):
    """Matn qaysi alifboda yozilgan: «cyrillic» yoki «latin».

    Rasmiy talab: ish lotin yozuviga asoslangan o'zbek alifbosida yoziladi.
    To'liq kirill matn tekshirilmaydi (0 ball), lotin matnidagi kirill
    so'zlar esa imloviy xato hisoblanadi.
    """
    return "cyrillic" if cyrillic_ratio(text) >= 0.6 else "latin"


def cyrillic_ratio(text):
    """Matndagi harflarning qancha qismi kirill ekani (0..1)."""
    cyrillic = len(_CYRILLIC_RE.findall(str(text or "")))
    latin = len(_LATIN_RE.findall(str(text or "")))
    total = cyrillic + latin
    return (cyrillic / float(total)) if total else 0.0


# Navbat chegaralari har hodisa tsikli (event loop) uchun alohida: bot bitta
# tsiklda, Mini App esa har so'rovda o'z tsiklida ishlaydi.
_GATES = threading.local()


def _gate(name, limit):
    loop_id = id(asyncio.get_running_loop())
    state = getattr(_GATES, "state", None)
    if state is None or state["loop"] != loop_id:
        state = {"loop": loop_id, "sems": {}}
        _GATES.state = state
    sem = state["sems"].get(name)
    if sem is None:
        sem = asyncio.Semaphore(limit)
        state["sems"][name] = sem
    return sem


# ===== Rasmdan matn (OCR) — Gemini vision =====
OCR_PROMPT = (
    "Bu rasmda o'quvchining qo'lyozma esse/insho matni (daftar yoki varaq) bor. "
    "Sahifadagi BARCHA qo'lyozma matnni to'liq va tartib bilan yozib bering.\n"
    "- Matn o'zbek lotin yoki kirill alifbosida qo'lda yozilgan bo'lishi mumkin. "
    "Qaysi alifboda yozilgan bo'lsa, o'sha alifbodagi harflarni aniq saqlang: lotinda "
    "o', g', sh, ch, ng harflari va apostroflar (o', g'), kirillda ў, қ, ғ, ҳ, "
    "ш, ч, нг harflari. Hech bir harfni tushirib qoldirmang va alifboni almashtirmang.\n"
    "- Daftar chizig'iga yozilgan mayda harflarni ham o'qing; o'quvchi qo'lda "
    "yozgan sarlavha, sana va imzoni ham qo'shing.\n"
    "- FAQAT o'quvchining esse matnini yozing. Bosma blank va shakl yozuvlarini "
    "yozmang: «ESSE NAMUNASI», «ESSE», «KIRISH» kabi bosma sarlavhalar, "
    "«ISM-FAMILIYA», «BALL», «VARIANT», sahifa raqami, blankdagi bosma namuna "
    "matni va ko'rsatmalar hisobotga kirmaydi.\n"
    "- Rasmda varaqdan tashqari narsalar bo'lsa (stol, gilam, qo'l, plastik "
    "paket, boshqa varaq, kitob, telefon), ularni va kamera/ilova suv belgisini "
    "(masalan «R X8d») yozmang.\n"
    "- Agar rasmda ochilgan daftar (ikki sahifa yonma-yon) yoki gazeta uslubidagi "
    "ustunlar bo'lsa, avval chap sahifa/ustunni to'liq, keyin o'ng sahifa/ustunni "
    "yozing. Qatorni o'rtadagi buklama yoki ustunlar orasidan birlashtirmang: "
    "chapdagi gapning oxiri bilan o'ngdagi gapning boshi bitta gap bo'lib qolmasin.\n"
    "- Ustidan chizilgan (bekor qilingan) so'z yoki gapni matnga QO'SHMANG: "
    "yozuvchi uni o'chirgan, u xato sifatida hisoblanmaydi. Agar chizilgan so'z "
    "yoniga tuzatilgan variant yozilgan bo'lsa, faqat tuzatilgan variantni yozing. "
    "Chizilganini baribir yozsangiz, ~~so'z~~ ko'rinishida belgilang.\n"
    "- Rasm yon tomonga yoki teskari (180°) olingan bo'lishi mumkin: matnni "
    "to'g'ri o'qib, odatdagi tartibda yozing.\n"
    "- Har bir so'zni qator kontekstida tekshiring: o'qilgan so'z o'zbek tilida "
    "mantiqiy bo'lmasa, uni qayta o'qing (masalan «bormoqda» ni «mogda» deb "
    "yozmang). o', g', sh, ch, ng birikmalari va nuqtali harflarni aniq ajrating.\n"
    "- Hech narsani qisqartirmang va tashlab ketmang; qatorlar va xatboshilarni saqlang.\n"
    "- Imlo va tinish belgilaridagi xatolarni TUZATMANG: so'z qanday yozilgan bo'lsa, "
    "aynan shunday yozing — tekshiruv uchun bu muhim.\n"
    "- So'z o'ylab topmang, izoh, sarlavha yoki tarjima qo'shmang.\n"
    "- Faqat matnning o'zini qaytaring. Rasmda matn bo'lmasa, bo'sh javob bering."
)

_CONTINUE_PROMPT = (
    "Sahifadagi matn to'liq yozilmadi. Quyida hozir yozilgan matnning oxiri berilgan. "
    "SHU JOYDAN davom etib, qolgan barcha matnni yozib bering. Faqat davomini "
    "yozing, avval yozilganini takrorlamang va izoh qo'shmang."
)

# Uzun va qat'iy ko'rsatmali so'rovga model ba'zan bo'sh javob beradi. Oxirgi
# chora sifatida oddiy, qisqa so'rov yuboriladi: «hammasini yozib ber».
SIMPLE_OCR_PROMPT = (
    "Bu rasmda qo'lyozma esse matni bor. Faqat qo'lyozma matnning so'zlarini "
    "yuqoridan pastga, qator tartibida so'zma-so'z yozib bering. Bosma blank "
    "yozuvlarini, boshqa varaqlarni va atrofdagi narsalarni yozmang. "
    "Faqat matnni qaytaring."
)


def prepare_image(data):
    """Rasmni o'qish uchun tayyorlaydi: kattalashtirish, kontrast, JPEG.

    Qo'lyozma uchun o'lcham muhim: juda kichik rasmda ingichka harflar yo'qoladi va
    model sahifaning faqat bir qismini o'qib qo'yadi. Shu sababli kichik suratni
    kattalashtiramiz, xira suratning kontrastini esa yengil ko'taramiz.
    """
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as source:
            source.load()
            # Telefon EXIF'da burilishni saqlaydi: uni qo'llamasak, sahifa
            # yon tomonga yotgan holda modelga yuboriladi.
            try:
                source = ImageOps.exif_transpose(source)
            except Exception:
                pass
            image = source.convert("RGB")
            longest = max(image.size)
            if longest > MAX_IMAGE_SIDE:
                ratio = MAX_IMAGE_SIDE / float(longest)
                size = (max(1, int(image.width * ratio)), max(1, int(image.height * ratio)))
                image = image.resize(size, Image.LANCZOS)
            elif longest < MIN_IMAGE_SIDE:
                ratio = MIN_IMAGE_SIDE / float(longest)
                size = (max(1, int(image.width * ratio)), max(1, int(image.height * ratio)))
                image = image.resize(size, Image.LANCZOS)
            try:
                # Daftar sahifasidagi kulrang fon va xira qalamni ajratish uchun.
                image = ImageOps.autocontrast(image, cutoff=1)
            except Exception:
                pass
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=92, optimize=True)
        return buffer.getvalue(), "image/jpeg"
    except Exception as exc:
        print(f"[check] rasm tayyorlanmadi: {type(exc).__name__}: {exc}", flush=True)
        return data, "image/jpeg"


def _vision_config(model, max_tokens):
    """So'rov sozlamalari.

    Gemini 2.5+ «o'ylash» byudjetini aynan shu javob tokenlaridan oladi: yoqilgan
    bo'lsa OCR matni yarmida uzilib qoladi (foydalanuvchi 300 so'zli qo'lyozma
    uchun «57 so'z» ko'rgan holat). Shuning uchun o'ylashni o'chiramiz.
    """
    config = {"temperature": 0, "maxOutputTokens": max_tokens}
    name = str(model or "").lower()
    if "2.0" not in name and "gemma" not in name:
        config["thinkingConfig"] = {"thinkingBudget": 0}
    return config


def _vision_text(raw):
    """Javobdan matn va «tugallanmagan» belgisini ajratadi."""
    try:
        data = json.loads(raw)
    except Exception:
        return "", False
    candidate = (data.get("candidates") or [{}])[0]
    parts = ((candidate.get("content") or {}).get("parts") or [])
    text = "".join(str(part.get("text") or "") for part in parts).strip()
    reason = candidate.get("finishReason")
    truncated = str(reason).upper() == "MAX_TOKENS" or reason == 2
    return text, truncated


# Bepul kvota tugagan modelni har bir sahifada qayta sinash 5-6 varaqli
# qo'lyozmada o'nlab bekorga so'rov degani. Xato bergan model vaqtincha
# chetlatiladi, shunda ishlaydigan modelga tezroq yetib boramiz.
_VISION_SKIP = {}
# Butun kalit uchun tanaffus (hudud cheklovi, balans): model nomi jonli
# katalogdan kelgan bo'lsa ham bu kalit sinalmaydi.
_VISION_ROW_SKIP = {}
# Model butunlay mavjud emas (HTTP 404/410) yoki provayder uni ko'rmaydi:
# bunday modelni boshqa kalitlarda ham sinash bekorga — ular ham 404 beradi
# (logda Groq'dagi 4 kalit × 2 model = 8 ta behuda so'rov shu edi).
_VISION_MODEL_SKIP = {}


def _vision_model_key(row, model):
    return f"*|{str(row.get('provider') or '')}|{str(model or '')}"


def _vision_row_skipped(row):
    name = str(row.get("name") or "")
    entry = _VISION_ROW_SKIP.get(name)
    if not entry:
        return False
    if time.time() >= entry[0]:
        _VISION_ROW_SKIP.pop(name, None)
        return False
    return True


def _vision_key(row, model):
    return f"{str(row.get('name') or '')}|{str(model or '')}"


def _vision_skipped(row, model):
    for key in (_vision_key(row, model), _vision_model_key(row, model)):
        entry = _VISION_SKIP.get(key)
        if not entry:
            continue
        if time.time() >= entry[0]:
            _VISION_SKIP.pop(key, None)
            continue
        return True
    return False


def _vision_fail(row, model, status, body):
    low = str(body or "").lower()
    key_level = False
    if "location is not supported" in low:
        # Kalit hudud cheklovi bilan yopilgan: qayta urinish foydasiz.
        seconds, reason = 6 * 3600, "hudud cheklangan (location not supported)"
        key_level = True
    elif status == 402 or "insufficient balance" in low:
        seconds, reason = 6 * 3600, "balans tugagan"
        key_level = True
    elif status == 429 and ("daily free allocation" in low
                            or "used up your daily" in low
                            or "daily limit" in low):
        # Cloudflare «you have used up your daily free allocation of 10 000
        # neurons» — bu daqiqalik emas, KUNLIK limit. Uni 90s lik tanaffus deb
        # hisoblash har 20-40 sekundda qayta urinishga olib kelardi: tekshiruv
        # bir necha daqiqaga cho'zilib, oxirida «sahifa o'qilmadi» chiqardi.
        seconds, reason = 3600, "kunlik bepul limit tugagan"
        key_level = True
    elif status == 429:
        minute = ("perminute" in low or "per minute" in low or "per_minute" in low)
        if minute:
            seconds, reason = 90, "so'rov limiti"
        elif "quota" in low or "billing" in low:
            # «You exceeded your current quota» — bepul (loyiha) kvotasi tugagan:
            # Google o'sha kalitning BARCHA modellariga bir xil 429 qaytaradi
            # (logda shunday: 8 model navbatma-navbat 429 olgan). Ilgari faqat
            # bitta model 30 daqiqaga chetlatilardi va sahifa byudjeti (8 so'rov)
            # o'lik kalitning modellariga ketib, ishlaydigan boshqa kalitlar
            # umuman sinalmasdi — foydalanuvchi «limit tugadi, oqilmayapdi» deb
            # ko'rardi, «/testapi» esa boshqa kalitlarda «ishlaydi» derdi.
            seconds, reason = 1800, "bepul kvota tugagan"
            key_level = "current quota" in low
        else:
            seconds, reason = 90, "so'rov limiti"
    elif status in (404, 410) or "no longer available" in low:
        seconds, reason = 6 * 3600, "model mavjud emas"
    elif status in (400, 401, 403):
        seconds, reason = 900, "model yoki kalit javob bermadi"
    elif status in (500, 502, 503, 504, 529):
        seconds, reason = 120, "model vaqtincha band"
        # Google so'rovlari bitta relay orqali ketadi: relay 503 qaytarsa,
        # kalitning QOLGAN modellari ham xuddi shu 503'ni beradi. Logda shu
        # sabab bitta sahifa 8 ta modelni navbat bilan sinab, 1 daqiqadan
        # ko'proq vaqt yo'qotardi.
        key_level = _is_google_row(row)
    else:
        return
    _VISION_SKIP[_vision_key(row, model)] = (time.time() + seconds, reason)
    if status in (404, 410) or "no longer available" in low:
        _VISION_MODEL_SKIP[_vision_model_key(row, model)] = (time.time() + seconds,
                                                             reason)
        _VISION_SKIP[_vision_model_key(row, model)] = (time.time() + seconds, reason)
    if key_level:
        # Hudud cheklovi/balans kalitning barcha modellariga tegishli: qolgan
        # 6-7 modelni sinab, har biriga bir xil 400 olish bekorga so'rov.
        _VISION_ROW_SKIP[str(row.get("name") or "")] = (time.time() + seconds, reason)
        for name in str(row.get("models") or "").split(","):
            name = name.strip()
            if name:
                _VISION_SKIP[_vision_key(row, name)] = (time.time() + seconds, reason)
    print(f"[check] ⏭ {row.get('name')} / {model}: {reason}", flush=True)


def clear_soft_vision_skips():
    """Qisqa muddatli (429/5xx) chetlatishlarni tozalaydi — sahifani qayta o'qish uchun.

    Kalit darajasidagi uzoq bloklar (hudud cheklovi, balans, model yo'q — 6 soat)
    saqlanadi: ularni qayta so'rash faqat bekorga urinish bo'lardi. 90-120s lik
    «so'rov limiti» esa bir daqiqada tiklanadi, shuning uchun qayta urinishda
    tozalanadi.
    """
    now = time.time()
    for table in (_VISION_SKIP, _VISION_ROW_SKIP):
        for key, entry in list(table.items()):
            try:
                until = float(entry[0])
            except (TypeError, IndexError):
                continue
            if 0 < until - now <= 300:
                table.pop(key, None)


def clear_vision_skips():
    """Barcha rasm chetlatishlarini tozalaydi (admin «/testapi» dan keyin).

    Admin kalit qo'shganda yoki balansni to'ldirganda eski 30 daqiqalik /
    6 soatlik chetlatishlar qolib, esse tekshiruvi «limit tugadi» deb ishlamay
    qolardi. Testdan keyin barcha chetlatishlar tozalanadi va tekshiruv darhol
    haqiqiy holat bilan boshlanadi.
    """
    _VISION_SKIP.clear()
    _VISION_ROW_SKIP.clear()
    _VISION_MODEL_SKIP.clear()


async def _vision_post(url, payload, total=90):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=total),
                                     proxy=AI_PROXY or None) as session:
        async with session.post(url, json=payload) as resp:
            return resp.status, await resp.text()


async def _vision_call(row, model, image_data, mime, prompt, total=90):
    """Bitta modeldan matnni o'qiydi. (matn, tugallanmaganmi) qaytaradi."""
    # GOOGLE_BASE_URL — relay (Render IP hududi bloklanganda). Ushbu sozlama
    # bo'lsa, kalitning bazadagi manzilidan ustun turadi.
    base = (GOOGLE_BASE_URL or str(row.get("base_url")
            or ai_pool.PROVIDER_BASE.get("google", ""))).rstrip("/")
    key = str(row.get("api_key") or "")
    if not base or not key:
        return "", False, False
    url = f"{base}/models/{model}:generateContent?key={key}"
    parts = [
        {"text": prompt},
        {"inlineData": {"mimeType": mime,
                        "data": base64.b64encode(image_data).decode("ascii")}},
    ]
    for attempt in range(2):
        config = _vision_config(model, VISION_MAX_TOKENS)
        if attempt:
            # Eski modellar thinkingConfig'ni bilmaydi — usiz qayta urinamiz.
            config.pop("thinkingConfig", None)
        payload = {"contents": [{"role": "user", "parts": parts}],
                   "generationConfig": config}
        try:
            status, body = await _vision_post(url, payload, total)
        except Exception as exc:
            print(f"[check] vision xatosi: {type(exc).__name__}: {exc}", flush=True)
            # Javob kelmasa (timeout) modelni qayta-qayta kutib o'tirmaymiz.
            _vision_fail(row, model, 504, f"{type(exc).__name__}: {exc}")
            return "", False, False
        if status == 200:
            text, truncated = _vision_text(body)
            return text, truncated, True
        # 400 har doim thinkingConfig aybi bo'lmasa ham, sozlamasiz qayta
        # so'rash arzon va ko'p holatda aynan shu sabab bo'ladi.
        if attempt == 0 and status == 400:
            continue
        # 5xx — provayder vaqtincha band, bir marta qayta so'raymiz.
        if attempt == 0 and status in (500, 502, 503, 504, 529):
            await asyncio.sleep(0.6)
            continue
        print(f"[check] vision {model}: HTTP {status}: {str(body)[:180]}", flush=True)
        _vision_fail(row, model, status, body)
        return "", False, False
    return "", False, False


def _chat_image(data, mime):
    """Chat-vision uchun rasmni data URI'ga aylantiradi (katta rasm kichraytiriladi).

    Groq base64 so'rovni 4 MB bilan cheklaydi, tayyorlangan 2600 px JPEG esa
    undan katta bo'lishi mumkin — shuning uchun katta rasm 1600 px ga keltiriladi.
    """
    if len(data) > 2 * 1024 * 1024:
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as source:
                image = source.convert("RGB")
                longest = max(image.size)
                if longest > 1600:
                    ratio = 1600 / float(longest)
                    image = image.resize((max(1, int(image.width * ratio)),
                                          max(1, int(image.height * ratio))),
                                         Image.LANCZOS)
                buffer = io.BytesIO()
                image.save(buffer, format="JPEG", quality=85, optimize=True)
                data = buffer.getvalue()
        except Exception:
            pass
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


async def _chat_vision_call(row, model, image_data, mime, prompt, total=120):
    """OpenAI-mos provayder orqali rasmni o'qiydi (Groq, Cloudflare, Mistral...).

    Qaytaradi: (matn, tugallanmaganmi, javob keldimi) — `_vision_call` bilan
    bir xil shartnoma, shunda davomiy o'qish mantiqi ikkalasida ham ishlaydi.
    """
    provider = str(row.get("provider") or "")
    base = str(row.get("base_url") or
               ai_pool.PROVIDER_BASE.get(provider, "")).rstrip("/")
    key = str(row.get("api_key") or "")
    if not base or not key:
        return "", False, False
    if provider == "cloudflare" or "/ai/v1" in base:
        # Cloudflare Workers AI rasmni OpenAI-mos `/chat/completions` da qabul
        # qilmaydi (400: «Unable to add image when there are no user-supplied
        # nor system-supplied messages»). Native `/ai/run/<model>` esa
        # `prompt` + `image` (baytlar massivi) bilan ishlaydi — sinovda 200.
        run_base = base[:-3] if base.endswith("/v1") else base
        payload = {"prompt": prompt, "image": list(image_data)}
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=total),
                    proxy=AI_PROXY or None) as session:
                async with session.post(
                        f"{run_base}/run/{model}", json=payload,
                        headers={"Authorization": f"Bearer {key}"}) as resp:
                    status, body = resp.status, await resp.text()
        except Exception as exc:
            print(f"[check] vision xatosi: {type(exc).__name__}: {exc}", flush=True)
            _vision_fail(row, model, 504, f"{type(exc).__name__}: {exc}")
            return "", False, False
        if status != 200:
            print(f"[check] vision {model}: HTTP {status}: {str(body)[:180]}", flush=True)
            _vision_fail(row, model, status, body)
            return "", False, False
        try:
            data = json.loads(body)
        except Exception:
            return "", False, True
        text = str((data.get("result") or {}).get("response") or "").strip()
        return text, False, True
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": VISION_MAX_TOKENS,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": _chat_image(image_data, mime)}},
            ],
        }],
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=total),
                                         proxy=AI_PROXY or None) as session:
            async with session.post(f"{base}/chat/completions", json=payload,
                                    headers={"Authorization": f"Bearer {key}"}) as resp:
                status, body = resp.status, await resp.text()
    except Exception as exc:
        print(f"[check] vision xatosi: {type(exc).__name__}: {exc}", flush=True)
        _vision_fail(row, model, 504, f"{type(exc).__name__}: {exc}")
        return "", False, False
    if status != 200:
        print(f"[check] vision {model}: HTTP {status}: {str(body)[:180]}", flush=True)
        _vision_fail(row, model, status, body)
        return "", False, False
    try:
        data = json.loads(body)
    except Exception:
        return "", False, True
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "") for part in content
                          if isinstance(part, dict))
    text = str(content or "").strip()
    truncated = str(choice.get("finish_reason") or "").lower() == "length"
    return text, truncated, True


async def _page_call(row, model, kind, data, mime, prompt, total=OCR_PAGE_TIMEOUT):
    """Sahifa so'rovini provayder turiga qarab yuboradi."""
    if kind == "chat":
        return await _chat_vision_call(row, model, data, mime, prompt, total=total)
    return await _vision_call(row, model, data, mime, prompt, total=total)


def _join_continuation(head, tail):
    """Davomiy javobni bosh matnga qo'shadi, takrorlangan joyni kesib tashlaydi."""
    head = str(head or "").rstrip()
    tail = str(tail or "").strip()
    if not head:
        return tail
    if not tail:
        return head
    # Model ba'zan davom so'roviga matnni BOSHIDAN qayta yozadi. Shunda
    # takrorlangan matn «izchillik» xatosi bo'lib ko'rinadi va ball tushadi.
    if len(tail) > len(head) and tail.startswith(head[:min(len(head), 80)]):
        return tail
    overlap = 0
    for size in range(min(len(tail), 240), 0, -1):
        if head.endswith(tail[:size]):
            overlap = size
            break
    if overlap:
        tail = tail[overlap:]
        return (head + tail).strip() if tail.strip() else head
    return (head + "\n" + tail).strip()


async def _read_full_page(row, model, data, mime, prompt, kind="google",
                          alternates=()):
    """Sahifani to'liq o'qiydi; javob uzilsa davomini so'raydi.

    Model limitga ursa (429/kvota/balans) yoki javob bermay qolsa, o'qish shu
    yerda to'xtamaydi: qolgan davom `alternates` dagi boshqa modelga topshiriladi
    va allaqachon o'qilgan matn saqlanib qoladi.

    (matn, biror model javob berdimi) qaytaradi. Ikkinchi qiymat muhim: bo'sh
    natija «rasmda matn yo'q» degani emas, ko'pincha model javob bermagan.
    """
    backup = [(alt_row, alt_model, alt_kind)
              for alt_row, alt_model, alt_kind in alternates
              if not _vision_skipped(alt_row, alt_model)]
    text, truncated, served = await _page_call(row, model, kind, data, mime, prompt)
    served_any = served
    if not served:
        # Birinchi so'rov ham o'tmadi: sahifani navbatdagi model o'qiydi.
        for alt_row, alt_model, alt_kind in backup:
            alt_text, truncated, served = await _page_call(
                alt_row, alt_model, alt_kind, data, mime, prompt)
            if not served:
                continue
            served_any = True
            if word_count(alt_text) > word_count(text):
                text = alt_text
            row, model, kind = alt_row, alt_model, alt_kind
            break
    rounds = 0
    while truncated and text and rounds < 3:
        rounds += 1
        tail_prompt = (f"{prompt}\n\n{_CONTINUE_PROMPT}\n\n"
                       f"HOZIR YOZILGAN MATNNING OXIRI:\n{text[-1200:]}")
        extra, truncated, more = await _page_call(row, model, kind, data, mime,
                                                  tail_prompt)
        served_any = served_any or more
        if more and extra:
            joined = _join_continuation(text, extra)
            if word_count(joined) <= word_count(text):
                break
            text = joined
            continue
        # Joriy model davom eta olmadi (limit, kvota, balans): davomi boshqa
        # modelda o'qiladi — matnning o'qilgan qismi yo'qolmaydi.
        switched = False
        for alt_row, alt_model, alt_kind in backup:
            if (alt_row, alt_model, alt_kind) == (row, model, kind):
                continue
            if _vision_skipped(alt_row, alt_model):
                continue
            extra, truncated, more = await _page_call(
                alt_row, alt_model, alt_kind, data, mime, tail_prompt)
            served_any = served_any or more
            if more and extra:
                joined = _join_continuation(text, extra)
                if word_count(joined) > word_count(text):
                    print(f"[check] OCR davomi {alt_model} ga o'tdi: "
                          f"{word_count(joined)} so'z", flush=True)
                    text = joined
                    row, model, kind = alt_row, alt_model, alt_kind
                    switched = True
                    break
        if not switched:
            break
    # Model javobni «tugadi» deb belgilab, matnning oxirini yozmay qo'yishi
    # mumkin: gap yarim qoladi va so'z soni kam chiqadi. Oxirgi belgi tinish
    # belgisi bo'lmasa, davomini bir-ikki marta so'raymiz.
    extra_rounds = 0
    # Faqat harf bilan tugagan matn «yarim qolgan» bo'lishi mumkin: raqam yoki
    # tinish belgisi bilan tugagan matn tugallangan. Aks holda «Sinov vaqti
    # 05:21:44» kabi oxirgi qator davom so'roviga sabab bo'lib, model butun
    # matnni qaytadan yozardi (30 so'zli esse 73 so'z bo'lib, bahosi buzilardi).
    while (text and rounds == 0 and extra_rounds < 1 and word_count(text) >= 20
           and str(text).rstrip()[-1:].isalpha()):
        extra_rounds += 1
        tail_prompt = (f"{prompt}\n\n{_CONTINUE_PROMPT}\n\n"
                       f"HOZIR YOZILGAN MATNNING OXIRI:\n{text[-1200:]}")
        extra, _trunc, more = await _page_call(row, model, kind, data, mime,
                                               tail_prompt)
        served_any = served_any or more
        if not (more and extra):
            break
        joined = _join_continuation(text, extra)
        if word_count(joined) <= word_count(text):
            break
        text = joined
        print(f"[check] OCR davomi qo'shildi: {word_count(text)} so'z", flush=True)
    if word_count(text) > MAX_PAGE_WORDS or _repeated_share(text) > 0.3:
        before = word_count(text)
        text = _trim_repeats(text, MAX_PAGE_WORDS)
        print(f"[check] OCR takrori qisqartirildi: {before} → {word_count(text)} so'z",
              flush=True)
    return text, served_any


def _repeated_share(text):
    """Matndagi takrorlangan gaplar ulushi (model o'zini takrorlaganini aniqlaydi)."""
    sentences = [part.strip().lower() for part in
                 re.split(r"(?<=[.!?])\s+", str(text or "")) if len(part.strip()) > 40]
    if len(sentences) < 6:
        return 0.0
    seen = {}
    for sentence in sentences:
        seen[sentence] = seen.get(sentence, 0) + 1
    repeated = sum(count for count in seen.values() if count > 1)
    return repeated / len(sentences)


def _trim_repeats(text, limit):
    """Takrorlangan gaplarni olib tashlaydi va chegara oshsa matnni kesadi."""
    kept, seen, words = [], set(), 0
    for part in re.split(r"(?<=[.!?])\s+", str(text or "")):
        chunk = part.strip()
        if not chunk:
            continue
        key = chunk.lower()
        if len(chunk) > 40 and key in seen:
            continue
        if len(chunk) > 40:
            seen.add(key)
        size = word_count(chunk)
        if words + size > limit:
            break
        kept.append(chunk)
        words += size
    return " ".join(kept).strip() or str(text or "")[:max(1, limit) * 6]


# Ustidan chizilgan (o'chirilgan) bo'lak: OCR uni ~~...~~ ichida belgilaydi.
_STRUCK_RE = re.compile(r"~~.+?~~", re.DOTALL)


def _strip_struck(text):
    """Matndan chizilgan (bekor qilingan) bo'laklarni olib tashlaydi."""
    cleaned = _STRUCK_RE.sub(" ", str(text or ""))
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _looks_reversed(text):
    """Matn teskari tartibda yozilganmi: xulosa belgilari boshida ko'p.

    Yon yotgan yoki teskari varaqda model qatorlarni varaqning pastidan
    yuqorisiga qarab o'qiydi: xulosa matni boshida, kirish esa oxirida
    ko'rinadi. Bunday matn «qismlar» va «mantiq» bandlarini buzardi.
    """
    chunks = [chunk for chunk in re.split(r"\n\s*\n", str(text or ""))
              if chunk.strip()]
    if len(chunks) < 3:
        # Model teskari varaqni bitta xatbosh qilib yozishi mumkin: shunda
        # xatboshilar o'rniga gaplar tartibini tekshiramiz.
        chunks = [part for part in _SENTENCE_SPLIT_RE.split(str(text or ""))
                  if part.strip()]
    if len(chunks) < 3:
        return False
    edge = max(1, len(chunks) // 3)
    head = len(_XULOSA_MARKERS.findall(" ".join(chunks[:edge])))
    tail = len(_XULOSA_MARKERS.findall(" ".join(chunks[-edge:])))
    return head > tail


def _unreverse(text):
    """Teskari tartibdagi xatboshilarni (yoki gaplarni) to'g'rilaydi."""
    chunks = [chunk.strip() for chunk in re.split(r"\n\s*\n", str(text or ""))
              if chunk.strip()]
    if len(chunks) >= 3:
        return "\n\n".join(reversed(chunks))
    parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(str(text or ""))
             if part.strip()]
    return " ".join(reversed(parts)) if parts else str(text or "")


def split_page(data):
    """Sahifani ustma-ust tushuvchi ikki qismga bo'ladi.

    Uzun daftar sahifasida mayda qo'lyozma butun rasmda o'qilmay qolishi mumkin:
    yarim sahifada harflar ikki barobar katta ko'rinadi va model ularni aniqroq
    ajratadi. Faqat OCR muvaffaqiyatsiz bo'lganda ishlatiladi.
    """
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as source:
            image = source.convert("RGB")
            width, height = image.size
            if height < width * 1.15:
                return []
            overlap = max(20, int(height * 0.04))
            middle = height // 2
            boxes = ((0, 0, width, middle + overlap),
                     (0, middle - overlap, width, height))
            parts = []
            for box in boxes:
                buffer = io.BytesIO()
                image.crop(box).save(buffer, format="JPEG", quality=92, optimize=True)
                parts.append(buffer.getvalue())
        return parts
    except Exception as exc:
        print(f"[check] sahifani bo'lib bo'lmadi: {type(exc).__name__}: {exc}", flush=True)
        return []


def split_spread(data):
    """Ochilgan daftar (ikki sahifa yonma-yon) suratini chap/o'ng yarmga bo'ladi.

    Bunday suratda model qatorlarni o'rtadagi buklama orqali birlashtiradi:
    chap sahifadagi gapning oxiriga o'ng sahifadagi gapning boshi qo'shilib,
    matn ma'nosiz bo'lib qoladi va esse noto'g'ri baholanadi. Har yarim
    alohida o'qilsa, har bir sahifa matni to'g'ri tartibda chiqadi.
    """
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as source:
            image = source.convert("RGB")
            width, height = image.size
            # Faqat keng (landshaft) va yetarlicha katta surat: daftar ikki
            # sahifasi yonma-yon. Kichik eskizda bo'lish mantiqsiz.
            if width < height * 1.15 or width < 900:
                return []
            overlap = max(20, int(width * 0.02))
            middle = width // 2
            boxes = ((0, 0, middle + overlap, height),
                     (middle - overlap, 0, width, height))
            parts = []
            for box in boxes:
                buffer = io.BytesIO()
                image.crop(box).save(buffer, format="JPEG", quality=92, optimize=True)
                parts.append(buffer.getvalue())
        return parts
    except Exception as exc:
        print(f"[check] daftarni bo'lib bo'lmadi: {type(exc).__name__}: {exc}", flush=True)
        return []


def _join_halves(parts):
    """Ustma-ust tushuvchi bo'laklarni takrorlamasdan birlashtiradi."""
    text = ""
    for part in parts:
        part = str(part or "").strip()
        if not part:
            continue
        if not text:
            text = part
            continue
        head = text.split()
        tail = part.split()
        overlap = 0
        for size in range(min(60, len(head), len(tail)), 1, -1):
            if [word.casefold() for word in head[-size:]] == \
                    [word.casefold() for word in tail[:size]]:
                overlap = size
                break
        if overlap:
            text = (text + " " + " ".join(tail[overlap:])).strip()
        else:
            text = text + "\n" + part
    return text


def _rotate_image(data, angle):
    """Tayyorlangan JPEG'ni 90/180/270° ga buradi (yon yotgan surat uchun)."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as source:
            rotated = source.rotate(-angle, expand=True)
            buffer = io.BytesIO()
            rotated.convert("RGB").save(buffer, format="JPEG", quality=92, optimize=True)
        return buffer.getvalue()
    except Exception:
        return None


_LIVE_MODELS_CACHE = {}
_LIVE_MODELS_TTL = 3600


async def _live_vision_models(row):
    """Google kalitining jonli model ro'yxati (nomi eskirgan bo'lsa ham).

    Qo'lyozma tekshiruvi faqat Google vision modellariga tayanadi. Ro'yxatda
    endi mavjud bo'lmagan nom qolsa, OCR butunlay ishlamay qolardi — shuning
    uchun avval provayder katalogidan haqiqiy flash modellari olinadi.
    """
    # Kalitning model ro'yxati har sahifada qayta so'ralardi: 3 sahifa ×
    # 3 kalit = 9 ta ortiqcha HTTP so'rov, har biri sekin javob berishi mumkin.
    cache_key = f"{(row.get('name') or '')}|{hash(str(row.get('api_key') or ''))}"
    cached = _LIVE_MODELS_CACHE.get(cache_key)
    if cached and time.time() - cached[1] < _LIVE_MODELS_TTL:
        return list(cached[0])
    try:
        import ai_api
        ref = {
            "name": row.get("name") or "Google",
            "base_url": row.get("base_url") or "",
            "api_key": row.get("api_key") or "",
            "type": "google",
            "models": [],
        }
        models = await ai_api._models_for_api(ref)
        if models:
            _LIVE_MODELS_CACHE[cache_key] = (list(models), time.time())
        return models
    except Exception:
        return []


def has_live_readers():
    """Hozir rasm o'qiy oladigan kalit bormi (kvota/balans chetlatishlaridan keyin).

    Hamma kalit kunlik limitda bo'lsa, 20s va 40s kutib qayta urinish faqat
    vaqtni yo'qotadi: foydalanuvchi darhol halol xabar olishi kerak.
    """
    try:
        for row in _vision_rows():
            if not _vision_row_skipped(row):
                return True
    except Exception:
        return True
    return False


# Bepul limiti alohida va javobi tez bo'lgan o'quvchilar: esse tekshiruvi
# shulardan boshlanadi, Google oxirida qoladi. Groq birinchi, chunki uning
# vision modeli (qwen3.8-27b) qo'lyozmani Cloudflare'ning 11B/7B modellaridan
# ancha to'g'ri o'qiydi; tartib teskari bo'lganda mayda qo'lyozma buzilib
# o'qilib, esse «mantiqsiz matn» deb 0 ball olgan.
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b\b", re.IGNORECASE)


def _model_strength(model):
    """Model nomidagi parametr hajmi («qwen3.8-27b» → 27). Nomi noma'lum — 0."""
    sizes = [float(size) for size in _SIZE_RE.findall(str(model or ""))]
    return max(sizes) if sizes else 0.0


# FreeLLMAPI birinchi: uy kompyuteridagi router javob bersa, qo'lyozma shu
# yerdan o'qiladi; javob bermasa, keyingi provayderlar sinaladi.
_OCR_FIRST_PROVIDERS = ("freellmapi", "groq", "cloudflare")


def _vision_candidates(models):
    """Sinash tartibi: eng yaxshi model birinchi, keyin kalitdagi qolganlar."""
    ordered = [model for model in VISION_MODELS if not models or model in models]
    ordered += [model for model in models if model not in ordered]
    return sorted(ordered, key=_model_rank, reverse=True)


# Oxirgi marta ishlagan model eslab qolinadi: keyingi sahifalarda birinchi
# navbatda o'sha sinaladi. Bu bepul kvotani behuda sarflashni kamaytiradi.
_VISION_LAST = {}
# Bir xil sahifa qayta yuborilsa (albomni qayta yig'ish, foydalanuvchi qayta
# urinishi) OCR takrorlanmaydi.
_OCR_CACHE = {}
_OCR_CACHE_TTL = 900
_OCR_CACHE_MAX = 40


def _ocr_cache_get(key):
    entry = _OCR_CACHE.get(key)
    if not entry:
        return ""
    if time.time() - entry[1] > _OCR_CACHE_TTL:
        _OCR_CACHE.pop(key, None)
        return ""
    return entry[0]


def _ocr_cache_put(key, text):
    if not text:
        return
    if len(_OCR_CACHE) >= _OCR_CACHE_MAX:
        oldest = min(_OCR_CACHE, key=lambda name: _OCR_CACHE[name][1])
        _OCR_CACHE.pop(oldest, None)
    _OCR_CACHE[key] = (text, time.time())


def _prefer_last_model(rows):
    """Oxirgi ishlagan kalitni ro'yxat boshiga suradi."""
    name = str(_VISION_LAST.get("key") or "")
    if not name:
        return rows
    return sorted(rows, key=lambda row: 0 if str(row.get("name") or "") == name else 1)


def _order_models(row, models):
    """Oxirgi ishlagan modelni birinchi qilib qaytaradi."""
    ordered = _vision_candidates(models)
    name = str(_VISION_LAST.get("key") or "")
    model = str(_VISION_LAST.get("model") or "")
    if name and model and str(row.get("name") or "") == name and model in ordered:
        ordered.remove(model)
        ordered.insert(0, model)
    return ordered


# Oxirgi OCR natijasining sababi: "" — matn o'qildi, "unavailable" — rasm
# o'qish xizmati javob bermadi (kalit yo'q, kvota tugagan, model band),
# "empty" — model javob berdi, lekin rasmda o'qiladigan matn topilmadi.
# Foydalanuvchiga bu ikkisi boshqacha aytiladi: yaxshi suratga «surat yaroqsiz»
# deb javob berish uni behuda qayta suratga olishga majbur qilardi.
LAST_OCR_REASON = ""


def _is_google_row(row):
    return (str(row.get("provider") or "") == "google"
            or "generativelanguage" in str(row.get("base_url") or ""))


# Eng yaxshi modellar birinchi: yangiroq Gemini avlodi va «lite» bo'lmagan
# variant qo'lyozmani aniqroq o'qiydi. Tartib qo'lda yozilgan ro'yxatga emas,
# model nomiga qarab hisoblanadi — katalog yangilansa ham to'g'ri qoladi.
def _model_rank(model):
    name = str(model or "").lower()
    score = 0.0
    for version, weight in (("3.7", 7.0), ("3.6", 6.5), ("3.5", 6.0),
                            ("3.", 5.0), ("2.5", 4.0), ("2.0", 1.0)):
        if version in name:
            score = weight
            break
    if "lite" in name:
        score -= 2.0
    if "pro" in name:
        score += 0.5
    return score


# Kalitlarning tirikligi oldindan tekshiriladi (kichik 1 tokenli so'rov):
# ishlaydiganlar birinchi sinaladi, kunlik limitdagilar oxirida qoladi.
_VISION_PROBE = {}
_VISION_PROBE_TTL = 600
_PROBE_LOCK = None
_PROBE_TASKS = set()


def _probe_ordered(rows):
    stamp = _VISION_PROBE.get("__time__")
    if not stamp or time.time() - float(stamp[0]) > _VISION_PROBE_TTL:
        return rows

    def order(row):
        entry = _VISION_PROBE.get(str(row.get("name") or ""))
        if not entry or time.time() - float(entry[0]) > _VISION_PROBE_TTL:
            return 1
        return 0 if entry[1] else 2

    return sorted(rows, key=order)


def _vision_rows():
    """Rasm o'qiy oladigan faol kalitlar: Cloudflare va Groq birinchi, Google oxirida.

    Google qo'lyozmani eng yaxshi o'qiydi, lekin Render IP'sidan relay orqali
    ishlaydi va relay yiqilganda (HTTP 503) har model navbatma-navbat sinaladi:
    logda bitta sahifa 8 ta Google modeliga urilib, Cloudflare/Groq'ga navbat
    yetmasdi. Shuning uchun avval Cloudflare va Groq sinaladi; ularning bepul
    limiti tugagan bo'lsa (kalit darajasida chetlatilgan bo'lsa), Google
    ishlatiladi. Google kalitlari oxirgi probe natijasi bo'yicha tartiblanadi.
    """
    first, other, google = [], [], []
    try:
        for item in ai_pool.keys(active_only=True):
            # `ai_pool.keys` bazadagi qatorlarni qaytaradi: ularda `label` bor,
            # `name` esa yo'q. `name` bo'lmasa uchta Google kalitning hammasi
            # bitta «None» nomi ostida birlashadi va bitta kalitning 429
            # chetlatishi qolgan ISHLAY DIGAN kalitlarning ayni shu modellarini
            # ham chetlatadi (logda «⏭ None / gemini-3.5-flash» — shu edi).
            # Natijada esse «limit tugadi, oqilmayapdi» bo'lardi, «/testapi» esa
            # `runtime_apis` bilan ishlagani uchun «ishlaydi» derdi.
            row = dict(item)
            row["name"] = str(item.get("label") or item.get("name")
                               or f"AI {item.get('id') or ''}").strip()
            provider = str(row.get("provider") or "")
            base = str(row.get("base_url") or "")
            if provider == "google" or "generativelanguage" in base:
                google.append(row)
            elif provider in CHAT_VISION_MODELS:
                (first if provider in _OCR_FIRST_PROVIDERS else other).append(row)
    except Exception as exc:
        print(f"[check] AI kalitlari olinmadi: {exc}", flush=True)
    first.sort(key=lambda row: _OCR_FIRST_PROVIDERS.index(
        str(row.get("provider") or "")))
    return first + other + _probe_ordered(_prefer_last_model(google))


async def _probe_one(row):
    """Bitta Google kaliti hozir javob beradimi (1 tokenli so'rov)."""
    models = [m.strip() for m in str(row.get("models") or "").split(",")
              if m.strip()]
    if not models:
        models = await _live_vision_models(row) or []
    model = _vision_candidates(models)[0] if models else VISION_MODELS[0]
    base = (GOOGLE_BASE_URL or str(row.get("base_url") or "")).rstrip("/")
    key = str(row.get("api_key") or "")
    if not base or not key:
        return False
    payload = {
        "contents": [{"role": "user", "parts": [{"text": "Salom"}]}],
        "generationConfig": {"maxOutputTokens": 1, "temperature": 0},
    }
    try:
        status, _body = await _vision_post(
            f"{base}/models/{model}:generateContent?key={key}", payload, total=10)
    except Exception:
        return False
    return status == 200


async def ensure_vision_probe(force=False):
    """Ishlaydigan Google kalitlarini oldindan aniqlaydi (10 daqiqada bir).

    Kalitlarni tartib bilan sinash o'lik kalitga har sahifada urilib, bepul
    kvotani va vaqtni yo'qotardi: logda uch kalit ham 429 bo'lib, tekshiruv
    bir necha daqiqaga cho'zilardi. Endi kichik so'rov bilan holat aniqlanadi.
    """
    global _PROBE_LOCK
    now = time.time()
    stamp = _VISION_PROBE.get("__time__")
    if not force and stamp and now - float(stamp[0]) < _VISION_PROBE_TTL:
        return
    if _PROBE_LOCK is None:
        _PROBE_LOCK = asyncio.Lock()
    async with _PROBE_LOCK:
        stamp = _VISION_PROBE.get("__time__")
        if not force and stamp and time.time() - float(stamp[0]) < _VISION_PROBE_TTL:
            return
        rows = [row for row in _vision_rows()
                if _is_google_row(row) and not _vision_row_skipped(row)]
        if not rows:
            _VISION_PROBE["__time__"] = (time.time(), True)
            return
        results = await asyncio.gather(*(_probe_one(row) for row in rows),
                                       return_exceptions=True)
        for row, ok in zip(rows, results):
            _VISION_PROBE[str(row.get("name") or "")] = (time.time(),
                                                          ok is True)
        alive = [str(row.get("name") or "") for row, ok in zip(rows, results)
                 if ok is True]
        print(f"[check] OCR kalitlari: ishlaydi {alive or '—'}", flush=True)
        _VISION_PROBE["__time__"] = (time.time(), True)


def start_vision_probe():
    """Probe'ni FONDA boshlaydi — birinchi sahifa uni kutib qolmaydi.

    Ilgari OCR `await ensure_vision_probe()` bilan boshlanardi: 3 kalit × 10s
    so'rov birinchi sahifani o'qishdan OLDIN bajarilardi. Endi tartib oxirgi
    ma'lum natijadan olinadi, yangi probe natijasi keyingi sahifalarga
    qo'llanadi.
    """
    try:
        task = asyncio.get_running_loop().create_task(ensure_vision_probe())
    except Exception:
        return
    _PROBE_TASKS.add(task)
    task.add_done_callback(_PROBE_TASKS.discard)


async def _ocr_candidates(rows):
    """Sinash tartibi: (kalit, model, tur) ro'yxati.

    Har kalitdan bitta model navbat bilan sinaladi: aks holda bitta
    provayderning 3 ta modeli byudjetni (OCR_BUDGET) yeb qo'yib, qolgan
    provayderlarga navbat yetmasdi.
    """
    groups = []
    for row in rows:
        if _vision_row_skipped(row):
            continue
        provider = str(row.get("provider") or "")
        configured = [m.strip() for m in str(row.get("models") or "").split(",")
                      if m.strip()]
        if provider == "google" or "generativelanguage" in str(row.get("base_url") or ""):
            # Kalitda model ro'yxati bor bo'lsa jonli katalog SO'RALMAYDI: bu
            # har kalit uchun alohida HTTP so'rov edi va OCR boshlanishidan
            # oldin ketma-ket kutilardi (birinchi sahifa sekinlashardi).
            models = configured or await _live_vision_models(row)
            group = [(row, model, "google") for model in _order_models(row, models)]
        else:
            # Kalitda ko'rsatilgan modellar ichidan faqat rasm ko'radiganlari;
            # ko'rsatilmagan bo'lsa — provayderning ma'lum vision modellari.
            wanted = CHAT_VISION_MODELS.get(provider) or ()
            if not wanted:
                continue
            if provider == "freellmapi":
                # Router model nomlarini o'zi biladi: kalitdagi ro'yxat ustuvor.
                models = configured or list(wanted)
            else:
                models = [model for model in configured if model in wanted] or list(wanted)
            group = [(row, model, "chat") for model in models]
        if group:
            groups.append(group)
    pairs = []
    for index in range(max((len(group) for group in groups), default=0)):
        for group in groups:
            if index < len(group):
                pairs.append(group[index])
    # Sifat birinchi: model nomidagi parametr hajmi kattaroq bo'lsa, u oldin
    # sinaladi (27B → 24B → 11B → 7B). Ilgari tartib faqat provayderga bog'liq
    # edi va kichik model birinchi bo'lib 160 so'z yig'ib, qolgan modellar
    # sinalmay qolardi. Gemini nomlarida hajm yo'q — ular oxirida qoladi.
    pairs.sort(key=lambda pair: _model_strength(pair[1]), reverse=True)
    return pairs


async def _ocr_page(row, model, data, mime, prompt=OCR_PROMPT, kind="google",
                    alternates=()):
    """Bitta sahifani o'qiydi: (matn, model javob berdimi)."""
    async with _gate("ocr", OCR_CONCURRENCY):
        text, served = await _read_full_page(row, model, data, mime, prompt,
                                             kind=kind, alternates=alternates)
    return _strip_struck(strip_form_artifacts(clean_ocr_text(text))), served


# Mistral OCR kaliti balanssiz/obunasiz bo'lsa (HTTP 402), har sahifada qayta
# so'ralib, 1-9 sekund kutish va bekorga so'rov sarflash kerak emas. Xato
# vaqtincha bloklanadi va qolgan o'quvchilar (Google/Groq) ishlatiladi.
_MISTRAL_COOLDOWN = {"until": 0.0, "reason": ""}


async def _mistral_ocr(data):
    """Mistral OCR — alohida kvotali zaxira o'quvchi.

    Google bepul kvotasi tugaganda (HTTP 429) qolgan vision modellari qo'lyozmani
    yarim o'qib qo'yadi va so'z soni kam chiqadi. Mistral OCR hujjat sahifasini
    to'liq matnga aylantiradi; uning kvotasi boshqa, shuning uchun tekshiruv
    butunlay to'xtab qolmaydi.
    """
    key = ""
    try:
        for item in ai_pool.keys(active_only=True):
            if str(item.get("provider") or "").lower() == "mistral":
                key = str(item.get("api_key") or "")
                if key:
                    break
    except Exception as exc:
        print(f"[check] Mistral kaliti olinmadi: {type(exc).__name__}", flush=True)
        return ""
    if not key:
        return ""
    if time.time() < float(_MISTRAL_COOLDOWN.get("until") or 0):
        return ""
    payload = {
        "model": "mistral-ocr-latest",
        "document": {"type": "image_url",
                     "image_url": "data:image/jpeg;base64,"
                                  + base64.b64encode(data).decode("ascii")},
    }
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=60)) as session:
            async with session.post("https://api.mistral.ai/v1/ocr", json=payload,
                                    headers={"Authorization": f"Bearer {key}"}) as resp:
                if resp.status != 200:
                    # 402 — balans/obuna yo'q, 401/403 — kalit yaroqsiz: bir soat
                    # qayta so'ramaymiz. 429/5xx — vaqtincha, qisqa tanaffus.
                    wait = (3600 if resp.status in (401, 402, 403)
                            else (600 if resp.status == 429 else 300))
                    _MISTRAL_COOLDOWN["until"] = time.time() + wait
                    _MISTRAL_COOLDOWN["reason"] = f"HTTP {resp.status}"
                    print(f"[check] Mistral OCR HTTP {resp.status}", flush=True)
                    return ""
                body = await resp.json(content_type=None)
    except Exception as exc:
        print(f"[check] Mistral OCR xatosi: {type(exc).__name__}", flush=True)
        return ""
    parts = [str(page.get("markdown") or "") for page in (body.get("pages") or [])]
    text = clean_ocr_text(strip_form_artifacts("\n\n".join(parts)))
    print(f"[check] Mistral OCR: {word_count(text)} so'z", flush=True)
    return text


def _self_test_image():
    """«/testapi» uchun sinov rasmi: bir necha qator o'zbek matni.

    Har chaqiruvda vaqt yoziladi: rasm har xil bo'lmasa, OCR keshi oldingi
    natijani qaytarib, sinov haqiqiy so'rov yubormasdan «ishlaydi» derdi.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new("RGB", (1000, 1000), "white")
        draw = ImageDraw.Draw(image)
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", 34)
        except Exception:
            font = ImageFont.load_default()
        lines = (
            "Bugun havo juda yaxshi bo'ldi.",
            "Men kitob o'qishni yaxshi ko'raman.",
            "Har bir inson baxtli bo'lishni xohlaydi.",
            "Bilim insonni yuksaltiradi va kuch beradi.",
            "Vatanimiz tinch va obod bo'lsin.",
            f"Sinov vaqti {time.strftime('%H:%M:%S')}.",
        )
        y = 60
        for line in lines:
            draw.text((50, y), line, fill="black", font=font)
            y += 70
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=90)
        return buffer.getvalue()
    except Exception as exc:
        print(f"[check] sinov rasmi yaratilmadi: {type(exc).__name__}: {exc}",
              flush=True)
        return b""


async def vision_self_test():
    """«/testapi» uchun haqiqiy rasm o'qish sinovi.

    Chat sinovi faqat matnli so'rovni tekshiradi: kalit matnda ishlab, rasmda
    kvota tugagan bo'lishi mumkin. Admin «hammasi ishlaydi»ni ko'rib, esse esa
    «limit tugadi» bo'lib qolardi. Endi test aynan esse yo'lini (rasmni) sinaydi
    va eski chetlatishlarni tozalaydi.
    """
    global LAST_OCR_REASON
    clear_vision_skips()
    data = _self_test_image()
    if not data:
        return "🖼 Rasm (vision): sinov rasmi yaratilmadi (PIL yo'q)"
    started = time.time()
    text = await ocr_image(data, "uz")
    spent = round(time.time() - started, 1)
    if word_count(text) >= MIN_OCR_WORDS:
        return (f"🖼 Rasm (vision): ishlaydi — {word_count(text)} so'z, "
                f"{spent}s")
    reason = LAST_OCR_REASON or "matn chiqmadi"
    return f"🖼 Rasm (vision): ishlamaydi — {reason}, {spent}s"


_PAGE_END = (".", "!", "?", "…", "»", '"', ")")


# Teskari (180°) yoki yon yotgan varaqda OCR harflar o'rniga ma'nosiz belgilar
# yig'indisini qaytaradi. So'z soni ko'p bo'lgani uchun bunday matn «yaxshi
# o'qildi» deb hisoblanib, burib ko'rish (rotate) umuman sinalmasdi.
_VOWEL_RE = re.compile(r"[aeiouаеёиоуыэюяөўүAEIOUАЕЁИОУЫЭЮЯӨЎҮ]")


def _looks_garbled(text):
    """Matn o'qilmaydigan belgilar to'plamimi (unlisi yo'q so'zlar ko'p)."""
    tokens = re.findall(r"[^\W\d_]{2,}", str(text or ""), flags=re.UNICODE)
    if len(tokens) < 8:
        return False
    odd = sum(1 for token in tokens if not _VOWEL_RE.search(token))
    return odd / float(len(tokens)) >= 0.35


def _good_enough(text):
    """Sahifa to'liq o'qildi deb hisoblash mumkinmi.

    Har bir qo'shimcha model — bitta bepul so'rov. Javob tugallangan gap bilan
    bitib, matn yetarlicha uzun bo'lsa, boshqa modelni sinash shart emas:
    ilgari 8 ta so'rov ketib, kvota tugab, keyingi sahifalar yarim o'qilardi.
    """
    body = str(text or "").strip()
    if not body:
        return False
    # Oxiridagi sahifa raqami yoki «X8d» kabi belgi tugallangan gapni
    # ko'rsatmaydi — ular hisobga olinmaydi.
    body = re.sub(r"(?:\s*\n\s*[\w\d]{1,4})+$", "", body).rstrip()
    words = word_count(body)
    if words >= OCR_ENOUGH_WORDS:
        return True
    return words >= 90 and body.endswith(_PAGE_END)


async def ocr_image(image_data, lang="uz"):
    """Rasmdagi matnni to'liq o'qib beradi.

    Bir nechta model sinaladi va eng to'liq (eng ko'p so'zli) natija olinadi:
    qo'lyozmani bitta model faqat qisman o'qib qo'yishi mumkin, o'shanda butun
    tekshiruv «matn juda qisqa» degan noto'g'ri xulosaga keladi. Matn umuman
    o'qilmasa, sahifa yarmi-yarmi qilib qayta o'qiladi va oddiy so'rov bilan
    yana bir marta uriniladi.

    Natija bo'sh bo'lsa, LAST_OCR_REASON sababni ko'rsatadi.
    """
    global LAST_OCR_REASON
    LAST_OCR_REASON = ""
    if not image_data:
        LAST_OCR_REASON = "empty"
        return ""
    cache_key = hashlib.sha1(image_data).hexdigest()
    cached = _ocr_cache_get(cache_key)
    if cached:
        print(f"[check] OCR keshdan: {word_count(cached)} so'z", flush=True)
        return cached
    # Ishlaydigan kalitlar fonda aniqlanadi (10 daqiqada bir marta) —
    # o'qishni kutdirmaydi, tartib oxirgi ma'lum natijadan olinadi.
    start_vision_probe()
    rows = _vision_rows()
    if not rows:
        LAST_OCR_REASON = "unavailable"
        return ""
    data, mime = prepare_image(image_data)
    pairs = await _ocr_candidates(rows)
    if not pairs:
        LAST_OCR_REASON = "unavailable"
        return ""
    best = ""
    best_row, best_model, best_kind = None, "", "google"
    last_row, last_model, last_kind = None, "", "google"
    served_any = False
    # Jami urinish byudjeti cheklangan: bitta sahifa uchun 8 ta so'rovdan
    # ko'proq ketmaydi, aks holda bepul kvotalar bir vaqtda tugaydi.
    budget = OCR_BUDGET
    # Sahifa umuman javob bermaydigan kalitlarga urilib qolmasin: umumiy vaqt
    # chegarasi. Har bir model sinalib, 50s kutish bilan 3-4 daqiqa ketardi.
    started = time.time()
    # Ochilgan daftar surati: qatorlar o'rtadagi buklama orqali aralashib
    # ketmasligi uchun chap va o'ng sahifa alohida o'qiladi.
    spread = split_spread(data)
    spread_done = False
    for index, (row, model, kind) in enumerate(pairs):
        if budget <= 0 or _good_enough(best) or \
                time.time() - started > OCR_PAGE_DEADLINE:
            break
        if _vision_skipped(row, model) or _vision_row_skipped(row):
            # Butun kalit chetlatilgan bo'lsa (kvota/balans), qolgan modellarini
            # sinash byudjetni behuda sarflaydi va ishlaydigan kalitga navbat
            # yetib bormaydi.
            continue
        budget -= 1
        if spread and not spread_done:
            spread_done = True
            parts = []
            for half in spread:
                part_text, part_served = await _ocr_page(row, model, half, "image/jpeg",
                                                         kind=kind)
                served_any = served_any or part_served
                if part_text.strip():
                    parts.append(part_text)
            text = _join_halves(parts)
            served = bool(parts)
            print(f"[check] OCR daftar ikki sahifada: {word_count(text)} so'z", flush=True)
            # Har doim butun rasmni ham o'qiymiz. Telefonda 90° burilib olingan
            # BITTA varaq ham landshaft ko'rinadi va yarmga bo'linganda matnning
            # yarmi yo'qoladi (logda 110 so'z chiqqan holat shu edi).
            budget -= 1
            full_text, full_served = await _ocr_page(
                row, model, data, mime, kind=kind,
                alternates=pairs[index + 1:index + 3])
            served_any = served_any or full_served
            if word_count(full_text) > word_count(text):
                text, served = full_text, full_served
        else:
            # Model limitga ursa, shu sahifaning davomi keyingi modelda o'qiladi.
            text, served = await _ocr_page(row, model, data, mime, kind=kind,
                                           alternates=pairs[index + 1:index + 3])
            served_any = served_any or served
        last_row, last_model, last_kind = row, model, kind
        if word_count(text) > word_count(best):
            best = text
            best_row, best_model, best_kind = row, model, kind
            if word_count(best) >= MIN_OCR_WORDS and kind == "google":
                _VISION_LAST["key"] = str(row.get("name") or "")
                _VISION_LAST["model"] = model
            if spread and _good_enough(best):
                # Daftar ikki sahifada tartib bilan o'qildi: boshqa modelda
                # butun rasm qayta o'qilsa, qatorlar yana aralashadi.
                break
    if _good_enough(best) and not _looks_garbled(best):
        if _looks_reversed(best):
            best = _unreverse(best)
            print("[check] OCR matni teskari tartibda edi — to'g'rilandi",
                  flush=True)
        _ocr_cache_put(cache_key, best)
        return best
    # Varaq yon yotgan yoki teskari olingan bo'lishi mumkin: model 0° da
    # atigi 0-20 so'z o'qiydi yoki umuman bo'sh javob beradi. Shunda ishlagan
    # model bilan rasmni 90/270/180° burab qayta o'qiymiz — varaq qaysi
    # holatda olingan bo'lsa ham esse tekshiriladi. Faqat biror model javob
    # bergan bo'lsa (served_any) burab ko'ramiz, aks holda kvota o'lik.
    rotate_row = best_row or last_row
    rotate_model = best_model or last_model
    rotate_kind = best_kind if best_row else last_kind
    if rotate_row and served_any and (word_count(best) < MIN_OCR_WORDS
                                      or _looks_garbled(best)):
        for angle in (90, 270, 180):
            if _vision_skipped(rotate_row, rotate_model):
                break
            rotated = _rotate_image(data, angle)
            if not rotated:
                break
            text, served = await _ocr_page(rotate_row, rotate_model, rotated,
                                           "image/jpeg", kind=rotate_kind)
            served_any = served_any or served
            if word_count(text) > word_count(best):
                best = text
                print(f"[check] OCR {angle}° burilgan rasmda yaxshiroq: "
                      f"{word_count(best)} so'z", flush=True)
            if word_count(best) >= MIN_OCR_WORDS:
                break
    # Sahifa butun holda o'qilmadi: yarim sahifalarda harflar kattaroq ko'rinadi.
    # Qo'lyozma uchun bu eng samarali zaxira yo'l.
    target_row = best_row or last_row
    target_model = best_model or last_model
    target_kind = best_kind if best_row else last_kind
    if target_row and word_count(best) < MIN_OCR_WORDS:
        halves = split_page(data)
        if halves:
            parts = []
            for half in halves:
                text, served = await _ocr_page(target_row, target_model, half,
                                               "image/jpeg", kind=target_kind)
                served_any = served_any or served
                if text.strip():
                    parts.append(text)
            joined = _join_halves(parts)
            if word_count(joined) > word_count(best):
                best = joined
                print(f"[check] OCR yarim sahifalarda yaxshiroq: "
                      f"{word_count(best)} so'z", flush=True)
    # Uzun va qat'iy so'rovga ba'zi modellar bo'sh javob beradi: oddiy so'rov
    # bilan yana bir marta urinamiz (javob bergan model bo'lsa — o'sha bilan).
    if target_row and word_count(best) < MIN_OCR_WORDS and \
            not _vision_skipped(target_row, target_model):
        text, served = await _ocr_page(target_row, target_model, data, mime,
                                       SIMPLE_OCR_PROMPT, kind=target_kind)
        served_any = served_any or served
        if word_count(text) > word_count(best):
            best = text
            print(f"[check] OCR oddiy so'rovda yaxshiroq: {word_count(best)} so'z",
                  flush=True)
    # Google bepul kvotasi tugagan paytda qolgan modellar sahifani yarim
    # o'qishi mumkin. Mistral OCR alohida kvotada ishlaydi va to'liq matn beradi.
    if word_count(best) < OCR_ENOUGH_WORDS:
        alt = await _mistral_ocr(data)
        if word_count(alt) > word_count(best):
            best = alt
            served_any = True
    if _looks_reversed(best):
        best = _unreverse(best)
        print("[check] OCR matni teskari tartibda edi — to'g'rilandi",
              flush=True)
    _ocr_cache_put(cache_key, best)
    if str(best or "").strip():
        # Qaysi model o'qiganini bilish keyingi nosozlikni topishni
        # osonlashtiradi (zaif modelning buzilgan matni 0 ballga sabab bo'lgan).
        print(f"[check] OCR manbasi: {best_model or '—'} — {word_count(best)} so'z",
              flush=True)
    if not str(best or "").strip():
        LAST_OCR_REASON = "empty" if served_any else "unavailable"
    return best


# ===== AI tahlili =====
def _json_closers(text):
    """Ochiq qolgan qavslar/satr uchun yopuvchi belgilar."""
    stack, in_string, escaped = [], False, False
    for char in str(text or ""):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in "}]" and stack:
            stack.pop()
    if in_string:
        stack.insert(0, '"')
    return "".join(stack)


def _repair_json(text):
    """Tokeni tugab uzilgan JSON javobini yopib ko'radi.

    Model javobni yarmida to'xtatsa, avvalgi kod butun hisobotni yo'qotardi va
    foydalanuvchi «xatolik» ko'rardi. Endi oxirgi to'liq bo'lmagan bo'lak
    kesiladi va qolgan qism yopiladi.
    """
    raw = str(text or "")
    start = raw.find("{")
    if start == -1:
        return None
    raw = raw[start:]
    for _ in range(8):
        if not raw.strip():
            return None
        head = raw.rstrip().rstrip(",")
        closers = _json_closers(head)
        if closers:
            try:
                data = json.loads(head + closers)
                if isinstance(data, dict) and "scores" in data:
                    return data
            except Exception:
                pass
        cut = max(head.rfind(","), head.rfind(":"))
        if cut <= 0:
            return None
        raw = head[:cut]
    return None


def _json_objects(raw):
    """Matndagi barcha to'liq JSON obyektlari (ichma-ichlari bilan)."""
    found, depth, start, in_string, escaped = [], 0, -1, False, False
    for index, char in enumerate(str(raw or "")):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    data = json.loads(raw[start:index + 1])
                except Exception:
                    data = None
                if isinstance(data, dict):
                    found.append(data)
    return found


def _scores_sum(data):
    return sum(_map_scores((data or {}).get("scores")).values())


def _parse_json_object(text):
    """Javobdagi JSON hisobotni oladi.

    Model topshiriq matnidagi NAMUNA JSON'ni ham javobiga ko'chirib yuboradi.
    Ilgari birinchi `{` dan oxirgi `}` gacha olinardi va ba'zan aynan namuna
    (barcha bandlari 0) tanlanib, hisobot «baholab bo'lmadi» bo'lib qolardi.
    Endi barcha to'liq obyektlar yig'ilib, BALLI bo'lgani tanlanadi; balli
    topilmasa — oxirgisi (javob odatda oxirida bo'ladi).
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    objects = _json_objects(raw)
    scored = [item for item in objects if isinstance(item.get("scores"), dict)]
    if scored:
        best = max(scored, key=_scores_sum)
        return best if _scores_sum(best) > 0 else scored[-1]
    if objects:
        return objects[-1]
    return _repair_json(raw)


def _clean_list(values, limit=5, size=180):
    out = []
    for value in values or []:
        if isinstance(value, dict):
            value = value.get("text") or value.get("comment") or ""
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        # Namunadagi «...» yoki bo'sh «—» ro'yxatga tushmasin: hisobotda
        # «Kuchli tomonlar: • ...» ko'rinishida chiqib qolardi.
        if not text or _is_placeholder_note(text) or len(text) < 3:
            continue
        out.append(text[:size])
        if len(out) >= limit:
            break
    return out


def _derived_strengths(scores, lang="uz"):
    """Model kuchli tomon yozmasa — bandlardan xolis xulosa."""
    info = labels(lang)
    names = info["crit"]
    full = [names[key] for key in CRITERIA_KEYS
            if float(scores.get(key) or 0) >= MAX_PER_BAND]
    if full:
        return [info["derived_strengths"].format(names=", ".join(full[:4]))]
    ranked = [key for key in sorted(CRITERIA_KEYS,
                                    key=lambda k: float(scores.get(k) or 0),
                                    reverse=True)
              if float(scores.get(key) or 0) > 0]
    if not ranked:
        return []
    return [info["derived_strengths_best"].format(
        names=", ".join(names[key] for key in ranked[:2]))]


def _derived_advice(scores, lang="uz"):
    """Model maslahat yozmasa — past baho olgan bandlar bo'yicha tavsiya."""
    info = labels(lang)
    names = info["crit"]
    items = [f"{names[key]} — {_fmt(scores.get(key))}/2" for key in CRITERIA_KEYS
             if 0 < float(scores.get(key) or 0) < MAX_PER_BAND]
    if not items:
        return []
    return [info["derived_advice"].format(items="; ".join(items[:6]))]


# Ba'zi modellar topshiriq o'zbekcha bo'lsa ham kuchli tomon, maslahat va
# taqrizni ingliz tilida yozib yuboradi (masalan «Eliminate repetitive
# sentences»). Foydalanuvchi bunday aralash hisobotni tushunmaydi, shuning uchun
# ingliz tilidagi qatorlar o'rniga bandlardan tuzilgan ona tilidagi xulosa
# qo'yiladi. Ingliz tili so'zlari ro'yxati faqat aniq inglizcha so'zlardan
# tuzilgan: nemis/fransuz matnidagi «die», «der», «la» kabi so'zlar bilan
# chalkashmasligi kerak.
_EN_WORDS = frozenset("""the and your write sentences improve ensure avoid should
    would they their because essay paragraphs paragraph conclusion introduction
    structure vocabulary grammar punctuation spelling repetitive repetitions
    coherence evidence arguments develop eliminate include consider clearly
    concise clearer adding removing support provide""".split())
_UZ_WORDS = ("o'", "o‘", "g'", "g‘", "ʻ", "va ", "uchun", "bilan", "kerak",
             "yozing", "qo'sh", "imlo", "band", "matn", "fikr", "gap",
             "takror", "esse", "xulosa", "misol")


def _looks_english(items):
    """Qatorlar ingliz tilida yozilganmi (o'zbekcha matnni chetga surmaydi)."""
    text = " ".join(str(item or "") for item in (items or [])).casefold()
    if not text.strip():
        return False
    english = sum(1 for token in re.findall(r"[a-z']+", text)
                   if token in _EN_WORDS)
    uzbek = sum(1 for marker in _UZ_WORDS if marker in text)
    return english >= 3 and english > uzbek


# AI ba'zan to'g'ri so'zni «xato» deb ko'rsatib, tuzatish o'rniga o'sha so'zni
# qaytaradi («Insho» → «Insho»). Bunday yozuvlar hisobotga chiqmasligi kerak.
_PLACEHOLDER_FIXES = ("to'g'ri yozilishi kerak", "to‘g‘ri yozilishi kerak",
                      "to'g'ri varianti", "to‘g‘ri varianti", "to'g'ri variant",
                      "xato yo'q", "o'zgartirish shart emas")


def _plain_cell(value):
    text = str(value or "").casefold()
    # «xato → tuzatish» ko'rinishida kelgan bo'lsa, faqat tuzatish qismi olinadi.
    for arrow in ("→", "->", "=>"):
        if arrow in text:
            text = text.split(arrow)[-1]
    text = re.sub(r"[«»\"'‘’ʻʼ`.,;:!?()\[\]—–-]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _letters_only(value):
    """Faqat harflar: apostrof, bo'sh joy va tinish belgilari tashlanadi."""
    return re.sub(r"[^\w]", "", str(value or "").casefold())


def _apostrophe_only_change(quote, fix):
    """«zoye» → «zo'ye» kabi faqat apostrof qo'shgan «tuzatish» xato emas.

    O'zbek lotin imlosida «zoye», «savdo» kabi so'zlar apostrofsiz yoziladi;
    model ularga apostrof qo'shib «xato» deb ko'rsatgan bo'lsa, matn aslida
    to'g'ri va bu yozuv hisobotga ham, ballga ham kirmasligi kerak.
    """
    left = _letters_only(quote).translate(_OCR_LETTER_FOLD)
    right = _letters_only(fix).translate(_OCR_LETTER_FOLD)
    return bool(left) and left == right and str(quote or "") != str(fix or "")


def _is_fake_error(quote, fix):
    """Xato deb ko'rsatilgan, lekin aslida tuzatish bermagan yozuv."""
    raw = str(fix or "").casefold()
    if not raw.strip():
        return True
    if any(marker in raw for marker in _PLACEHOLDER_FIXES):
        return True
    return bool(quote) and _plain_cell(fix) == _plain_cell(quote)


# O'zbek lotin alifbosida bu harflar yo'q. Model ularni qo'shib «tuzatish»
# bergan bo'lsa (masalan «enagalar» → «enağalar»), demak u to'g'ri yozilgan
# so'zni xato deb ko'rsatgan — bunday yozuv hisobotga ham, ballga ham
# ta'sir qilmasligi kerak.
_FOREIGN_LETTER_RE = re.compile(r"[ğəıöüşçâêîôûñ]")


# Model ba'zan tuzatish o'rniga izoh yozadi: «asrashi (to'g'ri: asrash)»,
# «inshootlar (kontekstga mos emas...)». Bu tuzatish emas — so'z xato emas.
_EXPLANATION_WORDS = ("ehtimol", "kontekst", "to'g'ri:", "to‘g‘ri:", "ya'ni",
                      "ya’ni", "masalan", "izoh", "taklif")


def _explanation_fix(fix):
    """Tuzatish o'rniga izoh/qavs yozilganini aniqlaydi."""
    text = str(fix or "").strip()
    if not text:
        return False
    if "(" in text or ")" in text:
        return True
    low = text.casefold()
    return any(word in low for word in _EXPLANATION_WORDS)


_LETTERS_RE = re.compile(r"[^\w]+", re.UNICODE)

# So'z oxiridan ketma-ket olinadigan qo'shimcha bo'laklari. Ikki yozilish shu
# bo'laklarni olib tashlaganda bir xil o'zakka kelsa — bu imlo xatosi emas,
# so'zning boshqa shakli.
_UZ_SUFFIX_PIECES = (
    "larimiz", "laringiz", "liklari", "liklar", "lari", "leri", "lar", "ler",
    "lik", "liq", "ning", "niki", "imiz", "ingiz", "miz", "ngiz",
    "dan", "den", "tan", "ten", "ga", "ka", "qa", "da", "de",
    "ni", "si", "li", "gi", "ki", "qi", "di", "ti", "im", "ing",
    "ng", "roq", "cha", "ish", "sh", "i", "m",
)


def _word_stems(word):
    """So'zdan qo'shimchalarni olib tashlab hosil bo'ladigan o'zaklar."""
    stems = {word}
    frontier = [word]
    for _ in range(3):
        nxt = []
        for item in frontier:
            for piece in _UZ_SUFFIX_PIECES:
                if item.endswith(piece) and len(item) - len(piece) >= 3:
                    stem = item[:-len(piece)]
                    if stem not in stems:
                        stems.add(stem)
                        nxt.append(stem)
        frontier = nxt
    return stems


def _suffix_only_change(quote, fix):
    """So'zning faqat qo'shimchasi o'zgargan bo'lsa — bu imlo xatosi emas.

    «ko'kalamzorlar» → «ko'kalamzorliklar», «asrashi» → «asrash» kabi takliflar
    so'zning boshqa shakli, xato yozilishi emas. Haqiqiy imlo xatosida o'zakning
    harflari ham o'zgaradi (Tobiiyki → Tabiiyki, Xoriy → Xorijiy).
    """
    left = _LETTERS_RE.sub("", str(quote or "").casefold())
    right = _LETTERS_RE.sub("", str(fix or "").casefold())
    if not left or not right or left == right:
        return False
    shared = {stem for stem in _word_stems(left) & _word_stems(right) if len(stem) >= 4}
    for stem in shared:
        # Bir shakl o'zakning o'zi: «asrashi» → «asrash», «davlat» → «davlatlar».
        if left == stem or right == stem:
            return True
        # Ikkala shaklda ham qo'shimcha bor, lekin yangi so'z yasovchi «lik/liq»
        # qo'shilgan: «ko'kalamzorlar» → «ko'kalamzorliklar» — bu boshqa so'z.
        tails = (left[len(stem):], right[len(stem):])
        if any("lik" in tail or "liq" in tail for tail in tails):
            return True
    return False


def _style_only_change(quote, fix):
    """Tuzatish faqat takror so'z/takroriy qo'shimchani olib tashlasa — imlo xatosi emas.

    «men o'z hayotimni» → «o'z hayotimni», «fuqarolarining hayot darajasi» →
    «fuqarolar hayot darajasi» kabi takliflar so'zning noto'g'ri yozilishi emas,
    uslubiy tahrir. Model ularni «imlo xatosi» deb sanaganda band asossiz
    pasayardi (foydalanuvchi hisobotida 4 ta «imlo» xatosining hammasi shunday).
    """
    def tokens(value):
        flat = str(value or "").translate(_APOSTROPHE_MAP).casefold()
        return re.findall(r"[\w'ʻ]+", flat)

    def same_word(left, right):
        if left == right:
            return True
        # Faqat qo'shimchasi boshqacha bo'lgan shakl (fuqarolarining → fuqarolar).
        return bool({stem for stem in _word_stems(left) & _word_stems(right)
                     if len(stem) >= 4})

    left, right = tokens(quote), tokens(fix)
    if not left or not right or left == right or len(right) > len(left):
        return False
    pos = 0
    dropped = 0
    reshaped = 0
    for word in left:
        if pos < len(right) and same_word(word, right[pos]):
            if word != right[pos]:
                reshaped += 1
            pos += 1
        else:
            dropped += 1
    # Tuzatishda yangi so'z paydo bo'lsa yoki 3 so'zdan ko'p olib tashlansa,
    # bu endi uslubiy tahrir emas.
    return pos == len(right) and (1 <= dropped <= 3 or reshaped > 0)


def _bad_correction(quote, fix, latin_text=False):
    """Tuzatish so'zni o'zgartirmasa, alifboni almashtirsa yoki begona harf qo'shsa."""
    fix_text = str(fix or "")
    quote_text = str(quote or "")
    if quote_text and _plain_cell(fix_text) == _plain_cell(quote_text):
        return True
    # «мактаб» → «maktab» — bu imlo xatosi emas, alifbo almashtirish.
    quote_cyr = bool(_CYRILLIC_RE.search(quote_text))
    fix_cyr = bool(_CYRILLIC_RE.search(fix_text))
    # Rasmiy qoida: lotin matnidagi kirill so'z — imloviy xato, uni tashlab
    # yubormaymiz.
    if latin_text and quote_cyr and not fix_cyr:
        return False
    if quote_cyr != fix_cyr:
        other = fix_text if quote_cyr else quote_text
        swapped = quote_text if quote_cyr else fix_text
        if _LATIN_RE.search(other) and not _CYRILLIC_RE.search(other):
            return True
        if _CYRILLIC_RE.search(swapped) and not _LATIN_RE.search(swapped):
            return True
    foreign = _FOREIGN_LETTER_RE.search(fix_text)
    return bool(foreign) and not _FOREIGN_LETTER_RE.search(quote_text)


# Qo'lyozmada so'z qator oxirida bo'linadi va OCR uni «standart--larga» yoki
# «standart¬larga» qilib qaytaradi. Bu imlo ham, tinish ham xatosi emas.
_BROKEN_HYPHEN_RE = re.compile(r"-{1,2}|\u00ac|\u00ad")


def _broken_word_break(quote, fix):
    """Parcha tuzatishdan faqat bo'g'in ko'chirish chiziqchasi bilan farq qilsa."""
    raw = str(quote or "")
    if not raw or not _BROKEN_HYPHEN_RE.search(raw):
        return False
    return _plain_cell(_BROKEN_HYPHEN_RE.sub("", raw)) == _plain_cell(fix)


# Qo'lyozmada so'z qator oxirida bo'linadi, OCR esa buni «so - halarda» yoki
# «nazarim ni» ko'rinishida beradi. Bunda faqat bo'sh joy/chiziqcha farq qiladi,
# tinish belgisi o'zgarmaydi — bu yozuvchining xatosi emas.
_CHECK_PUNCT_RE = re.compile(r"[.,;:!?…\"'«»()\[\]]")


def _space_break_artifact(quote, fix):
    """Parcha tuzatishdan faqat bo'sh joy/chiziqcha bilan farq qilsa."""
    left, right = str(quote or ""), str(fix or "")
    if not left or not right:
        return False
    if _CHECK_PUNCT_RE.search(left) or _CHECK_PUNCT_RE.search(right):
        return False
    flat = _flat_text(left)
    return bool(flat) and flat == _flat_text(right)


def _merged_word_artifact(quote):
    """OCR qo'shni so'zni qo'shib yuborgan: «so'z» + «Birinchi» → «saBirinchi»."""
    return bool(re.search(r"[a-z\u00e0-\u024f][A-Z]", str(quote or "")))


def _weak_correction(quote, fix):
    """«Tuzatish» matn jihatidan juda uzoq — bu imlo xatosi emas, taxmin."""
    left, right = _flat_text(quote), _flat_text(fix)
    if not left or not right:
        return False
    return difflib.SequenceMatcher(None, left, right).ratio() < 0.55


# Promptda aytilgan: paremiya uchun maqol shart emas, dalil uchun statistika
# shart emas. Model esa shu sabab bilan bandni 1 ga tushiradi — bunday
# tushirish asossiz, shuning uchun qabul qilinmaydi.
_EVIDENCE_BANDS = ("uslub", "dalillar", "mantiq", "izchillik", "paremiya", "adabiy")
_INVALID_LOWERING = {
    "paremiya": (re.compile(r"(maqol|topishmoq|paremiya)[^.;!?]*"
                            r"(yo'q|emas|keltirilmagan|ishlatilmagan)", re.IGNORECASE),
                 # «Maqol bor, lekin to'liq ifodalanmagan» — baribir asossiz tushirish.
                 re.compile(r"(maqol|topishmoq|paremiya|tasviriy\s+ifoda|ibora)[^.;!?]*"
                            r"(to'liq|aniq)[^.;!?]*(emas|ifodalanmagan|kuchsiz)",
                            re.IGNORECASE)),
    "dalillar": re.compile(r"(statistik|raqam|manba|adabiyot)[^.;!?]*"
                           r"(yetarli emas|keltirilmagan|ko'rsatilmagan|berilmagan|yo'q)",
                           re.IGNORECASE),
    "qarashlar": re.compile(r"(shaxsiy|muallif)[^.;!?]*"
                            r"(fikr|munosabat|qarash|nuqtai\s+nazar|pozitsiya)[^.;!?]*"
                            r"(aniq ajratil|ifodalanmagan|ko'rsatilmagan|emas|yo'q)",
                            re.IGNORECASE),
}


# Matnda muallifning o'z munosabati borligi (qarashlar bandi uchun).
# Qo'lyozmada ko'p uchraydigan shakllar ham kiradi: «Shaxsiy fikrimga ko'ra,
# men ... tarafdoriman», «fikrimcha», «men bu fikrga qo'shilaman».
_PERSONAL_VIEW_RE = re.compile(
    r"(mening\s+fikrimcha|menimcha|mening\s+nazarimda|mening\s+fikrim\w*|"
    r"mening\s+qarashimcha|shaxsiy\s+fikrim\w*|fikrimcha|fikrimga\s+ko'ra|"
    r"shaxsan\s+men|bu\s+fikrga\s+qo'shilaman|"
    r"men\s+shunday\s+o'ylayman|men\s+[^.;!?]{0,60}deb\s+(hisoblayman|o'ylayman)|"
    r"men\s+[^.;!?]{0,80}(tarafdoriman|qarshisiman)|"
    r"deb\s+(hisoblayman|o'ylayman)|o'z\s+fikrim)",
    re.IGNORECASE)


def _has_personal_view(text):
    """Matnda «menimcha/mening fikrimcha» kabi shaxsiy munosabat bormi."""
    value = str(text or "").translate(_APOSTROPHE_MAP).casefold()
    return bool(_PERSONAL_VIEW_RE.search(value))


_SECTION_WORDS = {
    "kirish": ("kirish", "введение", "introduction"),
    "asosiy": ("asosiy qism", "основн", "main part"),
    "xulosa": ("xulosa", "заключен", "conclusion"),
}
_MISSING_CLAIM_RE = re.compile(
    r"(qo['’ʻ]sh|yozing|kirit|kerak|zarur|yetishmaydi|kerakli|kerakli|"
    r"yo['’ʻ]q|emas|add |missing|добав|нет )", re.IGNORECASE)


def _drop_missing_section_advice(advice, sections):
    """Tuzilma aniqlangan bo'lsa, «xulosa qo'shing» degan maslahat olib tashlanadi.

    Hisobotda «🧱 Kirish ✅ · Asosiy ✅ · Xulosa ✅» turib, maslahatda «xulosa
    bo'limini qo'shing» deyilishi o'z-o'ziga zid edi (foydalanuvchi shunday
    hisobot olgan).
    """
    sections = sections or {}
    kept = []
    for item in advice or []:
        text = str(item or "")
        low = text.casefold()
        contradictory = False
        for key, names in _SECTION_WORDS.items():
            if not sections.get(key):
                continue
            if not any(name in low for name in names):
                continue
            if _MISSING_CLAIM_RE.search(low):
                contradictory = True
                break
        if not contradictory:
            kept.append(item)
    return kept


def _invalid_lowering(key, note):
    """Izohdagi tushirish sababi rasmiy qoidaga zidmi."""
    patterns = _INVALID_LOWERING.get(key)
    if not patterns:
        return False
    if hasattr(patterns, "search"):
        patterns = (patterns,)
    return any(pattern.search(str(note or "")) for pattern in patterns)


_REPEAT_CLAIM_RE = re.compile(r"(takrorlan|qaytaril)", re.IGNORECASE)


def _repeat_claim_unsupported(note, text):
    """«Takrorlanadi» degan izoh, keltirilgan parcha matnda bir marta bo'lsa."""
    note = re.sub(r"\s+", " ", str(note or ""))
    if not _REPEAT_CLAIM_RE.search(note):
        return False
    flat = _flat_text(text)
    fragments = re.findall(r"[«\"“„]([^«»\"“”„]{4,})[»\"“”]", note)
    if not fragments:
        words = re.findall(r"[\w'’ʻ]+", note)
        fragments = [" ".join(words[i:i + 4]) for i in range(len(words) - 3)]
    present = [_flat_text(fragment) for fragment in fragments
               if _flat_text(fragment) and _flat_text(fragment) in flat]
    if not present:
        return False
    return all(flat.count(needle) < 2 for needle in present)


def _clean_note_claims(note):
    """Izohdagi o'z-o'zini inkor etuvchi «tuzatish»larni olib tashlaydi.

    Model «azosi» o'rniga «azosi» yoki «intellektual» o'rniga «intellektual»
    (to'g'ri) deb yozadi — bu xato emas, shunchaki shovqin.
    """
    markers = r"o'rniga|o\u2018rniga|o\u02bbrniga|\u2192"
    pattern = re.compile(r"[«\"‘“]([^«»\"“”‘’]{2,40})[»\"”’]\s*(?:" + markers +
                         r")\s*[«\"‘“]([^«»\"“”‘’]{2,40})[»\"”’]")

    def _drop_equal(match):
        if _plain_cell(match.group(1)) == _plain_cell(match.group(2)):
            return ""
        return match.group(0)

    cleaned = pattern.sub(_drop_equal, str(note or ""))
    cleaned = re.sub(r"\(\s*to'g'ri\s*\)", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip(" ,;").strip()


# Promptdagi JSON namunasi («qisqa asos», «...») javobga izoh o'rniga ko'chirilib
# qoladi. Bunday «izoh» bandning past ballini oqlmaydi va hisobotda ko'rinmaydi.
_PLACEHOLDER_NOTES = {"qisqa asos", "asos", "izoh", "n a", "na", "yoq", "-", "…"}


def _is_placeholder_note(note):
    flat = _plain_cell(note)
    return not flat or flat in _PLACEHOLDER_NOTES


def _score_value(value):
    """AI 1,5, "1,5", "1.5/2" yoki "2 ball" qaytarishi mumkin — 0,5 qadam bilan oladi."""
    if isinstance(value, bool) or value is None:
        return 0.0
    if isinstance(value, (int, float)):
        raw = float(value)
    else:
        match = re.search(r"-?\d+(?:[.,]\d+)?", str(value))
        if not match:
            return 0.0
        try:
            raw = float(match.group(0).replace(",", "."))
        except ValueError:
            return 0.0
    raw = max(0.0, min(float(MAX_PER_BAND), raw))
    return round(raw / SCORE_STEP) * SCORE_STEP


def _map_scores(raw_scores):
    """AI qaytargan ballarni kanonik band kalitlariga bog'laydi."""
    mapped = {}
    if not isinstance(raw_scores, dict):
        return mapped
    for raw_key, value in raw_scores.items():
        key = _criterion_key(raw_key)
        if not key or key in mapped:
            continue
        # null yoki bo'sh qiymat — «baholanmagan», 0 emas.
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        mapped[key] = max(0.0, min(float(MAX_PER_BAND), _score_value(value)))
    return mapped


def missing_criteria(raw_scores):
    """AI javobida umuman baholanmagan bandlar."""
    mapped = _map_scores(raw_scores)
    return [key for key in CRITERIA_KEYS if key not in mapped]


def band_scores(raw_scores, fallback=1):
    """Har bir bandni 0..2 oralig'iga keltiradi.

    ``fallback`` — javobda umuman ko'rsatilmagan band uchun ball. Rasmiy
    qoidaga ko'ra 0 faqat ish bajarilmagan holat uchun, shuning uchun
    o'tkazib yuborilgan band 0 emas, 1 (o'rtacha) oladi.
    """
    mapped = _map_scores(raw_scores)
    return {key: mapped.get(key, fallback) for key in CRITERIA_KEYS}


def official_error_score(count):
    """Rasmiy jadval: xatolar soni → banddagi ball.

    0 xato — 2; 1–2 — 1,5; 3–4 — 1; 5–6 — 0,5; 7 va undan ko'p — 0.
    """
    try:
        value = int(count or 0)
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        return 2.0
    if value <= 2:
        return 1.5
    if value <= 4:
        return 1.0
    if value <= 6:
        return 0.5
    return 0.0


# Izohda aytilgan xatolar soni: «7 dan ortiq», «3-4 ta imlo xatosi»,
# «more than 7 errors», «более 7 ошибок» kabi iboralar.
_CLAIM_RE = re.compile(
    r"(\d+)\s*(?:[-–—]\s*(\d+))?\s*(?:dan|ta|tadan)?\s*"
    r"(?:ortiq|or more|\+|и более)?\s*(?:ta\s*)?"
    r"(?:imlo|tinish|qo[’']shimcha|so[’']z\s*qo[’']llash|xato|errors?|ошиб|орфограф|пунктуац|аффикс|лексик|словоупотреб)",
    re.IGNORECASE,
)
# Son oldidan keladigan shakl: «more than 7 errors», «более 7 ошибок».
_CLAIM_PREFIX_RE = re.compile(
    r"(?:more than|over|более|свыше)\s*(\d+)\s*"
    r"(?:ta\s*)?(?:errors?|ошиб\w*|xato\w*)",
    re.IGNORECASE,
)


def claimed_error_count(note):
    """Izohda ko'rsatilgan xatolar soni (eng kichik ishonchli qiymat).

    Model ba'zan ro'yxatda hamma xatoni ko'rsatmaydi, lekin izohida sonini
    yozadi («7 dan ortiq imlo xatosi»). Bunday holatda ball izohdagi songa
    mos bo'lishi kerak — aks holda 7+ xatoga 2 ball qo'yilib qoladi.
    """
    # Matn tekislanadi, lekin «3-4» kabi oraliq saqlanadi (_flat_text uni
    # «34» ga aylantirib yuboradi).
    text = re.sub(r"\s+", " ", str(note or "")).strip()
    if not text:
        return 0
    best = 0
    for pattern in (_CLAIM_RE, _CLAIM_PREFIX_RE):
        for match in pattern.finditer(text):
            try:
                first = int(match.group(1))
            except (TypeError, ValueError):
                continue
            best = max(best, first)
    return best


def to_scale_75(total):
    """Rasmiy jadval bo'yicha 24 ballik natijani 75 ballik shkalaga o'tkazadi.

    Jadval: 24→75, 23,5→74, … 12→51, 11,5→50, … 0,5→28, 0→0. Ya'ni
    12 ballik nuqtadan boshlab har 0,5 ball 1 shkala balliga teng.
    """
    try:
        value = float(total or 0)
    except (TypeError, ValueError):
        value = 0.0
    value = max(0.0, min(float(MAX_TOTAL), value))
    if value <= 0:
        return 0
    return int(round(51 + 2 * (value - 12)))


def baseline_scores(text):
    """AI baholay olmagan holat uchun ehtiyot bahosi.

    Rasmiy qoidada yaroqli ish 0 ball olmaydi (0 — bo'sh varaq yoki faqat
    kirish qismi uchun). Shuning uchun matn mavjud bo'lsa
    har bir bandga pastki (1) baho qo'yiladi, «qismlar» esa xatboshilar soniga
    qarab aniqlanadi. Hisobotda bu taxminiy ekani ogohlantiriladi.
    """
    paragraphs = [part for part in re.split(r"\n+", str(text or ""))
                  if word_count(part) >= 5]
    scores = {key: 1 for key in CRITERIA_KEYS}
    scores["qismlar"] = 2 if len(paragraphs) >= 3 else 1
    return scores


# Izohda qolib ketgan, lekin ro'yxatdan chiqarilgan «xato» juftliklari:
# «tahsil → ta'lim» kabi to'qib chiqarilgan tuzatishlar hisobotda xato
# ro'yxatida ko'rinmasa, izohda ham turmasligi kerak.
_NOTE_PAIR_RE = re.compile(
    r"[«\"‘“]([^«»\"“”‘’]{2,60})[»\"”’]\s*(?:→|->|o[ʻ’']rniga|o‘rniga)\s*"
    r"[«\"‘“]([^«»\"“”‘’]{2,60})[»\"”’]")


def _strip_dropped_pairs(note, dropped_quotes):
    """Izohdan ro'yxatdan chiqarilgan «xato → tuzatish» juftliklarini olib tashlaydi."""
    def replace(match):
        left = _flat_text(match.group(1))
        if left and any(left in quote for quote in dropped_quotes):
            return ""
        return match.group(0)

    cleaned = _NOTE_PAIR_RE.sub(replace, str(note or ""))
    cleaned = re.sub(r"\s+([,;:.!?])", r"\1", cleaned)
    cleaned = re.sub(r"[,;:]\s*[,;:]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(" ,;:—-")


# Taqriz modeldan keladi va bandlar jadvaliga zid gap yozishi mumkin: tuzilma
# «✅✅✅» va 2/2 bo'lsa ham «tuzilishi buzilgan, xulosa boshida» deb. Hisobot
# o'z-o'ziga zid ko'rinmasligi uchun zid gaplar olib tashlanadi.
_STRUCTURE_CLAIM_RE = re.compile(
    r"(tuzilish|tuzilma|kompozitsiya|asosiy\s+qism|kirish|xulosa|abzats|paragraf|"
    r"структур|композиц|введен|заключен|абзац|"
    r"structur|introduction|conclusion|paragraph)", re.IGNORECASE)
_LOGIC_CLAIM_RE = re.compile(
    r"(mantiq|izchillik|bog[‘'ʻ]lanish|ketma-ketlik|"
    r"логик|последовательн|связ|"
    r"logic|coheren|consisten)", re.IGNORECASE)
_SPELLING_CLAIM_RE = re.compile(
    r"(imlo|orfograf|savod|орфограф|spelling)", re.IGNORECASE)
_EVIDENCE_CLAIM_RE = re.compile(
    r"(dalil|statistik|raqam|manba|misol|adabiyot|"
    r"доказательств|статистик|источник|пример|"
    r"evidence|statistic|source|example)", re.IGNORECASE)
_NEGATIVE_CLAIM_RE = re.compile(
    r"(buzil|buzuq|noto[‘'ʻ]g[‘'ʻ]ri|tartibsiz|aralash|chalkash|jiddiy|"
    r"qayta\s+tuz|qayta\s+ko[‘'ʻ]rib|yetarli\s+emas|keltirilmagan|ko[‘'ʻ]rsatilmagan|"
    r"ifodalanmagan|yo[‘'ʻ]q\b|emas\b|kam\b|zaif|bo[‘'ʻ]lmagan|joylashgan|"
    r"нарушен|неверн|отсутств|перестав|недостаточ|"
    r"broken|wrong|missing|reorder|reversed|insufficient|lacks|weak)",
    re.IGNORECASE)

# Izohdagi «ko'plab xatolar», «7 ta xato» kabi sonli da'vo.
_ERROR_COUNT_CLAIM_RE = re.compile(
    r"(xatolar\w*[^.;]*\b(ko[‘'ʻ]?p|ko[‘'ʻ]?plab|juda)|"
    r"(ko[‘'ʻ]?p|ko[‘'ʻ]?plab)[^.;]*xato\w*|[0-9]+\s*(?:ta\s*)?xato\w*|"
    r"(xato\w*|nuqson\w*|kamchilik\w*|yetish\w*|noto[‘'ʻ]?g[‘'ʻ]?ri)"
    r"[^.;]{0,80}(ko[‘'ʻ]?p|ko[‘'ʻ]?plab|juda)|"
    r"ошиб\w*[^.;]*(много|более|множество)|[0-9]+\s*ошиб\w*|"
    r"many\s+errors|[0-9]+\s*errors?)", re.IGNORECASE)

_REVIEW_FALLBACK = {
    "uz": ("Umuman olganda, ish {total}/{max} ball to‘pladi. Kuchli bandlar: {best}. "
           "Past baho olgan bandlar: {worst}. {advice}"),
    "ru": ("В целом работа набрала {total}/{max} баллов. Сильные критерии: {best}. "
           "Слабые критерии: {worst}. {advice}"),
    "en": ("Overall the work scored {total}/{max}. Strong criteria: {best}. "
           "Weakest criteria: {worst}. {advice}"),
    "tr": ("Genel olarak çalışma {total}/{max} puan aldı. Güçlü ölçütler: {best}. "
           "Zayıf ölçütler: {worst}. {advice}"),
    "de": ("Insgesamt erreichte die Arbeit {total}/{max} Punkte. Starke Kriterien: {best}. "
           "Schwache Kriterien: {worst}. {advice}"),
    "fr": ("Au total, le travail a obtenu {total}/{max}. Critères forts : {best}. "
           "Critères faibles : {worst}. {advice}"),
}


def _fallback_review(scores, total, lang, advice=None):
    """Ballar jadvalidan tuzilgan, hech qachon zid bo'lmagan taqriz."""
    info = labels(lang)
    names = info["crit"]
    ordered = sorted(scores.items(), key=lambda pair: (-float(pair[1] or 0), pair[0]))
    best = ", ".join(names.get(key, key) for key, value in ordered[:2]
                     if float(value or 0) >= MAX_PER_BAND) or "—"
    weak_pairs = [(key, value) for key, value in ordered if float(value or 0) < MAX_PER_BAND]
    weak_pairs.sort(key=lambda pair: (float(pair[1] or 0), pair[0]))
    worst = ", ".join(f"{names.get(key, key)} ({_fmt(value)}/2)"
                      for key, value in weak_pairs[:2]) or "—"
    tip = (advice or [""])[0]
    template = _REVIEW_FALLBACK.get(str(lang or "en").lower(), _REVIEW_FALLBACK["en"])
    return template.format(total=_fmt(total), max=MAX_TOTAL, best=best, worst=worst,
                           advice=tip).strip()


def _consistent_review(review, scores, sections, errors, total, lang, advice=None):
    """Taqrizni bandlar jadvaliga moslashtiradi: zid gaplar olib tashlanadi."""
    text = re.sub(r"\s+", " ", str(review or "")).strip()
    if not text:
        return _fallback_review(scores, total, lang, advice)
    complete_structure = (all(bool((sections or {}).get(key)) for key in ("kirish", "asosiy", "xulosa"))
                          and float((scores or {}).get("qismlar") or 0) >= MAX_PER_BAND)
    logic_ok = (float((scores or {}).get("mantiq") or 0) >= MAX_PER_BAND
                and float((scores or {}).get("izchillik") or 0) >= MAX_PER_BAND)
    spelling_ok = float((scores or {}).get("imlo") or 0) >= MAX_PER_BAND
    evidence_ok = float((scores or {}).get("dalillar") or 0) >= MAX_PER_BAND
    view_ok = float((scores or {}).get("qarashlar") or 0) >= MAX_PER_BAND
    no_errors = not (errors or [])

    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        chunk = sentence.strip()
        if not chunk:
            continue
        negative = bool(_NEGATIVE_CLAIM_RE.search(chunk))
        if negative and complete_structure and _STRUCTURE_CLAIM_RE.search(chunk):
            continue
        if negative and logic_ok and _LOGIC_CLAIM_RE.search(chunk):
            continue
        if negative and spelling_ok and _SPELLING_CLAIM_RE.search(chunk):
            continue
        if negative and evidence_ok and _EVIDENCE_CLAIM_RE.search(chunk):
            continue
        if negative and view_ok and re.search(r"(shaxsiy|muallif|автор|личн)", chunk, re.IGNORECASE) \
                and re.search(r"(fikr|qarash|munosabat|мнени|позици|opinion|view)", chunk, re.IGNORECASE):
            continue
        if no_errors and re.search(r"(xatolar|xato\s+ko[‘'ʻ]p|ошиб|errors?)", chunk, re.IGNORECASE) \
                and negative:
            continue
        kept.append(chunk)
    joined = " ".join(kept).strip()
    if len(joined) < 40:
        return _fallback_review(scores, total, lang, advice)
    return joined[:700]


def normalize_report(data, text, lang="uz", topic="", from_image=False):
    """AI javobini rasmiy qoidalar bilan tekshirilgan hisobotga aylantiradi.

    ``from_image`` — matn rasm (qo'lyozma) dan o'qilgani. Bunday matn to'liq
    o'qilmagan bo'lishi mumkin, shuning uchun hajm bo'yicha «2 ball» qoidasi
    o'rniga foydalanuvchiga qayta yuborish taklif qilinadi.
    """
    missing = missing_criteria(data.get("scores"))
    scores = band_scores(data.get("scores"))
    notes = {}
    raw_notes = data.get("notes") if isinstance(data.get("notes"), dict) else {}
    mapped_notes = {}
    for raw_key, raw_note in raw_notes.items():
        key = _criterion_key(raw_key)
        if key and key not in mapped_notes:
            mapped_notes[key] = raw_note
    for key in CRITERIA_KEYS:
        note = str(mapped_notes.get(key) or "").strip()
        cleaned = _clean_note_claims(re.sub(r"\s+", " ", note))[:200]
        notes[key] = "" if _is_placeholder_note(cleaned) else cleaned

    script = detect_script(text)
    latin_text = script == "latin"
    errors = []
    # Xato turi faqat tekshiruvdan o'tgan yozuvlardan yig'iladi: to'qib
    # chiqarilgan yoki OCR shovqinidan kelib chiqqan «xato» bandni 0 da ushlab
    # turmasligi kerak.
    counted = {}
    seen = set()
    # Ro'yxatdan chiqarilgan «xato» parchalari: izohlarda ularga havola
    # qolmasligi kerak.
    dropped = set()
    for item in (data.get("errors") or [])[:MAX_ERRORS]:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("quote") or "").strip()[:160]
        fix = str(item.get("fix") or "").strip()[:160]
        if not quote and not fix:
            continue
        if (_is_fake_error(quote, fix)
                or _apostrophe_only_change(quote, fix)
                or _style_only_change(quote, fix)
                or _bad_correction(quote, fix, latin_text=latin_text)
                or _broken_word_break(quote, fix)):
            dropped.add(_flat_text(quote))
            continue
        # Matnda bo'lmagan parcha — OCR xatosi yoki to'qib chiqarilgan so'z.
        if quote and not _quote_in_text(quote, text):
            dropped.add(_flat_text(quote))
            continue
        kind = _flat_text(item.get("type") or "imlo")[:24] or "imlo"
        kind = _TYPE_ALIASES.get(kind, kind)
        # Tuzatish o'rniga izoh yozilgan yoki faqat so'z oxiri o'zgargan bo'lsa,
        # bu haqiqiy imlo xatosi emas — ro'yxatga ham, ballga ham kirmaydi.
        if _explanation_fix(fix) or (kind == "imlo" and _suffix_only_change(quote, fix)):
            dropped.add(_flat_text(quote))
            continue
        if from_image and (_space_break_artifact(quote, fix)
                           or _merged_word_artifact(quote)):
            dropped.add(_flat_text(quote))
            continue
        # «emish» → «e'tibor qilgan» kabi uzoq o'zgartirish imlo xatosi emas:
        # imlo tuzatishi harf jihatidan yaqin bo'ladi.
        if (from_image and kind in ("imlo", "tinish")
                and not (latin_text and _CYRILLIC_RE.search(quote)
                         and not _CYRILLIC_RE.search(fix))
                and _weak_correction(quote, fix)):
            dropped.add(_flat_text(quote))
            continue
        # Rasmiy qoida: bir xil xato bir necha o'rinda takrorlansa — bitta xato.
        quote_key = _flat_text(quote)
        if quote_key and quote_key in seen:
            continue
        if quote_key:
            seen.add(quote_key)
        errors.append({
            "quote": quote,
            "fix": fix,
            "type": kind,
            "rule": str(item.get("rule") or "").strip()[:180],
        })
        counted[kind] = counted.get(kind, 0) + 1

    # Izohlarda ro'yxatdan chiqarilgan «xato» ga havola qolmasin: hisobot
    # «1 xato» deb turganda izohda «tahsil → ta'lim» kabi parchalar turishi
    # o'quvchi uchun o'z-o'ziga zid.
    dropped.discard("")
    for key in ("imlo", "tinish", "qoshimchalar", "soz"):
        if notes.get(key) and dropped:
            cleaned = _strip_dropped_pairs(notes[key], dropped)
            if not re.search(r"[\w]{2,}", cleaned):
                cleaned = ""
            notes[key] = cleaned

    words = word_count(text)
    raw_sections = data.get("sections") if isinstance(data.get("sections"), dict) else {}
    detected, para_count = detect_sections(text, loose=from_image)
    # Tuzilma matndan aniqlanadi; AI faqat qo'shimcha tasdiq bera oladi.
    sections = {key: bool(detected.get(key)) or raw_sections.get(key) is True
                for key in ("kirish", "asosiy", "xulosa")}
    # «Faqat kirish yozilgan» degan 0-ball qoidasi AI xulosasiga tayanadi:
    # xatboshilar soni bu yerda dalil emas.
    # «Reja yo'q» / «epigraf yo'q» — rasmiy talabda kamchilik emas, izohdan olib
    # tashlanadi (model buni baribir qismlar izohiga qo'shib qo'yardi).
    for key, note in list(notes.items()):
        cleaned = re.sub(r"[^.;!?]*\b(reja|epigraf)\b[^.;!?]*(yo'q|emas|yozilmagan)[^.;!?]*[.;!?]?",
                         " ", note, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
        if cleaned != note:
            notes[key] = cleaned
    flags = []
    total = sum(scores.values())
    estimated = data.get("estimated") is True

    # 0 ball: varaq bo'sh yoki faqat kirish yozilgan. Alifbo (lotin/kirill)
    # tanlovi kamchilik emas — imlo shu alifbo qoidalari bo'yicha baholanadi.
    if words == 0:
        flags.append("blank")
    elif script == "cyrillic" and cyrillic_ratio(text) >= FULL_CYRILLIC_RATIO:
        # Rasmiy qoida: to'liq kirill alifbosidagi ish tekshirilmaydi — 0 ball.
        flags.append("cyrillic")
    elif raw_sections.get("kirish") is True and not (
            raw_sections.get("asosiy") is True or raw_sections.get("xulosa") is True):
        flags.append("notask")
    # 2 ball: mavzu va ko'chirma. So'zlar soni baholanmaydi — ball faqat
    # 12 mezon bo'yicha qo'yiladi (qo'lyozmada so'z sanash ishonchsiz o'lchov).
    elif topic and data.get("topic_match") is False:
        flags.append("offtopic")
    elif data.get("plagiarism_suspected") is True:
        # Qo'lyozma surati hech qanday manba bilan solishtirilmaydi: model bu
        # ayblovni faqat matn tushunarsiz bo'lgani uchun aytadi. Shunda yaxshi
        # esse «ko'chirilgan» bo'lib 2 ball olardi va bandlar bahosi yo'qolardi
        # (logda: 554 so'z, barcha band 0, «ko'chirilgan» — 2/24).
        if from_image:
            print("[check] suratdagi ishga «ko'chirilgan» qoidasi qo'llanmadi",
                  flush=True)
        else:
            flags.append("copied")

    if flags and flags[0] in ("blank", "notask", "cyrillic"):
        total = 0
    elif flags:
        total = 2
    blocking = [flag for flag in flags if flag in RULE_FLAGS]
    # «Qismlar» matnda uch qism haqiqatan bo'lsa 2 oladi — buning uchun
    # AI'ning «bo'limlar yo'q» degan xulosasi asos bo'lmaydi. So'zlar soni
    # qo'lyozmada ishonchsiz o'lchov, shuning uchun unga bog'lanmaydi.
    if not blocking and sum(scores.values()) > 0:
        if all(sections.values()) and scores["qismlar"] < 2:
            scores["qismlar"] = 2
            notes["qismlar"] = ""
        # «Shaxsiy fikr aniq ajratilmagan» degan izoh matnda «Mening
        # fikrimcha» bo'lsa asossiz: ikkala qarash ham, o'z munosabati ham bor.
        if (scores["qarashlar"] < 2 and _has_personal_view(text)
                and _invalid_lowering("qarashlar", notes["qarashlar"])):
            scores["qarashlar"] = 2
            notes["qarashlar"] = ""
        # Izohsiz qo'yilgan 0 ham asossiz: nima uchun bajarilmagan deb
        # hisoblangani ko'rsatilmagan bo'lsa, band 0 da qolmaydi.
        if scores["qarashlar"] == 0 and not notes["qarashlar"].strip():
            scores["qarashlar"] = 2 if _has_personal_view(text) else 1
            notes["qarashlar"] = ""
        # Rasmiy ta'rifga zid tushirish («maqol yo'q», «manba yo'q») va
        # matnda bir marta uchraydigan «takror» ayblovi qabul qilinmaydi.
        for key in _EVIDENCE_BANDS:
            if scores[key] >= 2:
                continue
            # Izohsiz qo'yilgan 0 ham asossiz: band nima uchun bajarilmagan
            # deb hisoblangani ko'rsatilmagan bo'lsa, 0 qoldirilmaydi.
            if (_invalid_lowering(key, notes[key])
                    or _repeat_claim_unsupported(notes[key], text)
                    or (not notes[key].strip() and scores[key] == 0)):
                scores[key] = 2
                notes[key] = ""
        total = sum(scores.values())
    # Rasmiy mezon: imlo, tinish, qo'shimcha va so'z qo'llash bandlari xatolar
    # SONI bo'yicha baholanadi, modelning taxminiy bahosi bilan emas. Bu blok
    # model «errors» maydonini umuman yubormaganda ham ishlaydi: aks holda
    # ro'yxatsiz 0/2 qolib, hisobot «xato yo'q» deb turar va o'z-o'ziga zid
    # bo'lardi.
    if (not blocking and isinstance(data.get("errors"), list)
            and sum(scores.values()) > 0):
        # Imlo va tinish to'liq rasmiy jadval bo'yicha. Ro'yxatga tushmagan,
        # lekin izohda aytilgan xatolar ham hisobga olinadi: «7 dan ortiq
        # xato» deb yozilgan bandga 2 ball qo'yilib qolmasin.
        effective = {}
        for key in ("imlo", "tinish", "qoshimchalar", "soz"):
            effective[key] = max(counted.get(key, 0), claimed_error_count(notes[key]))
        for key in ("imlo", "tinish"):
            scores[key] = official_error_score(effective[key])
        # Qo'shimcha va so'z qo'llashda modelning past bahosi saqlanadi:
        # uslubiy tanlov har doim ham «xato» ro'yxatiga tushmaydi.
        for key in ("qoshimchalar", "soz"):
            scores[key] = min(float(scores[key]), official_error_score(effective[key]))
        total = sum(scores.values())
    # Ba'zi bandlar AI javobida umuman yo'q bo'lsa, ular 1 ball bilan
    # to'ldirildi — bu taxminiy, foydalanuvchi buni bilishi kerak.
    if missing and not flags:
        estimated = True
    if estimated:
        # Taxminiy ballar hisobotda alohida ogohlantirish bilan ko'rsatiladi.
        flags.append("estimated")
    # Oddiy holatda jami ball — 12 bandning aniq yig'indisi (yarim ballar bilan).
    # Faqat rasmiy «0/2 ball» qoidalari qo'llanilganda jami qoida bo'yicha qoladi.
    if not any(flag in RULE_FLAGS for flag in flags):
        total = round(sum(scores.values()) * 2) / 2

    # Bandga to'liq ball qo'yilgan bo'lsa, izohda «xatolar ko'p» degan gap
    # qolmasin: aks holda hisobot o'z-o'ziga zid ko'rinadi (2/2, lekin «ko'plab
    # imlo xatolari»). Faqat son/«ko'p» da'vosi bo'lgan izohlar tozalanadi.
    for key in ("imlo", "tinish", "qoshimchalar", "soz"):
        note = notes.get(key) or ""
        if float(scores.get(key) or 0) >= MAX_PER_BAND and note and _ERROR_COUNT_CLAIM_RE.search(note):
            notes[key] = ""

    # Kuchli tomon va maslahat har qanday modelda ham bo'sh qolmasin: model
    # yozmasa, bandlarning o'zidan xolis xulosa tuziladi.
    strengths = _clean_list(data.get("strengths"), 3) or _derived_strengths(scores, lang)
    advice = _clean_list(data.get("advice"), 3) or _derived_advice(scores, lang)
    # Model ingliz tilida yozib yuborsa, o'rniga bandlardan tuzilgan ona
    # tilidagi qatorlar qo'yiladi — hisobot bir tilda bo'lsin.
    if str(lang) != "en":
        if _looks_english(strengths):
            strengths = _derived_strengths(scores, lang) or strengths
        if _looks_english(advice):
            advice = _derived_advice(scores, lang) or advice
    # Model ba'zan maslahat o'rniga kuchli tomonni takrorlaydi (yoki aksi).
    # Bir xil gaplar ikki bo'limda turmasin — takrorlari olib tashlanadi.
    if strengths and advice:
        seen_strengths = {_flat_text(item) for item in strengths}
        unique_advice = [item for item in advice
                         if _flat_text(item) not in seen_strengths]
        advice = unique_advice or _derived_advice(scores, lang) or advice
    # Tuzilma matnda bor bo'lsa, «bo'lim qo'shing» degan zid maslahat qolmasin.
    if advice:
        trimmed = _drop_missing_section_advice(advice, sections)
        advice = trimmed if trimmed else (_derived_advice(scores, lang) or [])
    # Taqriz modeldan keladi va bandlar jadvaliga zid bo'lishi mumkin
    # («tuzilma 2/2», lekin «tuzilishi buzilgan»). Hisobot o'z-o'ziga zid
    # ko'rinmasligi uchun taqriz jadval bilan moslashtiriladi.
    raw_review = data.get("review") or data.get("summary") or ""
    # Taqriz o'rniga essening o'zidan ko'chirilgan parcha kelishi mumkin —
    # bunday matn taqriz emas, shuning uchun jadvaldan tuzilgan xulosa olinadi.
    if _is_copied_review(raw_review, text):
        raw_review = ""
    if str(lang) != "en" and _looks_english([raw_review]):
        # Inglizcha taqriz ham jadvalga mos, ona tilidagi xulosa bilan
        # almashtiriladi.
        raw_review = ""
    review = _consistent_review(
        raw_review, scores, sections, errors, total, lang, advice)

    return {
        "scores": scores,
        "notes": notes,
        "script": script,
        "total": total,
        "max_total": MAX_TOTAL,
        "scale_75": to_scale_75(total),
        "sections": sections,
        "missing_criteria": missing,
        "estimated": estimated,
        "plan_written": data.get("has_plan") is True,
        "epigraph_written": data.get("has_epigraph") is True,
        "flags": flags,
        "word_count": words,
        "min_words": MIN_WORDS,
        "errors": errors,
        "strengths": strengths,
        "advice": advice,
        "review": review[:700],
        "topic": str(topic or "").strip()[:300],
        "language": str(data.get("language") or lang)[:16],
    }


def build_prompt(text, topic="", lang="uz", retry=False, from_image=False):
    """Rasmiy mezon asosidagi tekshirish topshirig'i."""
    bands = BAND_GUIDE
    retry_block = (
        "QAYTA BAHOLASH: oldingi javobda barcha bandlarga 0 qo'yilgan, bu rasmiy "
        "qoidaga zid. Matnni qayta o'qib, har bir bandga 0, 0,5, 1, 1,5 yoki 2 dan "
        "mos qiymat qo'ying.\n\n" if retry else ""
    )
    topic_block = (f"ESSE MAVZUSI / TOPSHIRIQ:\n\"\"\"\n{topic}\n\"\"\"\n\n"
                   if topic else
                   "ESSE MAVZUSI: berilmagan — mavzuga moslikni matnning o'zidan baholang.\n\n")
    script = detect_script(text)
    ocr_block = (
        "MATN QO'LYOZMADAN O'QILGAN (OCR): qator oxiridagi bo'g'in ko'chirish "
        "chiziqchalari, harf uzilishlari va ʼ/’/ʻ ko'rinishidagi apostrof "
        "belgilari imlo xatosi emas. Faqat yozuvchining haqiqiy imlo "
        "xatolarini ko'rsating.\n\n" if from_image else ""
    )
    if script == "cyrillic" and cyrillic_ratio(text) >= FULL_CYRILLIC_RATIO:
        script_block = (
            "ALIFBO: esse to'liq kirill alifbosida yozilgan. Rasmiy qoidaga ko'ra "
            "bunday ish tekshirilmaydi va 0 ball bilan baholanadi. Baribir 12 bandni "
            "to'ldiring, lekin buni hisobotda aks ettiring.\n\n"
        )
    elif script == "cyrillic":
        script_block = (
            "ALIFBO: matnda kirill harflari aralashgan. Lotin matni ichida kirill "
            "alifbosida yozilgan so'z yoki harf rasmiy qoidaga ko'ra imloviy xato "
            "hisoblanadi.\n\n"
        )
    else:
        script_block = (
            "ALIFBO: esse lotin yozuvidagi o'zbek alifbosida yozilgan. Imlo va "
            "tinish belgilarini shu alifbo qoidalari bo'yicha baholang. Lotin matni "
            "ichida kirill harfi yoki kirill so'zi uchrasa — imloviy xato.\n\n"
        )
    detected, para_count = detect_sections(text, loose=from_image)
    structure_block = (
        "MATN TUZILISHI (avtomatik aniqlandi — shu ma'lumotga tayaning):\n"
        f"- xatboshilar soni: {para_count}\n"
        f"- kirish: {'bor' if detected['kirish'] else 'yoq'}\n"
        f"- asosiy qism: {'bor' if detected['asosiy'] else 'yoq'}\n"
        f"- xulosa: {'bor' if detected['xulosa'] else 'yoq'}\n\n"
    )
    return (
        "Siz O'zbekiston Bilim va malakalarni baholash agentligining ona tili va "
        "adabiyot fanidan yozma ish (esse) bo'yicha ekspertisiz. Quyidagi esseni "
        "rasmiy mezon bo'yicha tekshiring.\n\n"
        "ISH TARTIBI: avval butun matnni boshidan oxirigacha o'qib chiqing — "
        "har bir xatboshini, kirish va xulosani alohida belgilang; shundan keyingina "
        "12 ta bandni birma-bir baholang.\n\n"
        f"{structure_block}"
        "RASMIY MEZON — 12 ta band, HAR BIRIGA FAQAT 0, 0,5, 1, 1,5 yoki 2 ball:\n"
        f"{bands}\n\n"
        "Ball qo'yish tartibi (yarim ball ham mumkin):\n"
        "- 2 — talab to'liq bajarilgan;\n"
        "- 1,5 — deyarli bajarilgan, kichik kamchilik;\n"
        "- 1 — qisman bajarilgan;\n"
        "- 0,5 — juda kam bajarilgan;\n"
        "- 0 — bajarilmagan.\n\n"
        "Muhim: quyidagi JSON sxemasidagi 0 lar — shunchaki namuna, ularni nusxa "
        "ko'chirmang. Har bir bandni matnga qarab baholang. Matn mavjud bo'lsa, "
        "barcha bandlarga birdan 0 qo'yish mumkin emas: bunday javob yaroqsiz. "
        "12 ta banddan kamida bittasi 0 dan katta bo'lishi shart.\n\n"
        "12 ta bandning HAMMASI baholanadi: \"scores\" obyektida yuqoridagi 12 ta "
        "kalitning barchasi (uslub, qarashlar, dalillar, qismlar, mantiq, izchillik, "
        "imlo, tinish, qoshimchalar, soz, paremiya, adabiy) bo'lishi shart. "
        "Bittasini ham tashlab ketmang va kalit nomlarini o'zgartirmang; "
        "\"notes\" da ham shu 12 band uchun izoh yozing.\n\n"
        "Adolatli baholang: ball bandning rasmiy ta'rifiga qarab qo'yiladi. "
        "Imlo, tinish, qo'shimcha va so'z qo'llash bandlarida ball faqat xatolar "
        "sonidan kelib chiqadi: 0 xato — 2; 1-2 — 1,5; 3-4 — 1; 5-6 — 0,5; "
        "7 va undan ko'p — 0. Shu sababli har bir haqiqiy xatoni ro'yxatda "
        "ko'rsating; xato bo'lmasa 2 qo'ying. Izohda xatolar sonini yozsangiz, "
        "ro'yxatdagi xatolar soni ham shu songa mos bo'lsin.\n\n"
        "BALLARNI OSHIRIB YUBORMANG: 2 faqat rasmiy ta'rifga to'liq mos bo'lsa "
        "qo'yiladi. 1,5 yoki 1 qo'ysangiz, izohda matndan aniq parcha yoki xato "
        "sonini ko'rsating. Tuzilma yuqorida berilgan; unga zid "
        "xulosa yozmang (masalan «kirish yo'q», «reja yo'q»).\n\n"
        f"{retry_block}"
        f"{ocr_block}"
        f"{script_block}"
        "IMLO TEKSHIRUVI: imlo bandini to'liq ko'rib chiqing — matndagi har bir "
        "so'zning yozilishini tekshiring: harf almashinuvi, tushib qolgan yoki "
        "ortiqcha harf, qo'shimchaning noto'g'ri yozilishi, so'zning qo'shilib "
        "ketishi yoki ajralib ketishi. Har bir topilgan xatoni alohida yozing "
        "(bir xil xato bir necha joyda bo'lsa — bitta). Faqat haqiqiy xatoni "
        "ko'rsating: to'g'ri yozilgan so'zni «xato» deb yozmang. Imlo bandida "
        "faqat harf darajasidagi xato (harf almashinuvi, tushib qolgan yoki "
        "ortiqcha harf) yoziladi; so'zning boshqa shakli (-lar, -lik, -ning) yoki "
        "uslubiy tanlov imlo xatosi emas. Tuzatish maydoniga izoh emas, faqat "
        "to'g'ri yozilgan so'zni yozing.\n\n"
        "Qat'iy qoidalar: matnda yo'q xatoni o'ylab topmang; bir xil xato bir necha "
        f"joyda takrorlansa — bitta xato; quote — matndagi aniq parcha; eng ko'pi "
        f"bilan {MAX_ERRORS} ta aniq xato ko'rsatiladi. Ustidan chizilgan so'z "
        "yoki gap o'chirilgan hisoblanadi: uni xato sifatida ko'rsatmang va shu "
        "sabab bilan ballni tushirmang.\n\n"
        "Rasmiy talablar (buzilishi ballni tushiradi):\n"
        "- esse lotin yozuviga asoslangan o'zbek alifbosida yoziladi; to'liq "
        "kirill alifbosidagi ish tekshirilmaydi — 0 ball; lotin matni ichidagi "
        "kirill so'zlari imloviy xato;\n"
        "- uslub publitsistik (argumentli, munozarali) bo'ladi;\n"
        "- kirish, asosiy qism va xulosa bo'ladi;\n"
        "- reja va epigraf yozilmaydi — matnda bo'lsa, has_plan/has_epigraph ni true "
        "qiling va bu kamchilikni «qismlar» bandida hisobga oling.\n"
        "- matnda reja yoki epigraf YO'Q bo'lsa, bu kamchilik emas: buning uchun "
        "ballni tushirmang va izohda «reja yo'q» deb yozmang.\n\n"
        "Ba'zi bandlarni baholashda ko'p uchraydigan xato:\n"
        "- dalillar: matnda misol, fakt, raqam yoki hayotiy holat keltirilgan bo'lsa — 2; "
        "adabiyot/manba ko'rsatilishi shart emas.\n"
        "- paremiya: maqol yoki topishmoq bo'lishi shart emas; vaziyatga mos atama, "
        "ilmiy-ommabop ibora yoki tasviriy ifoda bo'lsa — 2.\n"
        "- adabiy: sheva, vulgarizm va varvarizm bo'lmasa — 2.\n"
        "- uslub: esse (fikr bildirish, munozara) ohangida yozilgan bo'lsa — 2; "
        "ilmiy maqola darajasidagi isbot talab qilinmaydi.\n"
        "- qarashlar: muqobil fikr va o'z munosabati (masalan «mening fikrimcha») "
        "bo'lsa — 2.\n\n"
        "Istisno qoidalar (o'zingiz qo'llamang, faqat hisobga oling): mavzuga mos "
        "emas — 2 ball, ko'chirilgan — 2 ball; faqat kirish "
        "yozilgan — 0 ball; to'liq kirill alifbosida — 0 ball.\n\n"
        f"{topic_block}"
        "Javob faqat shu JSON sxemasida bo'lsin (boshqa matn yozmang):\n"
        "{\n"
        '  "scores": {"uslub": 0, "qarashlar": 0, "dalillar": 0, "qismlar": 0, '
        '"mantiq": 0, "izchillik": 0, "imlo": 0, "tinish": 0, "qoshimchalar": 0, '
        '"soz": 0, "paremiya": 0, "adabiy": 0},\n'
        '  "notes": {"uslub": "qisqa asos", "qarashlar": "...", "dalillar": "...", '
        '"qismlar": "...", "mantiq": "...", "izchillik": "...", "imlo": "...", '
        '"tinish": "...", "qoshimchalar": "...", "soz": "...", "paremiya": "...", '
        '"adabiy": "..."},\n'
        '  "sections": {"kirish": true, "asosiy": true, "xulosa": true},\n'
        '  "has_plan": false, "has_epigraph": false,\n'
        '  "topic_match": true,\n'
        '  "plagiarism_suspected": false,\n'
        '  "errors": [{"quote": "matndan parcha", "fix": "to\'g\'ri varianti", '
        '"type": "imlo|tinish|soz|qoshimcha|uslub", "rule": "qisqa qoida"}],\n'
        '  "strengths": ["..."],\n'
        '  "advice": ["..."],\n'
        '  "review": "3-5 jumlalik taqriz: umumiy xulosa va eng muhim tavsiya"\n'
        "}\n\n"
        f'ESSE MATNI:\n"""\n{text}\n"""'
    )


ANALYSIS_SYSTEM = (
    "Siz ona tili va adabiyot fanidan yozma ishni baholovchi ekspertsiz. "
    "Faqat JSON obyekt qaytarasiz, ballarni 0, 0.5, 1, 1.5 yoki 2 dan boshqa "
    "qiymatda bermaysiz. Izoh, kuchli tomon, maslahat va taqriz faqat esse "
    "tilida yoziladi (o'zbekcha esse — o'zbekcha, ruscha esse — ruscha); "
    "ingliz tilida yozmang."
)


async def _request_report(body, topic, lang, retry=False, from_image=False,
                          skip_current=False):
    """AI'dan JSON hisobot so'raydi; xato bo'lsa None.

    Javob uzilib qolishi yoki provayder almashishi mumkin, shuning uchun bitta
    muvaffaqiyatsiz urinishdan keyin hisobot yana bir marta so'raladi.
    """
    import ai_api
    system = ANALYSIS_SYSTEM
    prompt = build_prompt(body, topic, lang, retry, from_image=from_image)
    raw = ""
    for attempt in range(2):
        try:
            async with _gate("analyze", ANALYZE_CONCURRENCY):
                # Har bir urinishda temperatura 0: bir xil matn har xil
                # baholanmasligi kerak. Ilgari 0,2/0,35 edi va bir xil ish
                # 50 dan 65 gacha chiqardi.
                raw = await ai_api._chat_complete(
                    prompt, system=system, max_tokens=4000 if attempt else 3000,
                    temperature=0.0,
                    frequency_penalty=0.2, presence_penalty=0.0,
                    skip_current=skip_current)
        except Exception as exc:
            print(f"[check] tahlil xatosi: {type(exc).__name__}: {exc}", flush=True)
            continue
        data = _parse_json_object(raw)
        if data:
            if not _scores_sum(data):
                # Sababni keyingi safar darhol ko'rish uchun: model nima
                # qaytargan (namuna JSON, bo'sh ballar va h.k.).
                print(f"[check] nol ball ({len(str(raw))} belgi): "
                      f"{str(raw)[:180]}", flush=True)
            return data
        print(f"[check] JSON o'qilmadi (urinish {attempt + 1}, {len(str(raw))} belgi): "
              f"{str(raw)[:200]}", flush=True)
        if attempt == 0 and not str(raw).strip():
            # Provayder butunlay bo'sh javob qaytardi: ikkinchi to'liq so'rov ham
            # behuda ketadi, kvotani tejash uchun qisqa so'rovga o'tamiz.
            print("[check] bo'sh javob — qisqa baholashga o'tildi", flush=True)
            break
        if attempt == 0:
            # Provayder xatosini keyingi urinishda o'tkazib yubormaslik uchun
            # qaysi sabab qaytgani logda ko'rinsin.
            last = getattr(ai_api, "LAST_ERROR", None)
            if last:
                print(f"[check] AI sababi: {last}", flush=True)

    # Zaif model to'liq hisobotni (izohlar, xatolar, taqriz) yozib tugata
    # olmaydi va javob yarmida uziladi. Ballar esa qisqa javobda ham yetib
    # keladi, shuning uchun faqat baholarni so'rab ko'ramiz.
    return await _request_compact(body, topic, system, skip_current=skip_current)


async def _request_compact(body, topic, system=None, skip_current=False):
    """Faqat 12 band ballini so'raydigan QISQA so'rov.

    Uzun topshiriq (12 band izohi, xatolar, taqriz) bepul tarifdagi daqiqalik
    token limitiga urilib 429 beradi. Qisqa so'rov esa o'tib, ballar qaytadi —
    shuning uchun u «nol ball» va uzilgan javob holatida ham ishlatiladi.
    """
    import ai_api
    system = system or ANALYSIS_SYSTEM
    compact = (
        "Faqat JSON qaytaring, izoh va boshqa matn yozmang."
        " Ballarni 0, 0.5, 1, 1.5 yoki 2 qilib bering; 12 ta bandning hammasini yozing.\n"
        "Sxemadagi 0 lar — faqat namuna, ularni nusxa ko'chirmang. Matn mavjud "
        "bo'lsa barcha bandlarga birdan 0 qo'yish mumkin emas: har bir bandni "
        "matnga qarab baholang.\n"
        '{"scores": {"uslub": 0, "qarashlar": 0, "dalillar": 0, "qismlar": 0, '
        '"mantiq": 0, "izchillik": 0, "imlo": 0, "tinish": 0, "qoshimchalar": 0, '
        '"soz": 0, "paremiya": 0, "adabiy": 0}, '
        '"sections": {"kirish": true, "asosiy": true, "xulosa": true}, '
        '"topic_match": true, "plagiarism_suspected": false, '
        '"has_plan": false, "has_epigraph": false}\n\n'
        # Butun matn yuboriladi: ilgari 8000 belgi bilan cheklanardi va uzun
        # essening xulosasi (oxiri) kesilib, «qismlar», «izchillik» va xato
        # ro'yxati noto'g'ri chiqardi.
        f"Mavzu: {topic or 'ko\'rsatilmagan'}\nESSE MATNI:\n" + str(body or "")[:MAX_CHARS]
    )
    # Model sxemadagi nollarni nusxa ko'chirib, yaroqli essega «hammasi 0»
    # javobini bergan holatlar bo'ldi: bunday javob hisobotga o'tmaydi (ball
    # 0/24 bo'lib ko'rinardi), shuning uchun bir marta aniqroq ko'rsatma bilan
    # qayta so'raladi. Ikkinchi urinish ham 0 bo'lsa — halol «baholab bo'lmadi».
    for attempt in range(2):
        prompt = compact
        if attempt:
            prompt += ("\n\nEslatma: avvalgi javobda barcha bandlar 0 bo'ldi — bu "
                       "noto'g'ri. Matn mavjud va o'qilgan: har bir bandga haqiqiy "
                       "ball qo'ying (imlo/tinish/qo'shimcha/so'z bandlarida xato "
                       "bo'lmasa — 2).")
        try:
            async with _gate("analyze", ANALYZE_CONCURRENCY):
                raw = await ai_api._chat_complete(prompt, system=system,
                                                  max_tokens=700,
                                                  temperature=0.1 + 0.1 * attempt,
                                                  skip_current=skip_current)
            data = _parse_json_object(raw)
            if data and _scores_sum(data):
                print("[check] qisqa (faqat ballar) javob ishlatildi", flush=True)
                return data
            if data:
                print("[check] qisqa javobda hamma band 0 — qayta so'raladi",
                      flush=True)
        except Exception as exc:
            print(f"[check] qisqa baholash xatosi: {type(exc).__name__}: {exc}",
                  flush=True)
    return None


async def _request_missing(body, topic, keys, skip_current=False):
    """Faqat baholanmagan bandlarni so'raydi.

    Ilgari yetishmagan band uchun butun hisobot (izohlar, xatolar, taqriz)
    qaytadan so'ralardi: zaif model yana uzun javob bera olmay qolardi va band
    1 ball bilan «taxminan» to'ldirilardi. Endi kichik JSON so'raladi — u
    deyarli har doim o'tadi va ball AI tomonidan qo'yiladi.
    """
    import ai_api
    wanted = [key for key in keys if key in CRITERIA_KEYS]
    if not wanted or not str(body or "").strip():
        return None
    names = {key: name for key, name in CRITERIA}
    items = "\n".join(f"- {key}: {names.get(key, key)}" for key in wanted)
    sample = ", ".join(f'"{key}": 0' for key in wanted)
    prompt = (
        "Quyidagi esse matnini to'liq o'qing va FAQAT shu bandlarni baholang.\n"
        f"{items}\n\n"
        "Har bir bandga 0, 0.5, 1, 1.5 yoki 2 ball qo'ying (boshqa qiymat "
        "bo'lmaydi). Sxemadagi 0 — namuna, uni nusxa ko'chirmang.\n"
        "Javob faqat JSON bo'lsin, izoh va boshqa matn yozmang:\n"
        f'{{"scores": {{{sample}}}}}\n\n'
        f"Mavzu: {topic or 'ko\'rsatilmagan'}\n"
        "ESSE MATNI:\n" + str(body or "")[:MAX_CHARS]
    )
    for attempt in range(2):
        try:
            async with _gate("analyze", ANALYZE_CONCURRENCY):
                raw = await ai_api._chat_complete(
                    prompt, system=ANALYSIS_SYSTEM, max_tokens=300,
                    temperature=0.0,
                    skip_current=skip_current or bool(attempt))
        except Exception as exc:  # noqa: BLE001
            print(f"[check] yetishmagan bandlar xatosi: {type(exc).__name__}: {exc}",
                  flush=True)
            continue
        data = _parse_json_object(raw)
        if data and _map_scores(data.get("scores")):
            print(f"[check] yetishmagan bandlar baholandi: {', '.join(wanted)}",
                  flush=True)
            return data
    print(f"[check] yetishmagan bandlar baholanmadi: {', '.join(wanted)}", flush=True)
    return None


def _merge_reports(first, second):
    """Ikkinchi javobdan birinchisida yo'q bandlarni to'ldiradi."""
    scores = _map_scores(first.get("scores"))
    for key, value in _map_scores((second or {}).get("scores")).items():
        scores.setdefault(key, value)
    notes = {}
    for source in (first, second):
        raw = (source or {}).get("notes")
        if not isinstance(raw, dict):
            continue
        for raw_key, note in raw.items():
            key = _criterion_key(raw_key)
            if key and str(note or "").strip() and key not in notes:
                notes[key] = note
    merged = dict(first)
    merged["scores"] = scores
    merged["notes"] = notes
    return merged


def _needs_details(report):
    """Hisobotda izohsiz past band yoki xatosiz past xato-bandi bormi.

    Bunday holatda model izoh, xato, kuchli tomon va maslahatni yozib
    tugatmagan bo'ladi — ular alohida, qisqa so'rov bilan to'ldiriladi.
    Shu bilan javob qaysi modeldan kelganidan qat'i nazar bir xil to'liq
    bo'ladi.
    """
    scores = report.get("scores") or {}
    notes = report.get("notes") or {}
    missing = [key for key in CRITERIA_KEYS
               if float(scores.get(key) or 0) < MAX_PER_BAND
               and not str(notes.get(key) or "").strip()]
    if len(missing) >= 2:
        return True
    return bool(not (report.get("errors") or [])
                and any(float(scores.get(key) or 0) < MAX_PER_BAND
                        for key in ("imlo", "tinish", "qoshimchalar", "soz")))


def _detail_richness(report):
    """Hisobotning to'liqligi: izohlar, xatolar, kuchli tomon va maslahat."""
    notes = [value for value in (report.get("notes") or {}).values()
             if str(value or "").strip()]
    return (len(notes) + len(report.get("errors") or [])
            + int(bool(report.get("strengths"))) + int(bool(report.get("advice"))))


def _merge_details(data, detail):
    """Asosiy javobga qo'shimcha so'rov natijasini qo'shadi (ballar o'zgarmaydi)."""
    merged = dict(data or {})
    raw_notes = merged.get("notes") if isinstance(merged.get("notes"), dict) else {}
    notes = dict(raw_notes)
    have = {}
    for raw_key, note in raw_notes.items():
        key = _criterion_key(raw_key)
        if key and str(note or "").strip():
            have[key] = True
    for raw_key, note in (detail.get("notes") or {}).items():
        key = _criterion_key(raw_key)
        text = str(note or "").strip()
        if key and text and not have.get(key):
            notes[raw_key] = text
            have[key] = True
    merged["notes"] = notes
    errors = list(merged.get("errors") or []) if isinstance(merged.get("errors"), list) else []
    if isinstance(detail.get("errors"), list):
        errors.extend(detail["errors"])
    merged["errors"] = errors
    for field in ("strengths", "advice", "review"):
        value = detail.get(field)
        if value and not _clean_list(merged.get(field), 1):
            merged[field] = value
    return merged


def build_detail_prompt(text, topic="", lang="uz", missing=None, from_image=False):
    """Ballar allaqachon qo'yilgan: faqat izoh, xato, kuchli tomon va maslahat."""
    keys = list(missing or CRITERIA_KEYS)
    ocr_block = (
        "MATN QO'LYOZMADAN O'QILGAN: qator oxiridagi bo'g'in ko'chirish "
        "chiziqchalari, harf uzilishlari va ʼ/’/ʻ apostroflari imlo xatosi "
        "emas.\n\n" if from_image else ""
    )
    topic_block = f"ESSE MAVZUSI:\n\"\"\"\n{topic}\n\"\"\"\n\n" if topic else ""
    return (
        "Siz ona tili va adabiyot fanidan yozma ish bo'yicha ekspertsiz. Baho "
        "allaqachon qo'yilgan — uni o'zgartirmang, qayta baholamang.\n\n"
        "FAQAT QUYIDAGI JSON javobini qaytaring, boshqa matn yozmang:\n"
        "{\n"
        '  "notes": {"<band kaliti>": "1-2 jumlalik aniq asos"},\n'
        '  "errors": [{"quote": "matndagi aniq parcha", "fix": "to\'g\'ri varianti", '
        '"type": "imlo|tinish|qoshimcha|soz", "rule": "qisqa qoida"}],\n'
        '  "strengths": ["aniq kuchli tomon"],\n'
        '  "advice": ["aniq maslahat"]\n'
        "}\n\n"
        f"notes — faqat shu bandlar uchun: {', '.join(keys)}\n"
        "errors — matndagi haqiqiy xatolar (imlo, tinish, qo'shimcha, so'z "
        "qo'llash). Xato bo'lmasa bo'sh ro'yxat: [].\n"
        "strengths — 2-3 ta, matndan dalil bilan. advice — 2-3 ta, aniq va "
        "bajariladigan.\n\n"
        "Qoidalar: matnda yo'q xatoni o'ylab topmang; ustidan chizilgan so'z "
        "yoki gap o'chirilgan hisoblanadi — uni xato sifatida ko'rsatmang; "
        "so'zning boshqa shakli (-lar, -lik, -ning) imlo xatosi emas; quote — "
        "matndagi aynan parcha; tuzatish maydoniga faqat to'g'ri so'zni yozing.\n\n"
        f"{ocr_block}"
        f"{topic_block}"
        f'ESSE MATNI:\n"""\n{text}\n"""'
    )


async def _request_details(body, topic, lang, report, from_image=False):
    """Etishmayotgan izoh, xato, kuchli tomon va maslahatni so'raydi."""
    import ai_api
    missing = [key for key in CRITERIA_KEYS
               if not str((report.get("notes") or {}).get(key) or "").strip()]
    prompt = build_detail_prompt(body, topic, lang, missing or None, from_image=from_image)
    system = ("Siz ona tili va adabiyot fanidan yozma ishni baholovchi ekspertsiz. "
              "Faqat JSON obyekt qaytarasiz.")
    try:
        async with _gate("analyze", ANALYZE_CONCURRENCY):
            raw = await ai_api._chat_complete(prompt, system=system, max_tokens=1800,
                                              temperature=0.2)
    except Exception as exc:
        print(f"[check] qo'shimcha so'rov xatosi: {type(exc).__name__}: {exc}", flush=True)
        return None
    data = _parse_json_object(raw)
    if not data:
        print(f"[check] qo'shimcha JSON o'qilmadi: {str(raw)[:160]}", flush=True)
    return data


def _unscored(report):
    """Matn yaroqli, lekin AI barcha bandlarga 0 qo'ygan — ishonchsiz natija.

    Faqat matnning o'zi baholanmagan holatlar istisno: varaq bo'sh, faqat
    kirish yozilgan, kirill alifbosi va hajm bo'yicha «0/2 ball» qoidalari —
    ularda bandlar haqiqatan 0 bo'ladi. «Ko'chirilgan» yoki «mavzuga mos emas»
    bayrog'i bunday tekshiruvga to'sqinlik qilmasligi kerak: logda aynan shu
    sabab bilan 12 bandning hammasi 0 bo'lgan javob qayta so'ralmay qolgan va
    foydalanuvchi «2/24, ko'chirilgan» degan noto'g'ri hisobot olgan.
    """
    settled = {"blank", "notask", "cyrillic", "short", "ocr_short", "offtopic"}
    flags = {flag for flag in (report.get("flags") or []) if flag != "estimated"}
    # Bandlar yig'indisi ko'riladi, «total» emas: «ko'chirilgan» qoidasi jami
    # 2 qilib qo'yadi, lekin bandlarning hammasi 0 bo'lsa javob ishonchsiz.
    bands = sum(float(value or 0) for value in (report.get("scores") or {}).values())
    return (bands == 0
            and not (flags & settled)
            and int(report.get("word_count") or 0) >= MIN_WORDS)


def not_graded(body, lang="uz", topic="", reason="unavailable"):
    """AI baholay olmagan holat: yolg'on ball o'rniga halol «baholab bo'lmadi».

    Ilgari bu yerda matn tahliliga asoslangan taxminiy ballar qo'yilardi va
    yaroqli esse 12/24 (yoki hajm qoidasi bilan 2/24) bo'lib ko'rinardi — bu
    foydalanuvchini chalg'itardi. Endi ball umuman ko'rsatilmaydi.
    """
    return {
        "not_graded": True,
        "reason": str(reason or "unavailable"),
        "word_count": word_count(body),
        "min_words": MIN_WORDS,
        "topic": str(topic or "").strip()[:300],
        "language": str(lang or "uz")[:16],
    }


async def analyze_essay(text, lang="uz", topic="", from_image=False, cache_key=None):
    """Esseni 12 band bo'yicha tekshiradi; AI ishlamasa «baholab bo'lmadi».

    ``cache_key`` — manba fayl/rasmning barqaror identifikatori. Berilsa,
    o'sha ish qayta yuborilganda saqlangan natija qaytadi (ball sakramasin).
    """
    body = str(text or "").strip()
    if len(body) < 40:
        return None
    body = body[:MAX_CHARS]
    # Kesh kaliti har doim bo'ladi: manba (fayl/rasm) berilmasa — matnning
    # o'zidan olinadi. Shu tufayli bir xil esse qayta yuborilganda (matn
    # ko'rinishida ham) aynan o'sha hisobot qaytadi va ball o'zgarmaydi.
    if cache_key:
        source = (f"v{REPORT_CACHE_VERSION}|{cache_key}|{lang}|{topic}|"
                  f"{int(bool(from_image))}")
    else:
        source = (f"v{REPORT_CACHE_VERSION}|text:{_flat_text(body)}|{lang}|{topic}|"
                  f"{int(bool(from_image))}")
    cache_id = hashlib.sha1(source.encode("utf-8", "ignore")).hexdigest()
    cached = _cache_get(cache_id)
    if cached:
        print("[check] bir xil ish — saqlangan natija qaytarildi", flush=True)
        return cached
    # Xotiradagi kesh Render qayta ishga tushganda yo'qoladi: hisobot
    # Firestore'dan ham olinadi, aks holda bir xil ish boshqacha baholanardi.
    persisted = await _fb_cache_get(cache_id)
    if persisted:
        _cache_put(cache_id, persisted)
        print("[check] bir xil ish — Firebase'dan saqlangan natija qaytarildi",
              flush=True)
        return persisted
    data = await _request_report(body, topic, lang, from_image=from_image)
    if not data:
        print("[check] AI hisobot bermadi — halol «baholab bo'lmadi» qaytadi", flush=True)
        return not_graded(body, lang, topic, "unavailable")
    report = normalize_report(data, body, lang, topic, from_image=from_image)
    # 12 ta mezonning barchasi baholanishi shart. AI ba'zi bandlarni tashlab
    # ketsa (uzilgan JSON, qisqa javob), ular 0 bo'lib qolmasligi uchun faqat
    # o'sha bandlar qayta so'raladi.
    blocking = [flag for flag in report.get("flags") or [] if flag != "estimated"]
    if report.get("missing_criteria") and not blocking:
        print(f"[check] baholanmagan bandlar: {', '.join(report['missing_criteria'])} — "
              "qayta so'raladi", flush=True)
        filled = await _request_missing(body, topic, report["missing_criteria"])
        if filled:
            merged = normalize_report(_merge_reports(data, filled), body, lang, topic,
                                      from_image=from_image)
            if len(merged.get("missing_criteria") or []) < len(report["missing_criteria"]):
                # Asosiy javob bu ish uchun manba: to'ldirilgan bandlarning
                # izohlari ham undan qolsin (aks holda izoh boshqa bahoga
                # tegishli bo'lib qoladi).
                data = _merge_details(data, filled)
                report = merged
        if report.get("missing_criteria"):
            # Kichik so'rov ham o'tmasa — oxirgi chora: butun hisobotni boshqa
            # provayderdan so'rash.
            retry_data = await _request_report(body, topic, lang, retry=True,
                                              from_image=from_image,
                                              skip_current=True)
            if retry_data:
                merged = normalize_report(_merge_reports(data, retry_data), body, lang,
                                          topic, from_image=from_image)
                if len(merged.get("missing_criteria") or []) < len(report["missing_criteria"]):
                    data = _merge_details(data, retry_data)
                    report = merged
    if _unscored(report):
        # 100+ so'zli lotin matniga barcha bandlar 0 — model sxemadagi nollarni
        # ko'chirgan bo'lishi mumkin. Avval QISQA (faqat ballar) so'rov: u arzon
        # va daqiqalik token limitiga urilmaydi. Ikkinchi urinish boshqa
        # provayderda ketadi (skip_current): javob bergan model ko'pincha aynan
        # o'sha nollarni qaytaradi, boshqa provayderlar esa sinalmay qolardi.
        print("[check] barcha bandlar 0 — qayta baholash so'raladi", flush=True)
        compact = await _request_compact(body, topic, skip_current=True)
        if compact:
            compact_report = normalize_report(compact, body, lang, topic,
                                             from_image=from_image)
            if compact_report["total"] > report["total"]:
                report = compact_report
        if _unscored(report):
            retry_data = await _request_report(body, topic, lang, retry=True,
                                              from_image=from_image,
                                              skip_current=True)
            if retry_data:
                retry_report = normalize_report(retry_data, body, lang, topic,
                                                from_image=from_image)
                if retry_report["total"] > report["total"]:
                    report = retry_report
        if _unscored(report):
            print("[check] AI baholay olmadi — ball qo'yilmaydi", flush=True)
            return not_graded(body, lang, topic, "no_scores")
    # Zaif model javobni to'liq yozib tugatmaydi: izohlar, xatolar, kuchli tomon
    # va maslahat bo'sh qoladi. Ular alohida qisqa so'rov bilan to'ldiriladi —
    # shunda hisobot qaysi model javob berganidan qat'i nazar bir xil bo'ladi.
    if _needs_details(report):
        print("[check] izoh/xato/maslahat to'ldiriladi", flush=True)
        detail = await _request_details(body, topic, lang, report, from_image=from_image)
        if detail:
            merged_data = _merge_details(data, detail)
            candidate = normalize_report(merged_data, body, lang, topic,
                                         from_image=from_image)
            if _detail_richness(candidate) > _detail_richness(report):
                # Qo'shimcha so'rov faqat izoh/xatoni to'ldiradi, ballarni
                # o'zgartirmaydi: baholar asosiy javobdan olinadi, shunda
                # bir xil ish qaysi model javob berganidan qat'i nazar bir xil
                # baholanadi.
                if merged_data.get("scores") is not None:
                    merged_data["scores"] = data.get("scores")
                    candidate = normalize_report(merged_data, body, lang, topic,
                                                 from_image=from_image)
                report = candidate
    if report and not report.get("not_graded"):
        _cache_put(cache_id, report)
        await _fb_cache_put(cache_id, report)
    return report


# ===== Hisobot matni (Telegram uchun oddiy matn) =====
def not_graded_text(report, lang="uz"):
    """AI baholay olmagan holat uchun halol xabar (ball ko'rsatilmaydi)."""
    info = labels(lang)
    lines = [
        info["title"], "",
        f"⚠️ {info['not_graded_title']}",
        info["flags"]["not_graded"], "",
    ]
    if report.get("topic"):
        lines.append(f"🎯 Mavzu: {report['topic']}")
    lines.extend(["", f"♻️ {info['not_graded_retry']}"])
    return "\n".join(lines)


def format_report(report, lang="uz"):
    info = labels(lang)
    if report.get("not_graded"):
        return not_graded_text(report, lang)
    percent = int(round(100.0 * report["total"] / MAX_TOTAL))
    lines = [info["title"], ""]
    lines.append(f"📊 {info['total']}: {_fmt(report['total'])}/{MAX_TOTAL} ball ({percent}%)")
    lines.append(f"📐 {info['scale']}: {report.get('scale_75', to_scale_75(report['total']))}/{SCALE_MAX} ball")
    if report.get("topic"):
        lines.append(f"🎯 Mavzu: {report['topic']}")
    sections = report.get("sections") or {}
    if sections:
        marks = " · ".join(
            f"{info['sections'][key]} {'✅' if sections.get(key) else '❌'}"
            for key in ("kirish", "asosiy", "xulosa"))
        lines.append(f"🧱 {info['structure']}: {marks}")
    if report.get("plan_written"):
        lines.append(f"⚠️ {info['plan_written']}")
    if report.get("epigraph_written"):
        lines.append(f"⚠️ {info['epigraph_written']}")
    for flag in report.get("flags") or []:
        text = info["flags"].get(flag)
        if text:
            lines.append(f"⚠️ {text}")
    lines.append("")
    lines.append(f"📌 {info['criteria']}:")
    for band, key in enumerate(CRITERIA_KEYS, 1):
        lines.append(f"   {band}. {info['crit'][key]} — {_fmt(report['scores'][key])}/2")
        note = (report.get("notes") or {}).get(key)
        if note:
            lines.append(f"      {note}")
    lines.append("")
    if report["errors"]:
        counts = {}
        for item in report["errors"]:
            counts[item["type"]] = counts.get(item["type"], 0) + 1
        summary = ", ".join(f"{name} — {count}" for name, count in counts.items())
        lines.append(f"❌ {info['errors']} ({len(report['errors'])}): {summary}")
        for index, item in enumerate(report["errors"], 1):
            head = f"   {index}. «{item['quote']}»" if item["quote"] else f"   {index}."
            if item["fix"]:
                head += f" → «{item['fix']}»"
            lines.append(head)
            detail = " / ".join(x for x in (item["type"], item["rule"]) if x)
            if detail:
                lines.append(f"      {detail}")
    else:
        # «Xato topilmadi» faqat imlo, tinish, qo'shimcha va so'z qo'llash
        # bandlari to'liq bo'lsa to'g'ri bo'ladi — aks holda hisobot o'ziga zid
        # ko'rinadi («xato yo'q», lekin band 1/2).
        error_bands = ("imlo", "tinish", "qoshimchalar", "soz")
        clean = all(float((report.get("scores") or {}).get(key) or 0) >= MAX_PER_BAND
                    for key in error_bands)
        lines.append(info["no_errors"] if clean else info["no_errors_note"])
    if report["strengths"]:
        lines.append("")
        lines.append(f"✅ {info['strengths']}:")
        lines.extend(f"   • {item}" for item in report["strengths"])
    if report["advice"]:
        lines.append("")
        lines.append(f"💡 {info['advice']}:")
        lines.extend(f"   • {item}" for item in report["advice"])
    if report["review"]:
        lines.append("")
        lines.append(f"🧾 {info['review']}: {report['review']}")
    # Yakuniy hisob: har doim ko'rinadi va 12 band yig'indisidan olinadi.
    total = float(report.get("total") or 0)
    scale = int(report.get("scale_75") or to_scale_75(total))
    rule = [flag for flag in (report.get("flags") or []) if flag in RULE_FLAGS]
    lines.append("")
    if rule:
        lines.append(f"🧮 {info['final']}: {_fmt(total)}/{MAX_TOTAL} {info['ball']} "
                     f"({info['final_rule']})")
    else:
        bands_sum = round(sum((report.get("scores") or {}).values()) * 2) / 2
        lines.append(f"🧮 {info['final']}: {info['final_sum']} {_fmt(bands_sum)} → "
                     f"{_fmt(total)}/{MAX_TOTAL} {info['ball']} ({percent}%) · "
                     f"{info['scale']}: {scale}/{SCALE_MAX}")
    return "\n".join(lines)


def criteria_payload(report, lang="uz"):
    """12 band ro'yxati — Mini App va boshqa interfeyslar uchun."""
    info = labels(lang)
    items = []
    for band, key in enumerate(CRITERIA_KEYS, 1):
        items.append({
            "band": band,
            "key": key,
            "name": info["crit"].get(key, key),
            "score": float((report.get("scores") or {}).get(key, 0) or 0),
            "max": MAX_PER_BAND,
            "note": str((report.get("notes") or {}).get(key) or ""),
        })
    return items


def report_payload(report, lang="uz"):
    """Hisobotni Mini App uchun to'liq JSON lug'atiga aylantiradi."""
    info = labels(lang)
    total = float(report.get("total") or 0)
    bands_sum = round(sum((report.get("scores") or {}).values()) * 2) / 2
    rule = any(flag in RULE_FLAGS for flag in report.get("flags") or [])
    return {
        "total": total,
        "bands_sum": bands_sum,
        "rule": rule,
        "max_total": MAX_TOTAL,
        "scale_75": int(report.get("scale_75") or to_scale_75(total)),
        "max_scale": SCALE_MAX,
        "percent": int(round(100.0 * total / MAX_TOTAL)),
        "word_count": int(report.get("word_count") or 0),
        "min_words": MIN_WORDS,
        "topic": str(report.get("topic") or ""),
        "flags": [{"key": key, "text": info["flags"].get(key, key)}
                  for key in report.get("flags") or []],
        "sections": {key: bool((report.get("sections") or {}).get(key))
                     for key in ("kirish", "asosiy", "xulosa")},
        "plan_written": bool(report.get("plan_written")),
        "epigraph_written": bool(report.get("epigraph_written")),
        "criteria": criteria_payload(report, lang),
        "missing_criteria": list(report.get("missing_criteria") or []),
        "estimated": bool(report.get("estimated")),
        "errors": list(report.get("errors") or []),
        "strengths": list(report.get("strengths") or []),
        "advice": list(report.get("advice") or []),
        "review": str(report.get("review") or ""),
        "not_graded": bool(report.get("not_graded")),
        "labels": {
            "total": info["total"],
            "scale": info["scale"],
            "words": info["words"],
            "required": info["required"],
            "structure": info["structure"],
            "sections": info["sections"],
            "criteria": info["criteria"],
            "errors": info["errors"],
            "no_errors": info["no_errors"],
            "strengths": info["strengths"],
            "advice": info["advice"],
            "review": info["review"],
            "plan_written": info["plan_written"],
            "epigraph_written": info["epigraph_written"],
            "not_graded": info["not_graded_title"],
            "not_graded_text": info["flags"]["not_graded"],
            "final": info["final"],
            "final_sum": info["final_sum"],
            "final_rule": info["final_rule"],
            "ball": info["ball"],
        },
    }
