# -*- coding: utf-8 -*-
"""Firebase (Firestore) — botning doimiy saqlash qatlami.

Nima uchun kerak: hosting (Render/alwaysdata) fayl tizimi kod yangilanganda
tozalanadi, shuning uchun SQLite fayli yo'qoladi. Bu modul foydalanuvchilar,
buyurtmalar va AI Chat tarixini Firestore'da saqlaydi; `database.py` ishga
tushishda ularni SQLite'ga qaytaradi va har bir yozuvda Firestore'ga nusxa
ko'chiradi.

Nima uchun `firebase-admin` SDK ishlatilmaydi: alwaysdata Free rejasida butun
akkaunt uchun 256 MB RAM bor, `firebase-admin` esa `google-cloud-firestore`
(gRPC) bilan birga ~50 MB egallaydi. Bu modul Firestore'ning REST API'siga
to'g'ridan-to'g'ri murojaat qiladi (JWT RS256 imzo + `urllib`), qo'shimcha
xotira esa ~8 MB.

Kalit faylni topish tartibi:
  1) FIREBASE_CREDENTIALS_JSON / FIREBASE_KEY_JSON muhit o'zgaruvchisi (JSON matn)
  2) /etc/secrets/firebase_key.json (Render Secret File)
  3) loyiha papkasidagi firebase_key.json / serviceAccountKey.json

Hech qanday xato botni to'xtatmaydi: Firebase bo'lmasa bot SQLite bilan ishlaydi.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

KEY_PATHS = [
    "/etc/secrets/firebase_key.json",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "firebase_key.json"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "serviceAccountKey.json"),
]
ENV_KEY_VARS = ("FIREBASE_CREDENTIALS_JSON", "FIREBASE_KEY_JSON", "FIREBASE_SERVICE_ACCOUNT")

STARTUP_ERROR = ""
SCOPE = "https://www.googleapis.com/auth/datastore"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TIMEOUT = 30


def _load_key():
    """Xizmat akkaunti JSON'ini topadi (env yoki fayl)."""
    global STARTUP_ERROR
    for var in ENV_KEY_VARS:
        raw = os.getenv(var, "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception as exc:
            STARTUP_ERROR = f"{var} JSON xato: {exc}"
            continue
        if isinstance(data, dict) and data.get("private_key"):
            return data
    for path in KEY_PATHS:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            STARTUP_ERROR = f"{path}: {exc}"
            continue
        if isinstance(data, dict) and data.get("private_key"):
            return data
        STARTUP_ERROR = f"{path}: private_key yo'q"
    return None


_KEY = _load_key()
_PRIVATE_KEY = None
if _KEY:
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        _PRIVATE_KEY = serialization.load_pem_private_key(
            str(_KEY.get("private_key") or "").encode("utf-8"), password=None)
    except Exception as exc:  # kalit buzilgan / kutubxona yo'q
        STARTUP_ERROR = f"kalit o'qilmadi: {exc}"
        _PRIVATE_KEY = None
        _KEY = None
elif not STARTUP_ERROR:
    STARTUP_ERROR = "firebase_key.json topilmadi"

PROJECT_ID = str((_KEY or {}).get("project_id") or "")
CLIENT_EMAIL = str((_KEY or {}).get("client_email") or "")
_BASE = (f"https://firestore.googleapis.com/v1/projects/{PROJECT_ID}"
         "/databases/(default)/documents") if PROJECT_ID else ""

_TOKEN = ""
_TOKEN_EXPIRES = 0.0

_USERS = "users"
_ORDERS = "orders"
_CHATS = "chats"
_ACTIONS = "user_actions"
_SETTINGS = "settings"


def is_enabled() -> bool:
    return bool(_BASE and _PRIVATE_KEY)


if is_enabled():
    print(f"✅ Firebase ulandi! Kalit: {PROJECT_ID}", flush=True)
else:
    print(f"⚠️ Firebase o'chirilgan — sabab: {STARTUP_ERROR}", flush=True)


# ============================== AUTH (JWT) ==============================
def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _access_token() -> str:
    """Xizmat akkaunti uchun OAuth2 token (kesh bilan)."""
    global _TOKEN, _TOKEN_EXPIRES
    if _TOKEN and time.time() < _TOKEN_EXPIRES:
        return _TOKEN
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iss": CLIENT_EMAIL, "scope": SCOPE, "aud": TOKEN_URL,
              "iat": now, "exp": now + 3600}
    signing = (_b64url(json.dumps(header, separators=(",", ":")).encode()) + "."
               + _b64url(json.dumps(claims, separators=(",", ":")).encode()))
    signature = _PRIVATE_KEY.sign(signing.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    assertion = signing + "." + _b64url(signature)
    body = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    }).encode("utf-8")
    request = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        payload = json.loads(response.read().decode("utf-8"))
    token = payload.get("access_token") or ""
    if not token:
        raise RuntimeError("access_token bo'sh")
    _TOKEN = token
    _TOKEN_EXPIRES = now + max(60, int(payload.get("expires_in") or 3600) - 120)
    return token


def _http(method, url, body=None, retry=True):
    """Firestore REST so'rovi. Token eskirsa bir marta yangilanadi."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {_access_token()}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 401 and retry:
            global _TOKEN
            _TOKEN = ""
            return _http(method, url, body, retry=False)
        raise
    return json.loads(raw.decode("utf-8")) if raw else {}


# ============================ TIPLARNI AYLANTIRISH ============================
def _enc(value):
    """Python qiymat -> Firestore REST maydoni."""
    if value is None:
        return {"nullValue": None}
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_enc(item) for item in value]}}
    if isinstance(value, dict):
        return {"mapValue": {"fields": {str(k): _enc(v) for k, v in value.items()}}}
    return {"stringValue": str(value)}


def _dec(field):
    """Firestore REST maydoni -> Python qiymat."""
    if not isinstance(field, dict):
        return None
    for key, value in field.items():
        if key == "nullValue":
            return None
        if key in ("booleanValue", "stringValue", "timestampValue"):
            return value
        if key == "integerValue":
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
        if key == "doubleValue":
            return float(value)
        if key == "arrayValue":
            return [_dec(item) for item in (value.get("values") or [])]
        if key == "mapValue":
            return {k: _dec(v) for k, v in (value.get("fields") or {}).items()}
    return None


def _decode_doc(doc):
    """{name, fields} -> dict (+ `fb_id`)."""
    fields = {k: _dec(v) for k, v in (doc.get("fields") or {}).items()}
    name = str(doc.get("name") or "")
    if name:
        fields["fb_id"] = name.rsplit("/", 1)[-1]
    return fields


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean(data: dict) -> dict:
    return {k: v for k, v in data.items() if v is not None}


def _collection(name) -> str:
    return f"{_BASE}/{urllib.parse.quote(name, safe='')}"


def _doc_path(collection, doc_id) -> str:
    return f"{_collection(collection)}/{urllib.parse.quote(str(doc_id), safe='')}"


def _merge_doc(collection, doc_id, fields):
    """PATCH + updateMask: mavjud hujjatni yangilaydi, yo'q bo'lsa yaratadi."""
    payload = _clean(fields)
    if not payload:
        return {}
    mask = "&".join("updateMask.fieldPaths=" + urllib.parse.quote(str(k), safe="")
                    for k in payload)
    return _http("PATCH", f"{_doc_path(collection, doc_id)}?{mask}",
                 {"fields": {k: _enc(v) for k, v in payload.items()}})


def _list_docs(collection, page_size=300, limit=5000, extra=""):
    """Kolleksiyadagi hujjatlarni varaqlab o'qiydi."""
    rows, token = [], ""
    while len(rows) < limit:
        params = {"pageSize": str(page_size)}
        if extra:
            params.update(extra)
        if token:
            params["pageToken"] = token
        url = f"{_collection(collection)}?{urllib.parse.urlencode(params)}"
        data = _http("GET", url)
        for doc in data.get("documents") or []:
            rows.append(_decode_doc(doc))
            if len(rows) >= limit:
                break
        token = str(data.get("nextPageToken") or "")
        if not token:
            break
    return rows


async def _run(func, default=None):
    """Bloklovchi REST so'rovni oqimda bajaradi; hech qachon xato ko'tarmaydi."""
    if not is_enabled():
        return default
    try:
        return await asyncio.to_thread(func)
    except Exception as exc:
        print(f"[FB] xato: {exc}", flush=True)
        return default


# ============================ FOYDALANUVCHILAR ============================
async def fb_save_user(telegram_id, username=None, first_name=None, last_name=None,
                       lang=None, balance=None, bonus_balance=None, premium=None,
                       referred_by=None, created_at=None, count_use=False):
    """Foydalanuvchini saqlash/yangilash (merge — mavjud maydonlar yo'qolmaydi)."""
    if not is_enabled():
        return
    uid = str(telegram_id)

    def op():
        fields = {
            "telegram_id": int(telegram_id),
            "username": username,
            "first_name": first_name,
            "last_name": last_name,
            "lang": lang,
            "balance": balance,
            "bonus_balance": bonus_balance,
            "premium": premium,
            "referred_by": referred_by,
            "created_at": created_at,
            "last_seen": _iso_now(),
        }
        _merge_doc(_USERS, uid, fields)
        if count_use:
            # Hujjat endi mavjud: maydonni serverda bittaga oshiramiz.
            _http("POST", f"{_BASE}:commit", {"writes": [{"transform": {
                "document": f"projects/{PROJECT_ID}/databases/(default)/documents"
                            f"/{_USERS}/{uid}",
                "fieldTransforms": [{
                    "fieldPath": "total_uses",
                    "increment": {"integerValue": "1"},
                }],
            }}]})

    await _run(op)


async def fb_load_users(limit=5000):
    """Barcha saqlangan foydalanuvchilarni qaytaradi (SQLite'ni tiklash uchun)."""
    if not is_enabled():
        return []
    return await _run(lambda: _list_docs(_USERS, limit=limit), []) or []


# ============================== BUYURTMALAR ==============================
async def fb_save_order(telegram_id, service, topic=None, options=None, price=0,
                        status="done", created_at=None):
    """Buyurtmani saqlash — statistika kod yangilangandan keyin ham qoladi."""
    if not is_enabled():
        return

    def op():
        fields = {
            "telegram_id": int(telegram_id),
            "user_id": int(telegram_id),
            "service": service,
            "topic": topic,
            "options": json.dumps(options, ensure_ascii=False) if isinstance(options, (dict, list)) else options,
            "price": price,
            "status": status,
            "created_at": created_at,
            "saved_at": _iso_now(),
        }
        _http("POST", _collection(_ORDERS),
              {"fields": {k: _enc(v) for k, v in _clean(fields).items()}})

    await _run(op)


async def fb_load_orders(limit=5000):
    if not is_enabled():
        return []

    def op():
        try:
            return _list_docs(_ORDERS, limit=limit, extra={"orderBy": "created_at"})
        except Exception:
            # Maydoni yo'q hujjat bo'lsa orderBy yiqiladi: tartibsiz o'qiymiz.
            return _list_docs(_ORDERS, limit=limit)

    return await _run(op, []) or []


async def fb_order_count():
    if not is_enabled():
        return 0

    def op():
        total, token = 0, ""
        while True:
            params = {"pageSize": "300", "mask.fieldPaths": "created_at"}
            if token:
                params["pageToken"] = token
            data = _http("GET", f"{_collection(_ORDERS)}?{urllib.parse.urlencode(params)}")
            total += len(data.get("documents") or [])
            token = str(data.get("nextPageToken") or "")
            if not token or total > 20000:
                return total

    return await _run(op, 0) or 0


# ============================ AI CHAT TARIXI ============================
async def fb_save_chat(telegram_id, messages):
    """Suhbatning oxirgi xabarlarini bitta hujjatda saqlash."""
    if not is_enabled():
        return
    uid = str(telegram_id)

    def op():
        _merge_doc(_CHATS, uid, {
            "telegram_id": int(telegram_id),
            "messages": list(messages or [])[-40:],
            "updated_at": _iso_now(),
        })

    await _run(op)


async def fb_load_chat(telegram_id):
    if not is_enabled():
        return []

    def op():
        try:
            data = _http("GET", _doc_path(_CHATS, telegram_id))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return []
            raise
        return _decode_doc(data).get("messages") or []

    return await _run(op, []) or []


async def fb_delete_chat(telegram_id):
    if not is_enabled():
        return

    def op():
        try:
            _http("DELETE", _doc_path(_CHATS, telegram_id))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise

    await _run(op)


# ============================== HARAKATLAR ==============================
async def fb_save_setting(key, value):
    """Admin o'zgartirgan sozlama (narx, to'lov rekviziti, kanal) saqlanadi."""
    if not is_enabled():
        return

    def op():
        _merge_doc(_SETTINGS, key, {
            "key": str(key),
            "value": str(value),
            "updated_at": _iso_now(),
        })

    await _run(op)


async def fb_load_settings():
    if not is_enabled():
        return {}

    def op():
        data = {}
        for row in _list_docs(_SETTINGS):
            data[str(row.get("key") or row.get("fb_id") or "")] = row.get("value")
        data.pop("", None)
        return data

    return await _run(op, {}) or {}


async def fb_log_action(telegram_id, action_type, topic=None, service_type=None):
    if not is_enabled():
        return

    def op():
        _http("POST", _collection(_ACTIONS), {"fields": {
            k: _enc(v) for k, v in _clean({
                "telegram_id": int(telegram_id),
                "action_type": action_type,
                "topic": topic,
                "service_type": service_type,
                "created_at": _iso_now(),
            }).items()
        }})

    await _run(op)


# Eski kod bilan moslik uchun nom saqlanadi.
async def fb_add_user(telegram_id, username=None, first_name=None, last_name=None,
                      lang="uz", count_use=True, **kwargs):
    await fb_save_user(telegram_id, username=username, first_name=first_name,
                       last_name=last_name, lang=lang, count_use=count_use, **kwargs)
