"""FreeLLMAPI routerini (uy kompyuteri) Render'dagi botga ulaydi.

Tunel ochadi, tashqi manzilni tekshiradi va Render'dagi `FREELLMAPI_URL`
ni o'zi yangilab, qayta deploy qiladi.

Ishga tushirish:  python tunnel/start_tunnel.py
To'xtatish:       Ctrl+C
"""

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
LOG_PATH = ROOT / "tunnel.log"
URL_PATH = ROOT / "current_url.txt"
RENDER_API = "https://api.render.com/v1"


def say(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def load_env(path):
    cfg = {}
    if not path.exists():
        raise SystemExit("tunnel/tunnel.env topilmadi. tunnel.env.example dan nusxa oling.")
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        cfg[key.strip()] = val.strip()
    return cfg


def http(url, method="GET", headers=None, body=None, timeout=30):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def check_router(base, api_key):
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    status, _ = http(base + "/v1/models", headers=headers, timeout=15)
    return status


def wait_for_url(path, pattern, proc, timeout=90):
    rx = re.compile(pattern)
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(2)
        if path.exists():
            match = rx.search(path.read_text(encoding="utf-8", errors="replace"))
            if match:
                return match.group(0)
        if proc.poll() is not None:
            return None
    return None


def update_render(cfg, value):
    api_key = cfg.get("RENDER_API_KEY", "")
    service_id = cfg.get("RENDER_SERVICE_ID", "")
    if not api_key or not service_id:
        say("Render uchun qo'lda yozing -> FREELLMAPI_URL = " + value)
        say("(Avtomatik qilish uchun tunnel.env ichida RENDER_API_KEY bo'lsin.)")
        return False
    headers = {"Authorization": "Bearer " + api_key}
    status, text = http(
        f"{RENDER_API}/services/{service_id}/env-vars/FREELLMAPI_URL",
        method="PUT", headers=headers, body={"value": value},
    )
    if status >= 300:
        say(f"Render: FREELLMAPI_URL yangilanmadi (HTTP {status}): {text[:200]}")
        return False
    say("Render: FREELLMAPI_URL yangilandi.")
    status, text = http(
        f"{RENDER_API}/services/{service_id}/deploys",
        method="POST", headers=headers, body={"clearCache": "do_not_clear"},
    )
    if status >= 300:
        say(f"Render: deploy boshlanmadi (HTTP {status}): {text[:200]}")
        return False
    say("Render: qayta deploy boshlandi (2-3 daqiqa).")
    return True


def main():
    cfg = load_env(ROOT / "tunnel.env")
    local = (cfg.get("LOCAL_URL") or "http://127.0.0.1:31415").rstrip("/")
    api_key = cfg.get("FREELLMAPI_KEY", "")
    port = urlparse(local).port or 31415

    status = 0
    try:
        status = check_router(local, api_key)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"FreeLLMAPI router javob bermadi ({local}): {exc}")
    if status != 200:
        raise SystemExit(
            f"FreeLLMAPI router javob bermadi ({local}, HTTP {status}). "
            "FreeLLMAPI dasturini oching va qayta urinib ko'ring."
        )
    say(f"FreeLLMAPI router ishlayapti: {local}")

    if LOG_PATH.exists():
        LOG_PATH.unlink()

    token = cfg.get("CLOUDFLARE_TUNNEL_TOKEN", "")
    hostname = cfg.get("CLOUDFLARE_HOSTNAME", "")
    ngrok_domain = cfg.get("NGROK_DOMAIN", "")
    cloudflared = ROOT / "bin" / "cloudflared.exe"
    ngrok = ROOT / "bin" / "ngrok.exe"

    if token:
        if not hostname:
            raise SystemExit("CLOUDFLARE_HOSTNAME bo'sh (masalan: bot.example.com).")
        if not cloudflared.exists():
            raise SystemExit("tunnel/bin/cloudflared.exe topilmadi.")
        say(f"Cloudflare named tunnel ishga tushmoqda: {hostname}")
        proc = subprocess.Popen(
            [str(cloudflared), "tunnel", "--no-autoupdate", "run", "--token", token],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        public_url = "https://" + hostname
    elif ngrok_domain:
        if not ngrok.exists():
            raise SystemExit("tunnel/bin/ngrok.exe topilmadi.")
        say(f"ngrok static domain ishga tushmoqda: {ngrok_domain}")
        log = open(LOG_PATH, "w", encoding="utf-8")
        proc = subprocess.Popen(
            [str(ngrok), "http", str(port), "--url", "https://" + ngrok_domain,
             "--log", "stdout", "--log-format", "logfmt"],
            stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        public_url = "https://" + ngrok_domain
    else:
        if not cloudflared.exists():
            raise SystemExit("tunnel/bin/cloudflared.exe topilmadi.")
        say("cloudflared quick tunnel ishga tushmoqda (manzil o'zgaruvchan)...")
        proc = subprocess.Popen(
            [str(cloudflared), "tunnel", "--no-autoupdate", "--url", local,
             "--logfile", str(LOG_PATH)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        public_url = wait_for_url(LOG_PATH, r"https://[a-z0-9-]+\.trycloudflare\.com", proc)
        if not public_url:
            proc.terminate()
            raise SystemExit("Tunnel manzili olinmadi. tunnel/tunnel.log ni tekshiring.")

    public_url = public_url.rstrip("/")
    say("Ommaviy manzil: " + public_url)
    URL_PATH.write_text(public_url + "/v1", encoding="ascii")

    ok = False
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    for _ in range(15):
        try:
            status, _ = http(public_url + "/v1/models", headers=headers, timeout=20)
            if status == 200:
                ok = True
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(5)
    say("Tekshiruv: tashqi manzil ishladi (HTTP 200)." if ok
        else "OGOHLANTIRISH: tashqi manzil hali javob bermadi.")

    update_render(cfg, public_url + "/v1")

    say("Tunel ishlayapti. Bu oynani yopmang. To'xtatish: Ctrl+C.")
    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        say("Tunel to'xtatildi.")


if __name__ == "__main__":
    main()
