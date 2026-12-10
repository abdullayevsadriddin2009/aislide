"""Esse tekshirish bo'limi — Milliy sertifikat mezoni bo'yicha tahlil.

Oqim: mavzu/topshiriq → ish (DOCX/TXT fayl, qo'lyozma rasmi yoki matn) → 12 band
bo'yicha 24 ballik hisobot va taqriz.

Bir necha varaq bitta albom bo'lib kelsa, ular alohida-alohida tekshirilmaydi:
albom tugashini kutib, barcha sahifalar matni birlashtirilib, bitta ish sifatida
tahlil qilinadi.
"""
import asyncio
import hashlib
import re
import time
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message)

import database as db
import essay_checker
from keyboards import _paint, balance_kb, ADMIN_CHECK_BTN
from chat_format import split_text
from services import service_name
from states import Check
from texts import t, daily_limit_message

router = Router()

_DOCX = (".docx",)
_TXT = (".txt", ".md", ".rtf")
_IMAGES = (".jpg", ".jpeg", ".png", ".webp")
_PDF = (".pdf",)
LANGS = ("uz", "ru", "en", "tr", "de", "fr")

# Telegram albomni bir necha alohida xabar qilib yuboradi. Ba'zan foydalanuvchi
# 5-6 varaqni albom qilib emas, ketma-ket alohida yuboradi. Ikkala holatda ham
# sahifalarni birlashtirish uchun har bir rasm kelganda qisqa vaqt kutamiz va
# yangi sahifa kelgach taymerni qaytadan boshlaymiz.
_ALBUM_WAIT = 4.0
_ALBUM_MAX = 12
_ALBUMS = {}
# Sahifalar sekin, birma-bir yuborilsa ham bitta ish bo'lib qolishi uchun
# oxirgi tekshiruvning sahifalari qisqa vaqt eslab qolinadi: keyingi rasm
# kelganda u avvalgi sahifalarga qo'shilib, yakuniy javob yangilanadi.
_PAGE_SESSION_TTL = 120
_PAGES = {}
# Tasdiqlash kartasi ko'rsatilgandan keyin «✅ Tekshirish» bosilishini kutayotgan
# ish. Matn shu yerda turadi: tugma bosilguncha kunlik limit sarflanmaydi.
_PENDING_TTL = 900
_PENDING = {}
# Mavzu qadamida kelgan rasm shu hajmdan qisqa bo'lsa — unda mavzu (topshiriq)
# yozilgan: u mavzu sifatida olinadi. Uzunroq matn — ishning o'zi.
_TOPIC_IMAGE_WORDS = 60
_TOPIC_IMAGE_CHARS = 400


async def _lang(user_id):
    u = await db.get_user(user_id)
    return u["lang"] if u and u["lang"] in LANGS else "uz"


def _retry_kb(lang):
    return InlineKeyboardMarkup(inline_keyboard=_paint([
        [InlineKeyboardButton(text=t("check_again", lang), callback_data="check:start")],
    ]))


def _topic_kb(lang):
    return InlineKeyboardMarkup(inline_keyboard=_paint([
        [InlineKeyboardButton(text=t("check_topic_skip", lang), callback_data="check:no_topic")],
        # Eng pastda: faqat admin profilga kiradi, tekshiruvni boshlamaydi.
        [InlineKeyboardButton(text=ADMIN_CHECK_BTN, callback_data="adm:enter")],
    ]))


def _confirm_kb(lang):
    return InlineKeyboardMarkup(inline_keyboard=_paint([
        [InlineKeyboardButton(text=t("check_go", lang), callback_data="check:go")],
        [InlineKeyboardButton(text=t("btn_cancel", lang), callback_data="check:cancel")],
        # Eng pastda: faqat admin profilga kiradi, tekshiruvni boshlamaydi.
        [InlineKeyboardButton(text=ADMIN_CHECK_BTN, callback_data="adm:enter")],
    ]))


async def _redirect_menu(message, state):
    """Asosiy menyu tugmasi kelsa tekshiruvni to'xtatib, o'sha bo'limni ochadi.

    Tekshiruv holatida «🚀 Yaratishni boshlash» yuborilsa, u mavzu yoki esse
    matni sifatida qabul qilinmasligi kerak.
    """
    try:
        from handlers import user as user_handlers
        return await user_handlers.handle_menu_action(message, state)
    except Exception as exc:
        print(f"[check] menyu tugmasi xatosi: {type(exc).__name__}: {exc}", flush=True)
        return False


async def _clear_album(chat_id):
    """Yangi tekshiruv boshlanganda eski yarim yig'ilgan sahifalar tashlanadi."""
    bucket = _ALBUMS.pop(chat_id, None)
    if bucket and bucket.get("task") and not bucket["task"].done():
        bucket["task"].cancel()
    _PAGES.pop(chat_id, None)


def _page_session(chat_id):
    """Oxirgi rasm tekshiruvining sahifalari (muddati o'tgan bo'lsa — yo'q)."""
    session = _PAGES.get(chat_id)
    if not session:
        return None
    if time.time() - float(session.get("time") or 0) > _PAGE_SESSION_TTL:
        _PAGES.pop(chat_id, None)
        return None
    return session


_SENT_END = (".", "!", "?", "…", "»", '"', ")")


def _looks_continuation(text):
    """Sahifa gap o'rtasidan boshlanadi (oldingi varaqning davomi)."""
    head = str(text or "").strip()
    if not head:
        return False
    return head[0].islower() or head[0] in ",;:)]"


def _looks_open_end(text):
    """Sahifa gap tugamay, yarim qolgan (keyingi varaqda davom etadi)."""
    tail = str(text or "").strip()
    if not tail:
        return False
    return not tail.endswith(_SENT_END)


def _order_pages(pages):
    """Sahifalarni to'g'ri o'qilish tartibiga keltiradi.

    Foydalanuvchi varaqlarni teskari (oxirgi varaq birinchi) yuborsa, matn
    teskari yig'ilib, esse «mantiqsiz» bo'lib baholanardi. Tartib ikki
    belgiga qarab tekshiriladi: birinchi varaq gap o'rtasidan boshlanmaydi va
    oxirgi varaq tugallangan gap bilan bitadi. Faqat teskari tartib shu
    shartga to'liq mos kelsa — varaqlar almashtiriladi.
    """
    items = list(pages or [])
    if len(items) < 2:
        return items
    texts = [str(page or "") for page, _reason in items]
    forward = not _looks_continuation(texts[0]) and not _looks_open_end(texts[-1])
    backward = not _looks_continuation(texts[-1]) and not _looks_open_end(texts[0])
    if backward and not forward:
        print("[check] varaqlar teskari tartibda keldi — to'g'rilandi", flush=True)
        return list(reversed(items))
    return items


def _dedupe_pages(pages):
    """Bir xil varaq ikki marta kelgan bo'lsa, takrori tashlanadi.

    Foydalanuvchi bir varaqni qayta suratga olib yuborsa yoki albom ikki marta
    kelsa, o'sha sahifa matni hisobotga ikki marta tushib, hajm sun'iy oshardi
    va model «bir xil gaplar 5-6 marta takrorlangan» deb bandni asossiz
    pasaytirardi.
    """
    kept, seen = [], []
    for page, reason in pages or []:
        flat = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ",
                                            str(page or "").casefold())).strip()
        if flat and any(flat == other or
                        (len(flat) >= 200 and (flat in other or other in flat))
                        for other in seen):
            print("[check] takrorlangan varaq olib tashlandi", flush=True)
            continue
        if flat:
            seen.append(flat)
        kept.append((page, reason))
    return kept


def _remember_pages(chat_id, images, message):
    if not images or message is None:
        _PAGES.pop(chat_id, None)
        return
    _PAGES[chat_id] = {"images": list(images), "time": time.time(),
                       "message": message}


async def start_check(message: Message, state: FSMContext):
    """Asosiy menyudagi tugma uchun: tekshiruvni mavzu qadamidan boshlaydi."""
    lang = await _lang(message.from_user.id)
    await _clear_album(message.chat.id)
    await state.clear()
    await state.set_state(Check.topic)
    await state.update_data(check_topic="")
    await message.answer(t("check_prompt", lang), reply_markup=_topic_kb(lang))


@router.callback_query(F.data == "check:start")
async def cb_check_start(call: CallbackQuery, state: FSMContext):
    """«Yaratishni boshlash» ichidagi tekshirish bo'limi — 1-qadam: mavzu."""
    lang = await _lang(call.from_user.id)
    await _clear_album(call.message.chat.id)
    await state.clear()
    await state.set_state(Check.topic)
    await state.update_data(check_topic="")
    try:
        await call.message.edit_text(t("check_prompt", lang), reply_markup=_topic_kb(lang))
    except Exception:
        await call.message.answer(t("check_prompt", lang), reply_markup=_topic_kb(lang))
    await call.answer()


@router.callback_query(F.data == "check:no_topic")
async def cb_check_no_topic(call: CallbackQuery, state: FSMContext):
    """Mavzusiz tekshirish: 2-qadamga o'tadi."""
    lang = await _lang(call.from_user.id)
    await state.set_state(Check.essay)
    await state.update_data(check_topic="")
    try:
        await call.message.edit_text(t("check_essay_prompt", lang))
    except Exception:
        await call.message.answer(t("check_essay_prompt", lang))
    await call.answer()


def _unreadable_key(default="check_image_unreadable"):
    """Rasm o'qilmaganda qaysi xabar ko'rsatiladi.

    Rasm o'qish xizmati javob bermagan bo'lsa, «surat yaroqsiz» deyish noto'g'ri:
    foydalanuvchi yaxshi suratni bekorga qayta olardi. Shunda «xizmat band,
    qayta yuboring» deyiladi va suratning o'zi saqlanib qoladi.
    """
    if essay_checker.LAST_OCR_REASON == "unavailable":
        return "check_ocr_busy"
    return default or "check_image_unreadable"


async def _download(message: Message):
    """Telegram faylini xotiraga yuklaydi."""
    buffer = await message.bot.download(message.document or message.photo[-1])
    try:
        return buffer.read()
    finally:
        try:
            buffer.close()
        except Exception:
            pass


def _is_image(message: Message):
    if message.photo:
        return True
    name = (message.document.file_name or "").lower() if message.document else ""
    return bool(name.endswith(_IMAGES))


def _file_key(data):
    """Manba faylning barqaror kaliti: bir xil fayl qayta yuborilsa,
    ball o'zgarib ketmasligi uchun saqlangan natija ishlatiladi."""
    return "file:" + hashlib.sha256(data).hexdigest()


_OCR_RETRY_WAITS = (12, 25)


async def _ocr_retry(data, lang, semaphore=None):
    """Bir sahifani o'qiydi; rasm o'qish xizmati band bo'lsa o'zi qayta urinadi.

    Qo'lyozma aniq bo'lsa ham, bir vaqtda ketgan so'rovlar provayderning
    daqiqalik limitiga urilib «sahifa o'qilmadi» bo'lib qolardi (foydalanuvchi
    aybsiz bo'lsa ham sahifani qayta yuborishga majbur edi). Endi 429/5xx
    chetlatishlari tozalanib, sahifa 20s va 40s dan keyin yana o'qiladi.
    """
    for attempt, wait in enumerate((0,) + _OCR_RETRY_WAITS):
        if wait:
            await asyncio.sleep(wait)
            essay_checker.clear_soft_vision_skips()
        try:
            if semaphore is None:
                text = await essay_checker.ocr_image(data, lang)
            else:
                async with semaphore:
                    text = await essay_checker.ocr_image(data, lang)
            reason = essay_checker.LAST_OCR_REASON
        except Exception as exc:
            print(f"[check] sahifa o'qilmadi: {type(exc).__name__}: {exc}", flush=True)
            text, reason = "", "unavailable"
        if str(text or "").strip():
            if attempt:
                print(f"[check] sahifa {attempt}-qayta urinishda o'qildi: "
                      f"{essay_checker.word_count(text)} so'z", flush=True)
            return text, reason
        if reason != "unavailable":
            # Rasm haqiqatan bo'sh/o'qilmaydigan: qayta urinish foydasiz.
            return text, reason
        if attempt < len(_OCR_RETRY_WAITS) and not essay_checker.has_live_readers():
            # Barcha o'quvchi kalitlar kunlik limitda: 12s+25s kutish faqat
            # vaqtni yo'qotadi (Render logida shu holat 5-6 daqiqa davom etgan).
            print("[check] rasm o'qish kalitlari limitda — qayta urinilmaydi",
                  flush=True)
            return text, reason
        if attempt < len(_OCR_RETRY_WAITS):
            print(f"[check] sahifa o'qilmadi (xizmat band) — "
                  f"{_OCR_RETRY_WAITS[attempt]}s dan keyin qayta urinamiz", flush=True)
    return "", "unavailable"


async def _read_work(message: Message, lang):
    """Xabardan matn ajratadi. (matn, xatolik_kaliti, kesh_kaliti)."""
    if message.document:
        name = (message.document.file_name or "").lower()
        if name.endswith(_PDF):
            return "", "check_pdf", None
        if not name.endswith(_DOCX + _TXT + _IMAGES):
            return "", "check_unsupported", None
        data = await _download(message)
        if name.endswith(_DOCX):
            return (await asyncio.to_thread(essay_checker.extract_docx_text, data),
                    "", _file_key(data))
        if name.endswith(_IMAGES):
            return (await _ocr_retry(data, lang),
                    "check_image_unreadable", _file_key(data))
        return essay_checker.decode_text(data), "", _file_key(data)
    if message.photo:
        data = await _download(message)
        return (await _ocr_retry(data, lang),
                "check_image_unreadable", _file_key(data))
    if (message.text or "").strip():
        return message.text.strip(), "", None
    return "", "check_prompt", None


# ===== Ko'p varaqli qo'lyozma (albom) =====
def _album_bucket(message, state, lang):
    key = message.chat.id
    bucket = _ALBUMS.get(key)
    if bucket is None:
        bucket = {"images": [], "task": None, "token": 0}
        session = _page_session(key)
        if session:
            # Oldingi sahifalar davom etmoqda: hammasini birga tekshiramiz.
            bucket["images"] = list(session["images"])
            bucket["waiting"] = session.get("message")
            bucket["continued"] = True
        _ALBUMS[key] = bucket
    bucket["state"] = state
    bucket["lang"] = lang
    bucket["message"] = message
    return bucket


async def _collect_album(message, state, lang):
    """Albomning bitta sahifasini yig'adi; oxirgi sahifadan keyin hammasini tekshiradi."""
    bucket = _album_bucket(message, state, lang)
    data = await _download(message)
    if len(bucket["images"]) < _ALBUM_MAX:
        bucket["images"].append(data)
    else:
        # Juda ko'p sahifa: eng eskisi tushirilib, oxirgilari qoladi.
        bucket["images"] = bucket["images"][-(_ALBUM_MAX - 1):] + [data]
    bucket["token"] += 1
    token = bucket["token"]
    if bucket["task"] and not bucket["task"].done():
        bucket["task"].cancel()
    bucket["task"] = asyncio.create_task(_flush_album(message.chat.id, token))


async def _flush_album(chat_id, token):
    try:
        await asyncio.sleep(_ALBUM_WAIT)
    except asyncio.CancelledError:
        return
    bucket = _ALBUMS.get(chat_id)
    if not bucket or bucket.get("token") != token:
        return
    _ALBUMS.pop(chat_id, None)
    message, state, lang = bucket["message"], bucket["state"], bucket["lang"]
    images = list(bucket["images"])
    if not images:
        return
    waiting = bucket.get("waiting")
    if waiting is None:
        waiting = await message.answer(t("check_waiting", lang))
    else:
        # Bir necha sahifa birma-bir keldi: bitta xabar yangilanib boradi.
        try:
            await waiting.edit_text(t("check_waiting", lang))
        except Exception:
            waiting = await message.answer(t("check_waiting", lang))
    # Tasdiqlash kartasi OCR'dan OLDIN ko'rsatiladi: varaqni o'qish ham, tahlil
    # ham API tokenlarini sarflaydi. Ilgari varaqlar avval o'qilib, keyin
    # «Tekshirishni tasdiqlaysizmi?» chiqardi — foydalanuvchi bekor qilsa ham
    # token va kvota ketgan bo'lardi. Endi tasdiqlangach o'qish boshlanadi.
    data = await state.get_data()
    topic = str(data.get("check_topic") or "")
    cache_key = "album:" + hashlib.sha256(b"".join(images)).hexdigest()
    await _ask_confirm(message, state, lang, message.from_user.id, "", topic,
                       True, waiting, True, images, cache_key, images=images)


async def _read_album(message, lang, images):
    """Varaqlarni o'qiydi: (matn, xatolik_kaliti, xatolik_parametrlari).

    Faqat tasdiqlangandan keyin chaqiriladi — rasm o'qish tokenlari bekorga
    sarflanmasin. Uch sahifa bir vaqtda o'qiladi (2 tada 4 varaq ikki navbat
    bo'lib, tekshiruv sun'iy cho'zilardi).
    """
    semaphore = asyncio.Semaphore(3)

    async def read_page(data):
        # Har bir sahifa o'zi qayta urinadi: baho faqat barcha sahifalar
        # o'qilgandan keyin qo'yiladi, shuning uchun bu yerda kutish arzon.
        return await _ocr_retry(data, lang, semaphore)

    pages = await asyncio.gather(*(read_page(data) for data in images))
    pages = _dedupe_pages(_order_pages(pages))
    text = "\n\n".join(page.strip() for page, _reason in pages
                        if page and page.strip())
    print(f"[check] albom: {len(images)} sahifa, "
          f"{essay_checker.word_count(text)} so'z", flush=True)
    if not text.strip():
        # Sahifalar yaxshi bo'lishi mumkin, faqat rasm o'qish xizmati javob
        # bermagan: «suratni aniqroq oling» deb ayblash noto'g'ri bo'lardi.
        reasons = [reason for _page, reason in pages]
        key = ("check_ocr_busy" if reasons and
               all(reason == "unavailable" for reason in reasons)
               else "check_image_unreadable")
        return "", key, {}
    # Biror sahifa o'qilmay qolgan bo'lsa (xizmat band), qolgan matn bilan baho
    # qo'yish noto'g'ri: xulosa yoki asosiy fikr o'sha sahifada bo'lishi mumkin.
    unread = [str(index + 1) for index, (page, reason) in enumerate(pages)
              if not str(page or "").strip() and reason == "unavailable"]
    if unread:
        return "", "check_page_partial", {"pages": ", ".join(unread)}
    return text, "", {}


async def _topic_from_image(message, state, lang):
    """Mavzu qadamida kelgan rasm: qisqa yozuv bo'lsa — mavzu sifatida olinadi.

    O'quvchi topshiriq varaqasini yoki mavzuni yozib suratga oladi. Rasmda qisqa
    yozuv bo'lsa, u mavzu sifatida saqlanadi va bot ishni so'raydi; uzun matn
    bo'lsa (ishning o'zi) — False qaytaradi va oddiy tekshiruv boshlanadi.
    """
    try:
        data = await _download(message)
        text = await essay_checker.ocr_image(data, lang)
    except Exception as exc:
        print(f"[check] mavzu rasmi o'qilmadi: {type(exc).__name__}: {exc}", flush=True)
        return False
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text or len(text) > _TOPIC_IMAGE_CHARS or \
            essay_checker.word_count(text) > _TOPIC_IMAGE_WORDS:
        return False
    await state.update_data(check_topic=text[:300])
    await state.set_state(Check.essay)
    await message.answer(t("check_topic_image_ok", lang, topic=escape(text[:300])))
    return True


@router.message(Check.topic)
async def topic_received(message: Message, state: FSMContext):
    """Mavzuni qabul qiladi; fayl/rasm kelsa — mavzusiz tekshirishga o'tadi."""
    lang = await _lang(message.from_user.id)
    if await _redirect_menu(message, state):
        return
    if message.document or message.photo:
        # Mavzu rasm ko'rinishida ham qabul qilinadi: topshiriq varaqasi yoki
        # mavzu yozilgan daftar surati. Rasmda ishning o'zi bo'lsa (uzun matn) —
        # mavzusiz tekshirish davom etadi.
        # Albom (6-10 varaq) — bu mavzu emas, ishning o'zi. Albomning birinchi
        # varag'i qisqa (sarlavha) bo'lsa ham u mavzu bo'lib qolmasin: aks holda
        # o'sha varaq ishdan tushib qolardi va ortiqcha o'qish so'rovi ketardi.
        if (not message.media_group_id and _is_image(message)
                and await _topic_from_image(message, state, lang)):
            return
        await state.update_data(check_topic="")
        await state.set_state(Check.essay)
        if _is_image(message):
            await _collect_album(message, state, lang)
            return
        await _run_check(message, state, lang)
        return
    topic = (message.text or "").strip()
    # Mavzu o'rniga ishning o'zi yuborilgan bo'lsa (uzun matn), uni yo'qotmaymiz.
    if len(topic) >= 400:
        await state.update_data(check_topic="")
        await state.set_state(Check.essay)
        await _run_check(message, state, lang)
        return
    if len(topic) < 3:
        await message.answer(t("check_prompt", lang), reply_markup=_topic_kb(lang))
        return
    await state.update_data(check_topic=topic[:300])
    await state.set_state(Check.essay)
    await message.answer(t("check_essay_prompt", lang))


@router.message(Check.essay)
async def check_received(message: Message, state: FSMContext):
    if await _redirect_menu(message, state):
        return
    lang = await _lang(message.from_user.id)
    # 5-6 varaq albomda yoki ketma-ket alohida kelsa ham bitta ish sifatida
    # tekshiriladi: faqat birinchi sahifa ko'rib qolmasin.
    if _is_image(message):
        if not _page_session(message.chat.id):
            await state.update_data(check_quota=False, check_paid=0)
        await _collect_album(message, state, lang)
        return
    await _run_check(message, state, lang)


async def _run_check(message: Message, state: FSMContext, lang):
    from_image = _is_image(message)
    # Yangi ish: oldingi albomdan qolgan «limit olingan» belgisi qayta
    # ishlatilmasin — aks holda keyingi tekshiruv bepul o'tib ketardi.
    await state.update_data(check_quota=False, check_paid=0)
    try:
        text, error_key, cache_key = await _read_work(message, lang)
    except Exception as exc:
        print(f"[check] faylni o'qish xatosi: {type(exc).__name__}: {exc}", flush=True)
        await message.answer(t("check_error", lang), reply_markup=_retry_kb(lang))
        return
    if error_key and not text.strip():
        key = _unreadable_key(error_key)
        await message.answer(t(key, lang), reply_markup=_retry_kb(lang))
        return
    if not text.strip():
        key = _unreadable_key()
        await message.answer(t(key, lang), reply_markup=_retry_kb(lang))
        return
    if len(text.strip()) < 60:
        await message.answer(t("check_empty", lang))
        return
    await _analyze_and_send(message, state, lang, text, from_image=from_image,
                            cache_key=cache_key)


def _pending(chat_id):
    """Tasdiqlash kutayotgan ishni oladi (muddati o'tgan bo'lsa — yo'q)."""
    item = _PENDING.get(chat_id)
    if not item:
        return None
    if time.time() - float(item.get("time") or 0) > _PENDING_TTL:
        _PENDING.pop(chat_id, None)
        return None
    return item


async def _ask_confirm(message, state, lang, uid, text, topic, from_image,
                       waiting, keep_state, pages, cache_key, images=None):
    """Tekshirishdan oldin tasdiqlash: qancha limit sarflanishi ko'rsatiladi.

    Tugma bosilmaguncha kunlik limit ham, balans ham tegilmaydi.
    """
    daily = await db.daily_status(uid, "check")
    price = await db.get_price("check")
    if daily["remaining"] > 0:
        note = t("daily_free_note", lang, remaining=daily["remaining"],
                 limit=daily["limit"])
    elif price > 0:
        note = t("daily_paid_note", lang, price=price)
    else:
        reset_in = int(daily.get("reset_in") or 0)
        hours = max(1, (reset_in + 3599) // 3600) if reset_in else 24
        note = t("daily_limit_no_price", lang, service=service_name("check", lang),
                 used=daily["used"], limit=daily["limit"], hours=hours)
    topic_line = t("check_confirm_topic", lang, topic=topic) if topic else ""
    if images and not str(text or "").strip():
        # Varaqlar hali o'qilmagan: so'z soni tekshiruvdan keyin aniqlanadi.
        body = t("check_confirm_photos", lang, pages=len(images),
                 topic=topic_line, note=note)
    else:
        body = t("check_confirm", lang, topic=topic_line, note=note)
    _PENDING[message.chat.id] = {
        "text": text, "images": list(images) if images else None,
        "from_image": from_image, "keep_state": keep_state,
        "pages": pages, "cache_key": cache_key, "lang": lang,
        "time": time.time(),
    }
    if waiting is not None:
        try:
            await waiting.edit_text(body, reply_markup=_confirm_kb(lang))
            return
        except Exception:
            pass
    await message.answer(body, reply_markup=_confirm_kb(lang))


@router.callback_query(F.data == "check:go")
async def cb_check_go(call: CallbackQuery, state: FSMContext):
    """Tasdiqlandi: endi limit/to'lov olinadi va tekshiruv boshlanadi."""
    pending = _pending(call.message.chat.id)
    if not pending:
        await call.answer(t("stale_button", await _lang(call.from_user.id)),
                          show_alert=True)
        return
    _PENDING.pop(call.message.chat.id, None)
    await call.answer()
    try:
        await call.message.edit_text(t("check_waiting", pending["lang"]))
    except Exception:
        pass
    await _analyze_and_send(call.message, state, pending["lang"],
                            pending.get("text") or "",
                            from_image=pending["from_image"], waiting=call.message,
                            keep_state=pending["keep_state"], pages=pending["pages"],
                            cache_key=pending["cache_key"], confirmed=True,
                            user_id=call.from_user.id,
                            images=pending.get("images"))


@router.callback_query(F.data == "check:cancel")
async def cb_check_cancel(call: CallbackQuery, state: FSMContext):
    """Bekor qilindi: hech qanday limit yoki to'lov sarflanmaydi."""
    pending = _pending(call.message.chat.id)
    _PENDING.pop(call.message.chat.id, None)
    lang = (pending or {}).get("lang") or await _lang(call.from_user.id)
    await state.clear()
    try:
        await call.message.edit_text(t("check_cancelled", lang))
    except Exception:
        pass
    await call.answer()


async def _analyze_and_send(message: Message, state: FSMContext, lang, text,
                            from_image=False, waiting=None, keep_state=False,
                            pages=None, cache_key=None, confirmed=False,
                            user_id=None, images=None):
    uid = int(user_id or message.from_user.id)
    data = await state.get_data()
    topic = str(data.get("check_topic") or "")
    # Tasdiqlash kartasi: foydalanuvchi nechta bepul qolganini ko'radi va
    # tasdiqlagach limit/to'lov olinadi.
    if not data.get("check_quota") and not confirmed:
        await _ask_confirm(message, state, lang, uid, text, topic, from_image,
                           waiting, keep_state, pages, cache_key, images=images)
        return
    # Esse tekshirish ham xizmat: kunlik bepul limit tugasa pulli bo'ladi.
    # Albom sahifalari qayta tekshirilganda limit ikkinchi marta olinmaydi.
    if not data.get("check_quota"):
        quota = await db.reserve_service(uid, "check")
        if not quota["ok"]:
            await message.answer(daily_limit_message(quota, "check", lang),
                                 reply_markup=balance_kb(lang))
            return
        await state.update_data(
            check_quota=True, check_paid=0 if quota["free"] else quota["price"])
    if waiting is None:
        waiting = await message.answer(t("check_waiting", lang))
    if images and not str(text or "").strip():
        # Tasdiqlangandan keyingina varaqlar o'qiladi (tokenlar endi sarflanadi).
        text, error_key, error_kwargs = await _read_album(message, lang, images)
        if not str(text or "").strip():
            # O'qilmadi: olingan kunlik birlik (va to'lov) qaytariladi.
            fresh = await state.get_data()
            try:
                await db.refund_service(uid, "check",
                                        int(fresh.get("check_paid") or 0))
                await state.update_data(check_quota=False, check_paid=0)
            except Exception as exc:
                print(f"[check] limitni qaytarib bo'lmadi: {exc}", flush=True)
            note = t(error_key, lang, **error_kwargs)
            try:
                await waiting.edit_text(note, reply_markup=_retry_kb(lang))
            except Exception:
                await message.answer(note, reply_markup=_retry_kb(lang))
            if keep_state:
                # Keyingi varaq kelganda oldingi sahifalar bilan birlashsin.
                _remember_pages(message.chat.id, pages, waiting)
            return
    print(f"[check] matn: {essay_checker.word_count(text)} so'z (rasm={from_image})", flush=True)
    try:
        report = await essay_checker.analyze_essay(text, lang, topic, from_image=from_image,
                                                  cache_key=cache_key)
    except Exception as exc:
        # Kutilmagan xato ham foydalanuvchini javobsiz qoldirmasligi kerak.
        import traceback
        print(f"[check] tahlil kutilmagan xatosi: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        report = None
    if not report:
        import ai_api
        reason = getattr(ai_api, "LAST_ERROR", "") or ""
        print(f"[check] hisobot olinmadi: {reason}", flush=True)
        # AI javob bera olmadi: olingan kunlik birlik (va to'lov) qaytariladi.
        try:
            await db.refund_service(uid, "check",
                                    int(data.get("check_paid") or 0))
            await state.update_data(check_quota=False, check_paid=0)
        except Exception as exc:
            print(f"[check] limitni qaytarib bo'lmadi: {exc}", flush=True)
        try:
            await waiting.edit_text(t("check_ai", lang), reply_markup=_retry_kb(lang))
        except Exception:
            await message.answer(t("check_ai", lang), reply_markup=_retry_kb(lang))
        return
    if report.get("not_graded"):
        # Yolg'on past ball ko'rsatilmaydi: halol «baholab bo'lmadi» xabari.
        print(f"[check] baholanmadi: {report.get('reason')}", flush=True)
        body = essay_checker.format_report(report, lang)
        try:
            await waiting.edit_text(body, parse_mode=None, reply_markup=_retry_kb(lang))
        except Exception:
            await message.answer(body, parse_mode=None, reply_markup=_retry_kb(lang))
        if keep_state:
            # Sahifalar saqlanadi: keyingi varaq kelganda hammasi qayta ko'riladi.
            _remember_pages(message.chat.id, pages, waiting)
        return

    body = essay_checker.format_report(report, lang)
    parts = split_text(body, 3500) or [body]
    kb = _retry_kb(lang)
    for index, part in enumerate(parts):
        markup = kb if index == len(parts) - 1 else None
        if index == 0:
            try:
                await waiting.edit_text(part, parse_mode=None, reply_markup=markup)
                continue
            except Exception:
                pass
        await message.answer(part, parse_mode=None, reply_markup=markup)
    if keep_state:
        # Rasm bilan tekshirildi: holat saqlanadi va sahifalar eslab qolinadi,
        # shunda keyingi varaq kelganda yakuniy javob hammasi bo'yicha yangilanadi.
        _remember_pages(message.chat.id, pages, waiting)
        await state.set_state(Check.essay)
    else:
        _PAGES.pop(message.chat.id, None)
        await state.clear()
