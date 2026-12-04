#!/bin/sh
# alwaysdata'da botni to'liq tekshirib, ishga tushirish.
#
# Ishlatish (SSH orqali):
#   cd ~/aislide && sh fix_alwaysdata.sh
# yoki sayt manzilini aniq berib:
#   cd ~/aislide && sh fix_alwaysdata.sh https://calories.alwaysdata.net/aislide
#
# Nima qiladi:
#   1) kodni yangilaydi (git pull)
#   2) virtualenv va kutubxonalarni tekshiradi
#   3) .env dagi PUBLIC_URL / WEBAPP_URL / SITE_PREFIX / WEBHOOK_SECRET ni to'g'rilaydi
#   4) BOT_OFF faylini o'chiradi
#   5) webhook'ni qayta o'rnatadi va Telegram holatini chiqaradi
#   6) sayt HTTP orqali javob beryaptimi tekshiradi
#
# Saytni qayta ishga tushirish faqat panelda bo'ladi:
#   Web -> Sites -> sayt -> Restart
set -e
cd "$(dirname "$0")" || exit 1

echo "=== 1) Kodni yangilash ==="
if [ -d .git ]; then
    git fetch --all --quiet || echo "ogohlantirish: git fetch ishlamadi (internet?)"
    git pull --ff-only || echo "ogohlantirish: git pull bajarilmadi — lokal o'zgarishlar bo'lishi mumkin"
else
    echo "ogohlantirish: .git topilmadi"
fi

echo
echo "=== 2) Virtualenv va kutubxonalar ==="
if [ ! -x .venv/bin/python ]; then
    echo ".venv yo'q — yaratilmoqda (bir necha daqiqa)"
    python3 -m venv .venv
    .venv/bin/pip install -q --upgrade pip
    .venv/bin/pip install -q -r requirements.txt
else
    echo ".venv bor: $(.venv/bin/python -V 2>&1)"
    .venv/bin/python -c "import aiogram, pptx, PIL, aiohttp" 2>/dev/null \
        || { echo "kutubxonalar yetishmayapti — o'rnatilmoqda"; \
             .venv/bin/pip install -q -r requirements.txt; }
fi

echo
echo "=== 3) .env sozlamalari ==="
if [ ! -f .env ]; then
    echo "XATO: .env fayli yo'q. .env.example dan nusxa oling va BOT_TOKEN/AI kalitlarni yozing:"
    echo "  cp .env.example .env && nano .env"
    exit 1
fi
chmod 600 .env 2>/dev/null || true

URL=${1:-}
if [ -z "$URL" ]; then
    URL=$(.venv/bin/python - <<'PY'
import config
print(config.PUBLIC_URL or "")
PY
)
fi
URL=$(printf '%s' "$URL" | sed 's:/*$::')
if [ -z "$URL" ]; then
    echo "XATO: sayt manzili noma'lum. Buyruqqa manzilni bering:"
    echo "  sh fix_alwaysdata.sh https://<akkaunt>.alwaysdata.net/aislide"
    exit 1
fi

# Sayt manzilidagi yo'l qismi SITE_PREFIX bo'ladi (masalan /aislide).
PREFIX=$(printf '%s' "$URL" | sed -n 's#^[a-z]*://[^/]*\(/.*\)$#\1#p')
SECRET=$(.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(24))")

set_kv() {
    key=$1; value=$2
    if grep -q "^${key}=" .env; then
        # qiymatdagi | va & belgilari uchun xavfsiz almashtirish
        .venv/bin/python - "$key" "$value" <<'PY'
import sys, pathlib
key, value = sys.argv[1], sys.argv[2]
path = pathlib.Path(".env")
lines = path.read_text(encoding="utf-8").splitlines()
out, done = [], False
for line in lines:
    if line.startswith(key + "="):
        out.append(f"{key}={value}")
        done = True
    else:
        out.append(line)
if not done:
    out.append(f"{key}={value}")
path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
    else
        printf '%s=%s\n' "$key" "$value" >> .env
    fi
}

set_kv PUBLIC_URL "$URL"
set_kv WEBAPP_URL "$URL"
set_kv SITE_PREFIX "$PREFIX"
if ! grep -q '^WEBHOOK_SECRET=.\+' .env; then
    set_kv WEBHOOK_SECRET "$SECRET"
    echo "WEBHOOK_SECRET o'rnatildi"
fi
echo "PUBLIC_URL=$URL"
echo "SITE_PREFIX=${PREFIX:-(bo'sh)}"

echo
echo "=== 4) BOT_OFF ==="
if [ -f BOT_OFF ]; then
    rm -f BOT_OFF
    echo "BOT_OFF o'chirildi (bot jim qilingan edi)"
else
    echo "BOT_OFF yo'q — yaxshi"
fi

echo
echo "=== 5) Webhook va Telegram holati ==="
.venv/bin/python webhook_set.py fix || true

echo
echo "=== 6) Sayt javobi ==="
for path in "/" "/webhook/test"; do
    code=$(curl -s -o /dev/null -m 20 -w '%{http_code}' "$URL$path" 2>/dev/null || echo 000)
    echo "$URL$path -> HTTP $code"
done
echo "(webhook/test uchun 403 normal: maxfiy yo'l noto'g'ri. 000 bo'lsa sayt ishlamayapti.)"

echo
echo "=== Tayyor ==="
echo "Endi panelda: Web -> Sites -> saytni tanlab -> Restart bosing."
echo "So'ng Telegramda botga /start yozib tekshiring."
echo "Agar hali ham javob bo'lmasa, shu buyruq chiqishini yuboring:"
echo "  tail -50 ~/admin/logs/* 2>/dev/null || true"
