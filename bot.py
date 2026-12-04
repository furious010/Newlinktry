import os
import re
import glob
import asyncio
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin

import imageio_ffmpeg
from yt_dlp import YoutubeDL
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeVideo

# Values Render ke Environment variables se aayengi (code mein kuch mat likhna)
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TOKEN = os.environ["BOT_TOKEN"]

MAX_MB = int(os.environ.get("MAX_MB", "500"))
MAX_BYTES = MAX_MB * 1024 * 1024
URL_RE = re.compile(r"https?://\S+")
HEIGHTS = [None, 1080, 720, 480, 360]  # None = original/best quality
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

LOCK = asyncio.Semaphore(1)


class Ping(BaseHTTPRequestHandler):
    def _ok(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self._ok()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self._ok()

    def log_message(self, *args):
        pass


def run_health_server():
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), Ping).serve_forever()


def ytdlp_download(url, folder, headers=None):
    last = len(HEIGHTS) - 1
    for i, h in enumerate(HEIGHTS):
        for f in glob.glob(f"{folder}/*"):
            os.remove(f)

        if h is None:
            fmt = "bv*+ba/b"
        else:
            fmt = f"bv*[height<={h}]+ba/b[height<={h}]"
        if i == last:
            fmt += "/w"

        opts = {
            "outtmpl": f"{folder}/%(title).60s.%(ext)s",
            "format": fmt,
            "format_sort": ["res", "vcodec:h264", "acodec:m4a"],
            "merge_output_format": "mp4",
            "ffmpeg_location": FFMPEG,
            "noplaylist": True,
            "quiet": True,
            "max_filesize": MAX_BYTES,
        }
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        files = [
            f for f in glob.glob(f"{folder}/*")
            if not f.endswith((".part", ".ytdl"))
        ]
        if files:
            path = max(files, key=os.path.getsize)
            if os.path.getsize(path) <= MAX_BYTES:
                return path, info

    raise Exception(f"Video is too large, even lowest quality is over {MAX_MB} MB.")


UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
)
MEDIA_RE = re.compile(
    r"""(?:https?:)?//[^\s"'\\<>]+?\.(?:m3u8|mp4)(?:\?[^\s"'\\<>]*)?""", re.I
)
FILE_RE = re.compile(r"""file\s*:\s*["']([^"']+\.(?:m3u8|mp4)[^"']*)["']""", re.I)
B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def fetch(url, referer=None):
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    try:
        from curl_cffi import requests as cr
        r = cr.get(url, headers=headers, impersonate="chrome", timeout=30)
        return r.text
    except ImportError:
        import urllib.request
        req = urllib.request.Request(url, headers=headers)
        return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")


def unpack(source):
    """Decode Dean Edwards p.a.c.k.e.d JavaScript (used by many players)."""
    m = re.search(
        r"\}\('(.*)',\s*(\d+),\s*(\d+),\s*'(.*?)'\.split\('\|'\)", source, re.S
    )
    if not m:
        return ""
    payload, radix, count, sym = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4).split("|")
    payload = payload.replace("\\'", "'").replace("\\\\", "\\")

    def to_base(n):
        if n == 0:
            return "0"
        s = ""
        while n:
            s = B62[n % radix] + s
            n //= radix
        return s

    table = {}
    for i in range(count):
        key = to_base(i)
        table[key] = sym[i] if i < len(sym) and sym[i] else key
    return re.sub(r"\b\w+\b", lambda x: table.get(x.group(0), x.group(0)), payload)


def find_media(text, base):
    found = FILE_RE.findall(text) + MEDIA_RE.findall(text)
    for u in found:
        u = u.replace("\\/", "/")
        if u.startswith("//"):
            u = "https:" + u
        u = urljoin(base, u)
        if ".m3u8" in u or ".mp4" in u:
            return u
    return None


def resolve_embedded(page_url):
    """Fallback: find the real video link hidden inside the page or its player iframe."""
    try:
        html = fetch(page_url)
    except Exception:
        return None

    pages = [(page_url, html)]
    frames = re.findall(r"""<iframe[^>]+?(?:src|data-src)=["']([^"']+)["']""", html, re.I)
    frames = [urljoin(page_url, f) for f in frames if not f.startswith("about:")]
    frames.sort(key=lambda f: 0 if re.search(r"lulu|/e/|embed|player", f, re.I) else 1)
    for f in frames[:6]:
        try:
            pages.append((f, fetch(f, referer=page_url)))
        except Exception:
            continue

    for src, text in pages:
        media = find_media(text, src) or find_media(unpack(text), src)
        if media:
            return media, {"Referer": src, "User-Agent": UA}
    return None


def download(url, folder):
    try:
        return ytdlp_download(url, folder)
    except Exception as first_error:
        resolved = resolve_embedded(url)
        if not resolved:
            raise first_error
        media_url, headers = resolved
        return ytdlp_download(media_url, folder, headers=headers)


async def on_start(event):
    await event.reply(
        "Send me a video link and I'll send it in the best quality available.\n"
        "Only download content you have the right to download."
    )


async def on_message(event, client):
    text = event.raw_text or ""
    if text.startswith("/"):
        return
    match = URL_RE.search(text)
    if not match:
        await event.reply("Please send a valid link.")
        return

    status = await event.reply("Waiting in queue…")
    async with LOCK:
        await status.edit("Downloading best quality… (thoda time lag sakta hai)")
        with tempfile.TemporaryDirectory() as tmp:
            try:
                path, info = await asyncio.to_thread(download, match.group(0), tmp)
                await status.edit("Uploading…")
                height = int(info.get("height") or 0)
                attrs = [DocumentAttributeVideo(
                    duration=int(info.get("duration") or 0),
                    w=int(info.get("width") or 0),
                    h=height,
                    supports_streaming=True,
                )]
                await client.send_file(
                    event.chat_id, path,
                    caption=f"{height}p" if height else None,
                    attributes=attrs, supports_streaming=True,
                )
                await status.delete()
            except Exception as e:
                await status.edit(f"Failed: {str(e)[:200]}")


async def main():
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.start(bot_token=TOKEN)
    client.add_event_handler(on_start, events.NewMessage(incoming=True, pattern=r"^/start"))
    client.add_event_handler(
        lambda e: on_message(e, client),
        events.NewMessage(incoming=True, func=lambda e: e.is_private),
    )
    print("Bot running")
    await client.run_until_disconnected()


if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    asyncio.run(main())
