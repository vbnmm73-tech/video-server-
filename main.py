import re
import time
import uuid
from typing import Dict, Any
from urllib.parse import quote

import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="VideoVault Extractor API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ذاكرة مؤقتة لحفظ روابط التحميل المستخرجة لمدة 30 دقيقة
CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 1800


class ExtractRequest(BaseModel):
    url: str


def cleanup_cache() -> None:
    now = time.time()
    expired = [k for k, v in CACHE.items() if now - v["created_at"] > CACHE_TTL_SECONDS]
    for k in expired:
        CACHE.pop(k, None)
    if len(CACHE) > 200:
        oldest = sorted(CACHE.items(), key=lambda x: x[1]["created_at"])[:50]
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
    return "other"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n]+', "", name).strip()
    if not cleaned:
        cleaned = "video"
    return cleaned[:60]


def pick_best_mp4_format(info: Dict[str, Any]) -> Dict[str, Any]:
    formats = info.get("formats") or []
    # نبحث أولاً عن صيغة mp4 تحتوي على فيديو وصوت معاً
    combined_mp4 = [
        f
        for f in formats
        if f.get("url")
        and f.get("ext") == "mp4"
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
    ]
    if combined_mp4:
        combined_mp4.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        return combined_mp4[0]

    # بديل: أي صيغة تحتوي على فيديو وصوت معاً
    combined_any = [
        f
        for f in formats
        if f.get("url")
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
    ]
    if combined_any:
        combined_any.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        return combined_any[0]

    # بديل أخير: الرابط المباشر الأعلى في info
    if info.get("url"):
        return {
            "url": info["url"],
            "http_headers": info.get("http_headers") or {},
            "filesize": info.get("filesize") or info.get("filesize_approx"),
            "ext": info.get("ext") or "mp4",
        }

    raise ValueError("لم يتم العثور على رابط فيديو مباشر")


@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "service": "VideoVault Extractor"}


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

    try:
        chosen = pick_best_mp4_format(info)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    token = uuid.uuid4().hex
    title = info.get("title") or "Video"
    safe_name = sanitize_filename(title) + ".mp4"
    headers = chosen.get("http_headers") or info.get("http_headers") or {}

    CACHE[token] = {
        "direct_url": chosen["url"],
        "headers": headers,
        "filename": safe_name,
        "created_at": time.time(),
    }

    return {
        "token": token,
        "title": title,
        "platform": detect_platform(url),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "filesize": chosen.get("filesize") or chosen.get("filesize_approx"),
        "filename": safe_name,
        "direct_url": chosen["url"],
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

    # قراءة الترويسة أولاً لمعرفة الحجم إن وجد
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
