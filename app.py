#!/usr/bin/env python3
"""Nick Converter downloader backend engine.

Sirf PUBLIC social-media links ke liye. User se login/password/cookie kabhi
nahi manga jata, private content download nahi hota.
Engine: yt-dlp (open source) + ffmpeg (audio MP3 / merge ke liye).

Endpoints:
  GET  /health                 -> {"ok": true, ...}
  POST /api/info   {"url":..}  -> title, thumbnail, duration, platform
  POST /api/download {"url":.., "mode":"video"|"audio",
                      "quality":"360"|"480"|"720" (video) / "128"|"192" (audio MP3 kbps)}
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
import subprocess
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
    "threads.net", "threads.com",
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
    if host.endswith("threads.com") or host.endswith("threads.net"):
        # og:image Threads ka share-card hai (text+counts), asal photo
        # embed page ke t51...-15 candidate me milti hai.
        try:
            ereq = urllib.request.Request(page_url.rstrip("/") + "/embed", headers={
                "User-Agent": "Mozilla/5.0 (compatible; facebookexternalhit/1.1)"})
            with urllib.request.urlopen(ereq, timeout=20) as r:
                epage = r.read().decode("utf-8", "ignore").replace("&amp;", "&")
            tcands = [c for c in re.findall(r'https://[^\s"\'<>]+\.jpg[^\s"\'<>]*', epage)
                      if "-15/" in c and "t51.2885-19" not in c and "82787-19" not in c]
            if tcands:
                image = tcands[0]
        except Exception:
            pass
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


IG_CODE_RE = re.compile(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")


def _ig_rank(u):
    """Crop/zoom wali photo ko peeche rakho. og:image stp=c216.0.648.648a
    _s640x640 = beech se kata 640x640 square (user ko yahi zoom lagta
    tha). Bina crop wali dst-jpg_e35 asal photo (1080x1350) pehle."""
    crop = 1 if re.search(r"stp=c[\d.]+a?_", u) else 0
    m = re.search(r"[_sp](\d+)x(\d+)", u)
    w = int(m.group(1)) if m else 2000
    return (crop, -w)


def instagram_items(url):
    """Photo/carousel ke asal (bina crop) items embed page se, bina login.
    Carousel: edge_sidecar display_url/video_url; single photo: sabse
    badi bina-crop photo. Na mile to khaali list."""
    m = IG_CODE_RE.search(url or "")
    if not m:
        return []
    try:
        req = urllib.request.Request(
            f"https://www.instagram.com/p/{m.group(1)}/embed/",
            headers={"User-Agent": "Mozilla/5.0 (compatible; facebookexternalhit/1.1)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            page = r.read().decode("utf-8", "ignore")
    except Exception:
        return []
    q = page.replace('\\"', '"').replace("\\/", "/").replace("&amp;", "&")
    q = re.sub(r"\\u0025", "%", q)
    items, seen = [], set()

    def add(kind, u):
        u = u.replace("\\", "").replace("&amp;", "&")
        key = u.split("?")[0].rsplit("/", 1)[-1]
        if key in seen or "t51.2885-19" in u:  # DP wali photo chhodo
            return
        seen.add(key)
        wm = re.search(r"[_sp](\d+)x\d+", u)
        items.append({"type": kind, "direct_url": u,
                      "width_hint": int(wm.group(1)) if wm else None,
                      "ext": "mp4" if kind == "video" else "jpg",
                      "filename": f"nick-converter-{len(items) + 1}."
                                  f"{'mp4' if kind == 'video' else 'jpg'}"})

    sidecar = q[q.find("edge_sidecar_to_children"):] \
        if "edge_sidecar_to_children" in q else ""
    if sidecar:
        for node in re.split(r'"node":\{', sidecar)[1:]:
            vm = re.search(r'"video_url":"([^"]+)"', node)
            dm = re.search(r'"display_url":"([^"]+)"', node)
            if vm:
                add("video", vm.group(1))
            elif dm:
                add("photo", dm.group(1))
    if not items:
        cands = re.findall(r'https://[^\s"\'<>]+\.jpg[^\s"\'<>]*', q)
        cands = [c for c in cands if "t51.2885-19" not in c
                 and "cdninstagram" in c]
        if cands:
            add("photo", min(cands, key=_ig_rank))
    return items


def caption_and_tags(description):
    desc = description or ""
    m = re.search(r':\s*"(.*)"\s*\.?\s*$', desc, re.S)
    caption = m.group(1).strip() if m else desc.strip()
    return caption, re.findall(r"#[\w]+", caption)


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



def qualities(info, url=""):
    """Asal formats se quality list — jo mile wahi dikhao, jhoota nahi.
    Video bucket chhoti side se: <=400->360, <=540->480, <=800->720.
    Facebook sd/hd ke dimension nahi aate: sd=360, hd=720."""
    fmts = info.get("formats") or []
    vq = set()
    for f in fmts:
        fid = str(f.get("format_id") or "").lower()
        if fid == "sd":
            vq.add(360); continue
        if fid == "hd":
            vq.add(720); continue
        if f.get("vcodec") in (None, "none") and not f.get("width"):
            continue
        w, h = f.get("width"), f.get("height")
        if not w or not h:
            continue
        short = min(w, h)
        if short <= 400: vq.add(360)
        elif short <= 540: vq.add(480)
        elif short <= 800: vq.add(720)
    if not vq and (info.get("width") or info.get("height")):
        short = min(info.get("width") or 9999, info.get("height") or 9999)
        vq.add(360 if short <= 400 else 480 if short <= 540 else 720)
    abr = max([f.get("abr") or 0 for f in fmts] + [info.get("abr") or 0])
    return {"video_qualities": sorted(vq),
            "audio_qualities": [128, 192],
            "audio_source_kbps": round(abr) or None}


def format_for(mode: str, quality: str, url: str = "") -> str:
    if mode == "audio":
        return "ba/b"
    q = quality if quality in ("720", "480", "360") else "720"
    # H.264 + AAC pehle: VP9/WebM ko MP4 me daalne se phone/player me
    # glitch aata tha aur kabhi awaaz gayab ho jati thi (Facebook/IG test).
    if "facebook.com" in url or "fb.watch" in url:
        # Facebook ka asal H.264+AAC file "sd"/"hd" naam se aata hai;
        # bina cap wala bv*+ba 1080 VP9 utha leta tha (glitch + 22 MB).
        if q == "720":
            return ("hd/sd/b[height<=720][acodec!=none][vcodec^=avc1]"
                    "/bv*[height<=720][vcodec^=avc1]+ba[acodec^=mp4a]"
                    "/b[acodec!=none]")
        return ("sd/b[height<=480][acodec!=none][vcodec^=avc1]"
                "/bv*[height<=480][vcodec^=avc1]+ba[acodec^=mp4a]"
                "/hd/b[acodec!=none]")
    # Cap chhoti side par: portrait 720x1280 ki height 1280 hai,
    # height<=720 use reject karke 360x640 de deta tha.
    return (f"bv*[width<={q}][height<={int(q)*16//9}][vcodec^=avc1]+ba[acodec^=mp4a]"
            f"/bv*[height<={q}][width<={int(q)*16//9}][vcodec^=avc1]+ba[acodec^=mp4a]"
            f"/b[width<={q}][acodec!=none][vcodec^=avc1]"
            f"/b[height<={q}][acodec!=none][vcodec^=avc1]"
            # VP9/AV1 aakhri raasta hai — ensure_h264 use H.264 bana dega
            f"/bv*[width<={q}][vcodec!^=vp][vcodec!^=av01]+ba"
            f"/bv*[width<={q}]+ba/b")



def pick_video_format(info, quality, url=""):
    """Quality = chhoti side ki cap (360/480/720). Asal format chuno:
    cap ke andar sabse bada, na mile to sabse chhota upar wala.
    Facebook sd=360, hd=720 (dimension nahi aata)."""
    q = int(quality) if quality in ("360", "480", "720") else 720
    fmts = [f for f in (info.get("formats") or []) if f.get("format_id")]
    named = {str(f["format_id"]).lower(): f for f in fmts}
    if "facebook.com" in url or "fb.watch" in url:
        pick = named.get("hd") if q == 720 else named.get("sd")
        if pick:
            return str(pick["format_id"])
    # Instagram progressive format (1/2/3) me codec/dimension khaali aata
    # hai lekin file H.264+AAC hoti hai; DASH sirf VP9 hai (glitch).
    # Progressive mile to wahi lo, VP9 kabhi seedha mat bhejo.
    prog = [f for f in fmts if f.get("vcodec") is None
            and f.get("acodec") is None
            and "dash" not in str(f.get("format_id") or "").lower()
            and f.get("ext") == "mp4"]
    if prog and "instagram.com" in url:
        return str(prog[-1]["format_id"])
    cands = [f for f in fmts if f.get("width") and f.get("height")
             and f.get("vcodec") not in (None, "none")]
    if not cands:
        return None
    def short(f): return min(f["width"], f["height"])
    under = [f for f in cands if short(f) <= q]
    has_under = bool(under)  # sort ke dauran list khaali dikhti hai
    pool = list(under or cands)
    # H.264 pehle (VP9 MP4 glitch), phir cap ke sabse kareeb bada
    def rank(f):
        side = short(f) if has_under else -short(f)
        vc = str(f.get("vcodec") or "")
        return (vc.startswith("avc") or vc.startswith("h264"), side,
                f.get("tbr") or 0)
    pool.sort(key=rank, reverse=True)
    vid = pool[0]
    if vid.get("acodec") not in (None, "none"):
        return str(vid["format_id"])
    auds = [f for f in fmts if f.get("vcodec") in (None, "none")
            and (f.get("acodec") not in (None, "none") or f.get("abr"))]
    if auds:
        aud = max(auds, key=lambda f: ((f.get("acodec") or "").startswith("mp4a"),
                                       f.get("abr") or 0))
        return f"{vid['format_id']}+{aud['format_id']}"
    return str(vid["format_id"])


def ensure_h264(path, tmp):
    """VP9/AV1/HEVC MP4 phone/player me glitch karta hai. Codec jaancho,
    H.264 na ho to ffmpeg se H.264+AAC me badal kar do."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:
        return path
    if not out or out == "h264":
        return path
    fixed = os.path.join(tmp, "fixed-h264.mp4")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", path,
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
             "-movflags", "+faststart", fixed],
            check=True, timeout=600)
        if os.path.getsize(fixed) > 0:
            return fixed
    except Exception:
        pass
    return path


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
        self.send_header("Access-Control-Expose-Headers",
                         "Content-Disposition, X-NC-Width, X-NC-Height, X-NC-Audio-Kbps")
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
        if self.path.rstrip("/") in ("/api/instagram/post", "/api/post"):
            items = instagram_items(url)
            if not items:
                self.send_json(422, {"ok": False, "error":
                    "No photo/video found in this post. It may be private, "
                    "removed, or a reel — for a reel use the video download."})
            else:
                self.send_json(200, {"ok": True, "items": items,
                                     "is_carousel": len(items) > 1,
                                     "count": len(items)})
        elif self.path.rstrip("/") == "/api/info":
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
            items = instagram_items(url) if "instagram.com" in url else []
            self.send_json(200, {
                "ok": True,
                "title": info.get("title") or "Untitled",
                "uploader": info.get("uploader") or info.get("channel") or "",
                "duration": dur,
                "thumbnail": info.get("thumbnail") or "",
                "platform": (info.get("extractor_key") or "").lower(),
                "description": (info.get("description") or "")[:2000],
                "caption": (info.get("description") or "")[:2000],
                "items": items,
                "is_carousel": len(items) > 1,
                "too_long": bool(dur and dur > MAX_DURATION_SEC),
                **qualities(info, url),
            })
        except Exception as e:
            fb = None
            try:
                fb = og_fallback(url)
            except Exception:
                pass
            items = instagram_items(url) if "instagram.com" in url else []
            if fb or items:
                caption, tags = caption_and_tags(fb["description"] if fb else "")
                # og:image crop/zoom wali 640x640 hoti hai; asal photo
                # items[0] (1080x1350) ko thumbnail banao. og page block
                # ho tab bhi embed items se photo milti hai.
                thumb = items[0]["direct_url"] if items else fb["image"]
                self.send_json(200, {
                    "ok": True, "title": fb["title"] if fb else "Instagram Photo",
                    "uploader": "",
                    "duration": None, "thumbnail": thumb,
                    "platform": ("pinterest" if "pinterest" in url or "pin.it" in url else "threads" if "threads" in url else "instagram"), "description": (fb["description"] if fb else "")[:2000],
                    "caption": caption, "hashtags": tags,
                    "items": items, "is_carousel": len(items) > 1,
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
            opts["skip_download"] = True
            if mode == "audio":
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": quality if quality in ("128", "192") else "192",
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
                picked = pick_video_format(info, quality, url) if mode == "video" else None
                if picked:
                    # Chune hue format se dobara extract+download: process_info
                    # purana format hi utha leta tha (X 720 par 360 aa raha tha).
                    by_id = {str(f.get("format_id")): f
                             for f in info.get("formats") or []}
                    first = by_id.get(picked.split("+")[0]) or {}
                    opts2 = dict(opts, format=picked, skip_download=False)
                    with yt_dlp.YoutubeDL(opts2) as ydl2:
                        info = ydl2.extract_info(url, download=True)
                    if first.get("width"): info["width"] = first["width"]
                    if first.get("height"): info["height"] = first["height"]
                else:
                    ydl.params["skip_download"] = False
                    ydl.process_info(info)
            files = [os.path.join(tmp, f) for f in os.listdir(tmp)
                     if os.path.isfile(os.path.join(tmp, f))]
            if not files:
                self.send_json(422, {"ok": False, "error": "No downloadable file was found in this public link."})
                return
            path = max(files, key=os.path.getsize)
            if mode == "video" and path.lower().endswith((".mp4", ".webm", ".mkv")):
                path = ensure_h264(path, tmp)
            size = os.path.getsize(path)
            if size > MAX_FILE_MB * 1024 * 1024:
                self.send_json(413, {"ok": False, "error": f"File is bigger than {MAX_FILE_MB} MB, so it cannot be downloaded here."})
                return
            ext = os.path.splitext(path)[1].lower() or (".mp3" if mode == "audio" else ".mp4")
            title = re.sub(r"[^A-Za-z0-9\- ]+", "", (info.get("title") or "nick-converter"))[:60].strip() or "nick-converter"
            ctype = {".mp4": "video/mp4", ".mp3": "audio/mpeg", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
                     ".m4a": "audio/mp4", ".webm": "video/webm"}.get(ext, "application/octet-stream")
            self.send_response(200)
            self.cors()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{title}{ext}"')
            if info.get("width"): self.send_header("X-NC-Width", str(info["width"]))
            if info.get("height"): self.send_header("X-NC-Height", str(info["height"]))
            if mode == "audio":
                self.send_header("X-NC-Audio-Kbps",
                                 quality if quality in ("128", "192") else "192")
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
            items = instagram_items(url) if ("instagram.com" in url and mode == "video") else []
            if fb or items:
                try:
                    # Asal bina-crop photo pehle; og:image 640x640 crop hai.
                    img_url = items[0]["direct_url"] if items else fb["image"]
                    req = urllib.request.Request(img_url, headers={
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
