import os
from dotenv import load_dotenv

load_dotenv()

# ===== Bot token =====
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "@Talaba_AI_SlideBot")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "@AbduIIayev_7").strip()
SUPPORT_CHAT = os.getenv("SUPPORT_CHAT", "@AbduIIayev_7").strip()

# ===== Ma'lumotlar bazasi =====
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Renderda doimiy disk ulangan bo'lsa: DATA_DIR=/var/data
DATA_DIR = os.getenv("DATA_DIR", BASE_DIR)
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = BASE_DIR
DB_PATH = os.path.join(DATA_DIR, "bot_database.db")

# ===== AI API =====
AI_BASE_URL = os.environ.get("AI_BASE_URL", "https://openrouter.ai/api/v1").strip()
AI_API_URL = AI_BASE_URL
AI_API_KEY = os.environ.get("AI_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "auto")
# Hugging Face Inference Providers token (hf_ prefix)
HF_TOKEN = (os.environ.get("HF_TOKEN", "")
             or os.environ.get("HUGGINGFACEHUB_API_TOKEN", "")
             or os.environ.get("HUGGINGFACE_KEY", ""))
# DeepSeek va Mistral AI kalitlari (OpenAI-mos API).
DEEPSEEK_KEY = os.environ.get("DEEPSEEK_KEY", "").strip()
MISTRAL_KEY = os.environ.get("MISTRAL_KEY", "").strip()
# FreeLLMAPI — bitta OpenAI-mos router (o'z kompyuterida ishlaydi).
# Manzil `http://127.0.0.1:31415/v1` faqat o'sha kompyuterdan ochiladi;
# Render'dan ishlashi uchun tunnel (masalan, cloudflared) manzili yoziladi.
FREELLMAPI_URL = os.environ.get("FREELLMAPI_URL", "http://127.0.0.1:31415/v1").strip()
FREELLMAPI_KEY = os.environ.get("FREELLMAPI_KEY", "").strip()
# Bo'sh bo'lsa model `/v1/models` katalogidan avtomatik tanlanadi.
FREELLMAPI_MODEL = os.environ.get("FREELLMAPI_MODEL", "").strip()
# Hugging Face Storage Buckets (S3-mos): ixtiyoriy zaxira saqlash.
HF_S3_ENDPOINT = os.environ.get("HF_S3_ENDPOINT", "").strip()
HF_S3_BUCKET = os.environ.get("HF_S3_BUCKET", "").strip()
# Bucket public bo'lsa, havolalar shu manzil orqali beriladi (ixtiyoriy).
HF_S3_PUBLIC_URL = os.environ.get("HF_S3_PUBLIC_URL", "").strip()
HF_S3_ACCESS_KEY_ID = os.environ.get("HF_S3_ACCESS_KEY_ID", "").strip()
HF_S3_SECRET_ACCESS_KEY = os.environ.get("HF_S3_SECRET_ACCESS_KEY", "").strip()

AI_TIMEOUT = int(os.getenv("AI_TIMEOUT", "120"))
# AI so'rovlari uchun proksi (http:// yoki socks5:// manzil).
# Google kaliti «User location is not supported» bersa, shu yerga boshqa
# hududdagi proksi yozilsa Gemini yana ishlaydi. Bo'sh bo'lsa ishlatilmaydi.
AI_PROXY = os.getenv("AI_PROXY", "").strip()
# Google AI (Gemini) uchun asosiy manzil. Render kabi hostinglarning IP hududi
# Gemini tomonidan bloklangan bo'lsa («User location is not supported»), shu
# yerga qo'llab-quvvatlanadigan mamlakatdagi relay yoziladi (masalan,
# Cloudflare Worker). Relay `/v1beta` bilan tugashi kerak: kod unga
# `/models/<model>:generateContent?key=...` yo'lini qo'shadi.
GOOGLE_BASE_URL = os.getenv("GOOGLE_BASE_URL", "").strip().rstrip("/")
# Bitta AI so'rovi uchun provayderlarni sinash byudjeti (soniya). Bir model
# javob bermay 120s kutib tursa, 10-12 modelni sinash hujjat generatsiyasini
# GEN_TIMEOUT (15 daqiqa) ichida tugatib ulgurmaydi va foydalanuvchi hech
# narsa olmaydi. Byudjet tugasa, so'rov tezda zaxira matnga o'tadi.
AI_ATTEMPT_BUDGET = int(os.getenv("AI_ATTEMPT_BUDGET", "180"))
# Bitta hujjat uchun umumiy chegara: undan oshsa xato xabari yuboriladi, jim qolmaydi.
GEN_TIMEOUT = int(os.getenv("GEN_TIMEOUT", "900"))
# Butun yaratish jarayoni (AI matn + rasm qidiruvi + fayl yig'ish) uchun qat'iy
# chegara. Undan oshsa jarayon to'xtatiladi, limit qaytariladi va foydalanuvchi
# aniq xato xabarini oladi — «Yaratilmoqda...» abadiy qolib ketmaydi.
CREATION_TIMEOUT = int(os.getenv("CREATION_TIMEOUT", "480"))
# Taqdimot uchun rasm qidirishga ketadigan vaqt (soniya). Commons 429 bersa
# qidiruv cheksiz cho'zilardi va fayl umuman chiqmasdi; tugasa slaydlar
# rasmsiz (dizayn vizuali bilan) davom etadi.
IMAGE_COLLECT_BUDGET = int(os.getenv("IMAGE_COLLECT_BUDGET", "120"))

# Taqdimotlarga rasm qo'shish. Standart holatda yoqilgan: rasmlar Wikimedia
# Commons'dan (bepul, API kalitsiz) slayd sarlavhasiga mosligi tekshirilib olinadi.
# SLIDE_IMAGES=1 — haqiqiy Wikimedia Commons rasmlar (standart)
# SLIDE_IMAGES=0 — generativ vizual (rasmsiz dizayn vizualari, Chegadaq oqimi kam)
# SLIDE_IMAGES=-1 — toliq rasm yo'q, faqat dizayn kodlari (minimal oqim)
SLIDE_IMAGES = int(os.getenv("SLIDE_IMAGES", "1").strip())
IMAGE_LITE = os.getenv("IMAGE_LITE", "0").strip().lower() in ("1", "true", "yes", "on")
# Slaydga qo'yiladigan rasmning eng katta tomoni (piksel). Wikimedia'dan
# kelgan 6000px foto xotirada 100 MB dan ko'p egallaydi va 256 MB RAM'li
# alwaysdata bepul tarifida OOM beradi. 1600px slayd uchun to'liq yetarli,
# fayl hajmi va xotira oqimi esa bir necha barobar kamayadi.
IMAGE_MAX_SIDE = int(os.getenv("IMAGE_MAX_SIDE", "1280"))

# ===== Proxy =====
PROXY_URL = os.getenv("PROXY_URL", "")

# ===== Web admin panel =====
WEB_ADMIN_HOST = os.getenv("WEB_ADMIN_HOST", "0.0.0.0")
WEB_ADMIN_PORT = int(os.getenv("PORT", os.getenv("WEB_ADMIN_PORT", "5000")))
WEB_ADMIN_PASSWORD = os.getenv("WEB_ADMIN_PASSWORD", "").strip()
WEB_ADMIN_SECRET_KEY = os.getenv("WEB_ADMIN_SECRET_KEY", "").strip()

# ===== Webhook (alwaysdata va shunga o'xshash hostinglar) =====
# PUBLIC_URL     — saytning public HTTPS manzili (masalan https://calories.alwaysdata.net/aislide)
# WEBHOOK_SECRET — webhook yo'lini yashiruvchi maxfiy qism
# SITE_PREFIX    — sayt domendagi yo'l ostida tursa (masalan /aislide)
PUBLIC_URL = (os.getenv("PUBLIC_URL", "").strip()
              or (os.getenv("WEBAPP_URL", "").strip())).rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
SITE_PREFIX = os.getenv("SITE_PREFIX", "").strip().rstrip("/")
if SITE_PREFIX and not SITE_PREFIX.startswith("/"):
    SITE_PREFIX = "/" + SITE_PREFIX

# ===== Telegram Mini App =====
# HTTPS manzil (Render domeni, alwaysdata sayti). Bo'sh bo'lsa Mini App tugmasi ko'rinmaydi.
WEBAPP_URL = (os.getenv("WEBAPP_URL", "").strip()
              or PUBLIC_URL
              or (os.getenv("RENDER_EXTERNAL_URL", "").strip())).rstrip("/")
# Chat input yonidagi menyu tugmasining matni (Telegram cheklovi: 64 belgi).
MINI_APP_TEXT = (os.getenv("MINI_APP_TEXT", "").strip() or "Ilova")[:64]

# ===== Kunlik bepul limit =====
# Har bir foydalanuvchi har bir xizmatdan kuniga shuncha marta bepul yaratadi.
# Limit tugasa narx bo'yicha balansdan yechiladi. 24 soatdan keyin yangilanadi.
DAILY_FREE_LIMIT = int(os.getenv("DAILY_FREE_LIMIT", "3"))

# ===== To'lov =====
FREE_MODE = os.getenv("FREE_MODE", "1") == "1"
DEFAULT_PAYMENT_INFO = os.getenv("DEFAULT_PAYMENT_INFO", "Humo: 9860 0000 0000 0000")
MIN_TOPUP = int(os.getenv("MIN_TOPUP", "1000"))

# ===== Referal =====
DEFAULT_REFERRAL_BONUS = int(os.getenv("DEFAULT_REFERRAL_BONUS", "500"))
REQUIRE_CHANNEL_SUBSCRIPTION = os.getenv("REQUIRE_CHANNEL_SUBSCRIPTION", "0") == "1"
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "@channel")
