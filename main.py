import json
import re
import time
import uuid
from typing import Dict, Any, List, Optional
from urllib.parse import quote

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="VideoVault Extractor API", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 1800

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


class ExtractRequest(BaseModel):
    url: str


def cleanup_cache() -> None:
    now = time.time()
    expired = [k for k, v in CACHE.items() if now - v["created_at"] > CACHE_TTL_SECONDS]
    for k in expired:
        CACHE.pop(k, None)
    if len(CACHE) > 300:
        oldest = sorted(CACHE.items(), key=lambda x: x[1]["created_at"])[:80]
        for k, _ in oldest:
            CACHE.pop(k, None)


def detect_platform(url: str) -> str:
    lower = url.lower()
    if "tiktok.com" in lower:
        return "tiktok"
    if "instagram.com" in lower:
        return "instagram"
    if "facebook.com" in lower or "fb.watch" in lower or "fb.com" in lower:
        return "facebook"
    if "twitter.com" in lower or "x.com" in lower or "t.co/" in lower:
        return "twitter"
    if "snapchat.com" in lower:
        return "snapchat"
    return "other"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', "", name).strip()
    if not cleaned:
        cleaned = "media"
    return cleaned[:60]


async def fetch_content_length_mb(url: str, headers: Dict[str, str]) -> Optional[float]:
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=5.0) as client:
            r = await client.head(url, headers=headers)
            cl = r.headers.get("content-length")
            if cl and cl.isdigit():
                return round(int(cl) / (1024 * 1024), 2)
    except Exception:
        pass
    return None


def estimate_size_mb(fmt: Dict[str, Any], duration: Any) -> Dict[str, Any]:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size and isinstance(size, (int, float)) and size > 0:
        return {"size_mb": round(size / (1024 * 1024), 2), "is_estimated": False}

    tbr = fmt.get("tbr")
    if tbr and duration and isinstance(tbr, (int, float)) and isinstance(duration, (int, float)):
        est_mb = (tbr * 1000 / 8) * duration / (1024 * 1024)
        if est_mb > 0.05:
            return {"size_mb": round(est_mb, 2), "is_estimated": True}

    return {"size_mb": None, "is_estimated": True}


async def extract_twitter_fx(url: str) -> Optional[Dict[str, Any]]:
    """استخراج فيديوهات أو صور تويتر/X عبر FxTwitter و VxTwitter عند حظر yt-dlp"""
    # حل الروابط المختصرة t.co أولاً
    resolved_url = url
    if "t.co/" in url.lower():
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                r = await client.get(url, headers=BROWSER_HEADERS)
                resolved_url = str(r.url)
        except Exception:
            pass

    m = re.search(r"(?:twitter\.com|x\.com)/([^/]+)/status/(\d+)", resolved_url, re.IGNORECASE)
    if not m:
        m_id = re.search(r"/status/(\d+)", resolved_url)
        if not m_id:
            return None
        user, status_id = "i", m_id.group(1)
    else:
        user, status_id = m.group(1), m.group(2)

    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        # محاولة 1: FxTwitter
        try:
            r = await client.get(
                f"https://api.fxtwitter.com/{user}/status/{status_id}",
                headers=BROWSER_HEADERS,
            )
            if r.status_code == 200:
                data = r.json()
                tweet = data.get("tweet") or {}
                title = (tweet.get("text") or f"X Post {status_id}").strip()
                safe_base = sanitize_filename(title)
                media = tweet.get("media") or {}
                videos = media.get("videos") or []
                photos = media.get("photos") or []

                if videos:
                    v = videos[0]
                    variants = v.get("variants") or []
                    mp4_vars = [
                        vr for vr in variants
                        if vr.get("url") and (vr.get("content_type") == "video/mp4" or ".mp4" in vr.get("url", ""))
                    ]
                    if not mp4_vars and v.get("url"):
                        mp4_vars = [{"url": v["url"], "bitrate": 0}]

                    mp4_vars.sort(key=lambda x: x.get("bitrate") or 0, reverse=True)
                    formats_out: List[Dict[str, Any]] = []
                    for idx, vr in enumerate(mp4_vars[:4]):
                        v_url = vr["url"]
                        res_match = re.search(r"/(\d+)x(\d+)/", v_url)
                        h = int(res_match.group(2)) if res_match else 0
                        label = f"{h}p" if h > 0 else f"جودة {idx + 1}"
                        if idx == 0 and h >= 720:
                            label = f"{h}p (أعلى جودة)"
                        elif idx == 0 and h == 0:
                            label = "أعلى جودة متاحة"

                        size_mb = await fetch_content_length_mb(v_url, BROWSER_HEADERS)
                        token = uuid.uuid4().hex
                        CACHE[token] = {
                            "direct_url": v_url,
                            "headers": BROWSER_HEADERS,
                            "filename": f"{safe_base}.mp4",
                            "media_type": "video",
                            "created_at": time.time(),
                        }
                        formats_out.append({
                            "token": token,
                            "label": label,
                            "height": h,
                            "size_mb": size_mb,
                            "is_estimated": False,
                            "direct_url": v_url,
                            "media_type": "video",
                        })

                    if formats_out:
                        first = formats_out[0]
                        return {
                            "token": first["token"],
                            "title": title,
                            "platform": "twitter",
                            "media_type": "video",
                            "filename": f"{safe_base}.mp4",
                            "direct_url": first["direct_url"],
                            "formats": formats_out,
                        }

                if photos:
                    formats_out = []
                    for idx, ph in enumerate(photos):
                        p_url = ph.get("url")
                        if not p_url:
                            continue
                        size_mb = await fetch_content_length_mb(p_url, BROWSER_HEADERS)
                        token = uuid.uuid4().hex
                        CACHE[token] = {
                            "direct_url": p_url,
                            "headers": BROWSER_HEADERS,
                            "filename": f"{safe_base}_{idx + 1}.jpg",
                            "media_type": "image",
                            "created_at": time.time(),
                        }
                        formats_out.append({
                            "token": token,
                            "label": f"صورة {idx + 1} (جودة أصلية)" if len(photos) > 1 else "صورة بجودة أصلية",
                            "height": ph.get("height") or 0,
                            "size_mb": size_mb,
                            "is_estimated": False,
                            "direct_url": p_url,
                            "media_type": "image",
                        })
                    if formats_out:
                        first = formats_out[0]
                        return {
                            "token": first["token"],
                            "title": title,
                            "platform": "twitter",
                            "media_type": "image",
                            "filename": f"{safe_base}.jpg",
                            "direct_url": first["direct_url"],
                            "formats": formats_out,
                        }
        except Exception:
            pass

        # محاولة 2: VxTwitter
        try:
            r = await client.get(
                f"https://api.vxtwitter.com/{user}/status/{status_id}",
                headers=BROWSER_HEADERS,
            )
            if r.status_code == 200:
                data = r.json()
                title = (data.get("text") or f"X Post {status_id}").strip()
                safe_base = sanitize_filename(title)
                media_ext = data.get("media_extended") or []
                formats_out = []
                for idx, m_item in enumerate(media_ext):
                    m_url = m_item.get("url")
                    m_type = "image" if m_item.get("type") == "image" else "video"
                    ext = "jpg" if m_type == "image" else "mp4"
                    if not m_url:
                        continue
                    size_mb = await fetch_content_length_mb(m_url, BROWSER_HEADERS)
                    token = uuid.uuid4().hex
                    CACHE[token] = {
                        "direct_url": m_url,
                        "headers": BROWSER_HEADERS,
                        "filename": f"{safe_base}_{idx + 1}.{ext}",
                        "media_type": m_type,
                        "created_at": time.time(),
                    }
                    formats_out.append({
                        "token": token,
                        "label": "صورة بجودة أصلية" if m_type == "image" else f"فيديو {idx + 1}",
                        "height": 0,
                        "size_mb": size_mb,
                        "is_estimated": False,
                        "direct_url": m_url,
                        "media_type": m_type,
                    })
                if formats_out:
                    first = formats_out[0]
                    return {
                        "token": first["token"],
                        "title": title,
                        "platform": "twitter",
                        "media_type": first["media_type"],
                        "filename": f"{safe_base}.mp4",
                        "direct_url": first["direct_url"],
                        "formats": formats_out,
                    }
        except Exception:
            pass

    return None


async def extract_snapchat_or_image_fallback(url: str, platform: str) -> Optional[Dict[str, Any]]:
    """استخراج احتياطي لسناب شات أو منشورات الصور (مثل صور إنستقرام وفيسبوك)"""
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
            r = await client.get(url, headers=BROWSER_HEADERS)
            if r.status_code >= 400:
                return None
            html = r.text

            title_match = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
            title = title_match.group(1) if title_match else f"{platform} Media"
            safe_base = sanitize_filename(title)

            # البحث عن فيديو أولاً (خاصة لسناب شات)
            vid_urls = re.findall(r'https://[^\s"\'<>]+?\.mp4[^\s"\'<>]*', html)
            og_vid = re.search(r'<meta[^>]+property=["\']og:video(?::url)?["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
            chosen_vid = og_vid.group(1) if og_vid else (vid_urls[0] if vid_urls else None)

            if chosen_vid:
                chosen_vid = chosen_vid.replace("&amp;", "&").replace("\\u002F", "/")
                size_mb = await fetch_content_length_mb(chosen_vid, BROWSER_HEADERS)
                token = uuid.uuid4().hex
                CACHE[token] = {
                    "direct_url": chosen_vid,
                    "headers": BROWSER_HEADERS,
                    "filename": f"{safe_base}.mp4",
                    "media_type": "video",
                    "created_at": time.time(),
                }
                return {
                    "token": token,
                    "title": title,
                    "platform": platform,
                    "media_type": "video",
                    "filename": f"{safe_base}.mp4",
                    "direct_url": chosen_vid,
                    "formats": [{
                        "token": token,
                        "label": "أفضل جودة متاحة",
                        "height": 0,
                        "size_mb": size_mb,
                        "is_estimated": False,
                        "direct_url": chosen_vid,
                        "media_type": "video",
                    }],
                }

            # البحث عن صورة (og:image)
            og_img = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
            if og_img:
                img_url = og_img.group(1).replace("&amp;", "&")
                if not any(bad in img_url.lower() for bad in ["favicon", "logo", "static.cdninstagram.com/rsrc"]):
                    size_mb = await fetch_content_length_mb(img_url, BROWSER_HEADERS)
                    token = uuid.uuid4().hex
                    CACHE[token] = {
                        "direct_url": img_url,
                        "headers": BROWSER_HEADERS,
                        "filename": f"{safe_base}.jpg",
                        "media_type": "image",
                        "created_at": time.time(),
                    }
                    return {
                        "token": token,
                        "title": title,
                        "platform": platform,
                        "media_type": "image",
                        "filename": f"{safe_base}.jpg",
                        "direct_url": img_url,
                        "formats": [{
                            "token": token,
                            "label": "صورة بجودة أصلية",
                            "height": 0,
                            "size_mb": size_mb,
                            "is_estimated": False,
                            "direct_url": img_url,
                            "media_type": "image",
                        }],
                    }
    except Exception:
        pass
    return None


async def collect_quality_formats(info: Dict[str, Any], safe_name: str) -> List[Dict[str, Any]]:
    formats = info.get("formats") or []
    duration = info.get("duration")
    default_headers = info.get("http_headers") or BROWSER_HEADERS

    candidates = [
        f
        for f in formats
        if f.get("url")
        and f.get("ext") == "mp4"
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
        and f.get("protocol") in (None, "http", "https")
    ]

    if not candidates:
        candidates = [
            f
            for f in formats
            if f.get("url")
            and f.get("ext") == "mp4"
            and f.get("vcodec") not in (None, "none")
            and f.get("protocol") in (None, "http", "https")
        ]

    if not candidates:
        candidates = [
            f
            for f in formats
            if f.get("url")
            and f.get("vcodec") not in (None, "none")
            and f.get("acodec") not in (None, "none")
            and f.get("protocol") in (None, "http", "https")
        ]

    by_height: Dict[int, Dict[str, Any]] = {}
    for f in candidates:
        h = f.get("height") or 0
        existing = by_height.get(h)
        if not existing or (f.get("tbr") or 0) > (existing.get("tbr") or 0):
            by_height[h] = f

    sorted_formats = sorted(by_height.values(), key=lambda f: f.get("height") or 0, reverse=True)

    if not sorted_formats and info.get("url"):
        sorted_formats = [
            {
                "url": info["url"],
                "height": info.get("height") or 0,
                "http_headers": default_headers,
                "filesize": info.get("filesize") or info.get("filesize_approx"),
                "tbr": info.get("tbr"),
            }
        ]

    if not sorted_formats:
        raise ValueError("لم يتم العثور على رابط فيديو مباشر لهذا المنشور.")

    result: List[Dict[str, Any]] = []
    for f in sorted_formats[:6]:
        h = f.get("height") or 0
        if h >= 1080:
            label = f"{h}p (جودة عالية HD)"
        elif h >= 720:
            label = f"{h}p (HD)"
        elif h > 0:
            label = f"{h}p"
        else:
            label = "أفضل جودة متاحة"

        headers = f.get("http_headers") or default_headers
        size_info = estimate_size_mb(f, duration)
        if size_info["size_mb"] is None:
            exact_mb = await fetch_content_length_mb(f["url"], headers)
            if exact_mb is not None:
                size_info = {"size_mb": exact_mb, "is_estimated": False}

        token = uuid.uuid4().hex
        CACHE[token] = {
            "direct_url": f["url"],
            "headers": headers,
            "filename": safe_name,
            "media_type": "video",
            "created_at": time.time(),
        }

        result.append(
            {
                "token": token,
                "label": label,
                "height": h,
                "size_mb": size_info["size_mb"],
                "is_estimated": size_info["is_estimated"],
                "direct_url": f["url"],
                "media_type": "video",
            }
        )

    return result


@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "service": "VideoVault Extractor v3"}


@app.post("/extract")
async def extract_video(req: ExtractRequest):
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="الرابط غير صالح، تأكد من نسخه بشكل كامل.")

    cleanup_cache()
    platform = detect_platform(url)

    # لتويتر/X: استخدام FxTwitter/VxTwitter أولاً لأنه أسرع ولا يتعرض لحظر 403
    if platform == "twitter":
        tw_res = await extract_twitter_fx(url)
        if tw_res:
            return tw_res

    ydl_opts = {
        "format": "best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "http_headers": BROWSER_HEADERS,
    }

    yt_err = None
    info = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
    except Exception as e:
        yt_err = str(e)

    if info:
        title = info.get("title") or "Video"
        safe_name = sanitize_filename(title) + ".mp4"
        try:
            quality_list = await collect_quality_formats(info, safe_name)
            first = quality_list[0]
            return {
                "token": first["token"],
                "title": title,
                "platform": platform,
                "media_type": "video",
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
                "filesize": first["size_mb"],
                "filename": safe_name,
                "direct_url": first["direct_url"],
                "formats": quality_list,
            }
        except ValueError:
            pass

    # بديل ذكي لسناب شات ومنشورات الصور (إنستقرام / فيسبوك)
    fallback = await extract_snapchat_or_image_fallback(url, platform)
    if fallback:
        return fallback

    detail_msg = "تعذر استخراج الوسائط. تأكد أن المنشور عام وليس خاصاً."
    if yt_err:
        detail_msg += f" ({yt_err[:100]})"
    raise HTTPException(status_code=400, detail=detail_msg)


@app.get("/file/{token}")
async def download_file(token: str):
    item = CACHE.get(token)
    if not item:
        raise HTTPException(status_code=404, detail="انتهت صلاحية رابط التحميل، أعد المحاولة.")

    direct_url = item["direct_url"]
    headers = dict(item.get("headers") or {})
    filename = item.get("filename") or "video.mp4"
    media_type = "image/jpeg" if item.get("media_type") == "image" else "video/mp4"

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60.0, read=120.0))

    async def iter_stream():
        try:
            async with client.stream("GET", direct_url, headers=headers) as resp:
                if resp.status_code >= 400:
                    raise HTTPException(status_code=502, detail="فشل جلب الملف من المصدر.")
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    yield chunk
        finally:
            await client.aclose()

    resp_headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store",
    }

    try:
        head_resp = await client.head(direct_url, headers=headers)
        cl = head_resp.headers.get("content-length")
        if cl and cl.isdigit():
            resp_headers["Content-Length"] = cl
    except Exception:
        pass

    return StreamingResponse(
        iter_stream(),
        media_type=media_type,
        headers=resp_headers,
    )
