
import json
import os
import re
import secrets
import subprocess
import threading
import time
import queue
import mimetypes

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import requests


# =========================
# Configuration
# =========================

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
CHAT_ID = str(os.environ["CHAT_ID"]).strip()

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

STATE_FILE = Path("state.json")
DOWNLOAD_DIR = Path("downloads")

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

DOWNLOAD_DURATION = 1800
TUNNEL_PORT = 8765

REQUEST = requests.Session()
REQUEST.headers.update({"User-Agent": "Telegram-Video-Bot/1.0"})


# =========================
# Telegram
# =========================

def tg(method, **data):
    response = REQUEST.post(
        f"{API}/{method}",
        data=data,
        timeout=60
    )

    response.raise_for_status()
    payload = response.json()

    if not payload.get("ok"):
        raise RuntimeError(
            f"Telegram API error: {payload}"
        )

    return payload["result"]


def send(message):
    tg(
        "sendMessage",
        chat_id=CHAT_ID,
        text=str(message)[:4000],
        disable_web_page_preview=True
    )


def read_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))

        if not isinstance(data, dict):
            raise ValueError("Invalid state format")

        return {
            "offset": max(0, int(data.get("offset", 0)))
        }

    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {"offset": 0}


def save_state(state):
    temporary = STATE_FILE.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(state, indent=2),
        encoding="utf-8"
    )

    temporary.replace(STATE_FILE)


# =========================
# URL validation
# =========================

def extract_youtube_url(text):
    if not text:
        return None

    match = re.search(
        r"https?://[^\s<>]+",
        text.strip(),
        re.IGNORECASE
    )

    if not match:
        return None

    url = match.group(0).rstrip(".,!?)\]}")

    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()

    allowed_hosts = {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    }

    if host not in allowed_hosts:
        return None

    return url


# =========================
# Download
# =========================

def download_video(url):
    """
    Downloads videos only when the user has permission
    to download and share them.
    """

    output_template = str(
        DOWNLOAD_DIR / "%(id)s.%(ext)s"
    )

    command = [
        "yt-dlp",
        "--ignore-config",
        "--no-warnings",
        "--no-playlist",
        "--no-overwrites",
        "--format", "bv*+ba/b",
        "--merge-output-format", "mp4",
        "--output", output_template,
        "--print", "after_move:filepath",
        url
    ]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800
        )

    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "زمان مجاز دانلود تمام شد."
        )

    except FileNotFoundError:
        raise RuntimeError(
            "yt-dlp نصب نیست یا در دسترس نیست."
        )

    if result.returncode != 0:
        error = (
            result.stderr.strip()
            or result.stdout.strip()
            or "خطای نامشخص از yt-dlp"
        )

        raise RuntimeError(
            "خطای واقعی yt-dlp:\n" + error[-2500:]
        )

    # The after_move output contains the final file path.
    candidates = [
        line.strip()
        for line in result.stdout.splitlines()
        if line.strip()
    ]

    file_path = None

    for candidate in reversed(candidates):
        possible = Path(candidate)

        if possible.is_file():
            file_path = possible
            break

    if file_path is None:
        raise RuntimeError(
            "دانلود تمام شد، اما فایل خروجی پیدا نشد."
        )

    # Make sure the file is inside our download directory.
    try:
        file_path.resolve().relative_to(
            DOWNLOAD_DIR.resolve()
        )
    except ValueError:
        raise RuntimeError(
            "مسیر فایل خروجی معتبر نیست."
        )

    if file_path.stat().st_size == 0:
        raise RuntimeError("فایل دانلودشده خالی است.")

    return file_path


# =========================
# Telegram updates
# =========================

def handle_updates(state):
    updates = tg(
        "getUpdates",
        offset=state["offset"],
        timeout=0,
        allowed_updates='["message"]'
    )

    jobs = []

    for update in updates:
        state["offset"] = update["update_id"] + 1

        message = update.get("message", {})

        chat_id = str(
            message.get("chat", {}).get("id", "")
        )

        if chat_id != CHAT_ID:
            continue

        text = (message.get("text") or "").strip()

        if not text:
            continue

        if text in ("/start", "/help"):
            send(
                "سلام!\n"
                "لینک ویدئوی مجاز YouTube را بفرست.\n"
                "بعد از دانلود، لینک موقت دریافت می‌کنی."
            )
            continue

        url = extract_youtube_url(text)

        if url:
            jobs.append(url)

            send(
                "لینک دریافت شد.\n"
                "در حال آماده‌سازی دانلود..."
            )

        else:
            send(
                "لطفاً یک لینک معتبر YouTube بفرست."
            )

    # Save the offset before starting downloads.
    save_state(state)

    return jobs


# =========================
# Temporary file server
# =========================

def create_handler(access_token, allowed_files):

    class SecureHandler(BaseHTTPRequestHandler):

        def log_message(self, *_):
            pass

        def do_GET(self):
            self.serve_file()

        def do_HEAD(self):
            self.serve_file(head_only=True)

        def serve_file(self, head_only=False):

            parsed = urlparse(self.path)

            parts = [
                unquote(part)
                for part in parsed.path.split("/")
                if part
            ]

            if len(parts) != 2:
                self.send_error(404)
                return

            received_token, filename = parts

            if not secrets.compare_digest(
                received_token,
                access_token
            ):
                self.send_error(404)
                return

            # Only files generated by this run are allowed.
            if filename not in allowed_files:
                self.send_error(404)
                return

            file_path = allowed_files[filename]

            if not file_path.is_file():
                self.send_error(404)
                return

            try:
                file_size = file_path.stat().st_size

                content_type = (
                    mimetypes.guess_type(file_path.name)[0]
                    or "application/octet-stream"
                )

                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    content_type
                )
                self.send_header(
                    "Content-Length",
                    str(file_size)
                )
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{quote(file_path.name)}"'
                )
                self.send_header(
                    "Cache-Control",
                    "no-store"
                )
                self.end_headers()

                if head_only:
                    return

                with file_path.open("rb") as file:
                    while True:
                        chunk = file.read(1024 * 1024)

                        if not chunk:
                            break

                        self.wfile.write(chunk)

            except (BrokenPipeError, ConnectionResetError):
                pass

            except OSError:
                pass

    return SecureHandler


# =========================
# Cloudflare Tunnel
# =========================

def start_cloudflare_tunnel():

    try:
        process = subprocess.Popen(
            [
                "cloudflared",
                "tunnel",
                "--url",
                f"http://127.0.0.1:{TUNNEL_PORT}",
                "--no-autoupdate"
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )

    except FileNotFoundError:
        raise RuntimeError(
            "cloudflared نصب نیست."
        )

    output_queue = queue.Queue()

    def read_output():
        try:
            for line in process.stdout:
                output_queue.put(line)
        finally:
            output_queue.put(None)

    threading.Thread(
        target=read_output,
        daemon=True
    ).start()

    deadline = time.monotonic() + 90

    while time.monotonic() < deadline:

        if process.poll() is not None:
            break

        try:
            line = output_queue.get(timeout=1)
        except queue.Empty:
            continue

        if line is None:
            break

        match = re.search(
            r"https://[a-zA-Z0-9-]+\.trycloudflare\.com",
            line
        )

        if match:
            return process, match.group(0)

    process.terminate()

    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()

    raise RuntimeError(
        "Cloudflare در ۹۰ ثانیه آدرس عمومی نداد."
    )


# =========================
# Main
# =========================

def main():

    state = read_state()

    try:
        jobs = handle_updates(state)

    except Exception as error:
        print(
            "Telegram update error:",
            repr(error)
        )
        return

    if not jobs:
        print("No new links.")
        return

    files = []

    for url in jobs:

        try:
            file_path = download_video(url)

            files.append(file_path)

            send(
                "دانلود با موفقیت انجام شد:\n"
                + file_path.name
            )

        except Exception as error:

            error_text = str(error)

            print(
                "Download error:",
                error_text
            )

            try:
                send(
                    "دانلود انجام نشد:\n"
                    + error_text[-2500:]
                )
            except Exception:
                pass

    if not files:
        return

    server = None
    tunnel_process = None

    try:
        access_token = secrets.token_urlsafe(24)

        allowed_files = {
            file_path.name: file_path
            for file_path in files
        }

        handler = create_handler(
            access_token,
            allowed_files
        )

        server = ThreadingHTTPServer(
            ("0.0.0.0", TUNNEL_PORT),
            handler
        )

        server_thread = threading.Thread(
            target=server.serve_forever,
            daemon=True
        )

        server_thread.start()

        tunnel_process, public_url = (
            start_cloudflare_tunnel()
        )

        for file_path in files:

            download_url = (
                f"{public_url}/"
                f"{access_token}/"
                f"{quote(file_path.name)}"
            )

            send(
                "لینک دانلود موقت:\n"
                + download_url
                + "\n\nاعتبار لینک: ۳۰ دقیقه"
            )

        print(
            "Temporary links are active for 30 minutes."
        )

        time.sleep(DOWNLOAD_DURATION)

    except Exception as error:

        print(
            "Tunnel error:",
            repr(error)
        )

        try:
            send(
                "ساخت لینک موقت ناموفق بود:\n"
                + str(error)[:1500]
            )
        except Exception:
            pass

    finally:

        if tunnel_process is not None:

            tunnel_process.terminate()

            try:
                tunnel_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                tunnel_process.kill()

        if server is not None:
            server.shutdown()
            server.server_close()

        # Delete temporary downloaded files.
        for file_path in DOWNLOAD_DIR.iterdir():

            try:
                if file_path.is_file():
                    file_path.unlink()
            except OSError as error:
                print(
                    "File cleanup error:",
                    repr(error)
                )

        print("Temporary files deleted.")


if __name__ == "__main__":
    main()
