import html
import inspect

from aiogram import Router, F, types
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.fsm.context import FSMContext
import config
import database as db
from texts import t, btn_all  # btn_all qo'shildi (barcha tillardagi tugma matnlari uchun)
from states import Admin
from keyboards import (admin_kb, main_kb, check_review_kb, payment_type_kb, price_kb,
                       channel_sub_kb, admin_user_kb, admin_reply_kb, ADMIN_PREP_BTN,
                       admin_profile_kb)
from services import PRICED_SERVICES, service_name

router = Router()

def is_admin(uid):
    return uid == config.ADMIN_ID

async def _admin_lang():
    """Admin tilini olish."""
    u = await db.get_user(config.ADMIN_ID)
    if u and u["lang"] in ("uz", "ru", "en", "tr", "de", "fr"):
        return u["lang"]
    return "uz"

async def _lang_safe(uid):
    u = await db.get_user(uid)
    if u and u["lang"] in ("uz", "ru", "en", "tr", "de", "fr"):
        return u["lang"]
    return "uz"

async def _menu(message: Message):
    lang = await _admin_lang()
    users = await db.user_count()
    total_bal = await db.total_balance()
    orders = await db.order_count()
    checks = await db.pending_check_count()
    ref_bonus = await db.get_referral_bonus()
    await message.answer(
        t("admin_panel", lang, users=users, balance=total_bal, orders=orders,
          checks=checks, ref_bonus=ref_bonus),
        reply_markup=admin_kb(lang))

@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        lang = await _lang_safe(message.from_user.id)
        await message.answer(t("not_admin", lang)); return
    await state.clear()
    await _menu(message)

def _profile_text(lang):
    """Admin profili: kimga yozish kerakligi ko'rsatiladi."""
    username = str(config.ADMIN_USERNAME or "").lstrip("@") or str(config.ADMIN_ID)
    return t("admin_profile_card", lang, admin=username)


async def _send_profile(message, user_id):
    lang = await _lang_safe(user_id)
    await message.answer(_profile_text(lang),
                         reply_markup=admin_profile_kb(lang, is_admin(user_id)))


@router.message(F.text == ADMIN_PREP_BTN)
async def adm_enter_message(message: Message, state: FSMContext):
    """«Admin tayyorlaydi» matni kelsa: admin profili ko'rsatiladi."""
    await state.clear()
    await _send_profile(message, message.from_user.id)


@router.callback_query(F.data == "adm:enter")
async def adm_enter_cb(call: CallbackQuery, state: FSMContext):
    """«Admin tayyorlaydi» / «Admin tekshiradi»: admin profili va yozish tugmasi."""
    await call.answer()
    await state.clear()
    await _send_profile(call.message, call.from_user.id)


@router.callback_query(F.data == "adm:panel")
async def adm_panel_cb(call: CallbackQuery, state: FSMContext):
    """Admin profilidagi «Admin panel» tugmasi (faqat admin uchun)."""
    if not is_admin(call.from_user.id):
        lang = await _lang_safe(call.from_user.id)
        await call.answer(t("not_admin", lang), show_alert=True)
        return
    await call.answer()
    await state.clear()
    await _menu(call.message)


@router.message(Command("testapi"))
async def cmd_testapi(message: Message):
    # Never return silently: a silent exit is exactly what looked like a broken
    # command, and the log line shows which account asked and which id is admin.
    print(f"[testapi] so'rov: uid={message.from_user.id} ADMIN_ID={config.ADMIN_ID}", flush=True)
    if not is_admin(message.from_user.id):
        lang = await _lang_safe(message.from_user.id)
        await message.answer(t("not_admin", lang)); return
    lang = await _admin_lang()
    note = await message.answer(t("api_checking", lang))
    from ai_api import test_api
    try:
        result = await test_api()
    except Exception as exc:
        # The admin must always get a report, even when the check itself fails.
        print(f"[testapi] {type(exc).__name__}: {exc}", flush=True)
        result = f"Tekshiruvda xato: {type(exc).__name__}: {exc}"
    # The bot sends HTML, so model names/errors containing "<" or "&" must be
    # escaped; otherwise Telegram rejects the message and nothing is shown.
    text = t("api_result", lang, result=html.escape(str(result)[:3500], quote=False))
    try:
        await note.edit_text(text)
    except Exception:
        await message.answer(text)

def _admin_menu_target(text):
    """Admin menyu tugmasi matni bo'lsa — chaqiriladigan handler nomi."""
    text = str(text or "").strip()
    if not text:
        return None
    if text.startswith("📢"):
        if any(word in text for word in ("Majburiy", "Обязательная", "Subscription")):
            return "adm_channel"
        return "adm_broadcast"
    for marker, name in (("📊", "adm_stats"), ("✅", "adm_checks"),
                         ("👤", "adm_users"), ("💲", "adm_prices"),
                         ("🎁", "adm_ref"), ("💳", "adm_payment"),
                         ("🎚", "adm_daily_limit")):
        if text.startswith(marker):
            return name
    if "⬅️" in text or text in btn_all("btn_back"):
        return "adm_back"
    return None


@router.message(F.from_user.id == config.ADMIN_ID, F.text.func(_admin_menu_target))
async def adm_menu_dispatch(message: Message, state: FSMContext):
    """Admin menyu tugmalari istalgan kiritish holatida ham ishlaydi.

    Ilgari foydalanuvchi kartochkasida summa kutilayotgan payt «💲 Narxlar»
    bosilsa, matn summa deb o'qilib, holat tozalanardi.
    """
    name = _admin_menu_target(message.text)
    handler = globals().get(name) if name else None
    if handler is None:
        return
    await state.clear()
    params = inspect.signature(handler).parameters
    if len(params) > 1:
        await handler(message, state)
    else:
        await handler(message)


# ===== Kunlik bepul limit =====
# Bu handler boshqa matn handlerlaridan OLDIN ro'yxatga olinadi: aks holda
# foydalanuvchi kartochkasida summa kutilayotgan payt tugma matni summa deb
# o'qilib qolardi va bo'lim ochilmasdi.
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("🎚"))
async def adm_daily_limit(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    limit = await db.get_daily_limit()
    await state.set_state(Admin.daily_limit)
    await message.answer(t("adm_daily_limit_current", lang, limit=limit))


@router.message(Admin.daily_limit)
async def adm_daily_limit_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    raw = str(message.text or "").strip()
    try:
        value = int(raw)
    except Exception:
        await message.answer(t("adm_daily_limit_invalid", lang))
        return
    if value < 0:
        await message.answer(t("adm_daily_limit_invalid", lang))
        return
    limit = await db.set_daily_limit(value)
    await state.clear()
    await message.answer(t("adm_daily_limit_saved", lang, limit=limit),
                         reply_markup=admin_kb(lang))

# ===== Statistika =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("📊") | F.text.contains("Statistika") | F.text.contains("Статистика") | F.text.contains("Statistics"))
async def adm_stats(message: Message):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    users = await db.user_count()
    total_bal = await db.total_balance()
    orders = await db.order_count()
    checks = await db.pending_check_count()
    ref_bonus = await db.get_referral_bonus()
    prices = await db.get_all_prices()
    plines = "\n".join(f'  {PRICED_SERVICES.get(c, {}).get("emoji", "")} {service_name(c, lang)}: {p} so\'m'
                       for c, p in prices.items())
    await message.answer(
        t("adm_stats", lang, users=users, balance=total_bal, orders=orders,
          checks=checks, ref_bonus=ref_bonus, price_lines=plines))

# ===== Broadcast =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("Broadcast") | F.text.contains("Рассылка") | F.text.contains("Xabar yuborish"))
async def adm_broadcast(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    await state.set_state(Admin.broadcast)
    await message.answer(t("adm_broadcast_text", lang))

@router.message(Admin.broadcast)
async def adm_broadcast_send(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    users = await db.all_users()
    count = 0
    broadcast_text = message.html_text or message.text or ""
    if not broadcast_text.strip():
        await message.answer(t("adm_broadcast_text", lang))
        return
    for u in users:
        try:
            await message.bot.send_message(u["telegram_id"], broadcast_text)
            count += 1
        except Exception:
            pass
    await state.clear()
    await message.answer(t("adm_broadcast_done", lang, count=count))

# ===== Cheklar =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("✅") | F.text.contains("Chek") | F.text.contains("Чек"))
async def adm_checks(message: Message):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    checks = await db.pending_checks()
    if not checks:
        await message.answer(t("adm_no_checks", lang)); return
    for c in checks:
        try:
            await message.bot.send_photo(message.chat.id, c["photo_file_id"],
                caption=t("adm_check_caption", lang, cid=c["id"], uid=c["user_id"], amount=c["amount"]),
                reply_markup=check_review_kb(c["id"], lang))
        except Exception:
            await message.answer(f"#{c['id']}: {c['amount']}", reply_markup=check_review_kb(c["id"], lang))

@router.callback_query(F.data.startswith("chk:"))
async def adm_check_review(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        lang = await _lang_safe(call.from_user.id)
        await call.answer(t("not_admin", lang)); return
    lang = await _admin_lang()
    _, cid, action = call.data.split(":")
    cid = int(cid)
    check = await db.get_check(cid)
    if not check or check["status"] != "pending":
        await call.answer(t("adm_already_reviewed", lang)); return
        
    if action == "approve":
        await db.review_check(cid, "approved", call.from_user.id)
        await db.add_balance(check["user_id"], check["amount"])
        try:
            user_lang = await _lang_safe(check["user_id"])
            await call.bot.send_message(check["user_id"], t("topup_notify", user_lang, amount=check["amount"]))
        except Exception:
            pass
        # Tahrirlashda ham tilga moslashtiriladi
        approved_txt = t("btn_approve", lang).replace("✅ ", "")
        try:
            await call.message.edit_caption(
                caption=(call.message.caption or "") + f"\n\n✅ {approved_txt}")
        except Exception:
            pass
        await call.answer(t("adm_approved", lang, amount=check["amount"]))
    else:
        await db.review_check(cid, "rejected", call.from_user.id)
        rejected_txt = t("btn_reject", lang).replace("❌ ", "")
        try:
            await call.message.edit_caption(
                caption=(call.message.caption or "") + f"\n\n❌ {rejected_txt}")
        except Exception:
            pass
        await call.answer(t("adm_rejected", lang))

# ===== Foydalanuvchi + balans =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("👤") | F.text.contains("Foydalanuvchi") | F.text.contains("Пользователь") | F.text.contains("User"))
async def adm_users(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    await state.set_state(Admin.user_lookup)
    await message.answer(t("adm_enter_user_id", lang))

@router.message(Admin.user_lookup)
async def adm_user_info(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    try:
        uid = int(message.text.strip())
    except Exception:
        await message.answer(t("adm_invalid_id", lang)); await state.clear(); return
    u = await db.get_user(uid)
    if not u:
        await message.answer(t("adm_user_not_found", lang)); await state.clear(); return
    refs, earned = await db.referral_stats(uid)
    orders = await db.order_count(uid)
    access = await db.user_access(uid)
    await state.update_data(uid=uid)
    await state.set_state(Admin.balance_adjust)
    await message.answer(
        await _user_card(uid, u, refs, orders, access, lang),
        reply_markup=admin_user_kb(uid, blocked=bool(access["blocked"]), lang=lang))


async def _user_card(uid, user_row, refs, orders, access, lang):
    """Foydalanuvchi kartochkasi: balans, blok, limit va kunlik foydalanish."""
    limit = access.get("limit", -1)
    limit_text = t("adm_unlimited", lang) if limit < 0 else str(limit)
    status = t("adm_status_blocked", lang) if access.get("blocked") else t("adm_status_active", lang)
    daily = await db.daily_summary(uid)
    return t("adm_user_info", lang, uid=uid, balance=user_row["balance"],
             bonus=user_row["bonus_balance"], refs=refs, orders=orders,
             status_line=t("adm_status_line", lang, status=status),
             limit_line=t("adm_limit_line", lang, limit=limit_text,
                          used=access.get("used", 0)) + "\n" +
                        t("adm_daily_line", lang, used=daily["used"], limit=daily["limit"]))


async def _refresh_user_card(event, uid, lang, answer=None):
    """Kartochkani yangi holat bilan qayta ko'rsatadi."""
    u = await db.get_user(uid)
    if not u:
        return
    refs, _earned = await db.referral_stats(uid)
    orders = await db.order_count(uid)
    access = await db.user_access(uid)
    markup = admin_user_kb(uid, blocked=bool(access["blocked"]), lang=lang)
    text = await _user_card(uid, u, refs, orders, access, lang)
    message = getattr(event, "message", None) or event
    try:
        await message.answer(text, reply_markup=markup)
    except Exception:
        pass


@router.callback_query(F.data.startswith("admblk:"))
async def adm_user_block_cb(call: CallbackQuery, state: FSMContext):
    """Foydalanuvchini bloklash yoki blokdan chiqarish."""
    if not is_admin(call.from_user.id):
        await call.answer(t("not_admin", await _lang_safe(call.from_user.id)))
        return
    lang = await _admin_lang()
    try:
        _, uid, flag = call.data.split(":")
        uid = int(uid)
    except Exception:
        await call.answer(t("adm_lookup_failed", lang))
        return
    action = "blocked" if str(flag) == "1" else "unblocked"
    access = await db.set_blocked(uid, blocked=str(flag) == "1")
    await _refresh_user_card(call, uid, lang)
    key = "adm_user_blocked_ok" if access["blocked"] else "adm_user_unblocked_ok"
    await call.answer(t(key, lang))
    try:
        user_lang = await _lang_safe(uid)
        await call.bot.send_message(uid, t("blocked_user", user_lang) if access["blocked"]
                                    else t("blocked_user_lifted", user_lang))
    except Exception:
        pass
    print(f"[admin] user {uid} {action}", flush=True)


@router.callback_query(F.data.startswith("admlimclr:"))
async def adm_user_limit_clear_cb(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer(t("not_admin", await _lang_safe(call.from_user.id)))
        return
    lang = await _admin_lang()
    try:
        uid = int(call.data.split(":")[1])
    except Exception:
        await call.answer(t("adm_lookup_failed", lang))
        return
    await db.set_gen_limit(uid, -1)
    await _refresh_user_card(call, uid, lang)
    await call.answer(t("adm_limit_cleared", lang))


@router.callback_query(F.data.startswith("admdayreset:"))
async def adm_user_daily_reset_cb(call: CallbackQuery, state: FSMContext):
    """Foydalanuvchining kunlik bepul limitini qo'lda yangilash."""
    if not is_admin(call.from_user.id):
        await call.answer(t("not_admin", await _lang_safe(call.from_user.id)))
        return
    lang = await _admin_lang()
    try:
        uid = int(call.data.split(":")[1])
    except Exception:
        await call.answer(t("adm_lookup_failed", lang))
        return
    limit = await db.reset_daily_usage(uid)
    await _refresh_user_card(call, uid, lang)
    await call.answer(t("adm_daily_reset_ok", lang, limit=limit))


@router.callback_query(F.data.startswith("admlim:"))
async def adm_user_limit_cb(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer(t("not_admin", await _lang_safe(call.from_user.id)))
        return
    lang = await _admin_lang()
    try:
        uid = int(call.data.split(":")[1])
    except Exception:
        await call.answer(t("adm_lookup_failed", lang))
        return
    await state.update_data(uid=uid)
    await state.set_state(Admin.user_limit)
    await call.message.answer(t("adm_enter_limit", lang))
    await call.answer()


@router.message(Admin.user_limit)
async def adm_user_limit_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    lang = await _admin_lang()
    raw = str(message.text or "").strip().casefold().replace("♾", "0")
    raw = raw.replace("cheksiz", "0").replace("безлимит", "0").replace("unlimited", "0")
    try:
        value = int(raw)
    except Exception:
        await message.answer(t("adm_limit_invalid", lang))
        return
    data = await state.get_data()
    uid = data.get("uid")
    if not uid:
        await message.answer(t("adm_lookup_failed", lang))
        await state.clear()
        return
    access = await db.set_gen_limit(uid, value)
    await state.set_state(Admin.balance_adjust)
    limit = access.get("limit", -1)
    if limit < 0:
        await message.answer(t("adm_limit_cleared", lang))
    else:
        await message.answer(t("adm_limit_saved", lang, limit=limit, used=access.get("used", 0)))
    await _refresh_user_card(message, uid, lang)

@router.message(Admin.balance_adjust)
async def adm_balance_adjust(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    try:
        amt = int(message.text.strip())
    except Exception:
        await message.answer(t("adm_invalid_amount", lang)); await state.clear(); return
    data = await state.get_data()
    uid = data.get("uid")
    await db.add_balance(uid, amt)
    u = await db.get_user(uid)
    try:
        user_lang = await _lang_safe(uid)
        await message.bot.send_message(uid, t("balance_changed", user_lang, amount=amt, balance=u['balance']))
    except Exception:
        pass
    await state.clear()
    await message.answer(t("adm_balance_updated", lang, balance=u['balance']))

# ===== Narxlar =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("💲") | F.text.contains("Narx") | F.text.contains("Цен") | F.text.contains("Price"))
async def adm_prices(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    prices = await db.get_all_prices()
    lines = "\n".join(f'{PRICED_SERVICES.get(c, {}).get("emoji", "")} {service_name(c, lang)}: <b>{p}</b>'
                       for c, p in prices.items())
    await message.answer(t("adm_prices_current", lang, lines=lines), reply_markup=price_kb(lang))

@router.callback_query(F.data.startswith("setprice:"))
async def adm_set_price_cb(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        lang = await _lang_safe(call.from_user.id)
        await call.answer(t("not_admin", lang)); return
    lang = await _admin_lang()
    code = call.data.split(":")[1]
    s = PRICED_SERVICES.get(code, {})
    cur = await db.get_price(code)
    await state.update_data(price_code=code)
    await state.set_state(Admin.set_price)
    await call.message.answer(t("adm_enter_new_price", lang, emoji=s.get("emoji",""),
                                name=service_name(code, lang), cur=cur))
    await call.answer()

@router.message(Admin.set_price)
async def adm_set_price_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    try:
        amt = int(message.text.strip())
    except Exception:
        await message.answer(t("adm_invalid_amount", lang)); await state.clear(); return
    data = await state.get_data()
    code = data.get("price_code")
    await db.set_price(code, amt)
    await state.clear()
    await message.answer(t("adm_price_saved", lang, name=service_name(code, lang), amount=amt))

# ===== Referal bonus =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text == "🎁 Referal bonus")
async def adm_ref(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    cur = await db.get_referral_bonus()
    await state.set_state(Admin.set_ref_bonus)
    await message.answer(t("adm_enter_ref_bonus", lang, cur=cur))

@router.message(Admin.set_ref_bonus)
async def adm_ref_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    try:
        amt = int(message.text.strip())
    except Exception:
        await message.answer(t("adm_invalid_amount", lang)); await state.clear(); return
    await db.set_referral_bonus(amt)
    await state.clear()
    await message.answer(t("adm_ref_bonus_saved", lang, amount=amt))

# ===== To'lov rekvizitlari =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("💳") | F.text.contains("To'lov") | F.text.contains("Платеж") | F.text.contains("Payment"))
async def adm_payment(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    await state.set_state(Admin.payment_type)
    await message.answer(t("adm_choose_payment_type", lang), reply_markup=payment_type_kb(lang))

@router.message(Admin.payment_type)
async def adm_payment_type(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    # 6 tildagi "Orqaga" tugmasini tekshirish
    text = message.text or ""
    if text in btn_all("btn_back") or "⬅️" in text:
        await state.clear(); await _menu(message); return
    p_type = (message.text or "Card").strip()
    await state.update_data(payment_type=p_type)
    await state.set_state(Admin.payment_number)
    await message.answer(t("adm_enter_payment_number", lang, ptype=p_type),
                         reply_markup=types.ReplyKeyboardRemove())

@router.message(Admin.payment_number)
async def adm_payment_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    data = await state.get_data()
    p_type = data.get("payment_type", "Card")
    p_number = (message.text or "").strip()
    if not p_number:
        await message.answer(t("adm_enter_payment_number", lang, ptype=p_type))
        return
    await db.set_setting("payment_type", p_type)
    await db.set_setting("payment_number", p_number)
    await db.set_setting("payment_info", f"{p_type}\n{p_number}")
    await state.clear()
    await message.answer(t("adm_payment_saved", lang, ptype=p_type, pnumber=p_number),
                         reply_markup=admin_kb(lang))

# ===== Majburiy kanal obunasi =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.contains("Majburiy") | F.text.contains("Обязательная") | F.text.contains("Subscription"))
async def adm_channel(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    require_sub = await db.get_setting("require_channel_sub", "0")
    channel = await db.get_setting("channel_username", "@channel")
    status = t("adm_channel_on", lang) if require_sub == "1" else t("adm_channel_off", lang)
    await message.answer(t("adm_channel_status", lang, status=status, channel=channel),
                         reply_markup=channel_sub_kb(lang))

@router.callback_query(F.data.startswith("chsub:"))
async def adm_channel_cb(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        lang = await _lang_safe(call.from_user.id)
        await call.answer(t("not_admin", lang)); return
    lang = await _admin_lang()
    action = call.data.split(":")[1]
    if action == "on":
        await db.set_setting("require_channel_sub", "1")
        await call.message.edit_text(t("adm_channel_turned_on", lang))
    elif action == "off":
        await db.set_setting("require_channel_sub", "0")
        await call.message.edit_text(t("adm_channel_turned_off", lang))
    elif action == "set":
        await state.set_state(Admin.set_channel)
        await call.message.answer(t("adm_enter_channel", lang))
    await call.answer()

@router.message(Admin.set_channel)
async def adm_channel_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    ch = (message.text or "").strip()
    if not ch:
        await message.answer(t("adm_enter_channel", lang))
        return
    if not ch.startswith("@"):
        ch = "@" + ch
    await db.set_setting("channel_username", ch)
    await state.clear()
    await message.answer(t("adm_channel_saved", lang, channel=ch), reply_markup=admin_kb(lang))

# ===== Yordam: foydalanuvchi savoliga javob =====
@router.callback_query(F.data.startswith("sup:reply:"))
async def adm_support_reply(call: CallbackQuery, state: FSMContext):
    """Savol ostidagi «Javob berish» tugmasi: javob matnini kutadi."""
    if not is_admin(call.from_user.id):
        await call.answer(t("not_admin", await _lang_safe(call.from_user.id)))
        return
    try:
        uid = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        await call.answer("Xato tugma", show_alert=True)
        return
    lang = await _admin_lang()
    await state.set_state(Admin.reply)
    await state.update_data(reply_uid=uid)
    await call.message.answer(t("admin_reply_prompt", lang, uid=uid))
    await call.answer()


@router.message(Admin.reply)
async def adm_support_reply_send(message: Message, state: FSMContext):
    """Admin javobini foydalanuvchiga yuboradi."""
    if not is_admin(message.from_user.id): return
    lang = await _admin_lang()
    data = await state.get_data()
    uid = data.get("reply_uid")
    text = (message.text or "").strip()
    if not uid or not text:
        await message.answer(t("admin_reply_prompt", lang, uid=uid or "—"))
        return
    user_lang = await _lang_safe(uid)
    try:
        await message.bot.send_message(
            int(uid),
            t("user_reply_from_admin", user_lang, text=html.escape(text[:4000])))
    except Exception as exc:
        print(f"[support] javob yuborilmadi: uid={uid} {type(exc).__name__}: {exc}", flush=True)
        await message.answer(t("admin_reply_fail", lang))
        return
    print(f"[support] javob yuborildi: uid={uid}", flush=True)
    await state.clear()
    await message.answer(t("admin_reply_sent", lang), reply_markup=admin_kb(lang))


# ===== Orqaga =====
@router.message(F.from_user.id == config.ADMIN_ID, F.text.in_(btn_all("btn_back")) | F.text.contains("⬅️"))
async def adm_back(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    await state.clear()
    lang = await _lang_safe(message.from_user.id)
    await message.answer(t("main_menu", lang), reply_markup=main_kb(lang))
