# alwaysdata'ga joylash (webhook rejimi)

Bot Render'dagi kabi 24/7 polling bilan emas, alwaysdata'ning **sayt** jarayonida
**webhook** rejimida ishlaydi. Sabab: alwaysdata'da uzoq ishlaydigan fon
jarayonlari (Services) faqat pullik rejalarda bor, sayt esa Telegram'dan update
kelganda o'zi uyg'onadi va bo'sh turganda to'xtab turadi.

Hozirgi holat (akkaunt `calories`, **ishga tushirilgan**):

| Nima | Qiymat |
|---|---|
| Kod | `/home/calories/aislide` |
| Virtualenv | `/home/calories/aislide/.venv` (Python 3.13) |
| Baza | `/home/calories/aislide/data/bot_database.db` (SQLite) |
| Sozlamalar | `/home/calories/aislide/.env` (chmod 600) |
| Kirish nuqtasi | `asgi.py` (uvicorn) |
| Sayt manzili | `https://calories.alwaysdata.net/aislide` |
| Webhook | `https://calories.alwaysdata.net/aislide/webhook/<WEBHOOK_SECRET>` |
| Mini App | `https://calories.alwaysdata.net/aislide/app` |
| Panel → Web → Sites | `calories.alwaysdata.net/aislide`, type **User program** |

Sayt buyrug'i (panelda saqlangan):

```
/home/calories/aislide/.venv/bin/python -m uvicorn asgi:app --host $IP --port $PORT --log-level info
```

Working directory: `aislide`. Panelda saytni o'zgartirsangiz shu ikkisini
saqlang — aks holda bot ko'tarilmaydi.

## 1. Qayta o'rnatish (masalan, boshqa akkauntda)

Panelda **Web → Sites → Add a site**:

| Maydon | Qiymat |
|---|---|
| Addresses | `<akkaunt>.alwaysdata.net/aislide` |
| Type | **User program** |
| Command | `/home/<akkaunt>/aislide/.venv/bin/python -m uvicorn asgi:app --host $IP --port $PORT --log-level info` |
| Working directory | `aislide` |

So'ng SSH orqali:

```sh
cd ~/aislide && sh enable_webhook.sh https://<akkaunt>.alwaysdata.net/aislide
```

Bu `.env` ga `PUBLIC_URL` / `WEBAPP_URL` / `SITE_PREFIX` yozadi va Telegram
webhook'ini o'rnatadi. `SITE_PREFIX` Mini App sahifasidagi `/api/mini/...`
yo'llarini prefiks bilan yozish uchun kerak.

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

- **Free reja 256 MB RAM / 1 GB disk**. Bot bo'sh holatda ~70 MB RAM oladi va
  sig'adi, lekin akkauntdagi ikkinchi bot (`ovozbot`) bilan birga limitga urilib,
  jarayonlar `SIGKILL` (signal 9) olishi mumkin. Barqaror ishlash uchun Small
  reja (1 GB RAM) tavsiya etiladi.
- **Sovuq start**: sayt 30 daqiqa bo'sh turgach to'xtaydi; keyingi Telegram
  update'ida uvicorn ~20 soniyada ko'tariladi. Bu vaqtda Telegram `502` oladi va
  update'ni qayta yuboradi (sinovda 4 urinishdan keyin `200`).
- **LibreOffice yo'q**: `docx2pdf` ishlamaydi, PDF `pdf_fallback.py` (reportlab)
  orqali yasaladi. Sifatni tekshirib ko'rish kerak.
- Baza — SQLite (bitta jarayon, shuning uchun xavfsiz). alwaysdata'ning MySQL
  bazasiga o'tkazish shart emas.
- Sayt 30 daqiqa (sozlanadigan) bo'sh turgach to'xtaydi; Telegram'dan keyingi
  update kelganda yana o'zi ko'tariladi — bot uchun bu normal holat.
- Jarayon to'xtab qolsa, davom etayotgan generatsiya yo'qoladi; foydalanuvchi
  qayta yuborishi kerak bo'ladi (limit `db.refund_service` bilan qaytariladi).
