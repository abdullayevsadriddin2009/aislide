# Tunnel: FreeLLMAPI routerini Render botiga ulash

`start_tunnel.py` quyidagini qiladi:
1. FreeLLMAPI router `127.0.0.1:31415` da ishlayotganini tekshiradi.
2. Tunel ochadi (doimiy ngrok manzili yoki cloudflared).
3. Tashqi manzilni sinaydi.
4. `RENDER_API_KEY` bo'lsa — Render'dagi `FREELLMAPI_URL` ni o'zi yangilab, qayta deploy qiladi.

## Ishga tushirish

```
cd <loyiha papkasi>
python tunnel/start_tunnel.py
```

Oyna ochiq tursin. Yopilsa tunel ham to'xtaydi.
To'xtatish: `Ctrl+C`.

## Doimiy manzil (o'zgarmaydi)

`tunnel/tunnel.env` da yozilgan:

```
NGROK_DOMAIN=area-tarnish-drained.ngrok-free.dev
```

Demak tashqi manzil har doim bir xil:

```
https://area-tarnish-drained.ngrok-free.dev/v1
```

Bu qiymatni Render → Environment → `FREELLMAPI_URL` ga **bir marta** yozasiz.
Keyingi ishga tushirishlarda manzil o'zgarmaydi.

`NGROK_DOMAIN` bo'sh bo'lsa skript cloudflared quick tunnel ishlatadi.
Uning manzili har safar o'zgaradi.

## Render'ni avtomatik yangilash (ixtiyoriy)

Manzil o'zgarsa ham qo'l tegmashi uchun:

1. dashboard.render.com → Account Settings → API Keys → yangi kalit.
2. `tunnel/tunnel.env` da `RENDER_API_KEY=` qatoriga yozing.

## Tekshirish

- Skript chiqishida: `Tekshiruv: tashqi manzil ishladi (HTTP 200).`
- Botda: `/testapi` → `FreeLLMAPI (router)` qatori.

## Fayllar

- `start_tunnel.py` — skript.
- `tunnel.env` — sozlamalar (gitga qo'shilmaydi, maxfiy).
- `bin/cloudflared.exe`, `bin/ngrok.exe` — tunel dasturlari (gitga qo'shilmaydi).
- `tunnel.log`, `current_url.txt` — ish paytida yaratiladi.
