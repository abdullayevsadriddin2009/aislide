# alwaysdata'ga joylash (webhook rejimi)

Bot Render'dagi kabi 24/7 polling bilan emas, alwaysdata'ning **sayt** jarayonida
**webhook** rejimida ishlaydi. Sabab: alwaysdata'da uzoq ishlaydigan fon
jarayonlari (Services) faqat pullik rejalarda bor, sayt esa Telegram'dan update
kelganda o'zi uyg'onadi va bo'sh turganda to'xtab turadi.

Hozirgi holat (akkaunt `calories`):

| Nima | Qiymat |
|---|---|
| Kod | `/home/calories/aislide` |
| Virtualenv | `/home/calories/aislide/.venv` (Python 3.13) |
| Baza | `/home/calories/aislide/data/bot_database.db` (SQLite) |
| Sozlamalar | `/home/calories/aislide/.env` (chmod 600) |
| Kirish nuqtasi | `asgi.py` (uvicorn) |

## 1. Panelda sayt yaratish (bir marta, qo'lda)

alwaysdata paneli → **Web → Sites → Add a site**:

| Maydon | Qiymat |
|---|---|
| Addresses | `aislide.calories.alwaysdata.net` (yangi manzil sifatida qo'shiladi) |
| Type | **User program** |
| Command | `cd /home/calories/aislide && .venv/bin/uvicorn asgi:app --host $IP --port $PORT` |
| Working directory | `/home/calories/aislide` |

Saqlagandan keyin manzilni brauzerda oching: `https://<manzil>/health` →
`OK` chiqishi kerak.

## 2. Webhook'ni ulash

Sayt ishlagach, SSH orqali bir marta:

```sh
cd ~/aislide && sh enable_webhook.sh https://aislide.calories.alwaysdata.net
```

Skript `.env` ga `PUBLIC_URL` / `WEBAPP_URL` yozadi va Telegram webhook'ini
o'rnatadi. Shundan keyin botga `/start` yozib tekshirish mumkin.

## 3. Render'ni to'xtatish (majburiy)

Bitta bot token bilan ikki joyda birdan ishlamaydi: Render'dagi eski nusxa
polling qilishda davom etsa Telegram `409 Conflict` qaytaradi va update'lar
bo'linib ketadi. alwaysdata'ga o'tgach Render servisini **suspend** qiling.

## Tekshirish

```sh
cd ~/aislide
.venv/bin/python webhook_set.py          # webhook holati va oxirgi xato
curl -s https://<manzil>/health          # OK
tail -50 ~/admin/logs/sites/*/*.log      # sayt jurnali (xatolar shu yerda)
```

## Nimalar o'zgardi (Render versiyasiga nisbatan)

- `asgi.py` — uvicorn uchun kirish nuqtasi: `POST /webhook/<WEBHOOK_SECRET>`
  (Telegram) va qolgan yo'llar (admin panel + Mini App) bitta jarayonda.
- Webhook javobi darhol `200` qaytaradi, update fonda bajariladi — 5–8 daqiqalik
  hujjat yaratish Telegram'ni kutdirib qo'ymaydi va boshqa foydalanuvchilar ham
  parallel xizmat oladi.
- `run.py` — dispatcher/middleware/xato handler'i `create_dispatcher()` ga
  ajratildi; `python run.py` (polling) avvalgidek ishlaydi.
- `webhook_set.py`, `enable_webhook.sh` — webhook'ni o'rnatish/o'chirish.
- `config.py` — `PUBLIC_URL`, `WEBHOOK_SECRET`; `WEBAPP_URL` bo'sh bo'lsa
  `PUBLIC_URL` dan olinadi.

## Ma'lum cheklovlar

- **LibreOffice yo'q**: `docx2pdf` ishlamaydi, PDF `pdf_fallback.py` (reportlab)
  orqali yasaladi. Sifatni tekshirib ko'rish kerak.
- Baza — SQLite (bitta jarayon, shuning uchun xavfsiz). alwaysdata'ning MySQL
  bazasiga o'tkazish shart emas.
- Sayt 30 daqiqa (sozlanadigan) bo'sh turgach to'xtaydi; Telegram'dan keyingi
  update kelganda yana o'zi ko'tariladi — bot uchun bu normal holat.
- Jarayon to'xtab qolsa, davom etayotgan generatsiya yo'qoladi; foydalanuvchi
  qayta yuborishi kerak bo'ladi (limit `db.refund_service` bilan qaytariladi).
