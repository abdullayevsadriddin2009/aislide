import asyncio
import gc
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery, BufferedInputFile
from aiogram.fsm.context import FSMContext
import config
import database as db
from texts import t, daily_limit_message
from states import Creation
from services import (SERVICES, service_name, ALL_LANGS, document_pages,
                      slide_body_count, slide_image_total)
from keyboards import (option_kb_for, confirm_kb, main_kb, option_label,
                       languages_kb, format_kb, template_kb, slide_count_kb, subjects_kb,
                       alphabet_kb, slide_format_kb, balance_kb)
from designs import (subject_name, detect_subject_key, lang_full_name, SLIDE_COUNTS,
                     design_name, DESIGNS, DESIGN_KEYS, SUBJECT_KEYS)
from ai_api import (generate, generate_slides_structured, get_last_error, search_images, download_image,
                    image_grade, related_keywords)
from pptx_generator import generate_pptx
from docx_generator import generate_docx
from alphabet import slides_to_new_alphabet, to_new_alphabet

router = Router()


def _release_memory():
    """Bo'sh xotirani OS'ga qaytaradi (Linux/alwaysdata).

    glibc bo'shatilgan bloklarni jarayonda ushlab turadi; katta rasmlar bilan
    ishlagandan keyin malloc_trim chaqirilmasa RSS o'sib borib 256 MB limitda
    OOM beradi.
    """
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def _menu_target(text):
    """Asosiy menyu tugmasi matni bo'lsa — qaysi bo'lim ekanini qaytaradi."""
    try:
        from handlers.user import _menu_action_for
        return _menu_action_for(str(text or "").strip())
    except Exception:
        return None


@router.message(F.text.func(lambda text: bool(_menu_target(text))))
async def menu_shortcut(message: Message, state: FSMContext):
    """Yaratish oqimining istalgan qadamida asosiy menyu tugmasi ishlaydi.

    Ilgari «🚀 Yaratishni boshlash» yoki «💰 Balans» tugmasi mavzu o'rniga
    yozilib qolardi: handler matnni mavzu deb qabul qilardi.
    """
    from handlers.user import handle_menu_action
    await handle_menu_action(message, state)


def _persist_file(order_id, content, filename):
    """Hujjatni DATA_DIR/files ga saqlaydi — Mini App'da istalgan vaqtda yuklab olinadi."""
    try:
        import os
        folder = os.path.join(config.DATA_DIR, "files")
        os.makedirs(folder, exist_ok=True)
        ext = os.path.splitext(str(filename))[1] or ".docx"
        path = os.path.join(folder, f"{int(order_id)}{ext}")
        with open(path, "wb") as handle:
            handle.write(content)
        return path
    except Exception as exc:
        print(f"[creation] faylni saqlab bo'lmadi: {exc}", flush=True)
        return None


async def _upload_copy(order_id, content, filename):
    """Hujjatning doimiy nusxasini HF bucketga yuklaydi (sozlangan bo'lsa).

    Lokal disk vaqtinchalik bo'lgani uchun havola bazaga yoziladi va Mini App
    fayl o'chganidan keyin ham shu havoladan yuklab olish imkonini beradi.
    """
    try:
        import storage
        if not order_id or not storage.enabled():
            return ""
        key = f"documents/{int(order_id)}/{filename}"
        return await asyncio.to_thread(storage.upload_bytes, content, key) or ""
    except Exception as exc:
        print(f"[creation] HF S3 nusxa xatosi: {exc}", flush=True)
        return ""



def _slide_count_prompt(lang):
    prompts = {
        "uz": "📊 Nechta slaydli taqdimot kerak? Dizaynni keyingi bosqichda tanlaysiz.",
        "ru": "📊 Сколько слайдов должно быть в презентации? Дизайн выберете на следующем шаге.",
        "en": "📊 How many slides should the presentation contain? You will choose the design next.",
        "tr": "📊 Sunum kaç slayt içersin? Tasarımı bir sonraki adımda seçeceksiniz.",
        "de": "📊 Wie viele Folien soll die Präsentation enthalten? Das Design wählen Sie im nächsten Schritt.",
        "fr": "📊 Combien de diapositives doit contenir la présentation ? Vous choisirez le design à l’étape suivante.",
    }
    return prompts.get(lang, prompts["en"])


def _slide_design_prompt(lang):
    total = len(DESIGN_KEYS)
    prompts = {
        "uz": f"🎨 Taqdimot shablonini tanlang ({total} ta variant). Har bir shablon siz tanlagan slayd sonida ishlaydi.",
        "ru": f"🎨 Выберите шаблон презентации (вариантов: {total}). Каждый шаблон работает с выбранным количеством слайдов.",
        "en": f"🎨 Choose a presentation template ({total} options). Every template supports your selected slide count.",
        "tr": f"🎨 Sunum şablonunu seçin ({total} seçenek). Her şablon seçtiğiniz slayt sayısını destekler.",
        "de": f"🎨 Wählen Sie eine Präsentationsvorlage ({total} Varianten). Jede Vorlage unterstützt die gewählte Folienzahl.",
        "fr": f"🎨 Choisissez un modèle de présentation ({total} options). Chaque modèle prend en charge le nombre de diapositives choisi.",
    }
    return prompts.get(lang, prompts["en"])

async def _collect_images(topic, slides_content, total=5, lang="uz"):
    """Download one distinct topic-matched photo per slide, cover included.

    Each slide title is searched on its own and the topic is searched as a wider
    pool, so a deck of six slides gets six different photos instead of the same two
    repeated. The returned list starts with the cover photo, then one photo per
    body slide in slide order; ``generate_pptx`` maps it by position.
    """
    import tempfile, os, textwrap, asyncio, re
    from PIL import Image, ImageDraw, ImageFont
    from urllib.parse import unquote

    tmpdir = tempfile.mkdtemp(prefix="pptx_imgs_")
    topic_text = str(topic or "").strip()

    # IMAGE_LITE rejimi: real rasm yuklab olmaydi, mavzuga mos generativ vizual
    # yaratadi. 256 MB RAM cheklovida (alwaysdata free plan) Wikimedia Commons
    # rasm yuklab olish OOM beradi. Generativ vizual xotira oqimini keskin
    # kamaytiradi va slaydlarga mavzuga oid rasm qo'yadi.
    if getattr(config, "IMAGE_LITE", False):
        paths = []
        slide_slots = max(1, len([s for s in (slides_content or []) if isinstance(s, dict)]))
        for index in range(1 + slide_slots):
            path = _generate_lite_visual(tmpdir, topic_text, index, lang)
            paths.append(path)
        return paths
    titles = [str(item.get("title") or "").strip()
              for item in (slides_content or []) if isinstance(item, dict)]
    titles = [title for title in titles if len(title) >= 3]
    # Section headings carry no subject of their own: "Xulosa" or "Tahlil" is where
    # a search engine returns logic diagrams and stock charts, which is how
    # unrelated pictures used to reach a slide.
    headings = {
        "xulosa", "kirish", "mundarija", "reja", "tahlil", "natijalar", "adabiyotlar",
        "mavzu", "asosiy qism", "savol", "savollar", "test", "amaliyot", "zhulosa",
        "conclusion", "introduction", "contents", "summary", "analysis", "results",
        "введение", "заключение", "содержание", "анализ", "выводы", "итоги",
        "giriş", "sonuç", "içindekiler", "einleitung", "fazit", "inhalt",
        "sommaire", "conclusion", "résumé",
    }
    titles = [title for title in titles
              if title.casefold().strip(" .,:;!?") not in headings]
    slide_slots = max(1, len(titles))

    queries = [query for query in ([topic_text] + titles) if len(query) >= 3][:12]
    if not queries:
        queries = [topic_text or str(lang)]

    # Uzun mavzu (10-20 so'z) rasm fayli nomida deyarli aynan uchramaydi, shuning
    # uchun qidiruv bo'sh qaytib, slaydlar rasmsiz qolardi. Mavzuning o'z
    # so'zlaridan qisqa birikmalar tuzamiz — tarjima emas, foydalanuvchi
    # yozgan so'zlarning o'zi.
    if len(topic_text.split()) > 6:
        words = [w for w in re.findall(r"[^\W\d_]{4,}", topic_text.casefold())][:9]
        for start in range(0, max(1, len(words) - 2), 2):
            part = " ".join(words[start:start + 3]).strip()
            if len(part) >= 3 and part not in queries:
                queries.append(part)
        queries = queries[:18]

    # Every photo is searched with exactly the words the user gave us: the topic and
    # the slide titles as they are written, never a translation or an AI paraphrase.
    keywords = list(queries)

    # Same-language words for the subject itself: the phrase's own words plus the
    # article titles this Wikipedia suggests for them. They are the second wave,
    # used only where the topic as written has no pictures.
    topic_terms = [topic_text or str(lang)]
    try:
        for extra in await related_keywords(topic_text, lang):
            if extra and extra.casefold() not in {term.casefold() for term in topic_terms}:
                topic_terms.append(extra)
    except Exception as exc:
        print(f"[creation] keyword expansion failed: {exc}", flush=True)

    async def search(query, keyword, count, use_wiki=False):
        try:
            return await search_images(query, count=count, keywords=keyword,
                                       use_wiki=use_wiki, lang=lang) or []
        except Exception as exc:
            print(f"[creation] search_images failed for {query!r}: {exc}", flush=True)
            return []

    def grade_rank(url):
        grade = image_grade(url)
        return 0 if grade == "A" else (1 if grade == "B" else 2)

    # The subject first: the article's own lead image and a pool of its pictures,
    # then one group of pictures per slide title.
    cover_urls, *pool_groups = await asyncio.gather(
        search(topic_text, keywords[0], 5, use_wiki=True),
        *(search(term, term, 10) for term in topic_terms[:4]),
    )
    topic_pool = sorted(dict.fromkeys(url for group in pool_groups for url in (group or [])),
                        key=grade_rank)
    # Har bir slayd uchun sarlavhadan tashqari uning asosiy entitetlari ham
    # qidiriladi: "Tahlil va natijalar" kabi sarlavha o'zi bo'yicha foto
    # topmaydi, Wikipedia taklif qilgan aniq nom esa mavzuning obyektiga olib
    # boradi. Nomlar tarjima qilinmaydi — foydalanuvchi tilidagi Vikipediya
    # bergan nomlar ishlatiladi.
    try:
        guesses = await asyncio.gather(
            *(related_keywords(title, lang, limit=4) for title in titles),
            return_exceptions=True)
    except Exception as exc:
        print(f"[creation] entitet qidiruvi ishlamadi: {exc}", flush=True)
        guesses = []
    used_terms = {str(query).casefold() for query in queries}
    entity_budget = 12
    slide_terms = []
    for index, title in enumerate(titles):
        terms = [title]
        guess = guesses[index] if index < len(guesses) else None
        if not isinstance(guess, Exception) and guess:
            for term in guess:
                candidate = re.sub(r"\s+", " ", str(term or "")).strip(" .,:;!?\"'")
                if (len(candidate) < 5 or candidate.casefold() in used_terms
                        or entity_budget <= 0):
                    continue
                used_terms.add(candidate.casefold())
                terms.append(candidate)
                entity_budget -= 1
                if len(terms) >= 3:
                    break
        slide_terms.append(terms)

    flat_searches = [search(term, term, 6) for terms in slide_terms for term in terms]
    flat_results = await asyncio.gather(*flat_searches) if flat_searches else []
    groups, cursor = [], 0
    for terms in slide_terms:
        merged = []
        for _term in terms:
            merged.extend(flat_results[cursor] or [])
            cursor += 1
        groups.append(list(dict.fromkeys(merged)))

    used, slot_urls = set(), []

    def take(candidates, grades=("A", "B")):
        for url in candidates or []:
            if url and url not in used and image_grade(url) in grades:
                used.add(url)
                return url
        return None

    # A photo confirmed to show the subject gets the cover; one that carries the
    # topic in its file name is the second choice, themed artwork the last.
    cover_url = (take(cover_urls, ("A",)) or take(topic_pool, ("A",))
                 or take(cover_urls) or take(topic_pool))
    for group in groups:
        # The deck's own subject first: a picture found through a heading such as
        # "Tahlil va natijalar" is what put unrelated photos into slides. A
        # heading's picture is used when it is verified for that subject ("A"),
        # otherwise the topic pool supplies the photo.
        slot_urls.append(take(topic_pool) or take(group, ("A",)) or take(group))

    # Slides that found nothing borrow a different photo from the topic pool or
    # from the leftovers of the other slides, so photos repeat only when the topic
    # really has fewer pictures than the deck has slides.
    leftovers = []
    for group in list(groups) + [topic_pool, cover_urls]:
        leftovers.extend(url for url in (group or []) if url)
    # Confirmed photos come first, topic-named ones after them: requiring a
    # Wikidata "depicts" statement for every slide left whole decks without any
    # photo, which is worse than a looser but still on-topic picture.
    leftovers = sorted(dict.fromkeys(leftovers),
                       key=lambda url: 0 if image_grade(url) == "A" else 1)
    if cover_url and image_grade(cover_url) not in ("A", "B"):
        cover_url = take(leftovers)
    for index, url in enumerate(slot_urls):
        if url and image_grade(url) not in ("A", "B"):
            slot_urls[index] = None
    for index in range(len(slot_urls)):
        if not slot_urls[index]:
            # Faqat tasdiqlangan (A) yoki nomida mavzu so'zi bor (B) rasm.
            # Tasdiqlanmagan surat noto'g'ri rasm degani.
            slot_urls[index] = take(leftovers)

    distinct = len({url for url in ([cover_url] + slot_urls) if url})
    if distinct < min(5, 1 + slide_slots):
        # The topic as written does not have enough pictures: search its
        # same-language keywords and synonyms before any slide goes without a
        # photo. The words are the user's own or the ones Wikipedia itself offers,
        # never a translation.
        topic_words = [word for word in re.findall(r"[^\W\d_]{4,}", topic_text.casefold())]

        def on_subject(url):
            """A related-title photo must still name the deck's own subject.

            A suggestion such as "Vatan urushi ordeni" is a real subject in the
            same language, but its medal is not a picture of "vatan"; the word in
            the file name is the cheap proof that the photo belongs to the deck.
            """
            name = unquote(str(url)).casefold()
            return not topic_words or any(word in name for word in topic_words)

        for term in topic_terms[1:6]:
            leftovers.extend(url for url in await search(term, term, 10)
                             if image_grade(url) in ("A", "B") and on_subject(url))
        if not leftovers:
            for term in topic_terms[:4]:
                leftovers.extend(url for url in await search(term, term, 12)
                                 if on_subject(url))
        leftovers = sorted(dict.fromkeys(leftovers), key=grade_rank)
        for index in range(len(slot_urls)):
            if not slot_urls[index]:
                slot_urls[index] = take(leftovers)
        if not cover_url:
            cover_url = take(leftovers)

    ordered_urls = []
    for url in [cover_url] + slot_urls:
        if url:
            ordered_urls.append(url)

    # Rasmlar ketma-ket yuklanadi: 256 MB RAM'li serverda ikki foto birga
    # dekodlansa ham xotira cho'qqisi limitdan oshib ketardi. Ketma-ket rejimda
    # har bir foto qayta ishlangach xotira OS'ga qaytariladi.
    gate = asyncio.Semaphore(1)

    async def download_one(index, url):
        path = os.path.join(tmpdir, f"img_{index}.jpg")
        try:
            async with gate:
                ok = await download_image(url, path)
            if not ok or not os.path.isfile(path) or os.path.getsize(path) < 1000:
                return None
            # HTTP 200 responses can still contain HTML/error pages instead of an
            # image; verify the bytes before passing the file to python-pptx.
            with Image.open(path) as image:
                if image.width < 640 or image.height < 360:
                    return None
                image.verify()
            return path
        except Exception as exc:
            print(f"[creation] image download failed/invalid: {exc}", flush=True)
            return None
        finally:
            _release_memory()

    downloaded = {}
    for index, url in enumerate(ordered_urls):
        path = await download_one(index, url)
        if path:
            downloaded[index] = path

    # A photo that failed to download (rate limit, broken file) is replaced by the
    # next unused photo of the topic instead of turning that slide into artwork.
    spare = []
    for url in leftovers:
        if url and url not in ordered_urls and url not in spare:
            spare.append(url)
    for index in range(len(ordered_urls)):
        if index in downloaded:
            continue
        while spare:
            path = await download_one(index, spare.pop(0))
            if path:
                downloaded[index] = path
                break

    # Yuklab olingan har bir foto AI vision bilan tekshiriladi: fayl nomi va
    # Commons tegi mavzuga mos bo'lsa ham, rasmning o'zi boshqa narsani
    # ko'rsatishi mumkin (shaxs nomidagi ko'cha, maktab binosi, gerb). Mos
    # bo'lmagan foto mavzuning boshqa fotosi bilan almashtiriladi; topilmasa
    # o'sha slaydda rasm qoldirilmaydi.
    try:
        import image_verify
        verify_image = image_verify.verify
    except Exception as exc:
        print(f"[creation] vision tekshiruvi yuklanmadi: {exc}", flush=True)
        verify_image = None
    labels = [topic_text] + list(titles[:slide_slots])

    async def approve(index):
        """Rasmni vision bilan tasdiqlaydi, nomuvofiqini almashtiradi."""
        if verify_image is None or index not in downloaded:
            return True
        label = labels[index] if index < len(labels) else topic_text
        verdict = await verify_image(downloaded[index], topic_text, label, lang)
        if verdict is not False:
            return True
        while spare:
            # Nomzod bir xil fayl nomiga yoziladi: rad etilgan rasmning o'rni
            # yangi foto bilan almashadi.
            alt = await download_one(index, spare.pop(0))
            if not alt:
                continue
            verdict = await verify_image(alt, topic_text, label, lang)
            if verdict is not False:
                return True
        print(f"[creation] mavzuga mos rasm topilmadi: {str(label)[:60]}", flush=True)
        return False

    checked_indexes = [index for index in range(1 + slide_slots) if index in downloaded]
    checked = []
    for index in checked_indexes:
        checked.append(await approve(index))
        _release_memory()
    approved = dict(zip(checked_indexes, checked))

    # Rasm qolmagan slaydlar uchun qo'shimcha nomzodlar: bular metadata bo'yicha
    # to'liq tasdiqlanmagan (masalan Commonsda mavzu so'zi tegida uchragan)
    # suratlar. Ular faqat vision aniq «ha» desa qo'yiladi — shubhali rasm
    # hech qachon slaydga chiqmaydi.
    missing = [index for index in range(1 + slide_slots) if not approved.get(index)]
    if verify_image is not None and missing:
        async def fill(index):
            label = labels[index] if index < len(labels) else topic_text
            for _attempt in range(3):
                if not spare:
                    return
                candidate_url = spare.pop(0)
                alt = await download_one(index, candidate_url)
                if not alt:
                    continue
                if await verify_image(alt, topic_text, label, lang) is True:
                    approved[index] = True
                    return

        for index in missing:
            await fill(index)
            _release_memory()
    ready = sum(1 for ok in approved.values() if ok)
    print(f"[creation] rasm tayyor: {ready}/{1 + slide_slots} slayd uchun", flush=True)
    # Yuklash va tekshirish tugadi: PIL keshi va bo'sh obyektlar xotirani
    # ushlab turmasin.
    _release_memory()
    fallback_path = None

    def fallback_visual():
        """Themed abstract artwork: better than an unrelated photo."""
        nonlocal fallback_path
        if fallback_path:
            return fallback_path
        try:
            width, height = 1600, 900
            canvas = Image.new("RGB", (width, height), (20, 32, 50))
            draw = ImageDraw.Draw(canvas)
            draw.ellipse((1030, -180, 1770, 560), outline=(201, 162, 39), width=12)
            draw.ellipse((1100, -110, 1690, 480), outline=(104, 125, 151), width=5)
            draw.rounded_rectangle((80, 90, 1520, 810), radius=38, outline=(201, 162, 39), width=4)
            try:
                font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
                title_font = ImageFont.truetype(font_path, 62)
                label_font = ImageFont.truetype(font_path, 28)
            except Exception:
                title_font = label_font = ImageFont.load_default()
            title = topic_text or "Educational presentation"
            lines = textwrap.wrap(title, width=30)[:4]
            y = 285 if len(lines) <= 2 else 220
            for line in lines:
                draw.text((145, y), line, font=title_font, fill=(255, 255, 255), stroke_width=1, stroke_fill=(20, 32, 50))
                y += 83
            labels = {
                "uz": "MAVZUGA OID VIZUAL", "ru": "ВИЗУАЛИЗАЦИЯ ТЕМЫ", "en": "TOPIC VISUAL",
                "tr": "KONU GÖRSELİ", "de": "THEMENVISUALISIERUNG", "fr": "VISUEL DU SUJET",
            }
            draw.text((145, 690), labels.get(str(lang).lower(), labels["en"]), font=label_font, fill=(201, 162, 39))
            path = os.path.join(tmpdir, "topic_visual.jpg")
            canvas.save(path, "JPEG", quality=90)
            fallback_path = path
        except Exception as exc:
            print(f"[creation] fallback image generation failed: {exc}", flush=True)
        return fallback_path

    # Cover first, then one entry per body slide, joyi saqlangan holda: mos rasm
    # topilmagan slaydda foto o'rniga dizaynning "rasm joyi" ko'rsatiladi va
    # boshqa slaydning surati o'sha yerga ko'chirilmaydi.
    paths = []
    for index in range(1 + slide_slots):
        path = downloaded.get(index) if approved.get(index, False) else None
        if not path and index == 0:
            # Muqova hech qachon bo'sh qolmaydi: mavzu nomi yozilgan vizual.
            path = fallback_visual()
        paths.append(path)
    return paths


def _generate_lite_visual(tmpdir, topic_text, index, lang):
    """Generative lite visual for IMAGE_LITE mode.

    Creates a themed abstract image for each slide without downloading from Wikimedia Commons.
    Uses different colors per slide so slides in a deck have distinct visuals.
    """
    import os, textwrap, random
    from PIL import Image, ImageDraw, ImageFont
    try:
        # Set a seed based on slide index and topic for consistent but different visuals
        random.seed(f"aislide_lite_{index}_{topic_text[:30]}")
        width, height = 1600, 900
        # Use a dark academic color palette
        bg_colors = [(20, 32, 50), (32, 50, 70), (40, 55, 80), (20, 40, 60), (30, 50, 90)]
        fg_colors = [(201, 162, 39), (104, 125, 151), (233, 165, 115), (242, 175, 130)]
        canvas = Image.new("RGB", (width, height), bg_colors[index % len(bg_colors)])
        draw = ImageDraw.Draw(canvas)
        # Draw decorative elements
        n_elements = 3 + (index % 4)
        for _ in range(n_elements):
            x1 = random.randint(100, 700)
            y1 = random.randint(-300, 300)
            x2 = random.randint(900, 1500)
            y2 = random.randint(600, 1200)
            color = fg_colors[index % len(fg_colors)]
            draw.ellipse((x1, y1, x2, y2 + random.randint(0, 100)), outline=color, width=random.randint(2, 8))
        # Draw a rounded rect like the original fallback
        draw.rounded_rectangle((80, 90, width - 80, height - 90), radius=38, outline=fg_colors[0], width=4)
        # Add topic text
        try:
            font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            title_font = ImageFont.truetype(font_path, 50)
            label_font = ImageFont.truetype(font_path, 24)
        except Exception:
            title_font = label_font = ImageFont.load_default()
        title = topic_text or "Presentation"
        # Different position per slide
        positions = [150, 200, 250, 300, 350]
        y = positions[min(index, 4)]
        lines = textwrap.wrap(title, width=40)[:3]
        for line in lines:
            draw.text((150, y), line, font=title_font, fill=(255, 255, 255), stroke_width=1)
            y += 70
        # Add slide label
        labels = {
            "uz": "SLIDE", "ru": "СЛАЙД", "en": "SLIDE",
            "tr": "SLAYF", "de": "FOLIE", "fr": "DIAPORAMA",
        }
        slide_label = labels.get(str(lang).lower(), "SLIDE") + " " + str(index + 1)
        draw.text((150, height - 80), slide_label,
                   font=label_font, fill=fg_colors[0])
        path = os.path.join(tmpdir, f"lite_img_{index}.jpg")
        canvas.save(path, "JPEG", quality=85)
        return path
    except Exception as exc:
        print(f"[creation] lite visual generation failed: {exc}", flush=True)
        # Fallback to a minimal image
        try:
            path = os.path.join(tmpdir, f"lite_img_{index}_fallback.jpg")
            canvas = Image.new("RGB", (400, 300), (20, 32, 50))
            canvas.save(path, "JPEG", quality=85)
            return path
        except Exception:
            return None

async def _lang(uid):
    u = await db.get_user(uid)
    return u["lang"] if u and u["lang"] in ALL_LANGS else "uz"

def _to_pdf(docx_bytes, topic, suffix="docx"):
    """Convert DOCX/PPTX to PDF on Linux/Windows when a converter exists."""
    import os
    import shutil
    import subprocess
    import tempfile

    suffix = "pptx" if str(suffix).lower() == "pptx" else "docx"
    safe = "".join(c for c in str(topic or "")[:40] if c.isalnum() or c in " _-").strip() or "document"
    with tempfile.TemporaryDirectory(prefix="aislide_pdf_") as tmpdir:
        docx_path = os.path.join(tmpdir, f"{safe}.{suffix}")
        pdf_path = os.path.join(tmpdir, f"{safe}.pdf")
        with open(docx_path, "wb") as f:
            f.write(docx_bytes)

        # Render deployment installs LibreOffice; prefer it over docx2pdf (which
        # requires Microsoft Word and is not supported on Linux).
        office = shutil.which("libreoffice") or shutil.which("soffice")
        if office:
            try:
                proc = subprocess.run(
                    [office, "--headless", "--convert-to", "pdf", "--outdir", tmpdir, docx_path],
                    capture_output=True, text=True, timeout=90, check=False,
                )
                if proc.returncode == 0 and os.path.isfile(pdf_path):
                    with open(pdf_path, "rb") as f:
                        return f.read()
                print(f"[creation] LibreOffice PDF conversion failed: {proc.stderr[-400:]}", flush=True)
            except Exception as exc:
                print(f"[creation] LibreOffice PDF conversion error: {exc}", flush=True)

        # LibreOffice bo'lmagan hosting (Render native) uchun reportlab zaxirasi:
        # aks holda PDF tanlansa ham DOCX qaytib ketardi.
        try:
            import pdf_fallback
            fallback = pdf_fallback.to_pdf(docx_bytes, suffix, topic)
            if fallback:
                print("[creation] PDF zaxira usulida yasaldi (LibreOffice yo'q)", flush=True)
                return fallback
        except Exception as exc:
            print(f"[creation] PDF zaxira xatosi: {type(exc).__name__}: {exc}", flush=True)

        if suffix != "docx":
            # docx2pdf faqat Word hujjatlari bilan ishlaydi.
            return None
        # Windows local fallback if Microsoft Word is installed.
        try:
            from docx2pdf import convert
            convert(docx_path, pdf_path)
            if os.path.isfile(pdf_path):
                with open(pdf_path, "rb") as f:
                    return f.read()
        except Exception as exc:
            print(f"[creation] docx2pdf conversion unavailable: {exc}", flush=True)
        return None

def _eid(event):
    if isinstance(event, CallbackQuery):
        return event.from_user.id, event.message
    return event.from_user.id, event


# Chegara ichida tugamasa ham foydalanuvchi jim qolmaydi: «Yaratilmoqda...»
# xabari yangilanib turadi, oxirida esa fayl yoki aniq xato sababi keladi.
_PROGRESS_STAGE = {
    "uz": {"content": "AI matn yozmoqda", "images": "rasmlar tanlanmoqda",
           "file": "fayl yig'ilmoqda"},
    "ru": {"content": "AI пишет текст", "images": "подбираются изображения",
           "file": "собирается файл"},
    "en": {"content": "AI is writing the text", "images": "selecting images",
           "file": "building the file"},
    "tr": {"content": "AI metni yazıyor", "images": "görseller seçiliyor",
           "file": "dosya hazırlanıyor"},
    "de": {"content": "KI schreibt den Text", "images": "Bilder werden gewählt",
           "file": "Datei wird erstellt"},
    "fr": {"content": "l'IA rédige le texte", "images": "sélection des images",
           "file": "création du fichier"},
}
_PROGRESS_TEXT = {
    "uz": "⏳ Yaratilmoqda... {elapsed}s o'tdi — {stage}.\nChegara: {limit}s. Tayyor bo'lishi bilan fayl shu chatga yuboriladi.",
    "ru": "⏳ Создаётся... прошло {elapsed}с — {stage}.\nЛимит: {limit}с. Файл придёт в этот чат, как только будет готов.",
    "en": "⏳ Generating... {elapsed}s elapsed — {stage}.\nLimit: {limit}s. The file will be sent here as soon as it is ready.",
    "tr": "⏳ Oluşturuluyor... {elapsed}sn geçti — {stage}.\nSınır: {limit}sn. Dosya hazır olur olmaz bu sohbete gönderilecek.",
    "de": "⏳ Wird erstellt... {elapsed}s vergangen — {stage}.\nGrenze: {limit}s. Die Datei kommt in diesen Chat, sobald sie fertig ist.",
    "fr": "⏳ Génération... {elapsed}s écoulées — {stage}.\nLimite : {limit}s. Le fichier arrivera dans ce chat dès qu'il sera prêt.",
}
_TIMEOUT_TEXT = {
    "uz": "⚠️ Yaratish {limit}s ichida tugamadi, shuning uchun to'xtatildi. Bu vaqt uchun kunlik limit sarflanmadi (qaytarildi).\n\nQayta urinib ko'ring: biroz kichikroq hajm yoki qisqaroq mavzu tanlang.",
    "ru": "⚠️ Создание не завершилось за {limit}с и было остановлено. Лимит за эту попытку не списан (возвращён).\n\nПопробуйте снова: меньший объём или более короткая тема.",
    "en": "⚠️ Generation did not finish within {limit}s and was stopped. The daily quota for this attempt was not used (it was returned).\n\nPlease try again with a smaller size or a shorter topic.",
    "tr": "⚠️ Oluşturma {limit}sn içinde bitmediği için durduruldu. Bu deneme için günlük kota kullanılmadı (geri verildi).\n\nDaha küçük hacim veya daha kısa bir konu ile tekrar deneyin.",
    "de": "⚠️ Die Erstellung wurde nach {limit}s abgebrochen. Das Tageslimit für diesen Versuch wurde nicht verbraucht (zurückerstattet).\n\nBitte erneut versuchen — mit kleinerem Umfang oder kürzerem Thema.",
    "fr": "⚠️ La génération n'a pas abouti en {limit}s et a été arrêtée. Le quota du jour n'a pas été consommé (il a été rendu).\n\nRéessayez avec un volume plus petit ou un sujet plus court.",
}
_PROGRESS_EVERY = 30


def _localized(table, lang):
    return table.get(str(lang or "uz").lower()) or table["en"]


async def _progress_ticker(msg, lang, ctx, limit):
    """Uzoq kutishda «Yaratilmoqda...» xabarini vaqt va bosqich bilan yangilaydi."""
    import time
    started = time.time()
    while True:
        await asyncio.sleep(_PROGRESS_EVERY)
        try:
            elapsed = int(time.time() - started)
            stage_key = str(ctx.get("stage") or "content")
            stage = _localized(_PROGRESS_STAGE, lang).get(stage_key) or stage_key
            await msg.edit_text(_localized(_PROGRESS_TEXT, lang).format(
                elapsed=elapsed, limit=limit, stage=stage))
        except asyncio.CancelledError:
            raise
        except Exception:
            # Xabar tahrirlanmasa (eski xabar, tarmoq) jarayon davom etadi.
            pass


async def _creation_failed(msg, state, lang, ctx, user_id, limit=0, exc=None):
    """Chegara yoki xato: limit qaytariladi va aniq sabab yoziladi."""
    if not ctx.get("sent"):
        service = ctx.get("service")
        if service:
            try:
                await db.refund_service(user_id, service, int(ctx.get("price") or 0))
            except Exception as refund_exc:
                print(f"[creation] limitni qaytarib bo'lmadi: {refund_exc}", flush=True)
    if exc is None:
        text = _localized(_TIMEOUT_TEXT, lang).format(limit=limit)
    else:
        text = t("gen_error", lang) + f"\n\n🔍 {type(exc).__name__}: {str(exc)[:250]}"
    try:
        await msg.edit_text(text, reply_markup=main_kb(lang))
    except Exception:
        try:
            await msg.answer(text, reply_markup=main_kb(lang))
        except Exception as send_exc:
            print(f"[creation] xato xabarini yuborib bo'lmadi: {send_exc}", flush=True)
    try:
        await state.clear()
    except Exception:
        pass


async def _guarded_creation(call: CallbackQuery, state: FSMContext, work):
    """Yaratishni vaqt bilan chegaralaydi: fayl yoki aniq xato — har doim javob."""
    user_id, msg = _eid(call)
    lang = await _lang(user_id)
    limit = max(60, int(getattr(config, "CREATION_TIMEOUT", 480)))
    ctx = {"stage": "content", "sent": False, "service": None, "price": 0}
    task = asyncio.create_task(work(call, state, ctx))
    ticker = asyncio.create_task(_progress_ticker(msg, lang, ctx, limit))
    try:
        await asyncio.wait_for(task, timeout=limit)
    except asyncio.TimeoutError:
        print(f"[creation] ⏱ {limit}s chegara tugadi "
              f"(bosqich: {ctx.get('stage')}, xizmat: {ctx.get('service')})", flush=True)
        await _creation_failed(msg, state, lang, ctx, user_id, limit=limit)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[creation] xato: {type(exc).__name__}: {exc}", flush=True)
        await _creation_failed(msg, state, lang, ctx, user_id, exc=exc)
    finally:
        ticker.cancel()

# ===== 1. Xizmat tanlash =====
@router.callback_query(Creation.service, F.data.startswith("svc:"))
async def cb_service(call: CallbackQuery, state: FSMContext):
    user_id, msg = _eid(call)
    lang = await _lang(user_id)
    service = call.data.split(":")[1]
    await state.update_data(service=service, options={})
    await state.set_state(Creation.topic)
    if service == "slide":
        await msg.edit_text(t("enter_slide_topic", lang))
    else:
        sname = service_name(service, lang)
        await msg.edit_text(t("enter_topic_generic", lang, service=sname))
    await call.answer()

# ===== 2. Mavzu =====
@router.message(Creation.topic)
async def topic_received(message: Message, state: FSMContext):
    user_id = message.from_user.id
    lang = await _lang(user_id)
    topic = (message.text or "").strip()
    if not topic:
        # Rasm, stiker yoki fayl kelganda `message.text` bo'sh bo'ladi.
        data = await state.get_data()
        key = "enter_slide_topic" if data.get("service") == "slide" else "enter_topic_generic"
        await message.answer(t(key, lang, service=service_name(data.get("service"), lang)))
        return
    data = await state.get_data()
    service = data.get("service")
    await state.update_data(topic=topic)
    
    if service == "slide":
        # Foydalanuvchi qaysi fandan tayyorlanishini o'zi tasdiqlaydi: taxmin
        # belgilanadi, kerak bo'lsa boshqasi tanlanadi yoki umuman tanlanmaydi.
        detected_key = detect_subject_key(topic)
        await state.update_data(subject=detected_key)
        await state.set_state(Creation.subject)
        await message.answer(
            t("subject_question", lang, subject=subject_name(detected_key, lang)),
            reply_markup=subjects_kb(detected_key, lang),
        )
        return
        
    s = SERVICES.get(service, {})
    ot = s.get("option_type", "pages")
    if ot in ("pages", "questions", "words"):
        await state.set_state(Creation.option)
        await message.answer(t("choose_option", lang), reply_markup=option_kb_for(service, lang))
    else:
        await _ask_author(message, state)

# ===== 3. Fan (faqat slayd) =====
@router.callback_query(Creation.subject, F.data.startswith("subj:"))
async def cb_subject(call: CallbackQuery, state: FSMContext):
    user_id, msg = _eid(call)
    lang = await _lang(user_id)
    subject_key = call.data.split(":", 1)[1]
    data = await state.get_data()
    service = data.get("service")
    if subject_key == "auto":
        # Fan ko'rsatilmasa material mavzuning o'zi bo'yicha yoziladi.
        subject_key = "umumiy"
    if subject_key not in SUBJECT_KEYS:
        await call.answer("—")
        return
    target_lang = data.get("language") or lang
    name = subject_name(subject_key, target_lang) if subject_key != "umumiy" else ""
    await state.update_data(subject=subject_key, subject_custom="", ref_subject=name)

    if service == "slide":
        await state.set_state(Creation.language)
        await msg.edit_text(t("choose_language", lang), reply_markup=languages_kb(lang))
        await call.answer()
        return
    # Hujjatlar: fan tanlandi, titul ma'lumotlariga o'tamiz.
    if service in FULL_TITLE_SERVICES:
        await state.set_state(Creation.ref_institution)
        await msg.edit_text(t(_academic_key(service, "ref_ask_institution", "academic_ask_institution"), lang))
    else:
        await state.set_state(Creation.ref_author)
        await msg.edit_text(t(_academic_key(service, "ref_ask_author", "academic_ask_author"), lang))
    await call.answer()


@router.message(Creation.subject)
async def subject_text(message: Message, state: FSMContext):
    """Ro'yxatdan tanlash o'rniga fan nomini yozib yuborish ham mumkin."""
    lang = await _lang(message.from_user.id)
    data = await state.get_data()
    service = data.get("service")
    value = (message.text or "").strip()
    if len(value) < 2:
        await message.answer(t("ask_doc_subject", lang), reply_markup=subjects_kb("", lang))
        return
    await state.update_data(subject="umumiy", subject_custom=value, ref_subject=value)
    if service == "slide":
        await state.set_state(Creation.language)
        await message.answer(t("choose_language", lang), reply_markup=languages_kb(lang))
        return
    if service in FULL_TITLE_SERVICES:
        await state.set_state(Creation.ref_institution)
        await message.answer(t(_academic_key(service, "ref_ask_institution", "academic_ask_institution"), lang))
    else:
        await state.set_state(Creation.ref_author)
        await message.answer(t(_academic_key(service, "ref_ask_author", "academic_ask_author"), lang))

# ===== 4. Til (slayd + non-slayd) =====
@router.callback_query(Creation.language, F.data.startswith("lng:"))
async def cb_language(call: CallbackQuery, state: FSMContext):
    user_id, msg = _eid(call)
    lang = await _lang(user_id)
    lang_code = call.data.split(":")[1]
    lang_name = lang_full_name(lang_code, lang)
    await state.update_data(language=lang_code, language_name=lang_name)
    data = await state.get_data()
    service = data.get("service")
    
    # Barcha hujjat xizmatlari uchun titul/metadata ma'lumotlarini oldindan yig'amiz.
    # Referat uchun alohida matnlar saqlanadi; qolgan xizmatlar umumiy lokalizatsiyani ishlatadi.
    if service != "slide":
        # Har bir hujjat xizmatida ham fan ro'yxatdan tanlanadi.
        await state.set_state(Creation.subject)
        await msg.edit_text(t("ask_doc_subject", lang), reply_markup=subjects_kb("", lang))
        await call.answer()
        return

    # Slayd soni va dizayni mustaqil tanlanadi.
    await state.set_state(Creation.slide_count)
    await msg.edit_text(_slide_count_prompt(lang), reply_markup=slide_count_kb(lang))
    await call.answer()

# ===== 5. Fayl formati (non-slayd) =====
@router.callback_query(Creation.format, F.data.startswith("fmt:"))
async def cb_format(call: CallbackQuery, state: FSMContext):
    fmt = call.data.split(":")[1]
    await state.update_data(file_format=fmt)

    # Barcha hujjat xizmatlari uchun muallif va qo'shimcha ma'lumotlar oldindan so'ralgan.
    await _show_confirm(call, state)
    await call.answer()

# ===== 6. Slaydlar soni =====
@router.callback_query(Creation.slide_count, F.data.startswith("scnt:"))
async def cb_slide_count(call: CallbackQuery, state: FSMContext):
    user_id, msg = _eid(call)
    lang = await _lang(user_id)
    try:
        count = int(call.data.split(":", 1)[1])
    except (TypeError, ValueError):
        await call.answer()
        return
    if count not in (10, 15, 20):
        await call.answer()
        return
    base_price = await db.get_price("slide")
    count_price = dict(SLIDE_COUNTS).get(count, 0)
    selected_price = base_price if base_price > 0 else count_price
    await state.update_data(slide_count=count, slide_price=selected_price)
    await state.set_state(Creation.slide_design)
    # Tugma darhol javob bersin: oltita rasmni tayyorlash bir necha soniya oladi.
    await call.answer()
    # Har bir dizayn alohida rasm ko'rinishida ko'rsatiladi (1..6), shundan
    # keyin tugmalar joylashgan xabar yuboriladi.
    try:
        from aiogram.types import BufferedInputFile, InputMediaPhoto
        from design_preview import render_design_preview_jpeg
        # Oltita rasm parallel chiziladi, keyin BITTA albom bo'lib yuboriladi.
        # Yakka tartibda yuborilsa Telegram har bir foto uchun ~1 soniya kutadi;
        # albom bitta so'rov, shuning uchun kartochkalar darhol keladi.
        # Kartochkalar ketma-ket olinadi: 6 tasini bir vaqtda chizish 256 MB
        # xotirali hostingda jarayonni o'ldirib yuborardi. Keshlangach tez.
        images = [await asyncio.to_thread(render_design_preview_jpeg, key, lang)
                  for key in DESIGN_KEYS]
        captions = [f"{index}. {design_name(key, lang)}"
                    for index, key in enumerate(DESIGN_KEYS, 1)]
        media = [InputMediaPhoto(media=BufferedInputFile(data, filename=f"{index}.jpg"),
                                 caption=caption)
                 for index, (data, caption) in enumerate(zip(images, captions), 1)]
        try:
            await msg.answer_media_group(media)
        except Exception as exc:
            # Albom rad etilsa — yakka tartibda (sekinroq, lekin ishlaydi).
            print(f"[creation] Albom yuborilmadi: {exc}", flush=True)
            for index, (data, caption) in enumerate(zip(images, captions), 1):
                await msg.answer_photo(
                    BufferedInputFile(data, filename=f"{index}.jpg"), caption=caption)
        await msg.answer(_slide_design_prompt(lang), reply_markup=template_kb(lang))
        try:
            await msg.delete()
        except Exception:
            pass
    except Exception as exc:
        print(f"[creation] Design preview error: {exc}", flush=True)
        await msg.edit_text(_slide_design_prompt(lang), reply_markup=template_kb(lang))

# ===== 7. Taqdimot dizayni =====
@router.callback_query(Creation.slide_design, F.data.startswith("tmpl:"))
async def cb_template(call: CallbackQuery, state: FSMContext):
    design_key = call.data.split(":", 1)[1]
    if design_key not in DESIGNS:
        await call.answer()
        return
    user_id, _ = _eid(call)
    lang = await _lang(user_id)
    await state.update_data(design_key=design_key, template_name=design_name(design_key, lang))
    await _ask_author(call, state)
    await call.answer()

# ===== 7. Parametr (non-slayd: pages/questions) =====
@router.callback_query(Creation.option, F.data.startswith("opt:"))
async def cb_option(call: CallbackQuery, state: FSMContext):
    _, otype, oval = call.data.split(":", 2)
    try:
        selected_value = int(oval)
    except (TypeError, ValueError):
        await call.answer("Invalid option", show_alert=True)
        return
    data = await state.get_data()
    service = data.get("service")
    allowed_values = {"pages": {10, 15, 20}, "questions": {10, 15, 20}, "words": {200, 300, 500}}
    s = SERVICES.get(service, {})
    allowed = set(s.get("options") or allowed_values.get(s.get("option_type", "pages"), set()))
    if selected_value not in allowed:
        await call.answer("Invalid option", show_alert=True)
        return
    options = data.get("options", {})
    options[otype] = selected_value
    await state.update_data(options=options)
    if service != "slide":
        lang = await _lang(call.from_user.id)
        await state.set_state(Creation.language)
        await call.message.edit_text(t("choose_language", lang), reply_markup=languages_kb(lang))
        await call.answer(); return
    await _ask_author(call, state)
    await call.answer()

# ===== 8. Muallif so'rash (Umumiy hujjatlar uchun) =====
async def _ask_author(event, state):
    user_id, msg = _eid(event)
    lang = await _lang(user_id)
    await state.set_state(Creation.author)
    text = t("enter_author", lang)
    if isinstance(event, CallbackQuery):
        await msg.edit_text(text)
    else:
        await msg.answer(text)

@router.message(Creation.author)
async def author_received(message: Message, state: FSMContext):
    author = (message.text or "").strip()
    skip_words = ["-", "—", "yo'q", "yoq", "none", "skip", "o'tkazib yubor", "нет", "пропустить"]
    if author.lower() in skip_words:
        author = ""
    lang = await _lang(message.from_user.id)
    await state.update_data(author=author)
    data = await state.get_data()
    if data.get("service") == "slide":
        # Taqdimot ham PPTX, ham PDF bo'lib yuboriladi — foydalanuvchi tanlaydi.
        await state.set_state(Creation.format)
        await message.answer(t("slide_format_question", lang), reply_markup=slide_format_kb(lang))
        return
    await _show_confirm(message, state)

# ===== 8.1 TITUL VARAQ MA'LUMOTLARI: REFERAT / KURS / DIPLOM =====
def _academic_key(service, ref_key, generic_key):
    return ref_key if service == "referat" else generic_key


FULL_TITLE_SERVICES = {"referat", "mustaqil", "kurs", "diplom"}

@router.message(Creation.ref_subject)
async def ref_subject(message: Message, state: FSMContext):
    lang = await _lang(message.from_user.id)
    data = await state.get_data()
    service = data.get("service")
    value = (message.text or "").strip()
    if not value:
        ask_key = "ref_ask_subject" if service == "referat" else "academic_ask_subject"
        await message.answer(t(ask_key, lang)); return
    await state.update_data(ref_subject=value)
    if service in FULL_TITLE_SERVICES:
        await state.set_state(Creation.ref_institution)
        await message.answer(t(_academic_key(service, "ref_ask_institution", "academic_ask_institution"), lang))
    else:
        # Essay, test, article and thesis use a compact header: subject + author is sufficient.
        await state.set_state(Creation.ref_author)
        await message.answer(t(_academic_key(service, "ref_ask_author", "academic_ask_author"), lang))

@router.message(Creation.ref_institution)
async def ref_institution(message: Message, state: FSMContext):
    lang = await _lang(message.from_user.id)
    data = await state.get_data()
    service = data.get("service")
    value = (message.text or "").strip()
    if not value:
        await message.answer(t(_academic_key(service, "ref_ask_institution", "academic_ask_institution"), lang)); return
    await state.update_data(ref_institution=value)
    await state.set_state(Creation.ref_faculty)
    await message.answer(t(_academic_key(service, "ref_ask_faculty", "academic_ask_faculty"), lang))

@router.message(Creation.ref_faculty)
async def ref_faculty(message: Message, state: FSMContext):
    lang = await _lang(message.from_user.id)
    data = await state.get_data()
    service = data.get("service")
    value = (message.text or "").strip()
    if not value:
        await message.answer(t(_academic_key(service, "ref_ask_faculty", "academic_ask_faculty"), lang)); return
    await state.update_data(ref_faculty=value)
    await state.set_state(Creation.ref_dept)
    await message.answer(t(_academic_key(service, "ref_ask_dept", "academic_ask_dept"), lang))

@router.message(Creation.ref_dept)
async def ref_dept(message: Message, state: FSMContext):
    lang = await _lang(message.from_user.id)
    data = await state.get_data()
    service = data.get("service")
    value = (message.text or "").strip()
    if not value:
        await message.answer(t(_academic_key(service, "ref_ask_dept", "academic_ask_dept"), lang)); return
    await state.update_data(ref_dept=value)
    await state.set_state(Creation.ref_author)
    await message.answer(t(_academic_key(service, "ref_ask_author", "academic_ask_author"), lang))

@router.message(Creation.ref_author)
async def ref_author(message: Message, state: FSMContext):
    lang = await _lang(message.from_user.id)
    data = await state.get_data()
    service = data.get("service")
    author = (message.text or "").strip()
    if not author:
        await message.answer(t(_academic_key(service, "ref_ask_author", "academic_ask_author"), lang)); return
    await state.update_data(ref_author=author, author=author)
    if service in FULL_TITLE_SERVICES:
        await state.set_state(Creation.ref_checker)
        await message.answer(t(_academic_key(service, "ref_ask_checker", "academic_ask_checker"), lang))
    else:
        await state.set_state(Creation.format)
        await message.answer(t("file_format_question", lang), reply_markup=format_kb(lang))

@router.message(Creation.ref_checker)
async def ref_checker(message: Message, state: FSMContext):
    lang = await _lang(message.from_user.id)
    data = await state.get_data()
    service = data.get("service")
    value = (message.text or "").strip()
    if not value:
        await message.answer(t(_academic_key(service, "ref_ask_checker", "academic_ask_checker"), lang)); return
    await state.update_data(ref_checker=value)
    await state.set_state(Creation.format)
    await message.answer(t("file_format_question", lang), reply_markup=format_kb(lang))

# ===== 9. Tasdiqlash =====
async def _show_confirm(event, state):
    user_id, msg = _eid(event)
    is_cb = isinstance(event, CallbackQuery)
    lang = await _lang(user_id)
    data = await state.get_data()
    service = data.get("service")
    topic = data.get("topic", "")
    options = data.get("options", {})
    if service not in SERVICES:
        # Eskirgan tugma (bot qayta ishga tushgan): bo'sh buyurtma ko'rsatilmaydi.
        await msg.answer(t("stale_button", lang), reply_markup=main_kb(lang))
        await state.clear()
        return
    
    # O'zbek tilida hujjat oxirida alifbo so'raladi: yangi alifbo tanlansa
    # matn butunlay ö/ğ/ş/ç bilan yoziladi, eski tanlansa hozirgi ko'rinish.
    if str(data.get("language") or "uz").lower() == "uz" and not data.get("alphabet"):
        await state.set_state(Creation.alphabet)
        text = t("choose_alphabet", lang)
        kb = alphabet_kb(lang)
        if is_cb:
            await msg.edit_text(text, reply_markup=kb)
        else:
            await msg.answer(text, reply_markup=kb)
        return

    # Referat bo'lsa ref_author, bo'lmasa oddiy author
    author = data.get("ref_author") or data.get("author", "") or "—"
    
    s = SERVICES.get(service, {})
    price = await db.get_price(service)
    
    if service == "slide":
        subject_key = data.get("subject") or "umumiy"
        language_code = data.get("language", lang)
        language_name = data.get("language_name", lang_full_name(language_code, lang))
        slide_count = data.get("slide_count", 10)
        template_name = data.get("template_name", design_name(data.get("design_key", DESIGN_KEYS[0]), lang))
        subj_name = data.get("subject_custom") or subject_name(subject_key, language_code)
        fmt = str(data.get("file_format") or "pptx").lower()
        fmt_label = t("pdf_format", lang) if fmt == "pdf" else t("pptx_format", lang)
        param = (f"{subj_name} • {language_name} • {template_name} • "
                 f"{t('slides_label', lang, n=slide_count)} • {fmt_label}")
        price = data.get("slide_price", await db.get_price(service))
    else:
        u = await db.get_user(user_id)
        if u and "pages" not in options and s.get("option_type") == "pages":
            allowed_pages = tuple(s.get("options") or (10, 15, 20))
            # sqlite3.Row da .get() yo'q: mavjud ustun bo'lsa o'sha olinadi.
            try:
                default_pages = int(u["default_pages"])
            except (KeyError, IndexError, TypeError, ValueError):
                default_pages = allowed_pages[0]
            options["pages"] = default_pages if default_pages in allowed_pages else allowed_pages[0]
        await state.update_data(options=options)
        lang_name = data.get("language_name", lang_full_name("uz", lang))
        fmt = data.get("file_format", "docx")
        fmt_label = t("word_format", lang) if fmt == "docx" else t("pdf_format", lang)
        param = f"{option_label(service, options, lang)} • {lang_name} • {fmt_label}"
        if service in FULL_TITLE_SERVICES:
            # Titul varaq uchun yig‘ilgan ma’lumotlar ham tasdiqlashdan oldin ko‘rsatiladi.
            academic_fields = [
                data.get("ref_subject", ""), data.get("ref_institution", ""),
                data.get("ref_faculty", ""), data.get("ref_dept", ""),
                data.get("ref_author", ""), data.get("ref_checker", ""),
            ]
            shown_fields = [str(v).strip() for v in academic_fields if str(v or "").strip()]
            if shown_fields:
                param += " • " + " / ".join(shown_fields)
        
    # Kunlik bepul limit holati tasdiqlash oynasida ko'rsatiladi: foydalanuvchi
    # pulli bo'lib qolishini oldindan biladi.
    daily = await db.daily_status(user_id, service)
    if daily["remaining"] > 0:
        free_note = t("daily_free_note", lang, remaining=daily["remaining"],
                      limit=daily["limit"])
    elif price > 0:
        free_note = t("daily_paid_note", lang, price=price)
    else:
        reset_in = int(daily.get("reset_in") or 0)
        hours = max(1, (reset_in + 3599) // 3600) if reset_in else 24
        free_note = t("daily_limit_no_price", lang, service=service_name(service, lang),
                      used=daily["used"], limit=daily["limit"], hours=hours)
    await state.set_state(Creation.confirm)
    text = t("confirm_order", lang, service=service_name(service, lang), topic=topic,
             author=author, param=param, price=price, free_note=free_note)
             
    if is_cb:
        await msg.edit_text(text, reply_markup=confirm_kb(lang))
    else:
        await msg.answer(text, reply_markup=confirm_kb(lang))

@router.callback_query(Creation.alphabet, F.data.startswith("alpha:"))
async def cb_alphabet(call: CallbackQuery, state: FSMContext):
    """Eski yoki yangi o'zbek alifbosi tanlandi — tasdiqlashga qaytamiz."""
    value = call.data.split(":", 1)[1]
    await state.update_data(alphabet="new" if value == "new" else "old")
    await call.answer()
    await _show_confirm(call, state)


# ===== 10. Yaratish =====
@router.callback_query(Creation.confirm, F.data == "confirm:yes")
async def cb_confirm(call: CallbackQuery, state: FSMContext):
    await _guarded_creation(call, state, _perform_confirm)


async def _perform_confirm(call: CallbackQuery, state: FSMContext, ctx):
    user_id, msg = _eid(call)
    lang = await _lang(user_id)
    data = await state.get_data()
    service = data.get("service")
    topic = data.get("topic", "")
    options = data.get("options", {})
    author = data.get("ref_author") or data.get("author", "")
    if service not in SERVICES:
        # Eskirgan tugma yoki yarim qolgan holat: limit hisoblanmasdan to'xtaydi.
        await msg.answer(t("stale_button", lang), reply_markup=main_kb(lang))
        await state.clear(); await call.answer(); return
    # Bitta joyda hal qilinadi: kunlik bepul limit → narx bo'yicha to'lov →
    # admin qo'ygan umumiy limit. Limit tugasa hech narsa yaratilmaydi va
    # balans yechilmaydi.
    quota = await db.reserve_service(user_id, service)
    if not quota["ok"]:
        reason = quota["reason"]
        if reason == "blocked":
            await msg.answer(t("blocked_user", lang), reply_markup=main_kb(lang))
        elif reason == "absolute_limit":
            await msg.answer(
                t("gen_limit_reached", lang, used=quota["used"], limit=quota["limit"]),
                reply_markup=main_kb(lang))
        else:
            # Kunlik limit tugadi: narx bo'lsa pulli davom ettirish, balans
            # yetmasa hisobni to'ldirish taklif qilinadi.
            await msg.answer(daily_limit_message(quota, service, lang),
                             reply_markup=balance_kb(lang))
        await state.clear(); await call.answer(); return
    # Bepul limitdan foydalanilgan bo'lsa 0, aks holda yechilgan narx.
    price = 0 if quota["free"] else quota["price"]
    # Chegara tugasa yoki xato bo'lsa shu limit qaytariladi.
    ctx["service"] = service
    ctx["price"] = int(price or 0)

    await msg.edit_text(t("generating", lang))
    await call.answer()
    # Logda «Yaratilmoqda» qaysi xizmatga tegishli ekani ko'rinsin: muammo
    # bo'lsa, qaysi bosqichda to'xtaganini shu qatordan topish oson.
    print(f"[creation] boshlandi: {service} | {topic[:60]}", flush=True)
    language_code = data.get("language", lang)
    # Foydalanuvchi yozgan mavzu o'zgartirilmaydi: tarjima qilinmaydi, matn,
    # titul va rasm qidiruvi aynan shu mavzu bo'yicha bajariladi.
    generation_topic = topic
    await state.update_data(generation_topic=generation_topic)
    data["generation_topic"] = generation_topic
    # Yangi o'zbek alifbosi tanlangan bo'lsa, fayl butunlay ö/ğ/ş/ç bilan yoziladi.
    new_alphabet = (str(language_code).lower() == "uz"
                    and data.get("alphabet") == "new")
    
    # Esse/insho rejasiz yoziladi: alohida reja qadami mavzuni o'zgartirib
    # yuborardi va foydalanuvchi boshqa mavzudagi ish olardi.
    safe_topic = "".join(c for c in topic[:25] if c.isalnum() or c in " _-").strip() or "document"
    
    if service == "slide":
        subject_key = data.get("subject") or "umumiy"
        language_code = data.get("language", "uz")
        slide_count = data.get("slide_count", 10)
        subj_display = data.get("subject_custom") or subject_name(subject_key, language_code)
        
        slides_content, real = await generate_slides_structured(
            generation_topic, subj_display, language_code, slide_body_count(slide_count))
        if new_alphabet:
            slides_content = slides_to_new_alphabet(slides_content)
        
        img_paths = []
        if config.SLIDE_IMAGES:
            # Commons 429 berganda qidiruv cheksiz cho'zilib, fayl umuman
            # chiqmasdi: rasm bosqichiga alohida byudjet qo'yiladi.
            ctx["stage"] = "images"
            img_budget = max(10, int(getattr(config, "IMAGE_COLLECT_BUDGET", 120)))
            try:
                # One photo per body slide keeps every layout on-topic; the download
                # budget is still capped so generation stays fast.
                image_total = slide_image_total(len(slides_content))
                img_paths = await asyncio.wait_for(
                    _collect_images(generation_topic, slides_content,
                                    total=image_total, lang=language_code),
                    timeout=img_budget)
            except asyncio.TimeoutError:
                print(f"[creation] rasm qidiruvi {img_budget}s da to'xtatildi — "
                      "slaydlar rasmsiz davom etadi", flush=True)
                img_paths = []
            except Exception as e:
                print(f"[creation] Image download error: {e}", flush=True)
                img_paths = []
            ctx["stage"] = "file"
            
        # python-pptx sinxron va og'ir: alohida oqimda bajariladi, shunda
        # taqdimot yasalayotganda bot boshqa xabarlarga javob berishda davom etadi.
        pptx_topic = (to_new_alphabet(generation_topic)
                      if new_alphabet else generation_topic)
        buf = await asyncio.to_thread(
            generate_pptx,
            topic=pptx_topic,
            subject=subj_display,
            lang=language_code,
            design_key=data.get("design_key", DESIGN_KEYS[0]),
            slide_count=slide_count,
            slides_content=slides_content,
            images=img_paths,
            author=author,
        )
        # python-pptx embeds image bytes in the presentation; the temporary files
        # can now be safely removed.
        if img_paths:
            try:
                import shutil
                shutil.rmtree(__import__("pathlib").Path(img_paths[0]).parent, ignore_errors=True)
            except Exception:
                pass
        # PPTX tayyor: rasm keshi va oraliq obyektlar xotirani egallab qolmasin.
        _release_memory()

        prefix = t("fname_slide", language_code)
        pptx_bytes = buf.read()
        slide_fmt = str(data.get("file_format") or "pptx").lower()
        pdf_bytes = None
        if slide_fmt == "pdf":
            # LibreOffice taqdimotni ham PDF qilib beradi; oqimni bloklamaymiz.
            pdf_bytes = await asyncio.to_thread(_to_pdf, pptx_bytes, topic, "pptx")
            if not pdf_bytes:
                print("[creation] PPTX→PDF konvertatsiya ishlamadi, PPTX yuboriladi", flush=True)
        pdf_failed = slide_fmt == "pdf" and not pdf_bytes
        ctx["stage"] = "file"
        if pdf_bytes:
            fname = f"{prefix}_{safe_topic}.pdf".replace(" ", "_")
            doc = BufferedInputFile(pdf_bytes, filename=fname)
        else:
            fname = f"{prefix}_{safe_topic}.pptx".replace(" ", "_")
            doc = BufferedInputFile(pptx_bytes, filename=fname)
        
        if real:
            caption = t("gen_done", lang)
        else:
            err = get_last_error() or "n/a"
            caption = t("gen_failed", lang) + f"\n\n🔍 {err}"
        if pdf_failed:
            caption += "\n\n" + t("pdf_fallback_note", lang)

        await msg.answer_document(doc, caption=caption, reply_markup=main_kb(lang))
        ctx["sent"] = True
        
    else:
        language_code = data.get("language", lang)
        # Tanlangan fan hujjat mazmuniga ham ta'sir qiladi.
        options["subject"] = data.get("ref_subject") or data.get("subject_custom") or ""
        if service == "esse":
            # Tanlov SERVICES dagi qiymatlar (250/400/600); AI ham shu hajmda yozishi
            # uchun qiymat generatsiyadan OLDIN tekshiriladi.
            allowed = tuple(SERVICES.get(service, {}).get("options") or (250, 400, 600))
            try:
                words = int(options.get("words", allowed[0]) or allowed[0])
            except (TypeError, ValueError):
                words = allowed[0]
            options["words"] = words if words in allowed else min(
                allowed, key=lambda value: abs(value - words))
            options["target_words"] = options["words"]
        ctx["stage"] = "content"
        text_content, real = await generate(service, generation_topic, options, language_code)
        ctx["stage"] = "file"
        doc_topic = generation_topic
        if new_alphabet:
            # Sarlavha ham, butun matn ham yangi alifboda.
            text_content = to_new_alphabet(text_content)
            doc_topic = to_new_alphabet(generation_topic)
        
        # Hajm ikkala interfeysda bir xil hisoblanadi.
        pages = document_pages(service, options)
            
        # Foydalanuvchi kiritgan titul ma'lumotlarini saqlaymiz; faqat fan nomi
        # tanlangan hujjat tiliga tarjima qilinadi. Ism va muassasa nomlari o'z holicha qoladi.
        document_data = dict(data)
        # Titul maydonlari ham foydalanuvchi yozganidek qoladi (tarjima qilinmaydi).
        # python-docx sinxron: hujjat yasalayotganda bot qotib qolmasin.
        buf = await asyncio.to_thread(
            generate_docx,
            topic=doc_topic,
            service_name=service_name(service, language_code),
            service_code=service,
            lang=language_code,
            pages=pages,
            content_text=text_content,
            author=author,
            extra_data=document_data,
        )
        docx_bytes = buf.read()
        fmt = data.get("file_format", "docx")
        prefix = t(f"fname_{service}", language_code)
        
        if fmt == "pdf":
            # LibreOffice bir necha soniya ishlaydi — oqimni bloklamaymiz.
            pdf_bytes = await asyncio.to_thread(_to_pdf, docx_bytes, topic)
            if pdf_bytes:
                fname = f"{prefix}_{safe_topic}.pdf".replace(" ", "_")
                doc = BufferedInputFile(pdf_bytes, filename=fname)
            else:
                fname = f"{prefix}_{safe_topic}.docx".replace(" ", "_")
                doc = BufferedInputFile(docx_bytes, filename=fname)
        else:
            fname = f"{prefix}_{safe_topic}.docx".replace(" ", "_")
            doc = BufferedInputFile(docx_bytes, filename=fname)
            
        if real:
            caption = t("gen_done", lang)
        else:
            caption = t("gen_failed", lang)
            detail = get_last_error()
            if detail:
                caption += f"\n\n🔍 {str(detail)[:350]}"
        await msg.answer_document(doc, caption=caption, reply_markup=main_kb(lang))
        ctx["sent"] = True
        
    order_id = await db.add_order(user_id, service, topic, options, price, topic[:100])
    if order_id:
        saved = _persist_file(order_id, doc.data, doc.filename)
        file_url = await _upload_copy(order_id, doc.data, doc.filename)
        if saved or file_url:
            await db.set_order_file(order_id, saved, doc.filename, file_url)
    await state.clear()

# ===== 11. Essay: reja tasdiqlandi, to'liq matn yoziladi =====
@router.callback_query(Creation.essay_outline, F.data == "essay:go")
async def cb_essay_go(call: CallbackQuery, state: FSMContext):
    await _guarded_creation(call, state, _perform_essay_go)


async def _perform_essay_go(call: CallbackQuery, state: FSMContext, ctx):
    user_id, msg = _eid(call)
    lang = await _lang(user_id)
    data = await state.get_data()
    service = data.get("service")
    topic = data.get("topic", "")
    generation_topic = data.get("generation_topic", topic)
    options = data.get("options", {})
    author = data.get("ref_author") or data.get("author", "")
    # Insho rejasi tasdiqlangach haqiqiy yaratish boshlanadi: limit shu yerda
    # hisobga olinadi (cb_confirm bilan bir xil qoida).
    quota = await db.reserve_service(user_id, service)
    if not quota["ok"]:
        if quota["reason"] == "absolute_limit":
            await msg.answer(t("gen_limit_reached", lang, used=quota["used"],
                               limit=quota["limit"]), reply_markup=main_kb(lang))
        else:
            await msg.answer(daily_limit_message(quota, service, lang),
                             reply_markup=balance_kb(lang))
        await state.clear(); await call.answer(); return
    price = 0 if quota["free"] else quota["price"]
    ctx["service"] = service
    ctx["price"] = int(price or 0)
    await msg.edit_text(t("generating", lang))
    await call.answer()
    # Logda «Yaratilmoqda» qaysi xizmatga tegishli ekani ko'rinsin: muammo
    # bo'lsa, qaysi bosqichda to'xtaganini shu qatordan topish oson.
    print(f"[creation] boshlandi: {service} | {topic[:60]}", flush=True)
    safe_topic = "".join(c for c in topic[:25] if c.isalnum() or c in " _-").strip() or "document"
    language_code = data.get("language", lang)
    plan = data.get("essay_outline", "")
    options["plan"] = plan
    new_alphabet = (str(language_code).lower() == "uz"
                    and data.get("alphabet") == "new")
    options["subject"] = data.get("ref_subject") or data.get("subject_custom") or ""
    ctx["stage"] = "content"
    text_content, real = await generate(service, generation_topic, options, language_code)
    ctx["stage"] = "file"
    essay_topic = generation_topic
    if new_alphabet:
        text_content = to_new_alphabet(text_content)
        plan = to_new_alphabet(plan)
        options["plan"] = plan
        essay_topic = to_new_alphabet(generation_topic)
    pages = document_pages(service, options)
    document_data = dict(data)
    document_data["insho_plan"] = plan
    # Titul maydonlari foydalanuvchi yozganidek qoladi.
    buf = await asyncio.to_thread(
        generate_docx, essay_topic, service_name(service, language_code),
        service, language_code, pages, text_content,
        author=author, extra_data=document_data)
    docx_bytes = buf.read()
    fmt = data.get("file_format", "docx")
    prefix = t(f"fname_{service}", language_code)
    if fmt == "pdf":
        pdf_bytes = await asyncio.to_thread(_to_pdf, docx_bytes, topic)
        if pdf_bytes:
            fname = f"{prefix}_{safe_topic}.pdf".replace(" ", "_")
            doc = BufferedInputFile(pdf_bytes, filename=fname)
        else:
            fname = f"{prefix}_{safe_topic}.docx".replace(" ", "_")
            doc = BufferedInputFile(docx_bytes, filename=fname)
    else:
        fname = f"{prefix}_{safe_topic}.docx".replace(" ", "_")
        doc = BufferedInputFile(docx_bytes, filename=fname)
    if real:
        caption = t("gen_done", lang)
    else:
        caption = t("gen_failed", lang)
        detail = get_last_error()
        if detail:
            caption += f"\n\n🔍 {str(detail)[:350]}"
    await msg.answer_document(doc, caption=caption, reply_markup=main_kb(lang))
    ctx["sent"] = True
    order_id = await db.add_order(user_id, service, topic, options, price, topic[:100])
    if order_id:
        saved = _persist_file(order_id, doc.data, doc.filename)
        file_url = await _upload_copy(order_id, doc.data, doc.filename)
        if saved or file_url:
            await db.set_order_file(order_id, saved, doc.filename, file_url)
    await state.clear()

