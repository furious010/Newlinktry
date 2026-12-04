import os
import re
import glob
import asyncio
import tempfile
import threading
import subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin, urlparse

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

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MEDIA_RE = re.compile(
    r"""(?:https?:)?//[^\s"'\\<>]+?\.(?:m3u8|mp4)(?:\?[^\s"'\\<>]*)?""", re.I
)
FILE_RE = re.compile(r"""file\s*:\s*["']([^"']+\.(?:m3u8|mp4)[^"']*)["']""", re.I)
B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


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


# ---------------- normal yt-dlp download ----------------

def ytdlp_download(url, folder, headers=None, use_impersonate=True):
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
        if IMPERSONATE and use_impersonate:
            opts["impersonate"] = IMPERSONATE
        if headers:
            opts["http_headers"] = headers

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


# ---------------- fallback for hidden players (Lulu etc.) ----------------

def http_get(url, headers, timeout=60):
    """Returns (status_code, bytes). Uses Chrome-like TLS when curl_cffi exists."""
    try:
        from curl_cffi import requests as cr
    except ImportError:
        cr = None
    if cr:
        r = cr.get(url, headers=headers, impersonate="chrome", timeout=timeout)
        return r.status_code, r.content
    import urllib.request
    import urllib.error
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def fetch(url, referer=None):
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    status, body = http_get(url, headers, timeout=30)
    return body.decode("utf-8", "ignore")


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
    """Find the real video link hidden inside the page or its player iframe."""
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
            p = urlparse(src)
            headers = {
                "Referer": src,
                "Origin": f"{p.scheme}://{p.netloc}",
                "User-Agent": UA,
            }
            return media, headers
    return None


def aes_cbc_decrypt(data, key, iv):
    """AES-128-CBC decrypt + remove PKCS7 padding (for encrypted HLS)."""
    out = None
    try:
        from Cryptodome.Cipher import AES
        out = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
    except ImportError:
        try:
            from Crypto.Cipher import AES
            out = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
        except ImportError:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            out = d.update(data) + d.finalize()
    pad = out[-1] if out else 0
    if 1 <= pad <= 16:
        out = out[:-pad]
    return out


def hls_variants(text, base):
    """Return playlist URLs, best quality first, with (height, width)."""
    if "#EXT-X-STREAM-INF" not in text:
        return [(base, 0, 0)]
    lines = text.splitlines()
    out = []
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        bw = re.search(r"BANDWIDTH=(\d+)", line)
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        for nxt in lines[i + 1:]:
            if nxt.strip() and not nxt.startswith("#"):
                out.append((
                    int(bw.group(1)) if bw else 0,
                    urljoin(base, nxt.strip()),
                    int(res.group(2)) if res else 0,
                    int(res.group(1)) if res else 0,
                ))
                break
    out.sort(reverse=True)
    return [(u, h, w) for _, u, h, w in out]


def hls_download(master_url, headers, folder):
    """Own HLS downloader using Chrome-like requests (when yt-dlp gets 403)."""
    def get(u):
        status, body = http_get(u, headers)
        if status != 200:
            raise Exception(f"HTTP {status}")
        return body

    master = get(master_url).decode("utf-8", "ignore")
    last_error = None
    for var_url, height, width in hls_variants(master, master_url):
        ts_path = os.path.join(folder, "video.ts")
        try:
            text = master if var_url == master_url else get(var_url).decode("utf-8", "ignore")
            seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
            seq = int(seq.group(1)) if seq else 0
            cur_key = None
            segs = []  # (segment_url, key_info, sequence_number)
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("#EXT-X-KEY"):
                    method = re.search(r"METHOD=([^,]+)", line).group(1)
                    if method == "NONE":
                        cur_key = None
                    elif method == "AES-128":
                        uri = re.search(r'URI="([^"]+)"', line).group(1)
                        ivm = re.search(r"IV=(0[xX][0-9a-fA-F]+)", line)
                        cur_key = (urljoin(var_url, uri), ivm.group(1) if ivm else None)
                    else:
                        raise Exception(f"Unsupported encryption: {method}")
                elif line and not line.startswith("#"):
                    segs.append((urljoin(var_url, line), cur_key, seq))
                    seq += 1
            if not segs:
                raise Exception("No video segments found")
            duration = sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))
            init = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)

            key_cache = {}
            total = 0
            with open(ts_path, "wb") as f:
                if init:
                    data = get(urljoin(var_url, init.group(1)))
                    total += len(data)
                    f.write(data)
                for seg_url, key_info, seg_seq in segs:
                    data = get(seg_url)
                    if key_info:
                        key_uri, iv_hex = key_info
                        if key_uri not in key_cache:
                            key_cache[key_uri] = get(key_uri)
                        iv = (bytes.fromhex(iv_hex[2:].zfill(32)) if iv_hex
                              else seg_seq.to_bytes(16, "big"))
                        data = aes_cbc_decrypt(data, key_cache[key_uri], iv)
                    total += len(data)
                    if total > MAX_BYTES:
                        raise Exception(f"Over {MAX_MB} MB")
                    f.write(data)

            out = os.path.join(folder, "video.mp4")
            subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-i", ts_path,
                 "-c", "copy", "-bsf:a", "aac_adtstoasc", out],
                check=True, timeout=900,
            )
            os.remove(ts_path)
            if os.path.getsize(out) > MAX_BYTES:
                raise Exception(f"Over {MAX_MB} MB")
            return out, {"height": height, "width": width, "duration": duration}
        except Exception as e:
            last_error = e
            for f in glob.glob(f"{folder}/*"):
                os.remove(f)
    raise Exception(f"HLS download failed: {last_error}")


def download(url, folder):
    # 1) Normal way first (works for YouTube, Instagram, etc.)
    try:
        return ytdlp_download(url, folder)
    except Exception as first_error:
        resolved = resolve_embedded(url)
        if not resolved:
            raise first_error
        media_url, headers = resolved

    # 2) Hidden player link found: yt-dlp with proper headers
    try:
        return ytdlp_download(media_url, folder, headers=headers, use_impersonate=False)
    except Exception:
        pass

    # 3) Own downloader (Chrome-like requests)
    if ".m3u8" in media_url:
        return hls_download(media_url, headers, folder)
    raise Exception("Video link mila par download nahi ho paya.")


# ---------------- Telegram bot ----------------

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
