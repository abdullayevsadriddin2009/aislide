#!/bin/sh
# alwaysdata sayti yaratilgandan keyin bir marta ishga tushiriladi.
#
# Ishlatish:
#   cd ~/aislide && sh enable_webhook.sh https://aislide.calories.alwaysdata.net
#
# Nima qiladi:
#   1) .env ichidagi PUBLIC_URL va WEBAPP_URL ni sayt manziliga yozadi
#   2) Telegram webhook'ini shu manzilga o'rnatadi
#   3) holatni chiqaradi (oxirgi xato bo'lsa ko'rinadi)

set -e
URL=${1:-}
if [ -z "$URL" ]; then
    echo "Manzil kerak: sh enable_webhook.sh https://<sayt-manzili>"
    exit 1
fi
URL=$(printf '%s' "$URL" | sed 's:/*$::')
cd "$(dirname "$0")" || exit 1

cp .env ".env.bak.$(date +%Y%m%d%H%M%S)"
sed -i "s|^PUBLIC_URL=.*|PUBLIC_URL=$URL|" .env
sed -i "s|^WEBAPP_URL=.*|WEBAPP_URL=$URL|" .env

echo "PUBLIC_URL=$URL"
.venv/bin/python webhook_set.py
