#!/usr/bin/env python3
"""Nick Converter downloader backend engine.

Sirf PUBLIC social-media links ke liye. User se login/password/cookie kabhi
nahi manga jata, private content download nahi hota.
Engine: yt-dlp (open source) + ffmpeg (audio MP3 / merge ke liye).

Endpoints:
  GET  /health                 -> {"ok": true, ...}
  POST /api/info   {"url":..}  -> title, thumbnail, duration, platform
  POST /api/download {"url":.., "mode":"video"|"audio", "quality":"best"|"720"|"480"|"360"}
                               -> file (mp4 / mp3) seedha download

Suraksha:
  - Sirf allowed platform domains (SSRF rok)
  - Per-IP rate limit (env se badal sakte ho)
  - File size + duration seema
  - DMCA/blocklist: BLOCKED_URLS env (comma list) ya blocklist.txt me
    ek line me ek URL/ID — complaint aaye to woh link turant band.
"""
import html as html_lib
import json
import os
import re
import urllib.request
import shutil
import tempfile
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import yt_dlp

PORT = int(os.environ.get("PORT") or os.environ.get("SERVER_PORT") or "7860")
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "200"))
MAX_DURATION_SEC = int(os.environ.get("MAX_DURATION_SEC", "3600"))  # 60 min
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "10"))
RATE_PER_DAY = int(os.environ.get("RATE_PER_DAY", "200"))
ALLOWED_ORIGINS = os.environ.get(
    "ALLOWED_ORIGINS",
    "https://nickconverter.web.app,https://nickconverter.firebaseapp.com",
).split(",")

ALLOWED_HOSTS = (
    "instagram.com", "youtube.com", "youtu.be", "facebook.com", "fb.watch",
    "tiktok.com", "twitter.com", "x.com", "pinterest.com", "pin.it",
    "reddit.com", "redd.it", "snapchat.com", "threads.net", "threads.com",
)
# pinterest ke country domains (pinterest.in, pinterest.co.uk ...)
PINTEREST_RE = re.compile(r"(^|\.)pinterest\.[a-z]{2,}(\.[a-z]{2})?$")

_hits = defaultdict(deque)
_lock = threading.Lock()


def host_allowed(host: str) -> bool:
    host = (host or "").lower()
    if PINTEREST_RE.search(host):
        return True
    return any(host == d or host.endswith("." + d) for d in ALLOWED_HOSTS)


def blocked(url: str) -> bool:
    items = [s.strip() for s in os.environ.get("BLOCKED_URLS", "").split(",") if s.strip()]
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blocklist.txt")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            items += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    return any(item in url for item in items)


def rate_ok(ip: str) -> bool:
    now = time.time()
    with _lock:
        q = _hits[ip]
        while q and now - q[0] > 86400:
            q.popleft()
        if len(q) >= RATE_PER_DAY:
            return False
        if sum(1 for t in q if now - t < 60) >= RATE_PER_MIN:
            return False
        q.append(now)
        return True


def clean_url(raw: str) -> str:
    m = re.search(r"https?://[^\s\"'<>]+", str(raw or ""))
    return m.group(0).rstrip("),.;") if m else ""


def normalize_url(url: str) -> str:
    """Threads post ka seedha link yt-dlp nahi leta; uska /embed page
    public video deta hai (28 Dec 2026 ko asal test me download hua)."""
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("threads.net") or host.endswith("threads.com"):
        path = urlparse(url).path.rstrip("/")
        if "/post/" in path and not path.endswith("/embed"):
            return f"https://www.threads.com{path}/embed"
    return url


def og_fallback(url):
    """Photo post me video nahi hota; public page se photo milti hai.
    Pinterest par og:image khaali aata hai, wahan pinimg originals me
    sabse zyada baar aayi photo hi asal pin photo hoti hai.
    Threads/Instagram ka logo (rsrc.php) photo nahi hai — use rok do."""
    host = (urlparse(url).hostname or "").lower()
    if not (host.endswith("instagram.com") or host.endswith("threads.com")
            or host.endswith("threads.net") or "pinterest." in host
            or host.endswith("pin.it")):
        return None
    page_url = url[:-len("/embed")] if url.endswith("/embed") else url
    req = urllib.request.Request(page_url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 Chrome/120 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=30) as r:
        page = r.read().decode("utf-8", "ignore")
    def og(prop):
        m = (re.search(rf'property="og:{prop}" content="([^"]+)"', page)
             or re.search(rf'content="([^"]+)" property="og:{prop}"', page))
        return html_lib.unescape(m.group(1)) if m else ""
    image = og("image")
    if "pinterest." in host or host.endswith("pin.it"):
        cands = re.findall(r"https://i\.pinimg\.com/originals/[^\s\"\'<>]+\.(?:jpg|png)", page)
        if cands:
            image = max(set(cands), key=cands.count)
    if not image or "rsrc.php" in image or "static.cdninstagram.com" in image:
        return None
    title = og("title")
    if "log in" in title.lower():
        title = "Photo"
    return {"title": title or "Photo", "image": image,
            "description": og("description")}


def base_opts(tmp: str) -> dict:
    return {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 2,
        "max_filesize": MAX_FILE_MB * 1024 * 1024,
        "outtmpl": os.path.join(tmp, "media.%(ext)s"),
        # login/cookie kabhi nahi — sirf public content
        "extractor_args": {"youtube": {"player_client": ["android_vr", "ios", "tv", "web"]}},
        "cookiefile": None,
        "username": None,
        "password": None,
    }


def format_for(mode: str, quality: str, url: str = "") -> str:
    if mode == "audio":
        return "ba/b"
    q = quality if quality in ("720", "480", "360") else "720"
    # H.264 + AAC pehle: VP9/WebM ko MP4 me daalne se phone/player me
    # glitch aata tha aur kabhi awaaz gayab ho jati thi (Facebook/IG test).
    if "facebook.com" in url or "fb.watch" in url:
        # Facebook ka asal H.264+AAC file "sd"/"hd" naam se aata hai;
        # baaki DASH tukde VP9 hain jo MP4 me glitch karte hain.
        return "sd/hd/b[acodec!=none]/bv*+ba/b"
    return (f"bv*[height<={q}][vcodec^=avc1]+ba[acodec^=mp4a]"
            f"/b[height<={q}][acodec!=none][vcodec^=avc1]"
            f"/bv*[height<={q}]+ba/b[height<={q}]/b")


class Handler(BaseHTTPRequestHandler):
    server_version = "NickConverterEngine/1.0"

    def log_message(self, fmt, *args):  # shant logs
        pass

    # ---------- helpers ----------
    def cors(self):
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS or origin.startswith("http://localhost") or origin.startswith("http://127.0.0.1"):
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Vary", "Origin")

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8", "ignore"))
        except Exception:
            return {}

    def client_ip(self):
        xff = self.headers.get("X-Forwarded-For", "")
        return xff.split(",")[0].strip() if xff else self.client_address[0]

    def validate(self, raw_url):
        url = clean_url(raw_url)
        if not url:
            return None, (400, "Paste a valid public link first.")
        host = urlparse(url).hostname or ""
        if not host_allowed(host):
            return None, (400, "This platform is not supported. Paste a public Instagram, YouTube, Facebook, TikTok, X, Pinterest or Threads link.")
        if blocked(url):
            return None, (451, "This link has been removed after a complaint.")
        return normalize_url(url), None

    # ---------- routes ----------
    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health"):
            self.send_json(200, {
                "ok": True, "engine": "nick-converter-downloader",
                "yt_dlp": yt_dlp.version.__version__,
                "platforms": ["instagram", "youtube", "facebook", "tiktok", "x",
                              "pinterest", "threads"],
                "public_only": True,
            })
        else:
            self.send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self):
        if not rate_ok(self.client_ip()):
            self.send_json(429, {"ok": False, "error": "Too many requests. Please wait a minute and try again."})
            return
        data = self.read_json()
        url, err = self.validate(data.get("url", ""))
        if err:
            self.send_json(err[0], {"ok": False, "error": err[1]})
            return
        if self.path.rstrip("/") == "/api/info":
            self.handle_info(url)
        elif self.path.rstrip("/") == "/api/download":
            mode = "audio" if str(data.get("mode", "video")).lower() == "audio" else "video"
            quality = str(data.get("quality", "best")).lower()
            self.handle_download(url, mode, quality)
        else:
            self.send_json(404, {"ok": False, "error": "Not found"})

    def handle_info(self, url):
        tmp = tempfile.mkdtemp(prefix="nc-")
        try:
            with yt_dlp.YoutubeDL({**base_opts(tmp), "skip_download": True}) as ydl:
                info = ydl.extract_info(url, download=False)
            if info.get("entries"):
                info = next((e for e in info["entries"] if e), info)
            dur = info.get("duration")
            self.send_json(200, {
                "ok": True,
                "title": info.get("title") or "Untitled",
                "uploader": info.get("uploader") or info.get("channel") or "",
                "duration": dur,
                "thumbnail": info.get("thumbnail") or "",
                "platform": (info.get("extractor_key") or "").lower(),
                "description": (info.get("description") or "")[:2000],
                "caption": (info.get("description") or "")[:2000],
                "too_long": bool(dur and dur > MAX_DURATION_SEC),
            })
        except Exception as e:
            fb = None
            try:
                fb = og_fallback(url)
            except Exception:
                pass
            if fb:
                self.send_json(200, {
                    "ok": True, "title": fb["title"], "uploader": "",
                    "duration": None, "thumbnail": fb["image"],
                    "platform": ("pinterest" if "pinterest" in url or "pin.it" in url else "threads" if "threads" in url else "instagram"), "description": fb["description"][:2000],
                    "too_long": False, "photo_only": True,
                })
            else:
                self.send_json(422, {"ok": False, "error": friendly_error(e)})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def handle_download(self, url, mode, quality):
        tmp = tempfile.mkdtemp(prefix="nc-")
        try:
            opts = base_opts(tmp)
            opts["format"] = format_for(mode, quality, url)
            if mode == "audio":
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }]
            else:
                opts["merge_output_format"] = "mp4"
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info.get("entries"):
                    info = next((e for e in info["entries"] if e), info)
                dur = info.get("duration")
                if dur and dur > MAX_DURATION_SEC:
                    self.send_json(413, {"ok": False, "error": f"This video is longer than {MAX_DURATION_SEC // 60} minutes, so it cannot be downloaded here."})
                    return
                ydl.process_info(info)
            files = [os.path.join(tmp, f) for f in os.listdir(tmp)
                     if os.path.isfile(os.path.join(tmp, f))]
            if not files:
                self.send_json(422, {"ok": False, "error": "No downloadable file was found in this public link."})
                return
            path = max(files, key=os.path.getsize)
            size = os.path.getsize(path)
            if size > MAX_FILE_MB * 1024 * 1024:
                self.send_json(413, {"ok": False, "error": f"File is bigger than {MAX_FILE_MB} MB, so it cannot be downloaded here."})
                return
            ext = os.path.splitext(path)[1].lower() or (".mp3" if mode == "audio" else ".mp4")
            title = re.sub(r"[^\w\- ]+", "", (info.get("title") or "nick-converter"))[:60].strip() or "nick-converter"
            ctype = {".mp4": "video/mp4", ".mp3": "audio/mpeg", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
                     ".m4a": "audio/mp4", ".webm": "video/webm"}.get(ext, "application/octet-stream")
            self.send_response(200)
            self.cors()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{title}{ext}"')
            self.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, length=1024 * 256)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            # Photo post fallback: video nahi hai to public og:image photo do
            try:
                fb = og_fallback(url) if mode == "video" else None
            except Exception:
                fb = None
            if fb:
                try:
                    req = urllib.request.Request(fb["image"], headers={
                        "User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=30) as r:
                        data = r.read()
                    self.send_response(200)
                    self.cors()
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Content-Disposition",
                                     'attachment; filename="nick-converter-photo.jpg"')
                    self.end_headers()
                    self.wfile.write(data)
                    return
                except Exception:
                    pass
            try:
                self.send_json(422, {"ok": False, "error": friendly_error(e)})
            except Exception:
                pass
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def friendly_error(e: Exception) -> str:
    msg = str(e).lower()
    if "no video in this post" in msg:
        return "This post has no video — it looks like a photo post."
    if "unsupported url" in msg:
        return "This link type is not supported yet. Paste the direct public video/post link."
    if ("private" in msg or "login" in msg or "sign in" in msg or "cookies" in msg
            or "authentication is required" in msg or "403" in msg):
        return "The platform is blocking this download or asking for login. Only public links can be downloaded, and we never ask for your password. Try again in a little while."
    if "not available" in msg or "removed" in msg or "404" in msg:
        return "This content is not available anymore, or the link is wrong. Check the link and try again."
    if "age-restricted" in msg or "age restricted" in msg or "confirm your age" in msg:
        return "This video is age-restricted, so it cannot be downloaded here."
    if "max-filesize" in msg or "larger than" in msg:
        return f"File is bigger than {MAX_FILE_MB} MB, so it cannot be downloaded here."
    return "The platform did not give this file right now. It may be private, removed, or temporarily blocked — try again in a little while."


if __name__ == "__main__":
    print(f"Nick Converter engine on port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
