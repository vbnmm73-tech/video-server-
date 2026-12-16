import asyncio
import html as htmllib
import os
import random
import re
import shutil
import tempfile
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="VideoVault Extractor API", version="4.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 1800

UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
UA_FACEBOOK = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
UA_TWITTERBOT = "Twitterbot/1.0"
UA_GOOGLEBOT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
UA_CURL = "curl/8.5.0"

BROWSER_HEADERS = {
    "User-Agent": UA_BROWSER,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
}

IMG_EXTS = ("jpg", "jpeg", "png", "webp", "gif", "bmp", "avif", "heic")
VID_EXTS = ("mp4", "mov", "webm", "m4v", "mkv")
CT_TO_EXT = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp",
    "image/gif": "gif", "image/bmp": "bmp", "image/avif": "avif", "image/heic": "heic",
    "video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm", "video/x-m4v": "m4v",
}
EXT_TO_MIME = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
    "gif": "image/gif", "bmp": "image/bmp", "avif": "image/avif", "heic": "image/heic",
    "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "m4v": "video/x-m4v",
    "mkv": "video/x-matroska",
}
SHORT_HOSTS = (
    "t.co", "t.snapchat.com", "vm.tiktok.com", "vt.tiktok.com", "fb.watch", "bit.ly",
    "tinyurl.com", "goo.gl", "ow.ly", "buff.ly", "is.gd", "cutt.ly", "instagr.am", "fb.me",
)

# أقصى عدد عناصر في المنشور المتعدد (ألبوم)
MAX_ITEMS = 10
# أقصى حجم لكل ملف عند دمج الصوت مع الفيديو
MAX_MERGE_BYTES = 400 * 1024 * 1024

_FFMPEG: Dict[str, Optional[str]] = {}


def _ffmpeg_path() -> Optional[str]:
    """مسار ffmpeg (النظام أو الحزمة imageio-ffmpeg)."""
    if "p" in _FFMPEG:
        return _FFMPEG["p"]
    path = shutil.which("ffmpeg")
    if not path:
        try:
            import imageio_ffmpeg
            path = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            path = None
    _FFMPEG["p"] = path
    return path


class ExtractRequest(BaseModel):
    url: str


# ───────────────────────── أدوات عامة ─────────────────────────

def cleanup_cache() -> None:
    now = time.time()
    expired = [k for k, v in CACHE.items() if now - v["created_at"] > CACHE_TTL_SECONDS]
    for k in expired:
        CACHE.pop(k, None)
    if len(CACHE) > 400:
        oldest = sorted(CACHE.items(), key=lambda x: x[1]["created_at"])[:120]
        for k, _ in oldest:
            CACHE.pop(k, None)


def clean_url(text: str) -> Optional[str]:
    """يستخرج أول رابط من أي نص (حتى لو الرابط ملصوق مع كلام)."""
    if not text:
        return None
    m = re.search(r"https?://[^\s<>\"'«»]+", text.strip(), re.I)
    if not m:
        return None
    url = m.group(0).rstrip(".,;:!?)]}،؛؟»”’")
    return url or None


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def host_is(host: str, *domains: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def detect_platform(url: str) -> str:
    h = host_of(url)
    if host_is(h, "tiktok.com"):
        return "tiktok"
    if host_is(h, "instagram.com", "instagr.am"):
        return "instagram"
    if host_is(h, "facebook.com", "fb.watch", "fb.com", "fb.me"):
        return "facebook"
    if host_is(h, "twitter.com", "x.com", "t.co", "fxtwitter.com", "vxtwitter.com",
               "fixupx.com", "fixvx.com", "twittpr.com"):
        return "twitter"
    if host_is(h, "snapchat.com", "snap.com"):
        return "snapchat"
    return "other"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n\t]+', " ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "media"
    return cleaned[:60].strip(" .") or "media"


def ext_from_url(url: str) -> Optional[str]:
    try:
        p = urlparse(url)
        m = re.search(r"\.([A-Za-z0-9]{2,5})$", p.path)
        if m and m.group(1).lower() in IMG_EXTS + VID_EXTS:
            return m.group(1).lower().replace("jpeg", "jpg")
        q = parse_qs(p.query)
        for key in ("format", "ext"):
            if key in q and q[key] and q[key][0].lower() in IMG_EXTS + VID_EXTS:
                return q[key][0].lower().replace("jpeg", "jpg")
    except Exception:
        pass
    return None


def mb(size_bytes: Optional[int]) -> Optional[float]:
    if size_bytes and size_bytes > 0:
        return round(size_bytes / (1024 * 1024), 2)
    return None


def unescape_url(u: str) -> str:
    u = htmllib.unescape(u)
    u = u.replace("\\u002F", "/").replace("\\u0026", "&").replace("\\/", "/").replace("\\u003D", "=")
    return u.strip().strip("\\")


def hd_label(h: int) -> str:
    if h >= 1080:
        return f"{h}p (جودة عالية HD)"
    if h >= 720:
        return f"{h}p (HD)"
    if h > 0:
        return f"{h}p"
    return "أفضل جودة متاحة"


# ───────────────────────── فحص الروابط والأحجام ─────────────────────────

async def probe_media(url: str, headers: Optional[Dict[str, str]] = None) -> Tuple[Optional[int], str, int]:
    """يرجع (الحجم بالبايت، نوع المحتوى، رمز الحالة) بدون تحميل الملف.
    يجرّب HEAD ثم GET بنطاق صغير ثم GET عادي، ويقرأ الترويسات فقط."""
    h = dict(headers or {})
    h.setdefault("User-Agent", UA_BROWSER)
    h["Accept-Encoding"] = "identity"
    size: Optional[int] = None
    ctype = ""
    status = 0
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(8.0)) as c:
            # 1) HEAD
            try:
                r = await c.head(url, headers=h)
                status = r.status_code
                if r.status_code < 400:
                    ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
                    cl = r.headers.get("content-length")
                    if cl and cl.isdigit() and int(cl) > 0:
                        return int(cl), ctype, status
            except Exception:
                pass
            # 2) GET بنطاق bytes=0-0 (نقرأ الترويسات فقط ثم نغلق)
            try:
                async with c.stream("GET", url, headers={**h, "Range": "bytes=0-0"}) as r:
                    status = r.status_code
                    if r.status_code < 400:
                        ctype = (r.headers.get("content-type") or ctype).split(";")[0].strip().lower()
                        cr = r.headers.get("content-range")
                        if cr and "/" in cr:
                            total = cr.rsplit("/", 1)[1].strip()
                            if total.isdigit():
                                return int(total), ctype, status
                        cl = r.headers.get("content-length")
                        if r.status_code == 200 and cl and cl.isdigit() and int(cl) > 1:
                            return int(cl), ctype, status
            except Exception:
                pass
            # 3) GET عادي (ترويسات فقط)
            try:
                async with c.stream("GET", url, headers=h) as r:
                    status = r.status_code
                    if r.status_code < 400:
                        ctype = (r.headers.get("content-type") or ctype).split(";")[0].strip().lower()
                        cl = r.headers.get("content-length")
                        if cl and cl.isdigit() and int(cl) > 0:
                            size = int(cl)
            except Exception:
                pass
    except Exception:
        pass
    return size, ctype, status


async def expand_short_url(url: str) -> str:
    h = host_of(url)
    is_short = host_is(h, *SHORT_HOSTS) or (host_is(h, "snapchat.com") and "/t/" in url)
    if not is_short:
        return url
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(10.0)) as c:
            # User-Agent بسيط لأن t.co يرد بصفحة HTML (meta refresh) للمتصفحات
            async with c.stream("GET", url, headers={"User-Agent": UA_CURL}) as r:
                final = str(r.url)
                if host_is(host_of(final), "t.co"):
                    body = b""
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > 8192:
                            break
                    m = re.search(r'(?:URL=|location\.replace\(")\s*([^"\'>\s)]+)',
                                  body.decode("utf-8", "ignore"), re.I)
                    if m:
                        final = unescape_url(m.group(1))
                return final
    except Exception:
        return url


# ───────────────────────── بناء النتائج ─────────────────────────

def register(direct_url: str, headers: Optional[Dict[str, str]], filename: str,
             media_type: str, ext: str, size_bytes: Optional[int] = None,
             audio_url: Optional[str] = None, audio_headers: Optional[Dict[str, str]] = None) -> str:
    token = uuid.uuid4().hex
    CACHE[token] = {
        "direct_url": direct_url,
        "headers": headers or {"User-Agent": UA_BROWSER},
        "filename": filename,
        "media_type": media_type,
        "ext": ext,
        "size_bytes": size_bytes,
        "audio_url": audio_url,
        "audio_headers": audio_headers,
        "created_at": time.time(),
    }
    return token


async def make_format(
    url: str,
    headers: Optional[Dict[str, str]],
    base_name: str,
    media_type: str,
    label: str,
    height: int = 0,
    ext: Optional[str] = None,
    exact_bytes: Optional[int] = None,
    est_bytes: Optional[int] = None,
    audio: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """يبني عنصر جودة واحد ويحسب حجمه الفعلي (أو التقديري إن تعذر)."""
    size_bytes = exact_bytes
    ctype = ""
    if not size_bytes:
        size_bytes, ctype, _ = await probe_media(url, headers)
    is_est = False
    if audio:
        a_size = audio.get("size")
        if not a_size:
            a_size, _, _ = await probe_media(audio["url"], audio.get("headers"))
        if size_bytes and a_size:
            size_bytes += a_size
        elif size_bytes:
            is_est = True  # حجم الصوت غير معروف: الإجمالي تقريبي
    if not size_bytes and est_bytes:
        size_bytes, is_est = est_bytes, True

    if not ext:
        ext = CT_TO_EXT.get(ctype) or ext_from_url(url) or ("jpg" if media_type == "image" else "mp4")
    filename = f"{base_name}.{ext}"
    token = register(url, headers, filename, media_type, ext, None if is_est else size_bytes,
                     audio["url"] if audio else None,
                     audio.get("headers") if audio else None)
    return {
        "token": token,
        "label": label,
        "height": height,
        "size_mb": mb(size_bytes),
        "is_estimated": is_est,
        "direct_url": url,
        "media_type": media_type,
        "ext": ext,
        "filename": filename,
    }


def build_result(title: str, platform: str, formats: List[Dict[str, Any]],
                 thumbnail: Optional[str] = None, duration: Optional[float] = None) -> Dict[str, Any]:
    first = formats[0]
    return {
        "token": first["token"],
        "title": title,
        "platform": platform,
        "media_type": first["media_type"],
        "thumbnail": thumbnail,
        "duration": duration,
        "filesize": first["size_mb"],
        "filename": first["filename"],
        "direct_url": first["direct_url"],
        "formats": formats,
    }


def twimg_orig(url: str) -> str:
    """صور تويتر بأعلى جودة (orig)."""
    try:
        p = urlparse(url)
        if p.hostname and p.hostname.lower() == "pbs.twimg.com" and p.path.startswith("/media/"):
            m = re.match(r"/media/([^./:]+)(?:\.([A-Za-z0-9]+))?", p.path)
            if m:
                fmt = m.group(2) or (parse_qs(p.query).get("format") or ["jpg"])[0]
                return f"https://pbs.twimg.com/media/{m.group(1)}?format={fmt}&name=orig"
    except Exception:
        pass
    return url


async def _image_format(primary: str, fallback: Optional[str], base: str, label: str) -> Optional[Dict[str, Any]]:
    """يجرب رابط الصورة الأفضل أولاً ثم البديل."""
    for u in [primary, fallback]:
        if not u:
            continue
        size, ctype, status = await probe_media(u, {"User-Agent": UA_BROWSER})
        if 0 < status < 400 and (ctype.startswith("image/") or ctype in ("", "application/octet-stream")):
            return await make_format(u, {"User-Agent": UA_BROWSER}, base, "image", label, 0,
                                     CT_TO_EXT.get(ctype), size)
    return None


# ───────────────────────── تويتر / X ─────────────────────────

def _tw_variants_to_items(variants: List[Dict[str, Any]], duration: Optional[float]) -> List[Dict[str, Any]]:
    """يحوّل قائمة variants إلى جودات mp4 (واحدة لكل ارتفاع)."""
    mp4s = []
    for vr in variants or []:
        u = vr.get("url") or ""
        ct = (vr.get("content_type") or "").lower()
        if not u:
            continue
        if ct == "video/mp4" or ".mp4" in u.split("?")[0]:
            m = re.search(r"/(\d{2,5})x(\d{2,5})/", u)
            mp4s.append({
                "url": u,
                "bitrate": vr.get("bitrate") or 0,
                # الدقة الحقيقية = الضلع الأصغر (فيديو عمودي 720x1280 هو 720p)
                "height": min(int(m.group(1)), int(m.group(2))) if m else int(vr.get("height") or 0),
            })
    best: Dict[int, Dict[str, Any]] = {}
    for v in mp4s:
        cur = best.get(v["height"])
        if not cur or v["bitrate"] > cur["bitrate"]:
            best[v["height"]] = v
    out = sorted(best.values(), key=lambda x: (x["height"], x["bitrate"]), reverse=True)
    for v in out:
        v["duration"] = duration
    return out[:4]


def parse_fxtwitter(data: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    tw = data.get("tweet") or {}
    text = (tw.get("text") or "").strip()
    items: List[Dict[str, Any]] = []

    def grab(tweet: Dict[str, Any]) -> None:
        media = tweet.get("media") or {}
        all_media = media.get("all") or []
        if not all_media:
            all_media = [dict(v, type=v.get("type") or "video") for v in (media.get("videos") or [])]
            all_media += [dict(p, type="photo") for p in (media.get("photos") or [])]
        for m in all_media:
            t = (m.get("type") or "").lower()
            if t in ("video", "gif", "animated_gif"):
                variants = m.get("variants") or []
                if not variants and m.get("url"):
                    variants = [{"url": m["url"], "content_type": "video/mp4", "bitrate": 0,
                                 "height": m.get("height") or 0}]
                vs = _tw_variants_to_items(variants, m.get("duration"))
                if not vs and m.get("url"):
                    vs = [{"url": m["url"], "bitrate": 0, "height": int(m.get("height") or 0),
                           "duration": m.get("duration")}]
                if vs:
                    items.append({"kind": "video", "variants": vs, "thumb": m.get("thumbnail_url")})
            elif t in ("photo", "image"):
                if m.get("url"):
                    items.append({"kind": "image", "url": m["url"]})

    grab(tw)
    if not items and tw.get("quote"):
        grab(tw["quote"])
    return text, items


def parse_vxtwitter(data: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    text = (data.get("text") or "").strip()
    items: List[Dict[str, Any]] = []

    def grab(d: Dict[str, Any]) -> None:
        for m in d.get("media_extended") or []:
            t = (m.get("type") or "").lower()
            u = m.get("url")
            if not u:
                continue
            if t == "image":
                items.append({"kind": "image", "url": u})
            else:
                size = m.get("size") or {}
                items.append({"kind": "video", "thumb": m.get("thumbnail_url"), "variants": [{
                    "url": u, "bitrate": 0, "height": int(size.get("height") or 0),
                    "duration": (m.get("duration_millis") or 0) / 1000.0 or None}]})

    grab(data)
    if not items and data.get("qrt"):
        grab(data["qrt"])
    return text, items


def parse_syndication(data: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    text = (data.get("text") or "").strip()
    items: List[Dict[str, Any]] = []

    def grab(d: Dict[str, Any]) -> None:
        for m in d.get("mediaDetails") or []:
            t = (m.get("type") or "").lower()
            if t in ("video", "animated_gif"):
                vi = m.get("video_info") or {}
                dur = (vi.get("duration_millis") or 0) / 1000.0 or None
                vs = _tw_variants_to_items(vi.get("variants") or [], dur)
                if vs:
                    items.append({"kind": "video", "variants": vs, "thumb": m.get("media_url_https")})
            elif t == "photo" and m.get("media_url_https"):
                items.append({"kind": "image", "url": m["media_url_https"]})

    grab(data)
    if not items and data.get("quoted_tweet"):
        grab(data["quoted_tweet"])
    return text, items


async def tw_items_to_result(text: str, items: List[Dict[str, Any]], status_id: str) -> Optional[Dict[str, Any]]:
    if not items:
        return None
    title = text or f"X Post {status_id}"
    base = sanitize_filename(title)
    tasks = []
    thumb = None
    n_items = len(items)
    for i, it in enumerate(items[:MAX_ITEMS]):
        prefix = f"{i + 1}. " if n_items > 1 else ""
        suffix = f"_{i + 1}" if n_items > 1 else ""
        if it["kind"] == "video":
            thumb = thumb or it.get("thumb")
            for j, v in enumerate(it["variants"]):
                h = v["height"]
                label = hd_label(h) if h else (f"جودة {j + 1}" if j else "أعلى جودة متاحة")
                if j == 0 and h >= 720:
                    label = f"{h}p (أعلى جودة)"
                est = None
                if v.get("bitrate") and v.get("duration"):
                    est = int(v["bitrate"] / 8 * v["duration"])
                tasks.append(make_format(
                    v["url"], {"User-Agent": UA_BROWSER}, base + suffix, "video",
                    f"{prefix}{label}", h, "mp4", None, est))
        else:
            orig = twimg_orig(it["url"])
            tasks.append(_image_format(
                orig, it["url"] if orig != it["url"] else None, base + suffix,
                f"{prefix}صورة (جودة أصلية)" if n_items > 1 else "صورة بجودة أصلية"))
    formats = [f for f in await asyncio.gather(*tasks) if f]
    if not formats:
        return None
    return build_result(title, "twitter", formats, thumbnail=thumb)


async def extract_twitter(url: str, platform: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"/status(?:es)?/(\d+)", url)
    if not m:
        return None
    status_id = m.group(1)
    um = re.search(r"(?:\.com|\.net)/([^/?#]+)/(?:web/)?status", url)
    user = um.group(1) if um and um.group(1).lower() not in ("i", "web") else "i"

    syn_token = "".join(random.choices("123456789abcdefghijklmnopqrstuvwxyz", k=10))
    sources = [
        ("fx", f"https://api.fxtwitter.com/{user}/status/{status_id}",
         {"User-Agent": UA_BROWSER}, parse_fxtwitter),
        ("vx", f"https://api.vxtwitter.com/{user}/status/{status_id}",
         {"User-Agent": UA_BROWSER}, parse_vxtwitter),
        ("syndication",
         f"https://cdn.syndication.twimg.com/tweet-result?id={status_id}&lang=en&token={syn_token}",
         {"User-Agent": UA_GOOGLEBOT}, parse_syndication),
    ]
    if user != "i":
        sources.insert(1, ("fx-i", f"https://api.fxtwitter.com/i/status/{status_id}",
                           {"User-Agent": UA_BROWSER}, parse_fxtwitter))

    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(12.0)) as client:
        for _name, api, hdrs, parser in sources:
            try:
                r = await client.get(api, headers=hdrs)
                if r.status_code != 200:
                    continue
                text, items = parser(r.json())
                res = await tw_items_to_result(text, items, status_id)
                if res:
                    return res
            except Exception:
                continue
    return None


# ───────────────────────── yt-dlp ─────────────────────────

def _cookie_file() -> Optional[str]:
    """اختياري: ضع محتوى cookies.txt في متغير البيئة COOKIES_TXT على Render."""
    content = os.environ.get("COOKIES_TXT")
    if not content:
        return None
    path = os.path.join(tempfile.gettempdir(), "vv_cookies.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path
    except Exception:
        return None


def _ydl_extract(url: str) -> Dict[str, Any]:
    base_opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": False,
        "playlistend": MAX_ITEMS,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "http_headers": {"User-Agent": UA_BROWSER},
        "ignore_no_formats_error": True,
        "socket_timeout": 20,
        "retries": 2,
        "extractor_retries": 2,
        "cachedir": False,
    }
    ck = _cookie_file()
    if ck:
        base_opts["cookiefile"] = ck

    attempts: List[Dict[str, Any]] = []
    try:
        import curl_cffi  # noqa: F401
        from yt_dlp.networking.impersonate import ImpersonateTarget
        attempts.append({**base_opts, "impersonate": ImpersonateTarget.from_str("chrome")})
    except Exception:
        pass
    attempts.append(base_opts)

    last_err: Optional[Exception] = None
    for opts in attempts:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as e:  # noqa: BLE001
            last_err = e
    raise last_err or RuntimeError("yt-dlp failed")


def _best_http_formats(info: Dict[str, Any]) -> List[Dict[str, Any]]:
    """يختار الجودات. إنستقرام/فيسبوك يفصلان الصورة عن الصوت (DASH)،
    فندمجهما بـ ffmpeg حتى لا ينزل الفيديو بدون صوت."""
    formats = info.get("formats") or []
    has_ffmpeg = _ffmpeg_path() is not None

    def ok(f: Dict[str, Any]) -> bool:
        return bool(f.get("url")) and f.get("protocol") in (None, "http", "https")

    def has_video(f: Dict[str, Any]) -> bool:
        return f.get("vcodec") != "none" and (f.get("vcodec") is not None or bool(f.get("height")))

    def muxed(f: Dict[str, Any]) -> bool:
        return ok(f) and has_video(f) and f.get("acodec") != "none"

    def video_only(f: Dict[str, Any]) -> bool:
        return ok(f) and has_video(f) and f.get("acodec") == "none"

    def audio_only(f: Dict[str, Any]) -> bool:
        return ok(f) and f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")

    def pick(cands: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        by_h: Dict[int, Dict[str, Any]] = {}
        for f in cands:
            h = f.get("height") or 0
            cur = by_h.get(h)
            key = (f.get("ext") == "mp4", f.get("tbr") or 0)
            if not cur or key > (cur.get("ext") == "mp4", cur.get("tbr") or 0):
                by_h[h] = f
        return sorted(by_h.values(), key=lambda f: f.get("height") or 0, reverse=True)

    muxed_best = pick([f for f in formats if muxed(f)])
    vonly_best = pick([f for f in formats if video_only(f)])
    audios = [f for f in formats if audio_only(f)]
    best_audio = max(
        audios, key=lambda f: (f.get("ext") in ("m4a", "mp4"), f.get("abr") or f.get("tbr") or 0)
    ) if audios else None

    out: List[Dict[str, Any]] = list(muxed_best)
    max_muxed = max([f.get("height") or 0 for f in muxed_best], default=0)
    for f in vonly_best:
        h = f.get("height") or 0
        if best_audio:
            if has_ffmpeg and (not muxed_best or h > max_muxed):
                out.append({**f, "audio": best_audio})
        elif not muxed_best:
            out.append(f)  # فيديو بلا مسار صوت أصلاً
    if not out and vonly_best:
        # يوجد صوت منفصل لكن ffmpeg غير متوفر: ننبّه المستخدم
        out = [{**f, "no_audio_note": True} for f in vonly_best]

    out.sort(key=lambda f: f.get("height") or 0, reverse=True)
    if not out and info.get("url") and (info.get("ext") in VID_EXTS or has_video(info)):
        out = [{
            "url": info["url"], "height": info.get("height") or 0,
            "http_headers": info.get("http_headers"), "filesize": info.get("filesize"),
            "filesize_approx": info.get("filesize_approx"), "tbr": info.get("tbr"),
            "ext": info.get("ext") or "mp4",
        }]
    return out[:6]


async def _formats_from_info(info: Dict[str, Any], base: str, prefix: str = "") -> List[Dict[str, Any]]:
    duration = info.get("duration")
    default_headers = info.get("http_headers") or {"User-Agent": UA_BROWSER}
    tasks = []

    vids = _best_http_formats(info)
    for f in vids:
        h = f.get("height") or 0
        exact = f.get("filesize")
        est = f.get("filesize_approx")
        if not est and f.get("tbr") and duration:
            est = int(f["tbr"] * 1000 / 8 * duration)
        f_ext = f.get("ext") if f.get("ext") in VID_EXTS else "mp4"
        audio = None
        if f.get("audio"):
            a = f["audio"]
            a_sz = a.get("filesize") or a.get("filesize_approx")
            audio = {"url": a["url"], "headers": a.get("http_headers") or default_headers,
                     "size": int(a_sz) if isinstance(a_sz, (int, float)) and a_sz > 0 else None}
            f_ext = "mp4"
        label = f"{prefix}{hd_label(h)}" + (" (بدون صوت)" if f.get("no_audio_note") else "")
        tasks.append(make_format(
            f["url"], f.get("http_headers") or default_headers, base, "video",
            label, h, f_ext,
            int(exact) if isinstance(exact, (int, float)) and exact > 0 else None,
            int(est) if isinstance(est, (int, float)) and est > 0 else None,
            audio=audio))

    if not vids:
        # منشور صورة؟
        img_url = None
        if info.get("ext") in IMG_EXTS and info.get("url"):
            img_url = info["url"]
        elif info.get("thumbnails") and not info.get("formats"):
            ths = [t for t in info["thumbnails"] if t.get("url")]
            if ths:
                ths.sort(key=lambda t: (t.get("width") or 0) * (t.get("height") or 0), reverse=True)
                img_url = ths[0]["url"]
        if img_url:
            tasks.append(_image_format(img_url, None, base, f"{prefix}صورة بجودة أصلية"))

    return [f for f in await asyncio.gather(*tasks) if f]


async def extract_ytdlp(url: str, platform: str) -> Optional[Dict[str, Any]]:
    info = await asyncio.to_thread(_ydl_extract, url)
    if not info:
        return None
    title = info.get("title") or "Video"
    base = sanitize_filename(title)

    entries = [e for e in (info.get("entries") or []) if e]
    formats: List[Dict[str, Any]] = []
    if len(entries) > 1:
        for i, e in enumerate(entries[:MAX_ITEMS]):
            fs = await _formats_from_info(e, f"{base}_{i + 1}", prefix=f"{i + 1}. ")
            formats.extend(fs[:2])
    else:
        node = entries[0] if entries else info
        formats = await _formats_from_info(node, base)
        info = node

    if not formats:
        return None
    return build_result(title, platform, formats, info.get("thumbnail"), info.get("duration"))


# ───────────────────────── استخراج من صفحة HTML ─────────────────────────

def parse_meta(html: str) -> Dict[str, List[str]]:
    metas: Dict[str, List[str]] = {}
    for tag in re.findall(r"<meta\s[^>]*>", html, re.I):
        key = re.search(r'(?:property|name|itemprop)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        val = re.search(r'content\s*=\s*"([^"]*)"|content\s*=\s*\'([^\']*)\'', tag, re.I)
        if key and val:
            metas.setdefault(key.group(1).lower(), []).append(unescape_url(val.group(1) or val.group(2) or ""))
    return metas


def parse_html_media(html: str) -> Tuple[str, List[str], List[str]]:
    metas = parse_meta(html)
    title = ""
    for k in ("og:title", "twitter:title"):
        if metas.get(k):
            title = metas[k][0]
            break
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        title = htmllib.unescape(m.group(1)).strip() if m else ""

    videos: List[str] = []
    images: List[str] = []
    for k in ("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream"):
        videos += metas.get(k, [])
    for k in ("og:image:secure_url", "og:image:url", "og:image", "twitter:image", "twitter:image:src"):
        images += metas.get(k, [])

    for m in re.finditer(r"<(?:video|source)\b[^>]*\bsrc\s*=\s*[\"']([^\"']+)[\"']", html, re.I):
        videos.append(unescape_url(m.group(1)))
    for m in re.finditer(
            r'"(?:contentUrl|videoUrl|video_url|playbackUrl|mediaUrl|previewUrl|downloadUrl)"\s*:\s*"([^"]+)"', html):
        videos.append(unescape_url(m.group(1)))
    for m in re.finditer(r'"(?:display_url|image_url|thumbnailUrl)"\s*:\s*"([^"]+)"', html):
        images.append(unescape_url(m.group(1)))
    for m in re.finditer(r'<link[^>]+rel=["\']image_src["\'][^>]+href=["\']([^"\']+)["\']', html, re.I):
        images.append(unescape_url(m.group(1)))

    unesc = html.replace("\\u002F", "/").replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
    videos += re.findall(r'https?://[^\s"\'<>\\]+?\.mp4[^\s"\'<>\\]*', unesc)
    videos += re.findall(r'https?://[^\s"\'<>\\]*sc-cdn\.net[^\s"\'<>\\]*', unesc)

    def dedupe(seq: List[str]) -> List[str]:
        seen, out = set(), []
        for u in seq:
            u = u.strip()
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http") and u not in seen:
                seen.add(u)
                out.append(u)
        return out

    videos = [u for u in dedupe(videos) if not re.search(r"/embed|\.html?(\?|$)|\.m3u8", u, re.I)]
    images = [u for u in dedupe(images)
              if not re.search(r"favicon|/logo|sprite|static\.cdninstagram\.com/rsrc|\.ico(\?|$)", u, re.I)]
    return title, videos, images


async def extract_from_html(url: str, platform: str) -> Optional[Dict[str, Any]]:
    uas = [UA_FACEBOOK, UA_BROWSER, UA_TWITTERBOT, UA_GOOGLEBOT]
    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(15.0)) as client:
        for ua in uas:
            try:
                hdrs = dict(BROWSER_HEADERS)
                hdrs["User-Agent"] = ua
                r = await client.get(url, headers=hdrs)
                if r.status_code >= 400:
                    continue
                ct = (r.headers.get("content-type") or "").lower()
                if ct and "html" not in ct and "xml" not in ct and "json" not in ct:
                    continue
                title, videos, images = parse_html_media(r.text)
                base = sanitize_filename(title or f"{platform} media")
                media_headers = {"User-Agent": UA_BROWSER, "Referer": str(r.url)}

                for v in videos[:6]:
                    size, ctype, status = await probe_media(v, media_headers)
                    if 0 < status < 400 and (ctype.startswith("video/") or ext_from_url(v) in VID_EXTS):
                        fmt = await make_format(v, media_headers, base, "video", "أفضل جودة متاحة", 0,
                                                CT_TO_EXT.get(ctype) or "mp4", size)
                        return build_result(title or f"{platform} media", platform, [fmt],
                                            images[0] if images else None)

                for im in images[:4]:
                    big = twimg_orig(im)
                    fmt = await _image_format(big, im if big != im else None, base, "صورة بجودة أصلية")
                    if fmt:
                        return build_result(title or f"{platform} media", platform, [fmt])
            except Exception:
                continue
    return None


# ───────────────────────── إنستقرام (صفحة التضمين) ─────────────────────────

async def extract_instagram_embed(url: str, platform: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
    if not m:
        return None
    code = m.group(1)
    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(15.0)) as client:
        r = await client.get(f"https://www.instagram.com/p/{code}/embed/captioned/", headers=dict(BROWSER_HEADERS))
        if r.status_code >= 400:
            return None
        page = r.text
        unesc = page.replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
        base = sanitize_filename(f"instagram_{code}")
        media_headers = {"User-Agent": UA_BROWSER, "Referer": "https://www.instagram.com/"}

        vids = [unescape_url(v) for v in re.findall(r'"video_url"\s*:\s*"([^"]+)"', page)]
        vids += re.findall(r'<video[^>]+src="([^"]+)"', unesc)
        for v in vids:
            size, _ctype, status = await probe_media(v, media_headers)
            if 0 < status < 400:
                fmt = await make_format(v, media_headers, base, "video", "أفضل جودة متاحة", 0, "mp4", size)
                return build_result(f"Instagram {code}", platform, [fmt])

        imgs = [unescape_url(u) for u in re.findall(r'"display_url"\s*:\s*"([^"]+)"', page)]
        imgs += re.findall(r'class="EmbeddedMediaImage"[^>]*\ssrc="([^"]+)"', unesc)
        imgs += re.findall(r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="([^"]+)"', unesc)
        seen: List[str] = []
        for u in imgs:
            u = htmllib.unescape(u)
            if u.startswith("http") and u not in seen:
                seen.append(u)
        formats = []
        for i, u in enumerate(seen[:MAX_ITEMS]):
            multi = len(seen) > 1
            fmt = await _image_format(u, None, f"{base}_{i + 1}" if multi else base,
                                      f"{i + 1}. صورة بجودة أصلية" if multi else "صورة بجودة أصلية")
            if fmt:
                formats.append(fmt)
        if formats:
            return build_result(f"Instagram {code}", platform, formats)
    return None


# ───────────────────────── رابط مباشر لصورة/فيديو ─────────────────────────

async def extract_direct(url: str, platform: str) -> Optional[Dict[str, Any]]:
    headers = {"User-Agent": UA_BROWSER}
    size, ctype, status = await probe_media(url, headers)
    if status == 0 or status >= 400:
        return None
    is_img = ctype.startswith("image/")
    is_vid = ctype.startswith("video/")
    if not (is_img or is_vid):
        return None
    name = os.path.splitext(os.path.basename(urlparse(url).path))[0] or ("image" if is_img else "video")
    base = sanitize_filename(name)
    if is_img:
        best = twimg_orig(url)
        fmt = await _image_format(best, url if best != url else None, base, "صورة بجودة أصلية")
        if not fmt:
            return None
    else:
        fmt = await make_format(url, headers, base, "video", "أفضل جودة متاحة", 0,
                                CT_TO_EXT.get(ctype) or "mp4", size)
    return build_result(name, platform, [fmt])


def looks_like_direct_media(url: str) -> bool:
    return bool(ext_from_url(url)) or host_is(host_of(url), "pbs.twimg.com", "i.imgur.com", "i.pinimg.com",
                                              "video.twimg.com")


# ───────────────────────── نقاط النهاية ─────────────────────────

@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "service": "VideoVault Extractor v4.1"}


@app.post("/extract")
async def extract_media(req: ExtractRequest):
    url = clean_url(req.url)
    if not url:
        raise HTTPException(status_code=400, detail="الرابط غير صالح، تأكد من نسخه بشكل كامل.")

    cleanup_cache()
    url = await expand_short_url(url)
    platform = detect_platform(url)
    direct_first = looks_like_direct_media(url)

    steps: List[Tuple[str, Any, float]] = []
    if direct_first:
        steps.append(("direct", extract_direct, 15))
    if platform == "twitter":
        steps.append(("twitter", extract_twitter, 30))
    steps.append(("yt-dlp", extract_ytdlp, 45))
    if platform == "instagram":
        steps.append(("instagram-embed", extract_instagram_embed, 20))
    if not direct_first:
        steps.append(("direct", extract_direct, 15))
    steps.append(("html", extract_from_html, 25))

    deadline = time.monotonic() + 105
    errors: List[str] = []
    for name, fn, limit in steps:
        remaining = deadline - time.monotonic()
        if remaining <= 3:
            break
        try:
            res = await asyncio.wait_for(fn(url, platform), timeout=min(limit, remaining))
            if res and res.get("formats"):
                return res
        except asyncio.TimeoutError:
            errors.append(f"{name}: timeout")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {str(e)[:140]}")

    detail = "تعذر استخراج الوسائط. تأكد أن المنشور عام وليس خاصاً، ثم أعد المحاولة."
    if errors:
        detail += " (" + " | ".join(errors)[:260] + ")"
    raise HTTPException(status_code=400, detail=detail)


@app.get("/size/{token}")
async def get_size(token: str):
    """يحسب حجم الملف عند الطلب (يستخدمه التطبيق إذا لم يظهر الحجم)."""
    item = CACHE.get(token)
    if not item:
        raise HTTPException(status_code=404, detail="انتهت صلاحية الرابط.")
    if item.get("size_bytes"):
        return {"size_mb": mb(item["size_bytes"]), "is_estimated": False}
    size, _, _ = await probe_media(item["direct_url"], item.get("headers"))
    if size and item.get("audio_url"):
        a_size, _, _ = await probe_media(item["audio_url"], item.get("audio_headers"))
        size = size + a_size if a_size else None
    if size:
        item["size_bytes"] = size
        return {"size_mb": mb(size), "is_estimated": False}
    return {"size_mb": None, "is_estimated": True}


async def _download_to(path: str, url: str, headers: Optional[Dict[str, str]]) -> bool:
    attempts = [
        {**(headers or {}), "Accept-Encoding": "identity"},
        {"User-Agent": UA_BROWSER, "Accept-Encoding": "identity"},
    ]
    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0)) as c:
        for h in attempts:
            try:
                async with c.stream("GET", url, headers=h) as r:
                    if r.status_code >= 400:
                        continue
                    total = 0
                    with open(path, "wb") as f:
                        async for chunk in r.aiter_raw(262144):
                            total += len(chunk)
                            if total > MAX_MERGE_BYTES:
                                return False
                            f.write(chunk)
                    return total > 0
            except Exception:
                continue
    return False


async def _merge_av(token: str, item: Dict[str, Any]) -> Optional[str]:
    """ينزّل الصورة والصوت ثم يدمجهما بدون إعادة ترميز. يرجع مسار الملف الناتج."""
    ff = _ffmpeg_path()
    if not ff:
        return None
    base = os.path.join(tempfile.gettempdir(), f"vv_{token}")
    v_path, a_path, out_path = base + "_v.bin", base + "_a.bin", base + "_out.mp4"
    try:
        ok_v, ok_a = await asyncio.gather(
            _download_to(v_path, item["direct_url"], item.get("headers")),
            _download_to(a_path, item["audio_url"], item.get("audio_headers") or item.get("headers")),
        )
        if not (ok_v and ok_a):
            return None
        proc = await asyncio.create_subprocess_exec(
            ff, "-y", "-loglevel", "error", "-i", v_path, "-i", a_path,
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", out_path,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            proc.kill()
            return None
        if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            return out_path
        return None
    finally:
        for pth in (v_path, a_path):
            try:
                os.remove(pth)
            except OSError:
                pass


@app.get("/file/{token}")
async def download_file(token: str):
    item = CACHE.get(token)
    if not item:
        raise HTTPException(status_code=404, detail="انتهت صلاحية رابط التحميل، أعد المحاولة.")

    direct_url = item["direct_url"]
    ext = item.get("ext") or ("jpg" if item.get("media_type") == "image" else "mp4")
    filename = item.get("filename") or f"media.{ext}"
    media_type = EXT_TO_MIME.get(ext) or ("image/jpeg" if item.get("media_type") == "image" else "video/mp4")

    if item.get("audio_url"):
        out_path = await _merge_av(token, item)
        if not out_path:
            raise HTTPException(status_code=502, detail="تعذر دمج الصوت مع الفيديو، أعد المحاولة.")
        file_size = os.path.getsize(out_path)

        async def iter_file():
            try:
                with open(out_path, "rb") as fh:
                    while True:
                        chunk = fh.read(262144)
                        if not chunk:
                            break
                        yield chunk
            finally:
                try:
                    os.remove(out_path)
                except OSError:
                    pass

        return StreamingResponse(iter_file(), media_type="video/mp4", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "Content-Length": str(file_size),
            "Cache-Control": "no-store",
        })

    base_headers = dict(item.get("headers") or {})
    base_headers["Accept-Encoding"] = "identity"
    parsed = urlparse(direct_url)
    origin = f"{parsed.scheme}://{parsed.netloc}/"
    header_attempts = [
        base_headers,
        {"User-Agent": UA_BROWSER, "Accept-Encoding": "identity"},
        {"User-Agent": UA_BROWSER, "Referer": origin, "Accept-Encoding": "identity"},
    ]

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0))
    resp = None
    last_status = 0
    for hdrs in header_attempts:
        try:
            req = client.build_request("GET", direct_url, headers=hdrs)
            resp = await client.send(req, stream=True)
            last_status = resp.status_code
            if resp.status_code < 400:
                break
            await resp.aclose()
            resp = None
        except Exception:
            resp = None
    if resp is None:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"فشل جلب الملف من المصدر ({last_status}).")

    length = resp.headers.get("content-length")
    if not (length and length.isdigit()) and item.get("size_bytes"):
        length = str(item["size_bytes"])

    async def iter_stream():
        try:
            async for chunk in resp.aiter_raw(chunk_size=65536):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    out_headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store",
    }
    if length and length.isdigit():
        out_headers["Content-Length"] = length

    return StreamingResponse(iter_stream(), media_type=media_type, headers=out_headers)
