import os
import re
import glob
import asyncio
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import imageio_ffmpeg
from yt_dlp import YoutubeDL
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeVideo

try:
    from yt_dlp.networking.impersonate import ImpersonateTarget
    IMPERSONATE = ImpersonateTarget.from_str("chrome")
except Exception:
    IMPERSONATE = None

# Values Render ke Environment variables se aayengi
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


def download(url, folder):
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
            "extractor_args": {"generic": {"impersonate": [""]}},
            "max_filesize": MAX_BYTES,
        }
        if IMPERSONATE:
            opts["impersonate"] = IMPERSONATE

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
