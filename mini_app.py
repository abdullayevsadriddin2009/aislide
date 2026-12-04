"""Telegram Mini App — backend (Flask blueprint).

Sahifa:      GET  /app
JSON API:    POST /api/mini/init      — initData tekshiruvi, profil + xizmatlar
             POST /api/mini/plan      — insho uchun REJA
             POST /api/mini/generate  — hujjat/slayd yaratishni navbatga qo'yish
             GET  /api/mini/job       — holat
             GET  /api/mini/download  — tayyor fayl
             GET  /api/mini/orders    — oxirgi buyurtmalar
             GET  /api/mini/profile   — balans va sozlamalar

Mini App bot bilan bir Flask jarayonida (Render'dagi bitta port) ishlaydi.
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from urllib.parse import parse_qsl

from flask import Blueprint, Response, jsonify, redirect, request, send_file

import config
from services import ALL_LANGS, SERVICES, service_name

mini = Blueprint("mini_app", __name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEBAPP_FILE = os.path.join(BASE_DIR, "webapp", "index.html")
OUTPUT_DIR = os.path.join(config.DATA_DIR, "mini")
# Buyurtma fayllari doimiy saqlanadi: 3 soatlik vaqtinchalik papkadan farqli,
# istalgan vaqtda yuklab olish mumkin.
FILES_DIR = os.path.join(config.DATA_DIR, "files")

JOBS = {}
TOKENS = {}
_LOCK = threading.Lock()
_SEMAPHORE = threading.BoundedSemaphore(max(1, int(os.getenv("MINI_MAX_JOBS", "2"))))
JOB_TTL = 3 * 3600
TOKEN_TTL = 12 * 3600
MAX_ACTIVE_PER_USER = 3

# To'liq titul varaq talab qiladigan xizmatlar (institut, fakultet, kafedra...).
TITLE_SERVICES = ("referat", "mustaqil", "kurs", "diplom")
COMPACT_AUTHOR_SERVICES = ("maqola", "tezis", "insho", "esse")


# =====================  Bazaga yordamchi funksiyalar  =====================
def _db():
    con = sqlite3.connect(config.DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    return con


def _setting(key, default=""):
    try:
        with _db() as con:
            row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default
    except Exception:
        return default


def _user_access(tg_id):
    """Admin panelidagi blok va limit holati (``remaining = -1`` — cheksiz)."""
    try:
        with _db() as con:
            row = con.execute(
                "SELECT COALESCE(blocked,0) b, COALESCE(gen_limit,-1) l,"
                " COALESCE(gen_used,0) u FROM users WHERE telegram_id=?", (int(tg_id),)
            ).fetchone()
    except Exception:
        # Ustunlar hali qo'shilmagan eski baza: cheklov yo'q.
        return {"blocked": 0, "limit": -1, "used": 0, "remaining": -1}
    if not row:
        return {"blocked": 0, "limit": -1, "used": 0, "remaining": -1}
    limit = int(row["l"] if row["l"] is not None else -1)
    used = int(row["u"] or 0)
    return {"blocked": int(row["b"] or 0), "limit": limit, "used": used,
            "remaining": -1 if limit < 0 else max(0, limit - used)}


def _use_generation(tg_id):
    """Mini App'da bitta yaratishni limitdan hisoblaydi."""
    try:
        with _db() as con:
            cur = con.execute(
                "UPDATE users SET gen_used=COALESCE(gen_used,0)+1"
                " WHERE telegram_id=? AND (COALESCE(gen_limit,-1)<0"
                " OR COALESCE(gen_used,0)<gen_limit)", (int(tg_id),))
            con.commit()
            return cur.rowcount > 0
    except Exception:
        return True


def _release_generation(tg_id):
    """Ish boshlanmay qolsa, limitdan olingan birlikni qaytaradi."""
    try:
        with _db() as con:
            con.execute("UPDATE users SET gen_used=MAX(0, COALESCE(gen_used,0)-1)"
                        " WHERE telegram_id=?", (int(tg_id),))
            con.commit()
    except Exception:
        pass


# =====================  Kunlik bepul limit  =====================
DAILY_WINDOW = 24 * 3600


def _daily_limit():
    try:
        return max(0, int(_setting("daily_free_limit", str(config.DAILY_FREE_LIMIT))))
    except (TypeError, ValueError):
        return max(0, int(config.DAILY_FREE_LIMIT))


def _daily_status(tg_id, service):
    """Bitta xizmat uchun 24 soatlik oyna: limit / ishlatilgan / yangilanish."""
    limit = _daily_limit()
    now = int(time.time())
    state = {"limit": limit, "used": 0, "remaining": limit, "reset_in": 0}
    if limit <= 0:
        state["remaining"] = 0
        return state
    try:
        with _db() as con:
            row = con.execute(
                "SELECT COALESCE(used,0) u, COALESCE(window_start,0) w"
                " FROM daily_usage WHERE user_id=? AND service=?",
                (int(tg_id), str(service))).fetchone()
    except Exception:
        return state
    if not row:
        return state
    start = int(row["w"] or 0)
    used = int(row["u"] or 0)
    if not start or now - start >= DAILY_WINDOW:
        return state
    state.update({"used": used, "remaining": max(0, limit - used),
                  "reset_in": max(0, start + DAILY_WINDOW - now)})
    return state


def _reserve_service(tg_id, service):
    """Bepul limit → narx bo'yicha to'lov → admin limiti tartibida hisoblaydi."""
    uid = int(tg_id)
    result = {"ok": False, "free": False, "price": 0, "reason": "",
              "daily_used": 0, "daily_limit": _daily_limit(),
              "reset_in": 0, "balance": 0}
    try:
        with _db() as con:
            row = con.execute(
                "SELECT COALESCE(blocked,0) b, COALESCE(gen_limit,-1) l,"
                " COALESCE(gen_used,0) u,"
                " COALESCE(balance,0)+COALESCE(bonus_balance,0) bal"
                " FROM users WHERE telegram_id=?", (uid,)).fetchone()
    except Exception:
        # Eski baza (blok/limit ustunlari yo'q) yoki o'qish xatosi: ilgari ham
        # xizmat to'xtatilmasdi, shuning uchun cheklovsiz davom etamiz.
        result.update({"ok": True, "free": True, "daily_used": 1})
        return result
    if row is None:
        result["reason"] = "blocked"
        return result
    balance = int(row["bal"] or 0)
    result["balance"] = balance
    if int(row["b"] or 0):
        result["reason"] = "blocked"
        return result
    limit = int(row["l"] if row["l"] is not None else -1)
    used = int(row["u"] or 0)
    if limit >= 0 and used >= limit:
        result["reason"] = "absolute_limit"
        return result

    daily = _daily_status(uid, service)
    result.update({"daily_used": daily["used"], "daily_limit": daily["limit"],
                   "reset_in": daily["reset_in"]})
    if daily["remaining"] > 0:
        now = int(time.time())
        use = daily["used"]
        try:
            with _db() as con:
                r = con.execute(
                    "SELECT COALESCE(used,0) u, COALESCE(window_start,0) w"
                    " FROM daily_usage WHERE user_id=? AND service=?",
                    (uid, str(service))).fetchone()
                use, start = 0, now
                if r:
                    w0 = int(r["w"] or 0)
                    if w0 and now - w0 < DAILY_WINDOW:
                        use, start = int(r["u"] or 0), w0
                con.execute(
                    "INSERT INTO daily_usage(user_id,service,used,window_start)"
                    " VALUES(?,?,?,?) ON CONFLICT(user_id,service) DO UPDATE SET"
                    " used=excluded.used, window_start=excluded.window_start",
                    (uid, str(service), use + 1, start))
                con.execute("UPDATE users SET gen_used=COALESCE(gen_used,0)+1"
                            " WHERE telegram_id=?", (uid,))
                con.commit()
        except Exception:
            # Eski baza yoki yozish xatosi xizmatni to'xtatmaydi.
            pass
        result.update({"ok": True, "free": True, "daily_used": use + 1})
        return result

    price = _price(service)
    result["price"] = price
    if price <= 0:
        result["reason"] = "daily_limit"
        return result
    if balance < price:
        result["reason"] = "balance"
        return result
    with _db() as con:
        u = con.execute(
            "SELECT COALESCE(bonus_balance,0) bb, COALESCE(balance,0) b"
            " FROM users WHERE telegram_id=?", (uid,)).fetchone()
        if not u or int(u["bb"] or 0) + int(u["b"] or 0) < price:
            result["reason"] = "balance"
            return result
        pay_bonus = min(int(u["bb"] or 0), price)
        con.execute(
            "UPDATE users SET bonus_balance=COALESCE(bonus_balance,0)-?,"
            " balance=COALESCE(balance,0)-? WHERE telegram_id=?",
            (pay_bonus, price - pay_bonus, uid))
        con.execute("UPDATE users SET gen_used=COALESCE(gen_used,0)+1"
                    " WHERE telegram_id=?", (uid,))
        con.commit()
    result.update({"ok": True, "free": False, "balance": max(0, balance - price)})
    return result


def _refund_service(tg_id, service, price=0):
    """Ish boshlanmay qolsa kunlik birlik va to'lov qaytariladi."""
    try:
        with _db() as con:
            con.execute(
                "UPDATE daily_usage SET used=MAX(0, COALESCE(used,0)-1)"
                " WHERE user_id=? AND service=?", (int(tg_id), str(service)))
            if price:
                con.execute("UPDATE users SET balance=COALESCE(balance,0)+?"
                            " WHERE telegram_id=?", (int(price), int(tg_id)))
            con.commit()
    except Exception:
        pass
    _release_generation(tg_id)


def _daily_payload(tg_id):
    """Mini App uchun har bir xizmat bo'yicha qolgan bepul limit."""
    from services import PRICED_SERVICES
    services_map = {}
    for code in PRICED_SERVICES:
        state = _daily_status(tg_id, code)
        services_map[code] = {"limit": state["limit"], "used": state["used"],
                              "remaining": state["remaining"],
                              "reset_in": state["reset_in"]}
    return {"limit": _daily_limit(), "services": services_map}


def _prices_payload():
    """Barcha xizmatlar narxi (tekshirish ham) — Mini App tasdiqlash oynasi uchun."""
    from services import PRICED_SERVICES
    return {code: _price(code) for code in PRICED_SERVICES}


def _quota_error(quota):
    """Limit/to'lov rad javobi: (json, HTTP status)."""
    reason = quota.get("reason")
    if reason == "blocked":
        return {"ok": False, "error": "blocked",
                "message": "Hisobingiz bloklangan. Admin bilan bog‘laning."}, 403
    if reason == "absolute_limit":
        return {"ok": False, "error": "limit",
                "message": "Yaratish limiti tugadi. Admin bilan bog‘laning."}, 429
    if reason == "balance":
        return {"ok": False, "error": "balance", "topup": True,
                "price": quota.get("price", 0),
                "message": "Bugungi bepul limit tugadi. Balans yetarli emas — "
                           "hisobni to‘ldiring."}, 402
    return {"ok": False, "error": "limit", "topup": True,
            "price": quota.get("price", 0),
            "message": "Bugungi bepul limit tugadi. Narx belgilanmagan — "
                       "admin bilan bog‘laning."}, 429


def _price(service):
    default = int(SERVICES.get(service, {}).get("price", 0) or 0)
    try:
        return int(_setting(f"price_{service}", str(default)))
    except (TypeError, ValueError):
        return default


def _ensure_user(tg_id, username=None, first_name=None):
    """Mini App'dan kirgan foydalanuvchini bazaga yozadi (bot bilan bir xil jadval)."""
    tg_id = int(tg_id)
    with _db() as con:
        con.execute(
            "INSERT OR IGNORE INTO users(telegram_id,username,first_name,created_at) VALUES(?,?,?,?)",
            (tg_id, username, first_name, int(time.time())),
        )
        con.commit()
        row = con.execute("SELECT * FROM users WHERE telegram_id=?", (tg_id,)).fetchone()
    return row


def _profile(uid):
    try:
        with _db() as con:
            row = con.execute("SELECT * FROM users WHERE telegram_id=?", (uid,)).fetchone()
            orders = con.execute(
                "SELECT id,service,topic,options,price,status,created_at FROM orders "
                "WHERE user_id=? ORDER BY id DESC LIMIT 30", (uid,)
            ).fetchall()
    except Exception:
        return {"id": uid, "first_name": "", "username": "", "balance": 0,
                "bonus_balance": 0, "premium": 0, "lang": "uz"}, []
    data = {
        "id": uid,
        "first_name": (row["first_name"] if row else "") or "",
        "username": (row["username"] if row else "") or "",
        "balance": int((row["balance"] if row else 0) or 0),
        "bonus_balance": int((row["bonus_balance"] if row else 0) or 0),
        "premium": int((row["premium"] if row else 0) or 0),
        "lang": (row["lang"] if row and row["lang"] in ALL_LANGS else "uz"),
    }
    history = []
    for order in orders:
        try:
            options = json.loads(order["options"] or "{}")
        except Exception:
            options = {}
        history.append({
            "id": order["id"],
            "service": order["service"],
            "service_name": service_name(order["service"], data["lang"]),
            "topic": order["topic"],
            "options": options,
            "price": int(order["price"] or 0),
            "status": order["status"],
            "created_at": int(order["created_at"] or 0),
        })
    return data, history


# =====================  Autentifikatsiya  =====================
_LAST_INIT_ERROR = ""


def verify_init_data(init_data):
    """Telegram WebApp initData imzosini tekshiradi va user dict qaytaradi."""
    global _LAST_INIT_ERROR
    _LAST_INIT_ERROR = ""
    if not init_data:
        _LAST_INIT_ERROR = "no_init_data"
        return None
    if not config.BOT_TOKEN:
        _LAST_INIT_ERROR = "no_bot_token"
        return None
    try:
        parsed = dict(parse_qsl(str(init_data), keep_blank_values=True))
    except Exception:
        _LAST_INIT_ERROR = "bad_init_data"
        return None
    received = str(parsed.pop("hash", "") or "").strip()
    if not received:
        _LAST_INIT_ERROR = "no_hash"
        return None
    # Bot API 7.2+ `signature` maydonini ham yuboradi. Ba'zi mijozlar uni hash
    # hisobiga qo'shadi, ba'zilari qo'shmaydi — ikkala variantni ham tekshiramiz.
    variants = ["\n".join(f"{key}={parsed[key]}" for key in sorted(parsed))]
    if "signature" in parsed:
        without_signature = {key: value for key, value in parsed.items() if key != "signature"}
        variants.append("\n".join(f"{key}={without_signature[key]}" for key in sorted(without_signature)))
    secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    if not any(hmac.compare_digest(hmac.new(secret, variant.encode(), hashlib.sha256).hexdigest(), received)
               for variant in variants):
        _LAST_INIT_ERROR = "bad_hash"
        print("[mini] initData imzosi mos kelmadi (BOT_TOKEN yoki maydonlar)", flush=True)
        return None
    try:
        auth_date = int(parsed.get("auth_date") or 0)
    except (TypeError, ValueError):
        auth_date = 0
    if auth_date and time.time() - auth_date > 86400:
        _LAST_INIT_ERROR = "stale"
        return None
    user = {}
    if parsed.get("user"):
        try:
            user = json.loads(parsed["user"])
        except Exception:
            user = {}
    if not isinstance(user, dict) or not user.get("id"):
        _LAST_INIT_ERROR = "no_user"
        return None
    return user


def _issue_token(user_id):
    token = secrets.token_urlsafe(32)
    with _LOCK:
        TOKENS[token] = (int(user_id), time.time() + TOKEN_TTL)
    return token


def _token_user():
    token = (request.headers.get("X-Mini-Token")
             or request.args.get("token")
             or ((request.get_json(silent=True) or {}).get("token") if request.is_json else ""))
    if not token:
        return 0
    with _LOCK:
        entry = TOKENS.get(str(token))
    if not entry:
        return 0
    user_id, expires = entry
    if time.time() > expires:
        TOKENS.pop(str(token), None)
        return 0
    return user_id


def _unauthorized():
    return jsonify({"ok": False, "error": "auth", "message": "Mini App sessiyasi tugagan. Qayta oching."}), 401


# =====================  Xizmatlar ro'yxati  =====================
def _services_payload(lang):
    from designs import DESIGN_KEYS, SUBJECT_KEYS, design_name, subject_name

    items = []
    for code, info in SERVICES.items():
        options = [int(value) for value in (info.get("options") or ())]
        if not options:
            options = [10, 15, 20]
        items.append({
            "code": code,
            "emoji": info.get("emoji", "📄"),
            "name": service_name(code, lang),
            "names": {lc: service_name(code, lc) for lc in ALL_LANGS},
            "option_type": info.get("option_type", "pages"),
            "options": options,
            "price": _price(code),
            "title_fields": code in TITLE_SERVICES,
            "author_only": code in COMPACT_AUTHOR_SERVICES,
            # Reja qadami olib tashlandi: u mavzuni o'zgartirib yuborardi.
            "needs_plan": False,
        })
    return {
        "services": items,
        "designs": [{"key": key, "name": design_name(key, lang)} for key in DESIGN_KEYS],
        "subjects": [{"key": key, "name": subject_name(key, lang)} for key in SUBJECT_KEYS],
    }


@mini.route("/app")
@mini.route("/app/")
def mini_page():
    """Mini App sahifasi (Telegram WebApp SDK bilan)."""
    if not os.path.isfile(WEBAPP_FILE):
        return "Mini App topilmadi", 404
    with open(WEBAPP_FILE, "r", encoding="utf-8") as handle:
        html = handle.read()
    injected = []
    if os.getenv("MINI_DEV") == "1":
        # Faqat lokal demo: brauzerda Telegram imzosisiz ochish uchun.
        injected.append("window.__MINI_DEV__=true;")
    username = str(getattr(config, "BOT_USERNAME", "") or "").lstrip("@").strip()
    if username:
        # initData kelmasa sahifa shu havola orqali qayta ochishni taklif qiladi.
        injected.append("window.__BOT_LINK__=" + json.dumps(f"https://t.me/{username}") + ";")
    if injected:
        html = html.replace('"use strict";', '"use strict";' + "".join(injected), 1)
    # Sayt domendagi yo'l ostida tursa (masalan calories.alwaysdata.net/aislide)
    # sahifadagi mutlaq yo'llar ham prefiks bilan yozilishi kerak: aks holda
    # /api/mini va /design-preview so'rovlari domendagi boshqa saytga ketadi.
    prefix = (getattr(config, "SITE_PREFIX", "") or "").rstrip("/")
    if prefix:
        for path in ("/api/mini", "/design-preview"):
            html = html.replace('"' + path, '"' + prefix + path)
            html = html.replace("`" + path, "`" + prefix + path)
    return Response(html, mimetype="text/html")


@mini.route("/design-preview/<key>.png")
@mini.route("/design-preview/<key>.jpg")
def design_preview_png(key):
    """6 ta dizaynning rasm ko'rinishi (botdagidek bir xil render).

    JPEG qaytariladi: PNG'dan 5-6 barobar kichik, shuning uchun Mini App'da
    oltita karta bir zumda yuklanadi. `.png` manzili ham ishlayveradi.
    """
    from design_preview import render_design_preview_jpeg
    from designs import normalize_design_key
    lang = str(request.args.get("lang") or "uz").lower()
    image = render_design_preview_jpeg(normalize_design_key(key), lang)
    response = Response(image, mimetype="image/jpeg")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@mini.route("/api/mini/init", methods=["POST"])
def api_init():
    data = request.get_json(silent=True) or {}
    tg_user = verify_init_data(data.get("initData"))
    if tg_user is None and os.getenv("MINI_DEV") == "1":
        # Faqat lokal sinov uchun: Telegram imzosisiz ham ishlaydi.
        dev_id = int(data.get("dev_user") or 0)
        if dev_id:
            tg_user = {"id": dev_id, "first_name": "Local test", "username": "dev"}
    if not tg_user or not tg_user.get("id"):
        return jsonify({"ok": False, "error": "auth", "code": _LAST_INIT_ERROR or "auth",
                        "message": "Mini App faqat Telegram ichidan ochiladi."}), 401
    uid = int(tg_user["id"])
    _ensure_user(uid, tg_user.get("username"), tg_user.get("first_name"))
    profile, history = _profile(uid)
    lang = str(data.get("lang") or profile.get("lang") or "uz").lower()
    if lang not in ALL_LANGS:
        lang = profile.get("lang") if profile.get("lang") in ALL_LANGS else "uz"
    payload = {
        "ok": True,
        "token": _issue_token(uid),
        "user": profile,
        "history": history,
        "languages": list(ALL_LANGS),
        "free_mode": _setting("free_mode", "1") == "1",
        "max_active": MAX_ACTIVE_PER_USER,
        "daily": _daily_payload(uid),
        "prices": _prices_payload(),
    }
    payload.update(_services_payload(lang))
    return jsonify(payload)


@mini.route("/api/mini/profile", methods=["GET"])
def api_profile():
    uid = _token_user()
    if not uid:
        return _unauthorized()
    profile, history = _profile(uid)
    return jsonify({"ok": True, "user": profile, "history": history,
                    "free_mode": _setting("free_mode", "1") == "1",
                    "daily": _daily_payload(uid),
                    "prices": _prices_payload()})


@mini.route("/api/mini/orders", methods=["GET"])
def api_orders():
    uid = _token_user()
    if not uid:
        return _unauthorized()
    _profile_data, history = _profile(uid)
    return jsonify({"ok": True, "orders": history})


@mini.route("/api/mini/order", methods=["GET"])
def api_order():
    """Bitta buyurtma tafsiloti (buyurtmalar ro'yxatidan bosilganda)."""
    uid = _token_user()
    if not uid:
        return _unauthorized()
    try:
        order_id = int(request.args.get("id") or 0)
    except (TypeError, ValueError):
        order_id = 0
    if not order_id:
        return jsonify({"ok": False, "error": "id", "message": "Buyurtma topilmadi."}), 404
    try:
        with _db() as con:
            row = con.execute(
                "SELECT id,service,topic,options,price,status,created_at FROM orders "
                "WHERE id=? AND user_id=?", (order_id, int(uid))
            ).fetchone()
    except Exception:
        row = None
    if not row:
        return jsonify({"ok": False, "error": "id", "message": "Buyurtma topilmadi."}), 404
    try:
        options = json.loads(row["options"] or "{}")
    except Exception:
        options = {}
    lang_row = _profile(uid)[0]
    job_id = None
    job = None
    for key, item in JOBS.items():
        if item.get("user_id") == uid and item.get("order_id") == order_id:
            job = item
            job_id = key
            break
    stored_path, stored_name = _order_file(uid, order_id)
    return jsonify({
        "ok": True,
        "download": bool(stored_path or _order_url(uid, order_id)),
        "filename": stored_name,
        "order": {
            "id": row["id"],
            "service": row["service"],
            "service_name": service_name(row["service"], lang_row.get("lang", "uz")),
            "topic": row["topic"],
            "options": options,
            "price": int(row["price"] or 0),
            "status": row["status"],
            "created_at": int(row["created_at"] or 0),
        },
        "job": job_id if job and job.get("status") == "done" else None,
        "file": bool(job and job.get("file") and os.path.isfile(job["file"])),
    })


# =====================  AI Chat  =====================
def _chat_history(uid, limit=16):
    try:
        with _db() as con:
            rows = con.execute(
                "SELECT role, content FROM chat_messages WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (int(uid), limit),
            ).fetchall()
    except Exception:
        return []
    return [{"role": row["role"], "content": row["content"]} for row in reversed(rows)]


def _chat_save(uid, role, text):
    try:
        with _db() as con:
            con.execute(
                "INSERT INTO chat_messages(user_id,role,content,created_at) VALUES(?,?,?,?)",
                (int(uid), role, str(text)[:8000], int(time.time())),
            )
            con.commit()
    except Exception:
        pass


@mini.route("/api/mini/chat", methods=["GET", "POST"])
def api_chat():
    """Botdagi AI Chat bilan bir xil suhbat (tarix umumiy)."""
    uid = _token_user()
    if not uid:
        return _unauthorized()
    if request.method == "GET":
        return jsonify({"ok": True, "messages": _chat_history(uid, 30)})

    data = request.get_json(silent=True) or {}
    message = re.sub(r"\s+", " ", str(data.get("message") or "")).strip()
    if not message:
        return jsonify({"ok": False, "error": "message", "message": "Savol bo'sh."}), 400
    message = message[:4000]
    lang = str(data.get("lang") or "uz").lower()
    if lang not in ALL_LANGS:
        lang = "uz"

    try:
        import ai_pool
        history_pairs = ai_pool.chat_history_limit() or 8
    except Exception:
        history_pairs = 8
    # "Juft xabar" — savol + javob, shuning uchun ikki barobar qator olinadi.
    history = _chat_history(uid, max(2, history_pairs * 2))
    try:
        from ai_api import chat_answer
        answer = asyncio.run(chat_answer(message, user_lang=lang, history=history))
    except Exception as exc:
        return jsonify({"ok": False, "error": "chat", "message": str(exc)[:200]}), 502
    if not answer or not str(answer).strip():
        try:
            import ai_pool
            custom_error = ai_pool.chat_error()
        except Exception:
            custom_error = ""
        return jsonify({"ok": False, "error": "chat",
                        "message": custom_error or "AI javob bermadi. Birozdan keyin urinib ko'ring."}), 502
    answer = str(answer).strip()[:8000]
    _chat_save(uid, "user", message)
    _chat_save(uid, "assistant", answer)
    return jsonify({"ok": True, "answer": answer})


# =====================  Insho REJA  =====================
@mini.route("/api/mini/plan", methods=["POST"])
def api_plan():
    uid = _token_user()
    if not uid:
        return _unauthorized()
    data = request.get_json(silent=True) or {}
    topic = re.sub(r"\s+", " ", str(data.get("topic") or "")).strip()
    lang = str(data.get("lang") or "uz").lower()
    if len(topic) < 3:
        return jsonify({"ok": False, "error": "topic", "message": "Mavzuni yozing."}), 400
    if lang not in ALL_LANGS:
        lang = "uz"
    try:
        pages = int(data.get("pages") or 3)
    except (TypeError, ValueError):
        pages = 3
    try:
        from ai_api import generate_insho_plan
        plan = asyncio.run(generate_insho_plan(topic, lang, pages))
    except Exception as exc:
        return jsonify({"ok": False, "error": "plan", "message": str(exc)[:200]}), 500
    return jsonify({"ok": True, "plan": plan})


# =====================  Esse tekshirish  =====================
CHECK_MAX_BYTES = 20 * 1024 * 1024
CHECK_DOCX = (".docx",)
CHECK_TXT = (".txt", ".md", ".rtf")
CHECK_IMAGES = (".jpg", ".jpeg", ".png", ".webp")


@mini.route("/api/mini/check", methods=["POST"])
def api_check():
    """Esseni botdagi kabi 12 rasmiy mezon bo'yicha tekshiradi."""
    uid = _token_user()
    if not uid:
        return _unauthorized()
    access = _user_access(uid)
    if access["blocked"]:
        return jsonify({"ok": False, "error": "blocked",
                        "message": "Hisobingiz bloklangan. Admin bilan bog‘laning."}), 403
    import essay_checker
    from texts import t as text_of

    # Brauzer FormData yuboradi; API mijozi JSON yuborishi ham mumkin.
    payload = request.get_json(silent=True) or {}
    lang = str(request.form.get("lang") or payload.get("lang")
               or request.args.get("lang") or "uz").lower()
    if lang not in ALL_LANGS:
        lang = "uz"
    topic = re.sub(r"\s+", " ", str(request.form.get("topic")
                                    or payload.get("topic") or "")).strip()[:300]
    body = str(request.form.get("text") or payload.get("text") or "").strip()
    from_image = False
    # Bir xil fayl qayta yuklansa, ball o'zgarmasin: manba bo'yicha kesh kaliti.
    cache_key = None
    upload = request.files.get("file")
    if upload and upload.filename:
        name = str(upload.filename).lower()
        if name.endswith(".pdf"):
            return jsonify({"ok": False, "error": "pdf",
                            "message": text_of("check_pdf", lang)}), 400
        data = upload.read(CHECK_MAX_BYTES + 1)
        if len(data) > CHECK_MAX_BYTES:
            return jsonify({"ok": False, "error": "size",
                            "message": "Fayl juda katta — 20 MB gacha."}), 400
        cache_key = "mini:" + hashlib.sha256(data).hexdigest()
        try:
            if name.endswith(CHECK_DOCX):
                body = essay_checker.extract_docx_text(data)
            elif name.endswith(CHECK_TXT):
                body = essay_checker.decode_text(data)
            elif name.endswith(CHECK_IMAGES):
                from_image = True
                body = asyncio.run(essay_checker.ocr_image(data, lang)) or ""
                if not body.strip():
                    # Surat yaroqli bo'lishi mumkin — xizmat javob bermagan bo'lsa,
                    # «suratni aniqroq oling» deb ayblamaymiz.
                    key = ("check_ocr_busy"
                           if essay_checker.LAST_OCR_REASON == "unavailable"
                           else "check_image_unreadable")
                    return jsonify({"ok": False, "error": "image",
                                    "message": text_of(key, lang)}), 400
            else:
                return jsonify({"ok": False, "error": "format",
                                "message": text_of("check_unsupported", lang)}), 400
        except Exception as exc:
            print(f"[mini] check fayl xatosi: {type(exc).__name__}: {exc}", flush=True)
            return jsonify({"ok": False, "error": "format",
                            "message": text_of("check_unsupported", lang)}), 400
    body = str(body or "").strip()
    if len(body) < 40:
        return jsonify({"ok": False, "error": "empty",
                        "message": text_of("check_empty", lang)}), 400
    # Tekshirish ham xizmat: botdagi kabi kunlik bepul limit hisoblanadi.
    # AI javob bera olmasa, olingan birlik qaytariladi.
    quota = _reserve_service(uid, "check")
    if not quota["ok"]:
        body_json, status = _quota_error(quota)
        return jsonify(body_json), status
    try:
        print(f"[mini] check matn: {essay_checker.word_count(body)} so'z "
              f"(rasm={from_image})", flush=True)
        report = asyncio.run(essay_checker.analyze_essay(body, lang, topic,
                                                        from_image=from_image,
                                                        cache_key=cache_key))
    except Exception as exc:
        print(f"[mini] check xatosi: {type(exc).__name__}: {exc}", flush=True)
        report = None
    if not report:
        _refund_service(uid, "check", 0 if quota["free"] else quota["price"])
        return jsonify({"ok": False, "error": "check",
                        "message": text_of("check_ai", lang)}), 502
    if report.get("not_graded"):
        # Ball o'ylab topilmaydi: Mini App ham halol xabarni ko'rsatadi.
        return jsonify({"ok": False, "error": "busy",
                        "message": essay_checker.not_graded_text(report, lang)}), 200
    return jsonify({"ok": True, "report": essay_checker.report_payload(report, lang)})


# =====================  Generatsiya navbati  =====================
def _clean_jobs():
    now = time.time()
    with _LOCK:
        stale = [jid for jid, job in JOBS.items() if now - float(job.get("created", now)) > JOB_TTL]
    for jid in stale:
        job = JOBS.pop(jid, None)
        path = job.get("file") if job else None
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass


def _payload_options(service, data):
    info = SERVICES.get(service, {})
    option_type = info.get("option_type", "pages")
    allowed = [int(value) for value in (info.get("options") or (10, 15, 20))]
    options = {}
    raw = data.get("options") or {}
    if not isinstance(raw, dict):
        raw = {}
    if option_type in ("pages", "questions", "words"):
        try:
            value = int(raw.get(option_type) or raw.get("value") or allowed[0])
        except (TypeError, ValueError):
            value = allowed[0]
        if value not in allowed:
            value = min(allowed, key=lambda item: abs(item - value))
        options[option_type] = value
    if option_type == "slides":
        try:
            count = int(raw.get("count") or data.get("slide_count") or allowed[0])
        except (TypeError, ValueError):
            count = allowed[0]
        # Botdagi kabi faqat tayyor variantlar: 10 / 15 / 20.
        options["count"] = min(allowed, key=lambda item: abs(item - count))
    if service == "insho":
        options["plan"] = str(data.get("plan") or "")[:4000]
    return options


def _extra_data(service, data, options):
    return {
        "ref_institution": str(data.get("institution") or "").strip()[:160],
        "ref_faculty": str(data.get("faculty") or "").strip()[:120],
        "ref_dept": str(data.get("dept") or "").strip()[:120],
        "ref_subject": str(data.get("subject") or "").strip()[:120],
        "ref_author": str(data.get("author") or "").strip()[:120],
        "ref_checker": str(data.get("checker") or "").strip()[:120],
        "ref_email": str(data.get("email") or "").strip()[:120],
        "ref_brief": str(data.get("brief") or "").strip()[:400],
        "insho_plan": options.get("plan", ""),
    }


def _safe_name(text, fallback="document"):
    value = "".join(char for char in str(text or "")[:30] if char.isalnum() or char in " _-").strip()
    return (value.replace(" ", "_") or fallback)


def _start_job(user_id, payload):
    _clean_jobs()
    with _LOCK:
        active = sum(1 for job in JOBS.values()
                     if job.get("user_id") == user_id and job.get("status") in ("queued", "running"))
        if active >= MAX_ACTIVE_PER_USER:
            return None
        job_id = uuid.uuid4().hex
        JOBS[job_id] = {
            "id": job_id,
            "user_id": user_id,
            "status": "queued",
            "stage": "queued",
            "created": time.time(),
            "payload": payload,
        }
    threading.Thread(target=_worker, args=(job_id,), daemon=True).start()
    return job_id


def _refund_job_quota(job):
    """Yaratish xato bilan tugasa: kunlik birlik va to'lov qaytariladi (bir marta)."""
    if not job or job.get("quota_refunded"):
        return
    payload = job.get("payload") or {}
    quota = payload.get("_quota") or {}
    if not quota:
        return
    job["quota_refunded"] = True
    try:
        _refund_service(job.get("user_id"), payload.get("service", ""),
                        int(quota.get("price") or 0))
    except Exception:
        pass


def _worker(job_id):
    with _SEMAPHORE:
        try:
            asyncio.run(_generate(job_id))
        except Exception as exc:  # pragma: no cover - himoya qatlami
            job = JOBS.get(job_id)
            if job:
                job["status"] = "error"
                job["error"] = str(exc)[:300]
                _refund_job_quota(job)


async def _generate(job_id):
    job = JOBS.get(job_id)
    if not job:
        return
    payload = job["payload"]
    service = payload["service"]
    topic = payload["topic"]
    lang = payload["lang"]
    options = payload["options"]
    fmt = payload.get("format", "docx")
    author = payload.get("author") or ""
    data = payload.get("extra") or {}
    try:
        job["status"] = "running"
        job["stage"] = "writing"

        if service == "slide":
            from pptx_generator import generate_pptx
            from ai_api import generate_slides_structured
            from designs import subject_name

            from services import slide_body_count, slide_image_total

            count = int(options.get("count") or 10)
            subject_key = payload.get("subject_key") or "umumiy"
            subject = subject_name(subject_key, lang)
            # Bot bilan bir xil: mavzu o'zgartirilmaydi (tarjima qilinmaydi).
            generation_topic = topic
            slides_content, real = await generate_slides_structured(
                generation_topic, subject, lang, slide_body_count(count))
            job["stage"] = "images"
            images = []
            if config.SLIDE_IMAGES:
                try:
                    from handlers.creation import _collect_images
                    # Rasmlar bosqichiga alohida chegara: Commons sekinlashsa
                    # Mini App job abadiy «rasm yuklanmoqda»da qolmasin.
                    img_budget = max(10, int(getattr(config, "IMAGE_COLLECT_BUDGET", 120)))
                    images = await asyncio.wait_for(
                        _collect_images(
                            generation_topic, slides_content,
                            total=slide_image_total(len(slides_content)), lang=lang),
                        timeout=img_budget)
                except Exception:
                    images = []
            job["stage"] = "building"
            buffer = generate_pptx(
                topic=generation_topic, subject=subject, lang=lang,
                design_key=payload.get("design_key") or "modern",
                slide_count=count, slides_content=slides_content,
                images=images, author=author,
            )
            if images:
                try:
                    import shutil
                    from pathlib import Path
                    shutil.rmtree(Path(images[0]).parent, ignore_errors=True)
                except Exception:
                    pass
            content, ext = buffer.read(), "pptx"
            # Rasm bilan ishlash tugadi: xotirani OS'ga qaytaramiz (alwaysdata
            # 256 MB limitida bu muhim).
            try:
                from handlers.creation import _release_memory
                _release_memory()
            except Exception:
                pass
            if fmt == "pdf":
                # Taqdimot PDF tanlangan bo'lsa, PDF bo'lib tushadi (bot bilan bir xil).
                job["stage"] = "convert"
                try:
                    from handlers.creation import _to_pdf
                    pdf = _to_pdf(content, topic, "pptx")
                    if pdf:
                        content, ext = pdf, "pdf"
                except Exception:
                    pass
        else:
            from ai_api import generate as generate_content
            from docx_generator import generate_docx

            # Botdagi kabi: mavzu o'zgartirilmaydi, matn tanlangan tilda yoziladi.
            generation_topic = topic
            text, real = await generate_content(service, generation_topic, options, lang)
            job["stage"] = "building"
            # Hajm bot bilan bir xil funksiyada hisoblanadi: test — savollar
            # soni, esse — so'z hajmi, qolganlari sahifa.
            from services import document_pages
            pages = document_pages(service, options)
            buffer = generate_docx(
                generation_topic, service_name(service, lang), service, lang, pages, text,
                author=author, extra_data=data,
            )
            content, ext = buffer.read(), "docx"
            if fmt == "pdf":
                job["stage"] = "convert"
                try:
                    from handlers.creation import _to_pdf
                    pdf = _to_pdf(content, topic)
                    if pdf:
                        content, ext = pdf, "pdf"
                except Exception:
                    pass

        filename = f"{_safe_name(service_name(service, lang))}_{_safe_name(topic)}_{job_id[:6]}.{ext}"
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        path = os.path.join(OUTPUT_DIR, f"{job_id}.{ext}")
        with open(path, "wb") as handle:
            handle.write(content)
        note = ""
        if not real:
            try:
                from ai_api import get_last_error
                note = str(get_last_error() or "").strip()[:300]
            except Exception:
                note = ""
        job.update(status="done", stage="done", file=path, filename=filename,
                   size=len(content), real=bool(real), note=note)
        job["order_id"] = _save_order(job["user_id"], service, topic, options)
        if job["order_id"]:
            job["stored"] = _store_file(job["order_id"], content, ext, filename)
    except Exception as exc:
        job["status"] = "error"
        job["stage"] = "error"
        job["error"] = str(exc)[:300] or exc.__class__.__name__
        _refund_job_quota(job)


def _store_file(order_id, content, ext, filename):
    """Faylni doimiy papkaga yozib, buyurtmaga bog'laydi."""
    try:
        os.makedirs(FILES_DIR, exist_ok=True)
        path = os.path.join(FILES_DIR, f"{int(order_id)}.{ext}")
        with open(path, "wb") as handle:
            handle.write(content)
        with _db() as con:
            con.execute("UPDATE orders SET file_path=?, file_name=? WHERE id=?",
                        (path, filename, int(order_id)))
            con.commit()
        return path
    except Exception:
        return None


def _order_file(uid, order_id):
    """(path, filename) — buyurtma fayli mavjud bo'lsa."""
    try:
        with _db() as con:
            row = con.execute(
                "SELECT file_path, file_name FROM orders WHERE id=? AND user_id=?",
                (int(order_id), int(uid)),
            ).fetchone()
    except Exception:
        return None, None
    if not row:
        return None, None
    path = row["file_path"] if "file_path" in row.keys() else None
    name = row["file_name"] if "file_name" in row.keys() else None
    if path and os.path.isfile(path):
        return path, name or os.path.basename(path)
    return None, None


def _order_url(uid, order_id):
    """HF bucketdagi doimiy nusxa havolasi (bo'lsa)."""
    try:
        with _db() as con:
            row = con.execute(
                "SELECT file_url FROM orders WHERE id=? AND user_id=?",
                (int(order_id), int(uid)),
            ).fetchone()
    except Exception:
        return ""
    if not row or "file_url" not in row.keys():
        return ""
    return str(row["file_url"] or "").strip()


def _save_order(user_id, service, topic, options):
    try:
        with _db() as con:
            cur = con.execute(
                "INSERT INTO orders(user_id,service,topic,options,price,status,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (int(user_id), service, topic, json.dumps(options, ensure_ascii=False),
                 _price(service), "done", int(time.time())),
            )
            con.commit()
            return cur.lastrowid
    except Exception:
        return None


@mini.route("/api/mini/generate", methods=["POST"])
def api_generate():
    uid = _token_user()
    if not uid:
        return _unauthorized()
    data = request.get_json(silent=True) or {}
    access = _user_access(uid)
    if access["blocked"]:
        return jsonify({"ok": False, "error": "blocked",
                        "message": "Hisobingiz bloklangan. Admin bilan bog‘laning."}), 403
    if access["remaining"] == 0:
        return jsonify({"ok": False, "error": "limit",
                        "message": f"Yaratish limiti tugadi ({access['used']}/{access['limit']}). "
                                   "Admin bilan bog‘laning."}), 429
    service = str(data.get("service") or "").strip()
    if service not in SERVICES:
        return jsonify({"ok": False, "error": "service", "message": "Xizmat tanlanmadi."}), 400
    topic = re.sub(r"\s+", " ", str(data.get("topic") or "")).strip()
    if len(topic) < 3:
        return jsonify({"ok": False, "error": "topic", "message": "Mavzuni to‘liqroq yozing."}), 400
    if len(topic) > 200:
        topic = topic[:200]
    lang = str(data.get("lang") or "uz").lower()
    if lang not in ALL_LANGS:
        lang = "uz"
    fmt = str(data.get("format") or "docx").lower()
    if fmt not in ("docx", "pdf", "pptx"):
        fmt = "docx"
    if service == "slide":
        fmt = "pptx"
    options = _payload_options(service, data)
    extra = _extra_data(service, data, options)
    subject_key = ""
    # Fan yo'nalishi barcha xizmatlarda tanlanadi; belgilanmasa material
    # mavzuning o'zi bo'yicha yoziladi.
    requested = str(data.get("subject_key") or "").strip()
    try:
        from designs import SUBJECT_KEYS, subject_name as subject_display_name
        if requested in SUBJECT_KEYS:
            subject_key = requested
            if (service != "slide" and requested != "umumiy"
                    and not str(extra.get("ref_subject") or "").strip()):
                # Titul varaqda tanlangan fan ko'rsatiladi.
                extra["ref_subject"] = subject_display_name(requested, lang)
    except Exception:
        subject_key = ""
    if service != "slide":
        # Hujjat mazmuni ham tanlangan fanga mos yoziladi.
        options["subject"] = str(extra.get("ref_subject") or "").strip()
    payload = {
        "service": service,
        "topic": topic,
        "lang": lang,
        "options": options,
        "format": fmt,
        "author": str(data.get("author") or "").strip()[:120],
        "subject_key": subject_key,
        "design_key": str(data.get("design_key") or "").strip()[:40],
        "extra": extra,
    }
    # Kunlik bepul limit tugasa pulli bo'ladi; balans yetmasa to'ldirish taklif
    # qilinadi. Limit hisobi faqat ish haqiqatan boshlanganda saqlanadi.
    quota = _reserve_service(uid, service)
    if not quota["ok"]:
        body, status = _quota_error(quota)
        return jsonify(body), status
    # Ish xato bilan tugasa, bu birlik (yoki to'lov) qaytariladi.
    payload["_quota"] = {"free": bool(quota["free"]),
                         "price": 0 if quota["free"] else int(quota["price"])}
    job_id = _start_job(uid, payload)
    if not job_id:
        _refund_service(uid, service, 0 if quota["free"] else quota["price"])
        return jsonify({"ok": False, "error": "busy",
                        "message": "Bir vaqtda ko‘pi bilan 3 ta ish yaratish mumkin."}), 429
    return jsonify({"ok": True, "job": job_id})


@mini.route("/api/mini/job", methods=["GET"])
def api_job():
    uid = _token_user()
    if not uid:
        return _unauthorized()
    job = JOBS.get(str(request.args.get("id") or ""))
    if not job or job.get("user_id") != uid:
        return jsonify({"ok": False, "error": "job", "message": "Ish topilmadi."}), 404
    response = {
        "ok": True,
        "id": job["id"],
        "status": job["status"],
        "stage": job["stage"],
        "filename": job.get("filename"),
        "size": job.get("size"),
        "error": job.get("error"),
        "real": job.get("real"),
        "note": job.get("note"),
        "elapsed": int(time.time() - float(job.get("created") or time.time())),
    }
    return jsonify(response)


@mini.route("/api/mini/download", methods=["GET"])
def api_download():
    uid = _token_user()
    if not uid:
        return _unauthorized()

    # Doimiy saqlangan buyurtma fayli (muddat cheklovisiz).
    order_id = request.args.get("order")
    if order_id:
        try:
            order_id = int(order_id)
        except (TypeError, ValueError):
            order_id = 0
        path, name = _order_file(uid, order_id) if order_id else (None, None)
        if not path and order_id:
            # Doimiy nusxa yo'q bo'lsa, hali xotirada turgan ish faylini beramiz.
            for item in JOBS.values():
                if (item.get("user_id") == uid and item.get("order_id") == order_id
                        and item.get("file") and os.path.isfile(item["file"])):
                    path, name = item["file"], item.get("filename")
                    break
        if path:
            return send_file(path, as_attachment=True, download_name=name)
        if order_id:
            # Lokal nusxa o'chgan bo'lsa — HF bucketdagi doimiy havolaga yo'naltiramiz.
            remote = _order_url(uid, order_id)
            if remote:
                return redirect(remote)
        return jsonify({"ok": False, "error": "file", "message": "Fayl topilmadi."}), 404

    job = JOBS.get(str(request.args.get("id") or ""))
    if not job or job.get("user_id") != uid or job.get("status") != "done":
        return jsonify({"ok": False, "error": "file", "message": "Fayl tayyor emas."}), 404
    path = job.get("file")
    if not path or not os.path.isfile(path):
        return jsonify({"ok": False, "error": "file", "message": "Fayl o‘chirilgan."}), 404
    return send_file(path, as_attachment=True, download_name=job.get("filename") or os.path.basename(path))


@mini.route("/api/mini/send", methods=["POST"])
def api_send():
    """Tayyor faylni foydalanuvchining Telegram chatiga bot orqali yuboradi."""
    uid = _token_user()
    if not uid:
        return _unauthorized()
    data = request.get_json(silent=True) or {}
    job = JOBS.get(str(data.get("job") or ""))
    filename = None
    if job and job.get("user_id") == uid and job.get("status") == "done":
        path = job.get("file")
        filename = job.get("filename")
    else:
        job = None
        path = None
    if not path or not os.path.isfile(path):
        # Doimiy saqlangan nusxa
        try:
            order_id = int(data.get("order") or 0)
        except (TypeError, ValueError):
            order_id = 0
        path, stored_name = _order_file(uid, order_id) if order_id else (None, None)
        filename = stored_name
    if not path or not os.path.isfile(path):
        return jsonify({"ok": False, "error": "file", "message": "Fayl topilmadi."}), 404
    if not config.BOT_TOKEN:
        return jsonify({"ok": False, "error": "bot", "message": "Bot tokeni sozlanmagan."}), 500

    async def _send():
        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties
        from aiogram.types import FSInputFile

        bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
        try:
            await bot.send_document(
                chat_id=int(uid),
                document=FSInputFile(path, filename=filename or os.path.basename(path)),
            )
        finally:
            await bot.session.close()

    try:
        asyncio.run(_send())
    except Exception as exc:
        return jsonify({"ok": False, "error": "send", "message": str(exc)[:200]}), 502
    return jsonify({"ok": True})
