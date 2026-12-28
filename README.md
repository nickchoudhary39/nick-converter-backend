# Nick Converter — Downloader Backend Engine

Public social-media link (Instagram, YouTube, Facebook, TikTok, X, Pinterest,
Reddit, Snapchat Spotlight, Threads) se video MP4 / audio MP3 dene wala engine.
Sirf public content — login/password/cookie kabhi nahi manga jata.

## Test ho chuka hai (28 Dec 2026)
- Instagram reel `https://www.instagram.com/reel/Dhek848gyXK/`
  - `/api/info` → title, uploader, thumbnail, description mila
  - `/api/download` video → MP4 2,419,368 bytes (1080×1920, awaaz ke saath)
  - `/api/download` audio → MP3 348,622 bytes
- Galat platform (example.com) → saaf mana, SSRF rok kaam karti hai

## Deploy (free) — Render, sabse asaan
1. render.com par account banao (GitHub ya Google se login — password chat me kabhi mat bhejo).
2. Is `backend` folder ko ek GitHub repo me daalo (ya Render dashboard se
   "New → Web Service → Docker" chuno aur repo jodo).
3. `render.yaml` pehle se taiyaar hai — Render khud Docker se bana lega.
4. Deploy ke baad URL milega, jaise `https://nick-converter-engine.onrender.com`.
   Browser me kholo — `{"ok": true, ...}` dikhna chahiye.
5. Website jodo: `public/index.html` me
   `window.NC_API_BASE=""` ki jagah woh URL daalo aur site dobara deploy karo.
   Bas — link daalte hi asal download chalega.

Hugging Face Spaces (Docker SDK) par bhi chalega: naya Space banao, SDK =
Docker, is folder ki files daalo, port 7860 pehle se set hai.

## Seemayein (imaandari se)
- Free server so jata hai: pehla download 30–60 second le sakta hai.
- Instagram/YouTube kabhi-kabhi server ka IP rok dete hain — tab kuch links
  fail honge, hamesha nahi. Private/age-restricted/login-wala content nahi milega.
- File seema 200 MB, video seema 60 minute (env `MAX_FILE_MB`,
  `MAX_DURATION_SEC` se badal sakte ho).
- Rate limit: ek IP se 10 request/minute, 200/day
  (`RATE_PER_MIN`, `RATE_PER_DAY`).

## DMCA / complaint
Complaint aaye to us link ya video ID ko `blocklist.txt` me ek line me likh
kar dobara deploy karo, ya Render env `BLOCKED_URLS` me daalo — woh link
turant band (HTTP 451).

## Local chalana
```bash
pip install -r requirements.txt   # ffmpeg bhi chahiye
python app.py                     # http://127.0.0.1:7860/health
```
