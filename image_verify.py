"""Yuklab olingan rasm mavzuga chindan mos kelishini AI vision bilan tekshirish.

Fayl nomi, Commons tegi yoki Wikidata bayonoti «rasm shu mavzuga tegishli»
deb ko'rsatishi mumkin, lekin rasmning o'zi boshqa narsani ko'rsatishi mumkin:
shaxs nomidagi ko'cha, maktab binosi, gerb, umumiy stok abstraksiya. Shuning
uchun yuklab olingan har bir fotosurat vision modelga ko'rsatiladi va faqat
«ha» degan rasm slaydga qo'yiladi. Model javob bermasa (kalit yo'q, limit
tugagan) qaror qabul qilinmaydi — `None` qaytadi va eski metadata tekshiruvi
kuchda qoladi.
"""
import asyncio
import hashlib
import io
import json
import os
import re
import time

# Vision so'rovi uchun rasm kichraytiriladi: 768 px tomoni mazmunni aniqlashga
# yetadi, lekin token va vaqtni tejaydi (slaydga baribir asl fayl qo'yiladi).
MAX_SIDE = 640
JPEG_QUALITY = 74

# Bir vaqtda bitta vision so'rovi: kam kvota va 256 MB RAM cheklovi uchun.
_GATE = asyncio.Semaphore(1)

# Bir xil rasm + mavzu qayta tekshirilmaydi (bitta taqdimotda takroriy
# nomzodlar ko'p uchraydi).
_CACHE = {}
_CACHE_MAX = 240
_CACHE_TTL = 6 * 3600

# Vision kaliti topilmasa 10 daqiqa qayta urinmaymiz: har slaydda bo'sh
# urinish taqdimotni sekinlashtiradi.
_NO_VISION_UNTIL = 0.0

_LAST = {"key": "", "model": ""}

# Kalitdagi modellar ro'yxati har rasm uchun qayta so'ralmaydi: `/models`
# so'rovi har tekshiruvda tarmoqqa chiqib, taqdimotni sekinlashtirardi.
_MODELS_CACHE = {}
_MODELS_TTL = 600


def _prompt(topic, label, lang):
    """Bir xil, qat'iy formatdagi savol: faqat JSON javob."""
    subject = re.sub(r"\s+", " ", str(topic or "")).strip()
    heading = re.sub(r"\s+", " ", str(label or "")).strip()
    lines = [
        "You are choosing a photo for a presentation slide.",
        f"Presentation topic: {subject}",
    ]
    if heading and heading.casefold() != subject.casefold():
        lines.append(f"Slide heading: {heading}")
    lines += [
        "",
        "Does this picture directly show the presentation topic"
        + (f" or the slide heading's subject" if heading else "") + "?",
        "Answer with JSON only: {\"match\": \"yes\" or \"no\", \"what\": \"what the picture shows in 3-6 words\"}",
        "",
        "Rules:",
        "- \"yes\" only when the picture itself shows the topic (the person, object, "
        "process, place or event named by the topic).",
        "- \"no\" for logos, coats of arms, flags, maps, diagrams, charts, screenshots, "
        "book covers, posters, generic decoration or abstract stock backgrounds.",
        "- \"no\" when the picture shows something that merely shares the name: a street, "
        "school, district, building or company named after the topic, or a place with "
        "the same name as a person or event.",
        "- A portrait or statue of the topic is \"yes\"; a random person is \"no\".",
        "- The caption text inside the picture does not matter, only its content.",
    ]
    if str(lang or "").lower() == "uz":
        lines.append("- Javob faqat yuqoridagi JSON bo'lsin.")
    return "\n".join(lines)


def _prepare(path):
    """Rasmni vision uchun kichik JPEG'ga aylantiradi."""
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as source:
            # draft() JPEG'ni to'g'ridan-to'g'ri kichik o'lchamda dekodlaydi:
            # katta foto 256 MB RAM'li serverda xotirani to'ldirib qo'yardi.
            try:
                source.draft("RGB", (MAX_SIDE, MAX_SIDE))
            except Exception:
                pass
            source.load()
            try:
                source = ImageOps.exif_transpose(source)
            except Exception:
                pass
            image = source.convert("RGB")
            longest = max(image.size)
            if longest > MAX_SIDE:
                ratio = MAX_SIDE / float(longest)
                image = image.resize((max(1, int(image.width * ratio)),
                                      max(1, int(image.height * ratio))), Image.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        return buffer.getvalue()
    except Exception as exc:
        print(f"[image_verify] rasm tayyorlanmadi: {type(exc).__name__}: {exc}", flush=True)
        return b""


def _parse(text):
    """Javobdan ha/yo'q qarorini ajratadi; tushunarsiz javob — None."""
    raw = str(text or "").strip()
    if not raw:
        return None
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
        except Exception:
            data = None
        if isinstance(data, dict):
            value = str(data.get("match") or data.get("mos") or data.get("answer") or "").strip().lower()
            if value in ("yes", "true", "ha", "да", "1"):
                return True
            if value in ("no", "false", "yo'q", "yoq", "нет", "0"):
                return False
    low = re.sub(r"[^a-zа-яё'ʻ’ ]", " ", raw.casefold())
    if re.search(r"\b(no|yo'q|yoq|нет)\b", low):
        return False
    if re.search(r"\b(yes|ha|да)\b", low):
        return True
    return None


def _cache_get(key):
    entry = _CACHE.get(key)
    if not entry:
        return None
    if time.time() - entry[1] > _CACHE_TTL:
        _CACHE.pop(key, None)
        return None
    return entry[0]


def _cache_put(key, value):
    if len(_CACHE) >= _CACHE_MAX:
        oldest = min(_CACHE, key=lambda name: _CACHE[name][1])
        _CACHE.pop(oldest, None)
    _CACHE[key] = (value, time.time())


def _google_rows():
    """Vision (rasmni ko'rish) qo'llaydigan faol kalitlar."""
    try:
        import ai_pool
        rows = []
        for item in ai_pool.keys(active_only=True):
            provider = str(item.get("provider") or "")
            base = str(item.get("base_url") or "")
            if provider == "google" or "generativelanguage" in base:
                # `ai_pool` ustunlari `label` deb ataladi; vision qatlami `name`
                # kutadi (log va modelni eslash uchun).
                item = dict(item)
                item["name"] = item.get("label") or provider
                rows.append(item)
        return rows
    except Exception as exc:
        print(f"[image_verify] AI kalitlari olinmadi: {type(exc).__name__}: {exc}", flush=True)
        return []


async def _models_for(row):
    """Kalitdagi jonli modellar, sinalgan vision modellari birinchi."""
    cache_key = str(row.get("api_key") or row.get("name") or "")
    cached = _MODELS_CACHE.get(cache_key)
    if cached and time.time() - cached[1] < _MODELS_TTL:
        live = list(cached[0])
    else:
        live = await _live_models(row)
        _MODELS_CACHE[cache_key] = (list(live), time.time())
    try:
        from essay_checker import VISION_MODELS
    except Exception:
        VISION_MODELS = ("gemini-2.5-flash", "gemini-flash-lite-latest")
    ordered = [model for model in VISION_MODELS if not live or model in live]
    ordered += [model for model in live if model not in ordered]
    key = str(row.get("name") or "")
    model = str(_LAST.get("model") or "")
    if _LAST.get("key") == key and model in ordered:
        ordered.remove(model)
        ordered.insert(0, model)
    return ordered


async def _live_models(row):
    """Provayder katalogidagi haqiqiy modellar (nomi eskirgan bo'lsa ham)."""
    try:
        import ai_api
        ref = {
            "name": row.get("name") or row.get("label") or "Google",
            "base_url": row.get("base_url") or "",
            "api_key": row.get("api_key") or "",
            "type": "google",
            "models": [],
        }
        return await ai_api._models_for_api(ref) or []
    except Exception:
        return []


async def verify(path, topic, label="", lang="uz", timeout=25):
    """Rasm mavzuga mosmi: True / False, yoki None (vision mavjud emas)."""
    global _NO_VISION_UNTIL
    global _LAST
    if not path or not topic or not os.path.isfile(path):
        return None
    if time.time() < _NO_VISION_UNTIL:
        return None
    scope = f"{topic}\n{label}".casefold().strip()
    key = hashlib.sha1(scope.encode("utf-8", "ignore") + b"|" + _file_digest(path)).hexdigest()
    cached = _cache_get(key)
    if cached is not None:
        return cached
    data = await asyncio.to_thread(_prepare, path)
    if not data:
        return None
    rows = _google_rows()
    if not rows:
        _NO_VISION_UNTIL = time.time() + 600
        print("[image_verify] vision kaliti yo'q — rasm AI bilan tekshirilmadi", flush=True)
        return None
    try:
        import essay_checker
    except Exception as exc:
        print(f"[image_verify] vision moduli yuklanmadi: {type(exc).__name__}", flush=True)
        return None
    question = _prompt(topic, label, lang)
    async with _GATE:
        for row in rows:
            for model in await _models_for(row):
                try:
                    if essay_checker._vision_skipped(row, model):
                        continue
                except Exception:
                    pass
                try:
                    text, _, _served = await essay_checker._vision_call(
                        row, model, data, "image/jpeg", question, total=timeout)
                except Exception as exc:
                    print(f"[image_verify] {model}: {type(exc).__name__}", flush=True)
                    continue
                verdict = _parse(text)
                if verdict is None:
                    continue
                _LAST = {"key": str(row.get("name") or ""), "model": model}
                _cache_put(key, verdict)
                print(f"[image_verify] {'mos' if verdict else 'mos emas'}: "
                      f"{os.path.basename(path)} ← {model}", flush=True)
                return verdict
    # Hech bir model qaror bermadi: metadata tekshiruvi kuchda qoladi.
    return None


def _file_digest(path):
    try:
        with open(path, "rb") as handle:
            return hashlib.sha1(handle.read()).digest()
    except Exception:
        return b""


def vision_available():
    """Vision kaliti bor-yo'qligini tez aytadi (test va log uchun)."""
    return bool(_google_rows())
