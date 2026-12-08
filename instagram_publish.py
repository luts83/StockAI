"""인스타그램 카드 캐러셀 게시.

토큰은 환경변수에서만 읽고, 로그와 이미지 주소에는 넣지 않는다.
이미지는 JPEG, 비율은 4:5(1080×1350)로 맞춘다.
"""
import io
import os
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

GRAPH = "https://graph.facebook.com/v27.0"
_JPEG_W = 1080
_JPEG_H = 1350
_BG = (0x0A, 0x0E, 0x14)
_MEDIA: dict[str, dict] = {}
_BATCH_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")
_NAME_RE = re.compile(r"^[0-9]+\.jpg$")

_SIGNAL_LABEL = {
    "BUY": "매수 검토",
    "SELL": "매수 자제",
    "AVOID": "매수 자제",
    "WATCH_UP": "상승 관망",
    "WATCH_DOWN": "하락 관망",
    "WATCH_FLAT": "관망",
    "WATCH": "관망",
}


def parse_tickers(raw: str) -> list[str]:
    seen = []
    for part in (raw or "").replace(";", ",").split(","):
        ticker = part.strip().upper()
        if ticker and ticker not in seen:
            seen.append(ticker)
    return seen


def seoul_today() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")


def build_caption(ticker: str, signal: str, conclusion: str) -> str:
    label = _SIGNAL_LABEL.get((signal or "").upper(), "관망")
    lines = [f"{ticker} · {label}"]
    text = (conclusion or "").strip()
    if text:
        lines.append(text[:300])
    lines.append("")
    lines.append("AI가 정리한 분석 카드입니다. 투자 권유가 아닙니다.")
    tag = re.sub(r"[^A-Za-z0-9가-힣]", "", ticker)
    if tag:
        lines.append(f"#주식 #{tag}")
    return "\n".join(lines)[:2200]


def png_to_jpeg(png: bytes) -> bytes:
    from PIL import Image

    image = Image.open(io.BytesIO(png)).convert("RGB")
    if image.height * 4 > image.width * 5:
        scale = _JPEG_H / image.height
        width = max(1, int(image.width * scale))
        image = image.resize((width, _JPEG_H), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", (_JPEG_W, _JPEG_H), _BG)
        canvas.paste(image, ((_JPEG_W - width) // 2, 0))
        image = canvas
    elif image.size != (_JPEG_W, _JPEG_H):
        image = image.resize((_JPEG_W, _JPEG_H), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()


def public_base() -> str:
    return os.getenv(
        "PUBLIC_BASE_URL",
        "https://web-production-3b251.up.railway.app",
    ).rstrip("/")


def remember_jpegs(cards: list) -> tuple[list[str], str]:
    """PNG 카드를 공개 JPEG 주소로 바꾼다. 주소에 액세스 토큰은 없다."""
    batch = secrets.token_urlsafe(18)
    now = time.time()
    urls = []
    base = public_base()
    for index, (_filename, png) in enumerate(cards, start=1):
        name = f"{index}.jpg"
        _MEDIA[f"{batch}/{name}"] = {
            "data": png_to_jpeg(png),
            "exp": now + 20 * 60,
        }
        urls.append(f"{base}/ig-media/{batch}/{name}")
    return urls, batch


def get_jpeg(batch: str, name: str) -> bytes | None:
    if not _BATCH_RE.match(batch or "") or not _NAME_RE.match(name or ""):
        return None
    item = _MEDIA.get(f"{batch}/{name}")
    if not item or item["exp"] < time.time():
        _MEDIA.pop(f"{batch}/{name}", None)
        return None
    return item["data"]


def forget_batch(batch: str):
    prefix = f"{batch}/"
    for key in [k for k in _MEDIA if k.startswith(prefix)]:
        _MEDIA.pop(key, None)


def _graph_error(body: dict) -> str:
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return "instagram api error"
    message = str(err.get("message") or "instagram api error")
    message = re.sub(r"access_token=[^&\s]+", "access_token=redacted", message)
    return f"{err.get('code')} {message}"[:400]


async def _wait_ready(client: httpx.AsyncClient, creation_id: str, token: str):
    for _ in range(30):
        response = await client.get(
            f"{GRAPH}/{creation_id}",
            params={"fields": "status_code", "access_token": token},
        )
        body = response.json()
        if response.status_code >= 400 or "error" in body:
            raise RuntimeError(_graph_error(body))
        status = body.get("status_code") or ""
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"media container {status}")
        await _asleep()
    raise RuntimeError("media container timeout")


async def _asleep():
    import asyncio
    await asyncio.sleep(2)


async def publish_carousel(ig_user_id: str, token: str, image_urls: list[str], caption: str) -> str:
    if len(image_urls) < 2:
        raise RuntimeError("carousel needs at least 2 images")
    async with httpx.AsyncClient(timeout=60) as client:
        child_ids = []
        for url in image_urls:
            response = await client.post(
                f"{GRAPH}/{ig_user_id}/media",
                data={
                    "image_url": url,
                    "is_carousel_item": "true",
                    "access_token": token,
                },
            )
            body = response.json()
            if response.status_code >= 400 or "error" in body or not body.get("id"):
                raise RuntimeError(_graph_error(body))
            child_ids.append(body["id"])
        for child_id in child_ids:
            await _wait_ready(client, child_id, token)
        response = await client.post(
            f"{GRAPH}/{ig_user_id}/media",
            data={
                "media_type": "CAROUSEL",
                "children": ",".join(child_ids),
                "caption": caption,
                "access_token": token,
            },
        )
        body = response.json()
        if response.status_code >= 400 or "error" in body or not body.get("id"):
            raise RuntimeError(_graph_error(body))
        carousel_id = body["id"]
        await _wait_ready(client, carousel_id, token)
        response = await client.post(
            f"{GRAPH}/{ig_user_id}/media_publish",
            data={"creation_id": carousel_id, "access_token": token},
        )
        body = response.json()
        if response.status_code >= 400 or "error" in body or not body.get("id"):
            raise RuntimeError(_graph_error(body))
        return str(body["id"])


def already_posted(ticker: str, day: str) -> bool:
    from database import get_db
    return get_db()["instagram_posts"].find_one({"_id": f"{ticker}_{day}"}) is not None


def mark_posted(ticker: str, day: str, media_id: str):
    from database import get_db
    get_db()["instagram_posts"].update_one(
        {"_id": f"{ticker}_{day}"},
        {"$setOnInsert": {
            "ticker": ticker,
            "day": day,
            "media_id": media_id,
            "created_at": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
        }},
        upsert=True,
    )
