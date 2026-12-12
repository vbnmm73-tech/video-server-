import re
import time
import uuid
from typing import Dict, Any, List
from urllib.parse import quote

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="VideoVault Extractor API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 1800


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
    return "other"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', "", name).strip()
    if not cleaned:
        cleaned = "video"
    return cleaned[:60]


def estimate_size_mb(fmt: Dict[str, Any], duration: Any) -> Dict[str, Any]:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size and isinstance(size, (int, float)) and size > 0:
        return {"size_mb": round(size / (1024 * 1024), 2), "is_estimated": False}

    tbr = fmt.get("tbr")
    if tbr and duration and isinstance(tbr, (int, float)) and isinstance(duration, (int, float)):
        # tbr بالكيلوبت/ثانية -> ميجابايت
        est_mb = (tbr * 1000 / 8) * duration / (1024 * 1024)
        if est_mb > 0.05:
            return {"size_mb": round(est_mb, 2), "is_estimated": True}

    return {"size_mb": None, "is_estimated": True}


def collect_quality_formats(info: Dict[str, Any], safe_name: str) -> List[Dict[str, Any]]:
    formats = info.get("formats") or []
    duration = info.get("duration")
    default_headers = info.get("http_headers") or {}

    # 1. صيغ MP4 مباشرة تحتوي فيديو وصوت
    candidates = [
        f
        for f in formats
        if f.get("url")
        and f.get("ext") == "mp4"
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
        and f.get("protocol") in (None, "http", "https")
    ]

    # 2. لبعض المنصات مثل تويتر/X: قد يكون الصوت مدمجاً لكن acodec غير مذكور
    if not candidates:
        candidates = [
            f
            for f in formats
            if f.get("url")
            and f.get("ext") == "mp4"
            and f.get("vcodec") not in (None, "none")
            and f.get("protocol") in (None, "http", "https")
        ]

    # 3. أي صيغة أخرى تحتوي فيديو وصوت
    if not candidates:
        candidates = [
            f
            for f in formats
            if f.get("url")
            and f.get("vcodec") not in (None, "none")
            and f.get("acodec") not in (None, "none")
            and f.get("protocol") in (None, "http", "https")
        ]

    # تجميع حسب الدقة (height) واختيار أعلى جودة لكل دقة
    by_height: Dict[int, Dict[str, Any]] = {}
    for f in candidates:
        h = f.get("height") or 0
        existing = by_height.get(h)
        if not existing or (f.get("tbr") or 0) > (existing.get("tbr") or 0):
            by_height[h] = f

    sorted_formats = sorted(by_height.values(), key=lambda f: f.get("height") or 0, reverse=True)

    # احتياط أخير إذا لم نجد في formats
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

        size_info = estimate_size_mb(f, duration)
        token = uuid.uuid4().hex
        headers = f.get("http_headers") or default_headers

        CACHE[token] = {
            "direct_url": f["url"],
            "headers": headers,
            "filename": safe_name,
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
            }
        )

    return result


@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "service": "VideoVault Extractor v2"}


@app.post("/extract")
async def extract_video(req: ExtractRequest):
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="الرابط غير صالح، تأكد من نسخه بشكل كامل.")

    cleanup_cache()

    ydl_opts = {
        "format": "best[ext=mp4]/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"تعذر استخراج الفيديو. تأكد أن المنشور عام وليس خاصاً. ({str(e)[:120]})",
        )

    title = info.get("title") or "Video"
    safe_name = sanitize_filename(title) + ".mp4"

    try:
        quality_list = collect_quality_formats(info, safe_name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    first = quality_list[0]
    return {
        "token": first["token"],
        "title": title,
        "platform": detect_platform(url),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "filesize": first["size_mb"],
        "filename": safe_name,
        "direct_url": first["direct_url"],
        "formats": quality_list,
    }


@app.get("/file/{token}")
async def download_file(token: str):
    item = CACHE.get(token)
    if not item:
        raise HTTPException(status_code=404, detail="انتهت صلاحية رابط التحميل، أعد المحاولة.")

    direct_url = item["direct_url"]
    headers = dict(item.get("headers") or {})
    filename = item.get("filename") or "video.mp4"

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60.0, read=120.0))

    async def iter_stream():
        try:
            async with client.stream("GET", direct_url, headers=headers) as resp:
                if resp.status_code >= 400:
                    raise HTTPException(status_code=502, detail="فشل جلب الفيديو من المصدر.")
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
        media_type="video/mp4",
        headers=resp_headers,
    )
