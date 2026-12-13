import json
import os
import re
import secrets
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import quote

import requests

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = str(os.environ["CHAT_ID"])
STATE_FILE = Path("state.json")
DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

def tg(method, **data):
    r = requests.post(f"{API}/{method}", data=data, timeout=60)
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError(payload)
    return payload["result"]

def send(text):
    tg("sendMessage", chat_id=CHAT_ID, text=text, disable_web_page_preview=True)

def read_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {"offset": 0}

def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))

def safe_name(value):
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return (value[:100] or "video") + ".mp4"

def download_video(url):
    # Only download videos you own or are authorized to download and share.
    info = subprocess.run(
        ["yt-dlp", "--no-warnings", "--no-playlist", "--print", "%(title)s",
         "--skip-download", url],
        check=True, capture_output=True, text=True, timeout=180
    )
    title = info.stdout.strip().splitlines()[0] if info.stdout.strip() else "video"
    filename = safe_name(title)
    output = DOWNLOAD_DIR / filename
    if output.exists():
        output = DOWNLOAD_DIR / f"{secrets.token_hex(4)}_{filename}"
    subprocess.run(
        ["yt-dlp", "--no-warnings", "--no-playlist",
         "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
         "--merge-output-format", "mp4",
         "-o", str(output), url],
        check=True, timeout=1500
    )
    # yt-dlp may choose a slightly different extension/name after merging.
    candidates = sorted(DOWNLOAD_DIR.glob(output.stem + ".*"), key=lambda p: p.stat().st_mtime, reverse=True)
    if candidates:
        return candidates[0]
    raise RuntimeError("فایل خروجی پیدا نشد.")

def handle_updates(state):
    updates = tg("getUpdates", offset=state.get("offset", 0), timeout=0, allowed_updates='["message"]')
    jobs = []
    for update in updates:
        state["offset"] = update["update_id"] + 1
        msg = update.get("message", {})
        chat = str(msg.get("chat", {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        if chat != CHAT_ID or not text:
            continue
        if text in ("/start", "/help"):
            send("لینک ویدئوی مجاز یوتیوب را بفرست. در اجرای بعدی دانلود می‌شود و لینک موقت دریافت می‌کنی.")
        elif text.startswith("http://") or text.startswith("https://"):
            if "youtube.com/" in text or "youtu.be/" in text:
                jobs.append(text.split()[0])
                send("لینک دریافت شد؛ در حال آماده‌سازی دانلود.")
            else:
                send("فعلاً فقط لینک‌های YouTube پشتیبانی می‌شوند.")
        else:
            send("لطفاً لینک YouTube را بفرست.")
    save_state(state)
    return jobs

class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass

def main():
    state = read_state()
    try:
        jobs = handle_updates(state)
    except Exception as e:
        print("Telegram update error:", repr(e))
        return

    if not jobs:
        print("No new links.")
        return

    files = []
    for url in jobs:
        try:
            file_path = download_video(url)
            files.append(file_path)
            send(f"دانلود آماده شد: {file_path.name}")
        except Exception as e:
            send(f"دانلود انجام نشد: {str(e)[:700]}")

    if not files:
        return

    # Random URL prefix makes the temporary file URLs harder to guess.
    token = secrets.token_urlsafe(18)
    handler = lambda *args, **kwargs: QuietHandler(*args, directory=str(DOWNLOAD_DIR), **kwargs)
    server = ThreadingHTTPServer(("0.0.0.0", 8765), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    proc = None
    try:
        proc = subprocess.Popen(
            ["cloudflared", "tunnel", "--url", "http://localhost:8765",
             "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        public_url = None
        deadline = time.time() + 90
        while time.time() < deadline:
            line = proc.stdout.readline()
            if "trycloudflare.com" in line:
                match = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
                if match:
                    public_url = match.group(0)
                    break
            if proc.poll() is not None:
                break
        if not public_url:
            raise RuntimeError("Cloudflare Tunnel آدرس عمومی نداد.")

        for file_path in files:
            url = f"{public_url}/{quote(file_path.name)}"
            send("لینک دانلود موقت (۳۰ دقیقه):\n" + url)

        print("Serving files for 30 minutes.")
        time.sleep(1800)
    except Exception as e:
        send(f"ساخت لینک موقت ناموفق بود: {str(e)[:500]}")
    finally:
        try:
            if proc is not None:
                proc.terminate()
                proc.wait(timeout=10)
        except Exception:
            pass
        server.shutdown()
        for file_path in DOWNLOAD_DIR.glob("*"):
            try:
                file_path.unlink()
            except Exception:
                pass

if __name__ == "__main__":
    main()