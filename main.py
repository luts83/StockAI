from fastapi import FastAPI, HTTPException, Request, Cookie, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, RedirectResponse, JSONResponse, Response
from pydantic import BaseModel
from typing import Optional
import anthropic
import asyncio
import io
import threading
import json as _json
import math
import os
import re as _re
import zipfile
import uvicorn
from dotenv import load_dotenv

load_dotenv()  # .env 먼저 로드 후 환경변수 읽기
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "")

from analyzer import (
    get_stock_data, calculate_indicators,
    get_valuation_data, get_extended_price, get_chat_live_snapshot,
)
from earnings import get_earnings_for_report, get_earnings_display_bundle
from chart import generate_chart
from news import fetch_news
from ai import analyze_with_claude
from claude_models import HAIKU_REQUEST, SONNET_REQUEST, message_text
from database import (
    save_analysis, get_analysis, get_history,
    get_all_history, get_history_count, append_chat, delete_analysis,
    upsert_user,
    save_market_brief, get_latest_market_brief, get_market_briefs,
    get_market_brief_by_id, get_recent_market_briefs, delete_market_brief, migrate_brief_types,
    refresh_fact_audit,
    get_today_analysis, update_analysis_news,
    get_today_public_analysis, save_public_analysis,
    ensure_indexes,
    get_user_analyses,
    upsert_signal_outcome, list_signal_outcomes, list_analyses_for_backfill,
    save_baseline_report, get_latest_baseline_report,
    upsert_signal_features, get_signal_features, list_signal_features,
    save_engine_training_run, get_latest_engine_training_run,
    get_previous_analysis, get_feedback_by_next_id,
    aggregate_transition_stats, list_ticker_feedback,
)
from signal_eval import (
    outcome_from_analysis_doc, summarize_baseline, ENGINE_VERSION,
)
from signal_features import (
    extract_features_from_df, FEATURES_VERSION,
)
from signal_engine import (
    decide_signal,
    resolve_display_signal,
    ENGINE_VERSION as SIGNAL_ENGINE_VERSION,
)
from job_memory import release_job_memory
from market_brief import (
    generate_market_brief,
    resolve_manual_brief_as_of,
    resolve_brief_target_date,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from auth import (
    get_redirect_uri, get_google_auth_url,
    exchange_code_for_token, get_google_userinfo,
    create_jwt, decode_jwt
)

app = FastAPI(title="Stock Analyzer API")
scheduler = AsyncIOScheduler()  # 모듈 레벨 전역 — health 엔드포인트에서도 접근 가능
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:5500",
        "http://localhost:5500",
        "http://127.0.0.1:8000",
        "https://luts83.github.io",
        "https://web-production-3b251.up.railway.app",
    ],
    # Live Server 등 로컬 임의 포트 → API CORS 차단으로 Failed to fetch 되는 경우 방지
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)
claude = anthropic.Anthropic()

# 스트리밍 keep-alive (프록시 타임아웃 방지 — 클라이언트에서 제거)
_STREAM_KEEPALIVE = "\u200b"
_STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}

# 추가질문·비교 분석 출력 한도
CHAT_MAX_TOKENS = 4096
COMPARE_MAX_TOKENS = 16384
COMPARE_ANALYSIS_CHARS = 8000

# ── 모델 ──────────────────────────────────────────────
class AnalyzeRequest(BaseModel):
    ticker: str
    period: Optional[str] = "6mo"
    interval: Optional[str] = "1d"
    force: Optional[bool] = False


# ── 분석 캐시 신선도 (장중 가격·시간 반영) ──────────────
CACHE_INTRADAY_TTL_MIN = 45     # 정규장 중 최대 수명
CACHE_PRICE_MOVE_PCT = 0.015    # 1.5% 이상 변동 시 재분석
CACHE_PREPOST_TTL_MIN = 90      # 프리/애프터 TTL


def _parse_created_at(raw):
    from datetime import datetime as _dt
    if not raw:
        return None
    try:
        if isinstance(raw, _dt):
            return raw.replace(tzinfo=None)
        return _dt.fromisoformat(str(raw).replace("Z", "")[:26])
    except Exception:
        return None


def _is_regular_session(ticker: str) -> bool:
    try:
        import pytz
        from datetime import datetime as _dt, timezone as _tz
    except ImportError:
        return False
    now = _dt.now(_tz.utc)
    t = (ticker or "").upper()
    if t.endswith(".KS") or t.endswith(".KQ"):
        local = now.astimezone(pytz.timezone("Asia/Seoul"))
        if local.weekday() >= 5:
            return False
        mins = local.hour * 60 + local.minute
        return 9 * 60 <= mins < 15 * 60 + 30
    local = now.astimezone(pytz.timezone("America/New_York"))
    if local.weekday() >= 5:
        return False
    mins = local.hour * 60 + local.minute
    return 9 * 60 + 30 <= mins < 16 * 60


def _is_extended_session(ticker: str) -> bool:
    try:
        import pytz
        from datetime import datetime as _dt, timezone as _tz
    except ImportError:
        return False
    t = (ticker or "").upper()
    if t.endswith(".KS") or t.endswith(".KQ"):
        return False
    local = _dt.now(_tz.utc).astimezone(pytz.timezone("America/New_York"))
    if local.weekday() >= 5:
        return False
    mins = local.hour * 60 + local.minute
    return (4 * 60 <= mins < 9 * 60 + 30) or (16 * 60 <= mins < 20 * 60)


def cache_is_fresh(doc: dict, ticker: str, live_price: Optional[float] = None):
    """당일 캐시 재사용 가능 여부 → (ok, reason)."""
    from datetime import datetime as _dt
    created = _parse_created_at(doc.get("created_at"))
    if not created:
        return False, "no_created_at"

    age_min = max(0.0, (_dt.utcnow() - created).total_seconds() / 60.0)

    try:
        cached_px = float(doc["current_price"]) if doc.get("current_price") is not None else None
    except (TypeError, ValueError):
        cached_px = None
    try:
        live_price = float(live_price) if live_price is not None else None
    except (TypeError, ValueError):
        live_price = None

    move_pct = None
    if cached_px and live_price and cached_px > 0:
        move_pct = abs(live_price - cached_px) / cached_px

    if _is_regular_session(ticker):
        if age_min > CACHE_INTRADAY_TTL_MIN:
            return False, f"intraday_ttl:{age_min:.0f}m"
        if move_pct is not None and move_pct >= CACHE_PRICE_MOVE_PCT:
            return False, f"price_move:{move_pct * 100:.2f}%"
        return True, f"intraday_ok:{age_min:.0f}m"

    if _is_extended_session(ticker):
        if age_min > CACHE_PREPOST_TTL_MIN:
            return False, f"extended_ttl:{age_min:.0f}m"
        if move_pct is not None and move_pct >= CACHE_PRICE_MOVE_PCT:
            return False, f"price_move:{move_pct * 100:.2f}%"
        return True, f"extended_ok:{age_min:.0f}m"

    return True, f"after_hours_ok:{age_min:.0f}m"


async def _live_price_for_cache(ticker: str) -> Optional[float]:
    """캐시 무효화용 라이브 호가 — 장외가 있으면 그 값(큰 갭 감지)."""
    try:
        ext = await asyncio.to_thread(get_extended_price, ticker)
        px = ext.get("extended_price") or ext.get("regular_price") or ext.get("session_close")
        if px is None and ext.get("last_price") is not None:
            px = ext["last_price"]
        return float(px) if px is not None else None
    except Exception as e:
        print(f"[cache] live price fail {ticker}: {e}")
        return None


def _session_price_from_doc(doc: dict | None) -> float | None:
    """리포트 분석 기준가 = 정규장 종가."""
    if not doc:
        return None
    for key in ("regular_price", "session_close", "current_price"):
        try:
            v = doc.get(key)
            if v is not None:
                return float(v)
        except (TypeError, ValueError):
            continue
    return None


async def _price_fields_for_response(doc: dict, ticker: str) -> dict:
    """캐시/저장 응답용 — 종가 기준 + 최신 장외 갭 갱신."""
    session_px = _session_price_from_doc(doc)
    try:
        live = await asyncio.to_thread(get_extended_price, ticker, session_px)
    except Exception:
        live = {}
    reg = live.get("regular_price") or session_px
    ext = live.get("extended_price")
    if ext is None:
        ext = doc.get("extended_price")
    gap = live.get("gap_pct")
    has_gap = live.get("has_gap")
    if gap is None and reg and ext and float(reg) > 0:
        try:
            gap = round((float(ext) - float(reg)) / float(reg) * 100, 2)
            has_gap = abs(gap) >= 1.0
        except (TypeError, ValueError):
            pass
    return {
        "current_price": reg,
        "regular_price": reg,
        "extended_price": ext,
        "has_gap": bool(has_gap),
        "gap_pct": gap,
        "price_basis": "session_close",
    }


class NewsSummaryRequest(BaseModel):
    title: str
    summary: str
    url: str
    source: str
    ticker: str

class ChatRequest(BaseModel):
    doc_id: str
    question: str
    section: Optional[str] = "전체"

class CompareRequest(BaseModel):
    doc_id_a: str
    doc_id_b: str

# ── 유틸 ──────────────────────────────────────────────
def safe(val, decimals=2):
    try:
        f = round(float(val), decimals)
        return None if math.isnan(f) or math.isinf(f) else f
    except:
        return None

def extract_signal(analysis: str) -> str:
    """LLM 제안 SIGNAL 파싱. 최종 권한은 signal_engine에 있다."""
    m = _re.search(
        r"\*{0,2}SIGNAL:\*{0,2}\s*(BUY|SELL|AVOID|WATCH_UP|WATCH_FLAT|WATCH_DOWN|WATCH_RISK|WATCH)",
        analysis,
        _re.I,
    )
    if not m:
        return "WATCH_FLAT"
    from signal_engine import normalize_signal
    return normalize_signal(m.group(1))


def clean_analysis(analysis: str) -> str:
    """SIGNAL 라인 제거 + 잔여 ** 정리.

    CONFIDENCE / WATCH_* 메타 라인은 프론트에서 배지/편향 표시용으로 파싱한 뒤
    화면 본문에서 제거하므로 여기서는 보존한다.
    """
    text = _re.sub(
        r"\*{0,2}SIGNAL:\*{0,2}\s*(BUY|SELL|AVOID|WATCH_UP|WATCH_FLAT|WATCH_DOWN|WATCH_RISK|WATCH)[^\n]*\n?",
        "",
        analysis,
        flags=_re.I,
    )
    # 짝이 맞지 않는 홀로 남은 ** 제거 (단어 경계 밖에 있는 것만)
    text = _re.sub(r"\*{2,}(?!\w)", "", text)   # 뒤에 단어 없는 **
    text = _re.sub(r"(?<!\w)\*{2,}", "", text)   # 앞에 단어 없는 **
    text = _re.sub(r"\*(?!\w)(?<!\w\*)", "", text)  # 홀로 남은 *
    text = _re.sub(r"\n{3,}", "\n\n", text)      # 빈 줄 3개 이상 → 2개로
    return text.strip()


# ── 분석 백그라운드 작업 저장소 ──────────────────────────
import uuid as _uuid

_jobs: dict = {}

class AnalyzeJob:
    def __init__(self):
        self.status = "pending"   # pending / running / done / error
        self.result = None
        self.error  = None


class BriefJob:
    def __init__(self):
        self.status = "pending"
        self.result = None
        self.error = None


_brief_jobs: dict = {}

def get_current_user(
    token: Optional[str] = None,
    authorization: Optional[str] = None,
) -> Optional[dict]:
    """Authorization 헤더(Bearer) 또는 쿠키 토큰으로 현재 유저 반환"""
    if authorization and authorization.startswith("Bearer "):
        token = authorization[len("Bearer "):]
    if not token:
        return None
    return decode_jwt(token)

# ── 인증 엔드포인트 ────────────────────────────────────

@app.get("/auth/login")
async def login(request: Request):
    """Google 로그인 시작"""
    redirect_uri = get_redirect_uri(str(request.base_url))
    auth_url = get_google_auth_url(redirect_uri)
    return RedirectResponse(auth_url)

@app.get("/auth/callback")
async def auth_callback(request: Request, code: str):
    """Google OAuth 콜백 — JWT 발급 후 프론트로 리다이렉트"""
    redirect_uri = get_redirect_uri(str(request.base_url))

    token_data = await exchange_code_for_token(code, redirect_uri)
    access_token = token_data.get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="Google 인증 실패")

    userinfo = await get_google_userinfo(access_token)
    user_id  = userinfo.get("id", "")
    email    = userinfo.get("email", "")
    name     = userinfo.get("name", "")
    picture  = userinfo.get("picture", "")

    # DB에 유저 저장
    upsert_user(user_id, email, name, picture)

    # JWT 발급
    jwt_token = create_jwt(user_id, email, name, picture)

    # 프론트로 리다이렉트 — URL 파라미터로 토큰 전달 (크로스 도메인 쿠키 문제 우회)
    is_local = "localhost" in str(request.base_url) or "127.0.0.1" in str(request.base_url)
    frontend_base = "http://127.0.0.1:5500/index.html" if is_local else "https://luts83.github.io/StockAI/"
    frontend_url = f"{frontend_base}?token={jwt_token}"
    return RedirectResponse(url=frontend_url)

@app.get("/auth/me")
async def get_me(
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),   # 로컬 하위 호환
):
    """현재 로그인 유저 정보"""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        return {"user": None}
    email = user.get("email", "")
    return {"user": {
        "id":       user.get("sub"),
        "email":    email,
        "name":     user.get("name"),
        "picture":  user.get("picture"),
        "is_admin": bool(ADMIN_EMAIL and email.strip().lower() == ADMIN_EMAIL.strip().lower()),
    }}

@app.post("/auth/logout")
async def logout():
    return JSONResponse({"ok": True})

# ── 분석 엔드포인트 ────────────────────────────────────

@app.post("/analyze")
async def analyze(
    req: AnalyzeRequest,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    ticker  = req.ticker.upper().strip()
    user    = get_current_user(token=stockai_token, authorization=authorization)
    user_id = user.get("sub", "") if user else ""

    # 비로그인 유저 — 당일 공용 캐시 (장중 TTL·가격변동 시 무효)
    if not user_id and not req.force:
        pub = get_today_public_analysis(ticker, req.period)
        if pub:
            live_px = await _live_price_for_cache(ticker)
            ok, reason = cache_is_fresh(pub, ticker, live_px)
            if ok:
                print(f"[PUBLIC CACHE] hit: {ticker} {req.period} ({reason})")
                earnings_disp = await asyncio.to_thread(
                    get_earnings_display_bundle, ticker, pub.get("earnings_snapshot")
                )
                price_fields = await _price_fields_for_response(pub, ticker)
                return {
                    "doc_id":         "",
                    "ticker":         pub["ticker"],
                    **price_fields,
                    "change_pct":     pub.get("change_pct", 0),
                    "indicators":     pub.get("indicators", {}),
                    "valuation":      pub.get("valuation", {}),
                    "chart_image":    pub.get("chart_b64", ""),
                    "news":           pub.get("news", []),
                    "analysis":       pub["analysis"],
                    "signal":         pub.get("signal", "WATCH"),
                    "is_saved":       False,
                    "cached":         True,
                    "cache_reason":   reason,
                    "has_new_news":   False,
                    "new_news_count": 0,
                    "data_date":      pub.get("data_date", pub.get("created_at", "")[:10]),
                    "earnings":       earnings_disp,
                }
            print(f"[PUBLIC CACHE] stale: {ticker} ({reason}) → reanalyze")

    # 로그인 유저 — 당일 캐시, 장중엔 신선도 검사
    if user_id and not req.force:
        existing = get_today_analysis(ticker, req.period, user_id)
        print(f"[CACHE] ticker={ticker} period={req.period} user={user_id[:8]}... hit={existing is not None}")
        if existing:
            live_px = await _live_price_for_cache(ticker)
            ok, reason = cache_is_fresh(existing, ticker, live_px)
            if not ok:
                print(f"[CACHE] stale: {ticker} ({reason}) → reanalyze")
            else:
                fresh_news = await asyncio.to_thread(fetch_news, ticker)
                existing_urls = {n.get("url", "") for n in existing.get("news", [])}
                new_news = [n for n in fresh_news if n.get("url", "") not in existing_urls]
                if new_news:
                    updated_news = (new_news + existing.get("news", []))[:15]
                    update_analysis_news(existing["_id"], updated_news)
                    existing["news"] = updated_news
                earnings_disp = await asyncio.to_thread(
                    get_earnings_display_bundle,
                    ticker,
                    existing.get("earnings_snapshot"),
                )
                price_fields = await _price_fields_for_response(existing, ticker)
                return {
                    "doc_id":          existing["_id"],
                    "ticker":          existing["ticker"],
                    **price_fields,
                    "change_pct":      existing.get("change_pct", 0),
                    "indicators":      existing.get("indicators", {}),
                    "valuation":       existing.get("valuation", {}),
                    "chart_image":     existing.get("chart_b64", ""),
                    "news":            existing["news"],
                    "analysis":        existing["analysis"],
                    "signal":          existing.get("signal", "WATCH"),
                    "signal_engine":   existing.get("signal_engine") or {},
                    "is_saved":        True,
                    "cached":          True,
                    "cache_reason":    reason,
                    "has_new_news":    bool(new_news),
                    "new_news_count":  len(new_news),
                    "data_date":       existing.get("data_date", existing.get("created_at", "")[:10]),
                    "chat_history":    existing.get("chat_history", []),
                    "earnings":        earnings_disp,
                }

    # 신규 분석 — 백그라운드 job 생성 후 job_id 즉시 반환
    job_id = str(_uuid.uuid4())
    _jobs[job_id] = AnalyzeJob()
    asyncio.create_task(_run_analysis_job(job_id, ticker, req, user_id))
    return {"job_id": job_id, "status": "pending"}


async def _run_analysis_job(job_id: str, ticker: str,
                             req: AnalyzeRequest, user_id: str,
                             retain: bool = True):
    job = _jobs.get(job_id)
    if not job:
        return
    job.status = "running"
    t0 = asyncio.get_event_loop().time()
    try:
        # 동기 I/O·차트는 스레드로 — 이벤트 루프 막아 status 폴링이 멈추는 것 방지
        df = await asyncio.to_thread(get_stock_data, ticker, req.period, req.interval)
        if df is None or df.empty:
            raise Exception(f"티커 '{ticker}' 데이터를 찾을 수 없습니다.")

        df = await asyncio.to_thread(calculate_indicators, df)
        chart_b64 = await asyncio.to_thread(generate_chart, df, ticker)
        news_items = await asyncio.to_thread(fetch_news, ticker)
        valuation = await asyncio.to_thread(get_valuation_data, ticker)
        earnings_bundle = await asyncio.to_thread(
            lambda: get_earnings_for_report(ticker, claude, force_sync=False)
        )
        analysis_date = df.index[-1].strftime("%Y-%m-%d")

        # Engine first → LLM explains (cannot override)
        signal_meta = {}
        feat = None
        signal = "WATCH_FLAT"
        try:
            feat = await asyncio.to_thread(
                lambda: extract_features_from_df(
                    df, ticker,
                    asof=analysis_date,
                    sector=(valuation or {}).get("sector"),
                    news=news_items,
                    valuation=valuation,
                )
            )
            prev_market_state = None
            fund_view = None
            try:
                if user_id:
                    prev_for_state = get_previous_analysis(
                        ticker, req.period, user_id=user_id
                    )
                else:
                    prev_for_state = get_today_public_analysis(ticker, req.period)
                if prev_for_state:
                    peng = prev_for_state.get("signal_engine") or {}
                    prev_market_state = peng.get("market_state")
                    fund_view = peng.get("fundamental_view")
            except Exception as e:
                print(f"[signal_engine] prev state lookup 실패: {e}")
            signal_meta = decide_signal(
                feat,
                prev_market_state=prev_market_state,
                fundamental_view=fund_view,
            )
            signal = signal_meta.get("signal") or "WATCH_FLAT"
            feat["signal"] = signal
        except Exception as e:
            print(f"[signal_engine] decide 실패: {e}")
            signal_meta = {}

        # 과거 시그널 전환 교훈 → LLM 설명층에만 주입 (SIGNAL 덮어쓰기 금지)
        feedback_context = ""
        try:
            from analysis_feedback import build_feedback_context_for_ticker
            feedback_context = build_feedback_context_for_ticker(
                ticker, req.period, current_signal=signal
            )
        except Exception as e:
            print(f"[feedback] context 실패: {e}")

        # 장외 갭은 LLM에 참고로 주입하되, 분석 기준가는 일봉 종가 고정
        regular_price_val = safe(df["Close"].iloc[-1])
        extended = await asyncio.to_thread(
            get_extended_price, ticker, regular_price_val
        )
        price_session = {
            "session_close": regular_price_val,
            "regular_price": regular_price_val,
            "extended_price": extended.get("extended_price"),
            "has_gap": extended.get("has_gap", False),
            "gap_pct": extended.get("gap_pct"),
            "price_basis": "session_close",
        }

        analysis_raw = await analyze_with_claude(
            chart_b64, df, ticker, news_items, valuation,
            analysis_date=analysis_date,
            earnings_context=earnings_bundle,
            signal_engine=signal_meta or None,
            feedback_context=feedback_context,
            price_session=price_session,
        )
        llm_signal = extract_signal(analysis_raw)
        analysis = clean_analysis(analysis_raw)
        if signal_meta:
            signal_meta["llm_signal"] = llm_signal
        else:
            # 엔진 실패 시에만 LLM 시그널 fallback
            signal = llm_signal
            signal_meta = {"signal": signal, "llm_signal": llm_signal, "engine_failed": True}

        indicators = {
            "rsi":         safe(df["RSI"].iloc[-1]),
            "macd":        safe(df["MACD"].iloc[-1], 4),
            "macd_signal": safe(df["MACD_Signal"].iloc[-1], 4),
            "ma20":        safe(df["MA20"].iloc[-1]),
            "ma60":        safe(df["MA60"].iloc[-1]),
            "ma200":       safe(df["MA200"].iloc[-1]),
        }

        extended_price_val = extended.get("extended_price")
        # 분석·저장·성과 기준가는 항상 정규장 종가
        current_price_val  = regular_price_val
        change_pct_val     = safe(
            (df["Close"].iloc[-1] - df["Close"].iloc[-2])
            / df["Close"].iloc[-2] * 100
        )
        has_gap_val = bool(extended.get("has_gap", False))
        gap_pct_val = extended.get("gap_pct")
        doc_id = ""
        signal_change = None
        if user_id:
            # 저장 전 직전 분석 (같은 유저·티커·기간)
            prev_doc = None
            try:
                prev_doc = get_previous_analysis(
                    ticker, req.period, user_id=user_id
                )
            except Exception as e:
                print(f"[feedback] prev lookup 실패: {e}")

            doc_id = save_analysis(
                ticker=ticker, period=req.period,
                indicators=indicators, analysis=analysis,
                signal=signal, news=news_items,
                chart_b64=chart_b64, user_id=user_id,
                current_price=current_price_val,
                change_pct=change_pct_val,
                valuation=valuation,
                data_date=analysis_date,
                llm_signal=llm_signal,
                signal_engine=signal_meta,
                earnings_snapshot=earnings_bundle,
                regular_price=regular_price_val,
                extended_price=extended_price_val,
                has_gap=has_gap_val,
                gap_pct=gap_pct_val,
                price_basis="session_close",
            )
            # SIGNAL 변경 시 자동 비교·피드백 저장
            try:
                if prev_doc and (prev_doc.get("signal") or "").upper() != (signal or "").upper():
                    from analysis_feedback import maybe_create_feedback, ui_payload
                    next_stub = {
                        "ticker": ticker,
                        "period": req.period,
                        "user_id": user_id,
                        "signal": signal,
                        "indicators": indicators,
                        "signal_engine": signal_meta,
                        "current_price": current_price_val,
                        "change_pct": change_pct_val,
                    }
                    fb = maybe_create_feedback(
                        prev=prev_doc, next_doc=next_stub, next_id=doc_id
                    )
                    signal_change = ui_payload(fb)
            except Exception as e:
                print(f"[feedback] create 실패: {e}")
            # Phase 1: 사후성과 stub (horizon은 스케줄러/백필이 채움)
            try:
                from datetime import datetime as _dt
                stub = {
                    "analysis_id": doc_id,
                    "ticker": ticker,
                    "timestamp": _dt.utcnow().isoformat(),
                    "data_date": analysis_date,
                    "entry_price": current_price_val,
                    "entry_date": analysis_date,
                    "signal": signal,
                    "llm_signal": llm_signal,
                    "engine_version": SIGNAL_ENGINE_VERSION,
                    "horizons_complete": {"1d": False, "5d": False, "10d": False, "20d": False},
                }
                upsert_signal_outcome(stub)
            except Exception as e:
                print(f"[baseline] outcome stub 실패: {e}")
            # Phase 2: feature 스냅샷
            try:
                if feat is not None:
                    feat["analysis_id"] = doc_id
                    feat["_id"] = doc_id
                    upsert_signal_features(feat)
            except Exception as e:
                print(f"[features] snapshot 실패: {e}")
        else:
            save_public_analysis(
                ticker=ticker, period=req.period,
                indicators=indicators, analysis=analysis,
                signal=signal, news=news_items,
                chart_b64=chart_b64,
                current_price=current_price_val,
                change_pct=change_pct_val,
                valuation=valuation,
                regular_price=regular_price_val,
                extended_price=extended_price_val,
                has_gap=has_gap_val,
                gap_pct=gap_pct_val,
                price_basis="session_close",
                data_date=analysis_date,
                earnings_snapshot=earnings_bundle,
            )

        # JSON 직렬화 가능한 결과만 보관 (NaN/ObjectId 등으로 status 폴링 500 방지)
        from database import _json_safe
        job.result = _json_safe({
            "doc_id":          doc_id,
            "ticker":          ticker,
            "current_price":   current_price_val,
            "regular_price":   regular_price_val,
            "extended_price":  extended_price_val,
            "has_gap":         has_gap_val,
            "gap_pct":         gap_pct_val,
            "price_basis":     "session_close",
            "change_pct":      change_pct_val,
            "indicators":      indicators,
            "valuation":       valuation,
            "chart_image":     chart_b64,
            "news":            news_items,
            "analysis":        analysis,
            "signal":          signal,
            "llm_signal":      llm_signal,
            "signal_engine":   signal_meta,
            "is_saved":        bool(user_id),
            "data_date":       analysis_date,
            "signal_change":   signal_change,
            "earnings":          earnings_bundle,
        })
        job.status = "done"
        elapsed = asyncio.get_event_loop().time() - t0
        print(
            f"[job] {job_id[:8]} 완료: {ticker} {req.period} "
            f"engine={signal} llm={llm_signal} elapsed={elapsed:.1f}s"
        )
        return job.result

    except Exception as e:
        job.status = "error"
        job.error  = str(e)
        elapsed = asyncio.get_event_loop().time() - t0
        print(f"[job] {job_id[:8]} 오류 ({elapsed:.1f}s): {e}")
        return None
    finally:
        # 화면 폴링은 1시간 보관. 인스타 자동게시처럼 호출자가 결과를 바로 쓰면 즉시 제거.
        if retain:
            await asyncio.sleep(3600)
        _jobs.pop(job_id, None)


@app.get("/analyze/status/{job_id}")
async def analyze_status(job_id: str):
    """분석 진행 상태 폴링.

    done 응답에서 chart_image(base64)는 제외한다.
    차트는 GET /analyze/chart/{job_id} 로 따로 받아 폴링 타임아웃·Failed to fetch 를 줄인다.
    """
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job.status == "done":
        result = dict(job.result or {})
        has_chart = bool(result.get("chart_image"))
        result.pop("chart_image", None)
        return {
            "status": "done",
            "doc_id": result.get("doc_id") or "",
            "has_chart": has_chart,
            "result": result,
        }
    if job.status == "error":
        return {"status": "error", "error": job.error}
    return {"status": job.status}


@app.get("/analyze/chart/{job_id}")
async def analyze_chart(job_id: str):
    """폴링용 — done job의 차트 base64만 반환."""
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job.status != "done":
        raise HTTPException(status_code=409, detail="analysis not ready")
    result = job.result or {}
    chart = result.get("chart_image") or ""
    if not chart:
        raise HTTPException(status_code=404, detail="chart not found")
    return {"chart_image": chart}


def _build_chat_live_context(snap: dict, news_live, doc, data_date: str) -> str:
    """채팅 system 프롬프트용 실시간 시세·지표·뉴스 블록."""
    live_blocks = []
    ticker = doc["ticker"]
    baseline = _session_price_from_doc(doc)
    try:
        if snap and (snap.get("regular_price") or snap.get("extended_price")):
            reg = snap.get("regular_price") or snap.get("session_close")
            ext = snap.get("extended_price")
            prev = snap.get("previous_close")
            live_quote = snap.get("live_quote") or ext or reg
            chg = None
            if reg is not None and prev:
                try:
                    chg = round((float(reg) - float(prev)) / float(prev) * 100, 2)
                except (TypeError, ValueError, ZeroDivisionError):
                    chg = None
            lines = [
                "[실시간 스냅샷 — 질문 시점, 서버가 방금 조회]",
                f"- 정규장 종가(지표·레벨 기준): ${reg}"
                + (f" (전일 대비 {chg:+.2f}%)" if chg is not None else ""),
            ]
            if ext is not None and reg is not None and ext != reg:
                gap = snap.get("gap_pct")
                gap_txt = f", 종가 대비 {gap:+.2f}%" if gap is not None else ""
                lines.append(f"- 장외/프리 참고 호가: ${ext}{gap_txt}")
                lines.append(
                    "  ※ '지금 가격' 질문에만 장외호가 사용. "
                    "지지/저항·트리거·무효화 레벨은 리포트 정규장 종가 기준으로만 인용."
                )
            elif live_quote is not None:
                lines.append(f"- 유효 현재가: ${live_quote} (정규장)")
            if prev:
                lines.append(f"- 전일종가: ${prev}")
            if snap.get("has_gap") and snap.get("gap_pct") is not None:
                lines.append(f"- 장외 갭: {snap['gap_pct']:+.2f}% (종가 대비)")
            lines.append(f"- 분석 리포트 기준가({data_date}, 정규장 종가): ${baseline}")
            vs = snap.get("vs_baseline_pct")
            if vs is not None and live_quote is not None and baseline is not None:
                quote_label = "장외호가" if ext and ext != reg else "종가"
                lines.append(
                    f"- 리포트 종가 대비 변동: {vs:+.2f}% "
                    f"(${baseline} → {quote_label} ${live_quote})"
                )

            ind = snap.get("indicators") or {}
            if ind:
                as_of = snap.get("data_as_of") or "최근 거래일"
                macd_note = "골든" if ind.get("macd", 0) > ind.get("macd_signal", 0) else "데드"
                lines.append(f"- 최신 지표 ({as_of} 종가 ${ind.get('daily_close', '—')} 기준):")
                lines.append(
                    f"  RSI {ind.get('rsi', '—')} · MACD {ind.get('macd', '—')} ({macd_note})"
                )
                lines.append(
                    f"  MA20 ${ind.get('ma20', '—')} · MA60 ${ind.get('ma60', '—')} · MA200 ${ind.get('ma200', '—')}"
                )
                lines.append(
                    f"  볼린저 ${ind.get('bb_lower', '—')} ~ ${ind.get('bb_upper', '—')}"
                )
            live_blocks.append("\n".join(lines))
        else:
            live_blocks.append("[실시간 시세] 조회 결과 없음")
    except Exception as e:
        print(f"[chat] 시세 블록 구성 실패 {ticker}: {e}")
        live_blocks.append("[실시간 시세] 일시 조회 실패")

    try:
        if news_live:
            lines = ["[최신 뉴스 — 방금 서버에서 조회 (최대 5건)]"]
            for n in news_live[:5]:
                title = n.get("title_ko") or n.get("title") or ""
                src = n.get("source") or ""
                pub = (n.get("published") or "")[:16]
                if title:
                    lines.append(f"- [{src} {pub}] {title}")
            live_blocks.append("\n".join(lines))
        else:
            live_blocks.append("[최신 뉴스] 수집된 헤드라인 없음")
    except Exception as e:
        print(f"[chat] 뉴스 블록 구성 실패 {ticker}: {e}")
        live_blocks.append("[최신 뉴스] 일시 조회 실패")

    return "\n\n".join(live_blocks)


async def _stream_claude_text(system: str, messages: list, *, max_tokens: int = CHAT_MAX_TOKENS):
    """Claude 텍스트 스트림 + keep-alive (동기 SDK를 스레드에서 실행)."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def _producer():
        try:
            with claude.messages.stream(
                **SONNET_REQUEST,
                max_tokens=max_tokens,
                system=system,
                messages=messages,
            ) as stream:
                for text in stream.text_stream:
                    loop.call_soon_threadsafe(q.put_nowait, ("chunk", text))
            loop.call_soon_threadsafe(q.put_nowait, ("done", None))
        except Exception as e:
            print(f"[chat] Claude 스트림 오류: {e}")
            loop.call_soon_threadsafe(q.put_nowait, ("error", str(e)))

    threading.Thread(target=_producer, daemon=True).start()

    while True:
        try:
            kind, payload = await asyncio.wait_for(q.get(), timeout=12.0)
        except asyncio.TimeoutError:
            yield _STREAM_KEEPALIVE
            continue

        if kind == "chunk":
            yield payload
        elif kind == "done":
            break
        elif kind == "error":
            yield f"\n\n[오류] AI 응답 생성 실패: {payload}"
            break


@app.post("/chat")
async def chat_stream(
    req: ChatRequest,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")

    doc = get_analysis(req.doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="분석 데이터를 찾을 수 없습니다.")

    # 본인 분석인지 확인
    if doc.get("user_id") != user.get("sub"):
        raise HTTPException(status_code=403, detail="접근 권한이 없습니다.")

    history = doc.get("chat_history", [])[-8:]
    messages = []
    from datetime import datetime as _dt
    ticker = doc["ticker"]
    _data_date = doc.get("data_date") or doc.get("created_at", "")[:10]
    _now_utc = _dt.utcnow().strftime("%Y-%m-%d %H:%M")

    # 시세·지표·뉴스 병렬 조회 (질문 시점 스냅샷)
    _baseline = _session_price_from_doc(doc)
    snap, news_live = await asyncio.gather(
        asyncio.to_thread(get_chat_live_snapshot, ticker, _baseline),
        asyncio.to_thread(fetch_news, ticker, False),
        return_exceptions=True,
    )
    if isinstance(snap, Exception):
        print(f"[chat] 스냅샷 조회 실패 {ticker}: {snap}")
        snap = {}
    if isinstance(news_live, Exception):
        print(f"[chat] 뉴스 조회 실패 {ticker}: {news_live}")
        news_live = []

    live_context = _build_chat_live_context(snap, news_live, doc, _data_date)
    saved_inds = doc.get("indicators") or {}
    earn_block = ""
    try:
        earn = get_earnings_display_bundle(ticker, doc.get("earnings_snapshot"))
        if earn.get("prompt_text"):
            earn_block = (
                f"\n=== 실적·어닝 (분석 시점 스냅샷 — 제공 데이터만 인용) ===\n"
                f"{earn['prompt_text']}\n"
                f"=== 실적·어닝 종료 ===\n"
            )
    except Exception as e:
        print(f"[chat] earnings context 실패: {e}")

    system = (
        f"당신은 주식 기술적 분석 전문가입니다.\n"
        f"\n"
        f"[분석 메타데이터]\n"
        f"- 분석 대상: {ticker}\n"
        f"- 분석 리포트 작성일: {_data_date}\n"
        f"- 리포트 분석 기준가(정규장 종가): ${_baseline if _baseline is not None else doc.get('current_price', '—')}\n"
        f"- 리포트 당시 RSI/MACD: {saved_inds.get('rsi', '—')} / {saved_inds.get('macd', '—')}\n"
        f"- 서버 시각(UTC): {_now_utc}\n"
        f"\n"
        f"=== 1순위: 실시간 데이터 (가격·지표·뉴스 질문은 반드시 여기 기준) ===\n"
        f"{live_context}\n"
        f"=== 실시간 데이터 종료 ===\n"
        f"\n"
        f"[답변 규칙 — 반드시 준수]\n"
        f"1. 길이: 일반 5~10문장. 복잡한 질문·시나리오는 필요한 만큼(최대 20문장). 중간에 끊지 말 것.\n"
        f"2. 형식: ### 헤더 금지. 불릿은 최대 4개.\n"
        f"3. 서론/인사 없이 결론부터.\n"
        f"4. 숫자 인용은 꼭 필요한 1~3개만.\n"
        f"\n"
        f"5. 가격 세션 규칙 (가장 중요 — 혼동 금지)\n"
        f"   - 리포트의 지지/저항/매수·하락 전환/무효화 레벨은 **정규장 종가 기준**으로만 인용.\n"
        f"   - 장외/프리 호가로 그 레벨을 다시 쓰거나 '현재가 $장외가이므로 저항이 ~'처럼 재해석 금지.\n"
        f"   - '지금 가격' 질문 → 장외호가가 있으면 장외호가 + 종가 대비 갭%를 함께 말함.\n"
        f"   - 장외 갭이 크면: '리포트는 종가 기준이며, 장외 급변으로 레벨 재검토가 필요'라고만 명시.\n"
        f"   - 리포트와 실시간 종가/장외가 숫자를 뒤섞어 변명하지 말 것.\n"
        f"   - 지표(RSI/MACD/MA) '지금' 값은 실시간 스냅샷의 일봉 종가 지표를 사용.\n"
        f"   - Yahoo/구글/HTS 확인 안내 금지. '실시간 조회 불가'라고 말하지 말 것.\n"
        f"   - 뉴스가 급등·급락 원인으로 보이면 헤드라인 1~2개만 인용.\n"
        f"\n"
        f"6. 리포트 참고 규칙\n"
        f"   - 아래 리포트는 {_data_date} 정규장 종가 스냅샷. 시나리오·저항/지지·트리거·종합 의견 참고용.\n"
        f"   - 제공되지 않은 실적 수치·어닝콜 발언·재무 세부 수치 생성 금지.\n"
        f"{earn_block}"
        f"\n"
        f"질문 섹션: {req.section}\n"
        f"\n"
        f"=== 2순위: 기존 분석 리포트 ({_data_date} 종가 기준, 참고용) ===\n"
        f"{doc['analysis']}\n"
        f"=== 리포트 종료 ==="
    )

    for h in history:
        messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": req.question})

    append_chat(req.doc_id, "user", req.question, req.section)

    async def generate():
        # 첫 바이트를 즉시 보내 프록시·클라이언트 타임아웃 완화
        yield _STREAM_KEEPALIVE
        full_response = []
        async for text in _stream_claude_text(system, messages, max_tokens=CHAT_MAX_TOKENS):
            if text == _STREAM_KEEPALIVE:
                yield text
                continue
            full_response.append(text)
            yield text
        if full_response:
            append_chat(req.doc_id, "assistant", "".join(full_response), req.section)

    return StreamingResponse(
        generate(),
        media_type="text/plain; charset=utf-8",
        headers=_STREAM_HEADERS,
    )

@app.get("/history")
async def all_history(
    limit: int = 5,
    skip: int = 0,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    uid = user.get("sub", "")
    items = get_all_history(limit=limit, skip=skip, user_id=uid)
    total = get_history_count(uid)
    for item in items:
        item["_id"] = str(item["_id"])
        item["display_signal"] = resolve_display_signal(item)
    return {"items": items, "total": total, "skip": skip, "limit": limit}

@app.get("/history/{ticker}")
async def ticker_history(
    ticker: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    items = get_history(ticker.upper(), limit=10, user_id=user.get("sub", ""))
    for item in items:
        item["_id"] = str(item["_id"])
        item["display_signal"] = resolve_display_signal(item)
    return items

@app.get("/analysis/{doc_id}")
async def load_analysis(
    doc_id: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    doc = get_analysis(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="분석을 찾을 수 없습니다.")
    if doc.get("user_id") != user.get("sub"):
        raise HTTPException(status_code=403, detail="접근 권한이 없습니다.")
    try:
        from analysis_feedback import ui_payload
        fb = get_feedback_by_next_id(doc_id)
        doc["signal_change"] = ui_payload(fb)
    except Exception:
        doc["signal_change"] = None
    try:
        doc["earnings"] = await asyncio.to_thread(
            get_earnings_display_bundle,
            doc.get("ticker", ""),
            doc.get("earnings_snapshot"),
        )
    except Exception as e:
        print(f"[analysis] earnings display 실패: {e}")
        doc["earnings"] = doc.get("earnings_snapshot") or {}
    return doc


@app.get("/feedback/transitions")
async def feedback_transitions(
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """시그널 전환 행렬·사후 채점 요약."""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    return aggregate_transition_stats(limit=2000)


@app.get("/feedback/{ticker}")
async def feedback_for_ticker(
    ticker: str,
    period: str = "6mo",
    limit: int = 5,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    items = list_ticker_feedback(ticker.upper(), period=period, limit=limit)
    return {"ticker": ticker.upper(), "period": period, "items": items}


@app.delete("/analysis/{doc_id}")
async def remove_analysis(
    doc_id: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    doc = get_analysis(doc_id)
    if doc and doc.get("user_id") != user.get("sub"):
        raise HTTPException(status_code=403, detail="접근 권한이 없습니다.")
    delete_analysis(doc_id)
    return {"deleted": doc_id}

@app.post("/compare")
async def compare_analyses(
    req: CompareRequest,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")

    doc_a = get_analysis(req.doc_id_a)
    doc_b = get_analysis(req.doc_id_b)
    if not doc_a or not doc_b:
        raise HTTPException(status_code=404, detail="분석 데이터를 찾을 수 없습니다.")

    prompt = f"""다음 두 시점의 {doc_a['ticker']} 분석을 비교해줘.

=== 분석 A ({doc_a['created_at'][:10]}) ===
지표: RSI {doc_a['indicators'].get('rsi')}, MACD {doc_a['indicators'].get('macd')}
시그널: {doc_a.get('signal')}
{doc_a['analysis'][:COMPARE_ANALYSIS_CHARS]}

=== 분석 B ({doc_b['created_at'][:10]}) ===
지표: RSI {doc_b['indicators'].get('rsi')}, MACD {doc_b['indicators'].get('macd')}
시그널: {doc_b.get('signal')}
{doc_b['analysis'][:COMPARE_ANALYSIS_CHARS]}

## 1. 주요 지표 변화
## 2. 추세 변화
## 3. 예측 vs 실제
## 4. 현재 시점 시사점 (시나리오 A/B/C + 최종 결론까지)

규칙:
- 반드시 위 4개 섹션을 끝까지 완성할 것. 중간에 끊지 말 것.
- 표와 bullet 위주로 간결하게. 같은 내용 반복 금지.
- 섹션 4는 시나리오별 대응 + 한 줄 최종 결론으로 끝낼 것."""

    def generate():
        with claude.messages.stream(
            **SONNET_REQUEST,
            max_tokens=COMPARE_MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            for text in stream.text_stream:
                yield text

    return StreamingResponse(generate(), media_type="text/plain; charset=utf-8")

@app.post("/news/summary")
async def news_summary_stream(req: NewsSummaryRequest):
    prompt = f"""다음 주식 뉴스를 한국어로 번역하고 요약해줘.
종목: {req.ticker} / 출처: {req.source}
제목: {req.title}
내용: {req.summary or "(본문 없음)"}

**📌 핵심 요약** (3~4줄)
**📈 주가 영향** (긍정/부정/중립 + 이유)
**🔍 주목 포인트** (2~3가지 bullet)"""

    def generate():
        with claude.messages.stream(
            **HAIKU_REQUEST,
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}]
        ) as stream:
            for text in stream.text_stream:
                yield text

    return StreamingResponse(generate(), media_type="text/plain; charset=utf-8")

def _extract_card_data_sync(claude_client, analysis_text: str) -> dict:
    """Claude로 분석 텍스트 → 카드뉴스용 구조화 JSON 추출"""
    prompt = f"""아래 주식 분석 텍스트에서 카드뉴스용 데이터를 JSON으로 추출해줘.
JSON만 반환, 코드블록이나 설명 없이. 없는 데이터는 null로.

{{
  "trend_summary": "전반적 추세 2~3문장으로 상세히 (100자 이내)",
  "resistance": ["1차저항 $XXX", "2차저항 $XXX", "3차저항 $XXX"],
  "support": ["1차지지 $XXX", "2차지지 $XXX", "3차지지 $XXX"],
  "volume_note": "거래량 현황 (평균 대비 몇%, 없으면 null)",
  "bull_prob": 강세확률정수(0-100),
  "bear_prob": 약세확률정수(0-100),
  "bull_targets": ["1차 목표 $XXX", "2차 목표 $XXX", "최대 목표 $XXX"],
  "bull_conditions": ["강세 조건1", "강세 조건2", "강세 조건3", "강세 조건4", "강세 조건5"],
  "bear_warnings": ["약세 경고1", "약세 경고2", "약세 경고3", "약세 경고4", "약세 경고5"],
  "stop_loss": "손절 레벨 $XXX (구체적 수치)",
  "strategy_conservative": "보수적 투자자 전략 2~3문장 (80자 이내)",
  "strategy_aggressive": "공격적 투자자 전략 2~3문장 (80자 이내)",
  "checkpoints": ["체크포인트1 (구체적 설명 포함)", "체크포인트2 (구체적 설명 포함)", "체크포인트3 (구체적 설명 포함)"],
  "conclusion": "종합 결론 2~3문장 (100자 이내)",
  "key_event": "주요 이벤트/날짜/촉매 (없으면 null)"
}}

분석 텍스트:
{analysis_text[:4000]}
"""
    try:
        msg = claude_client.messages.create(
            **HAIKU_REQUEST,
            max_tokens=1500,
            messages=[{"role": "user", "content": prompt}]
        )
        text = message_text(msg).strip()
        match = _re.search(r'\{[\s\S]*\}', text)
        if match:
            return _json.loads(match.group())
    except Exception as e:
        print(f"[card_data extract error] {e}")
    return {}


async def _build_card_pngs(doc: dict) -> tuple:
    """분석 doc → (PNG 목록, 카드용 추출 JSON)."""
    card_data = await asyncio.to_thread(
        _extract_card_data_sync, claude, doc.get("analysis", "")
    )

    card_chart_b64 = None
    try:
        from chart import generate_chart_for_card
        _ticker = doc.get("ticker", "")
        _period = doc.get("period", "6mo")
        _df = await asyncio.to_thread(get_stock_data, _ticker, _period)
        if _df is not None and not _df.empty:
            _df = calculate_indicators(_df)
            card_chart_b64 = await asyncio.to_thread(
                generate_chart_for_card, _df, _ticker
            )
            print(f"[card] 가로형 차트 생성 완료: {_ticker}")
    except Exception as _e:
        print(f"[card] 가로형 차트 생성 실패 — 기존 차트 사용: {_e}")

    from card import generate_cards
    cards = await asyncio.wait_for(
        generate_cards(doc, card_data, card_chart_b64=card_chart_b64),
        timeout=120.0,
    )
    print(f"[card] PNG {len(cards)}장 생성 완료: {doc.get('ticker')}", flush=True)
    return cards, card_data or {}


def _require_admin(authorization, stockai_token):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    if ADMIN_EMAIL and user.get("email", "").strip().lower() != ADMIN_EMAIL.strip().lower():
        raise HTTPException(status_code=403, detail="관리자 전용 기능입니다.")
    return user


@app.get("/card/{doc_id}")
async def create_card(
    doc_id: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """분석 결과 → 인스타그램 카드 ZIP 다운로드 (관리자 전용)"""
    user = _require_admin(authorization, stockai_token)

    doc = get_analysis(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="분석을 찾을 수 없습니다.")
    if doc.get("user_id") != user.get("sub"):
        raise HTTPException(status_code=403, detail="접근 권한이 없습니다.")

    try:
        cards, _card_data = await _build_card_pngs(doc)
    except asyncio.TimeoutError:
        print(f"[card] PNG 생성 타임아웃: {doc_id}", flush=True)
        raise HTTPException(
            status_code=503,
            detail="카드 생성 시간이 초과되었습니다. 잠시 후 다시 시도해 주세요.",
        )
    except RuntimeError as e:
        print(f"[card] PNG 생성 실패: {e}")
        raise HTTPException(
            status_code=503,
            detail="카드 이미지 생성에 실패했습니다. 잠시 후 다시 시도해 주세요.",
        ) from e
    except Exception as e:
        print(f"[card] 예상치 못한 오류: {e}")
        raise HTTPException(
            status_code=503,
            detail="카드 생성 중 서버 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
        ) from e

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for filename, data in cards:
            zf.writestr(filename, data)
    zip_buf.seek(0)

    ticker = doc.get("ticker", "card")
    date   = (doc.get("created_at") or "")[:10].replace("-", "")
    fname  = f"{ticker}_{date}_cards.zip"

    return StreamingResponse(
        zip_buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/ig-media/{batch}/{name}")
def ig_media(batch: str, name: str):
    """인스타 서버가 카드를 가져가는 공개 주소. 토큰은 주소에 없다."""
    from instagram_publish import get_jpeg

    data = get_jpeg(batch, name)
    if data is None:
        raise HTTPException(status_code=404, detail="not found")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=600"},
    )


_ig_lock = asyncio.Lock()


async def _run_instagram_daily(only_ticker: str = "") -> dict:
    """지정 종목을 분석해 카드 캐러셀로 게시. 같은 날 같은 종목은 한 번만."""
    import uuid as _uuid_mod
    from datetime import datetime as _dt
    from instagram_publish import (
        already_posted,
        build_caption,
        forget_batch,
        mark_posted,
        parse_tickers,
        publish_carousel,
        remember_jpegs,
        seoul_today,
    )

    token = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip()
    ig_user_id = os.getenv("INSTAGRAM_USER_ID", "").strip()
    if not token or not ig_user_id:
        print("[instagram] 토큰 또는 계정 ID 없음", flush=True)
        return {"ok": False, "reason": "missing_credentials", "results": []}

    if only_ticker:
        tickers = parse_tickers(only_ticker)
    else:
        tickers = parse_tickers(os.getenv("INSTAGRAM_TICKERS", ""))
    day = seoul_today()
    if not tickers:
        print("[instagram] INSTAGRAM_TICKERS 비어 있음", flush=True)
        return {"ok": True, "day": day, "results": []}

    results = []
    async with _ig_lock:
        for ticker in tickers:
            if already_posted(ticker, day):
                print(f"[instagram] 오늘 이미 게시함: {ticker}", flush=True)
                results.append({"ticker": ticker, "ok": True, "skipped": True})
                continue
            batch = ""
            try:
                job_id = str(_uuid_mod.uuid4())
                _jobs[job_id] = AnalyzeJob()
                result = await _run_analysis_job(
                    job_id,
                    ticker,
                    AnalyzeRequest(ticker=ticker, period="6mo", force=True),
                    "",
                    retain=False,
                )
                if not result:
                    raise RuntimeError("분석 실패")
                doc = {
                    "ticker": ticker,
                    "period": "6mo",
                    "signal": result.get("signal") or "WATCH",
                    "indicators": result.get("indicators") or {},
                    "valuation": result.get("valuation") or {},
                    "analysis": result.get("analysis") or "",
                    "chart_b64": result.get("chart_image") or "",
                    "created_at": _dt.now().isoformat(),
                    "current_price": result.get("current_price"),
                    "change_pct": result.get("change_pct"),
                }
                cards, card_data = await _build_card_pngs(doc)
                doc["chart_b64"] = ""
                conclusion = ""
                if isinstance(card_data, dict):
                    conclusion = card_data.get("conclusion") or card_data.get("trend_summary") or ""
                urls, batch = remember_jpegs(cards)
                caption = build_caption(ticker, doc["signal"], conclusion)
                media_id = await publish_carousel(ig_user_id, token, urls, caption)
                mark_posted(ticker, day, media_id)
                print(
                    f"[instagram] 게시 완료 {ticker} 카드 {len(cards)}장 {media_id}",
                    flush=True,
                )
                results.append({
                    "ticker": ticker,
                    "ok": True,
                    "media_id": media_id,
                    "cards": len(cards),
                })
            except Exception as e:
                print(f"[instagram] {ticker} 실패: {e}", flush=True)
                results.append({"ticker": ticker, "ok": False, "error": str(e)[:300]})
            finally:
                if batch:
                    forget_batch(batch)
                release_job_memory()
    return {"ok": True, "day": day, "results": results}


async def _instagram_daily_job():
    print("[instagram] daily start", flush=True)
    try:
        await _run_instagram_daily()
    except Exception as e:
        print(f"[instagram] daily failed: {e}", flush=True)
    finally:
        release_job_memory()


async def _instagram_test_once():
    """TSLA 카드 전체를 캐러셀 한 게시물로 한 번만 올린다. 매일 반복하지 않는다."""
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    from database import get_db

    key = "oneshot_tsla_cards"
    if not os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip():
        return
    if not os.getenv("INSTAGRAM_USER_ID", "").strip():
        return
    try:
        coll = get_db()["instagram_posts"]
        existing = coll.find_one({"_id": key})
    except Exception as e:
        print(f"[instagram] 시험 게시 확인 실패: {e}", flush=True)
        return
    if existing and existing.get("status") == "done":
        print("[instagram] TSLA 카드 시험 게시는 이미 끝남", flush=True)
        return
    now = _dt.now(ZoneInfo("Asia/Seoul")).isoformat()
    coll.update_one(
        {"_id": key},
        {"$set": {"status": "started", "ticker": "TSLA", "created_at": now}},
        upsert=True,
    )
    print("[instagram] TSLA 카드 전체 시험 게시 시작", flush=True)
    try:
        result = await _run_instagram_daily(only_ticker="TSLA")
    except Exception as e:
        coll.update_one({"_id": key}, {"$set": {"status": "failed", "error": str(e)[:300]}})
        print(f"[instagram] TSLA 시험 게시 실패: {e}", flush=True)
        return
    rows = result.get("results") or []
    ok = [r for r in rows if r.get("ok") and not r.get("skipped")]
    if ok or any(r.get("ok") and r.get("skipped") for r in rows):
        posted = ok[0] if ok else {}
        coll.update_one(
            {"_id": key},
            {"$set": {
                "status": "done",
                "media_id": posted.get("media_id", ""),
                "cards": posted.get("cards"),
            }},
        )
        return
    err = ""
    for row in result.get("results") or []:
        err = row.get("error") or err
    coll.update_one({"_id": key}, {"$set": {"status": "failed", "error": err[:300]}})
    print(f"[instagram] TSLA 시험 게시 실패: {err}", flush=True)


@app.post("/instagram/post")
async def instagram_post_now(
    ticker: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """관리자가 지금 카드를 게시. ticker가 없으면 INSTAGRAM_TICKERS 전체."""
    _require_admin(authorization, stockai_token)
    return await _run_instagram_daily(only_ticker=ticker or "")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "scheduler_running": scheduler.running,
        "jobs": [
            {"id": j.id, "next_run": str(j.next_run_time)}
            for j in scheduler.get_jobs()
        ],
    }

@app.get("/debug/admin")
def debug_admin():
    """임시 디버그: ADMIN_EMAIL 설정 확인 (값 일부만 노출)"""
    raw = os.getenv("ADMIN_EMAIL", "")
    masked = (raw[:3] + "***" + raw[-8:]) if len(raw) > 11 else ("SET" if raw else "NOT_SET")
    return {
        "admin_email_set": bool(raw),
        "admin_email_masked": masked,
        "admin_email_len": len(raw),
        "has_leading_space": raw != raw.lstrip(),
        "has_trailing_space": raw != raw.rstrip(),
    }

@app.get("/debug/scheduler")
async def debug_scheduler():
    """스케줄러 상태 + 최신 시황 생성 시각 확인 (4종)"""
    import pytz
    from datetime import datetime
    kst = pytz.timezone("Asia/Seoul")
    now_kst = datetime.now(kst)

    def _brief_info(b):
        if not b:
            return {"exists": False}
        return {
            "exists":     True,
            "id":         str(b.get("_id", "")),
            "date":       b.get("date"),
            "created_at": b.get("created_at"),
            "signal":     b.get("signal"),
        }

    return {
        "server_time_kst": now_kst.strftime("%Y-%m-%d %H:%M:%S KST"),
        "scheduler_running": scheduler.running,
        "jobs": [
            {"id": j.id, "next_run": str(j.next_run_time)}
            for j in scheduler.get_jobs()
        ],
        "latest": {
            bt: _brief_info(get_latest_market_brief(bt))
            for bt in ("kr_premarket", "kr_close", "us_premarket", "us_close")
        },
    }


@app.get("/debug/briefs")
async def debug_briefs(
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """관찰용 읽기 전용 — 4종 시황의 생성시각 vs 데이터 신선도 대조.
    각 타입 최근 5건. 기존 로직/데이터는 전혀 변경하지 않음."""
    token = stockai_token or (
        authorization.replace("Bearer ", "") if authorization else None
    )
    if not token:
        raise HTTPException(status_code=401, detail="로그인 필요")
    user = decode_jwt(token)
    if not user or user.get("email", "").strip().lower() != ADMIN_EMAIL.strip().lower():
        raise HTTPException(status_code=403, detail="관리자 전용")

    import pytz
    from datetime import datetime as _dt
    kst = pytz.timezone("Asia/Seoul")
    bst = pytz.timezone("Europe/London")

    LABELS = {
        "kr_premarket": "🇰🇷 한국장 전 시황",
        "kr_close":     "🇰🇷 한국장 마감 시황",
        "us_premarket": "🇺🇸 미국장 전 시황",
        "us_close":     "🇺🇸 미국장 마감 시황",
    }

    def _fmt_dual(created: str):
        """created_at(ISO) → BST/KST 둘 다 표기"""
        if not created:
            return {"raw": None, "bst": None, "kst": None}
        try:
            t = _dt.fromisoformat(created.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = pytz.utc.localize(t)
            return {
                "raw": created,
                "bst": t.astimezone(bst).strftime("%Y-%m-%d %H:%M %Z"),
                "kst": t.astimezone(kst).strftime("%Y-%m-%d %H:%M %Z"),
            }
        except Exception:
            return {"raw": created, "bst": None, "kst": None}

    def _data_last_date(doc: dict, brief_type: str):
        """그 시황이 참조한 시장 데이터의 실제 최신 거래일 (신선도 확인용)"""
        md = doc.get("market_data") or {}
        region = "한국" if brief_type.startswith("kr_") else "미국"
        out = {}
        for reg, reg_data in md.items():
            dates = [
                d.get("last_date", "")[:10]
                for d in reg_data.values()
                if isinstance(d, dict) and d.get("last_date")
            ]
            if dates:
                out[reg] = max(dates)
        return {"target_region": region,
                "target": out.get(region),
                "all_regions": out}

    result = {}
    for bt in ("kr_premarket", "kr_close", "us_premarket", "us_close"):
        docs = get_recent_market_briefs(limit=5, brief_type=bt)
        rows = []
        for d in docs:
            dld = _data_last_date(d, bt)
            rows.append({
                "type":          bt,
                "label":         LABELS[bt],
                "date":          d.get("date"),
                "created_at":    _fmt_dual(d.get("created_at", "")),
                "signal":        d.get("signal"),
                "status":        d.get("status"),   # 현재 문서엔 미저장 → 보통 None
                "data_last_date": dld,
                "_id":           str(d.get("_id", "")),
            })
        result[bt] = rows

    return {"count_per_type": {k: len(v) for k, v in result.items()},
            "briefs": result}


# ── 시황 엔드포인트 ────────────────────────────────────

@app.get("/market/brief/latest")
async def latest_brief():
    """최신 시황 + 직전 시황 조회 (비회원 접근 가능)"""
    briefs = get_recent_market_briefs(limit=2)
    if not briefs:
        return {"brief": None, "prev_brief": None}
    return {
        "brief":      briefs[0],
        "prev_brief": briefs[1] if len(briefs) > 1 else None,
    }


@app.get("/market/brief/list")
async def brief_list(brief_type: Optional[str] = None, limit: int = 40):
    """시황 히스토리 목록 — 타입별·날짜순 preview"""
    if brief_type and brief_type not in (
        "kr_premarket", "kr_close", "us_premarket", "us_close",
        "premarket", "close", "korea_close",
    ):
        raise HTTPException(status_code=400, detail="invalid brief_type")
    cap = max(1, min(limit, 60))
    return get_market_briefs(limit=cap, brief_type=brief_type or None)


@app.get("/market/brief/item/{doc_id}")
async def brief_item(doc_id: str):
    """시황 전문 조회 (히스토리에서 선택 시)"""
    doc = get_market_brief_by_id(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="시황을 찾을 수 없습니다")
    return doc


@app.post("/market/brief/audit/{doc_id}")
async def brief_audit(
    doc_id: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """시황 팩트 검증 재실행 (관리자 전용) — market_data vs 본문 수치"""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user or user.get("email", "").strip().lower() != ADMIN_EMAIL.strip().lower():
        raise HTTPException(status_code=403, detail="관리자만 사용할 수 있습니다")
    audit = refresh_fact_audit(doc_id)
    if audit is None:
        raise HTTPException(status_code=404, detail="시황 또는 market_data를 찾을 수 없습니다")
    return {"doc_id": doc_id, "fact_audit": audit}


@app.get("/market/brief/accuracy")
async def brief_accuracy_api():
    """시황 적중률 조회 (최근 50회)"""
    from database import get_brief_accuracy
    return get_brief_accuracy(limit=50)


@app.post("/market/brief/generate")
async def generate_brief(
    brief_type: str = "us_close",
    as_of: Optional[str] = None,
    force: bool = False,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """수동 시황 생성 (관리자 전용)
    brief_type: kr_premarket | kr_close | us_premarket | us_close
    as_of: YYYY-MM-DD — 해당일 기준으로 백필/재생성
    force: true — 동일일 기존 시황이 있어도 재생성 (토큰 2배 소모)"""
    token = stockai_token or (
        authorization.replace("Bearer ", "") if authorization else None
    )
    if not token:
        raise HTTPException(status_code=401, detail="로그인 필요")
    user = decode_jwt(token)
    if not user or user.get("email", "").strip().lower() != ADMIN_EMAIL.strip().lower():
        raise HTTPException(status_code=403, detail="관리자 전용")

    effective_as_of = resolve_manual_brief_as_of(brief_type, as_of)
    if effective_as_of and not as_of:
        print(f"[market_brief] 주말 수동 생성 → as_of={effective_as_of} 자동 지정 ({brief_type})")

    from database import get_market_brief_by_date

    target_date = resolve_brief_target_date(brief_type, effective_as_of)
    existing = get_market_brief_by_date(brief_type, target_date)
    if existing and not force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{brief_type}_{target_date} 시황이 이미 있습니다 "
                f"(SIGNAL:{existing.get('signal', '—')}). "
                f"재생성은 force=true — Sonnet 약 2만 토큰 추가 소모"
            ),
        )

    job_id = str(_uuid.uuid4())
    _brief_jobs[job_id] = BriefJob()
    asyncio.create_task(
        _run_brief_generate_job(
            job_id, brief_type, effective_as_of, rescore=not bool(existing)
        )
    )
    return {
        "job_id": job_id,
        "status": "pending",
        "as_of": effective_as_of,
        "target_date": target_date,
        "replaced_existing": bool(existing),
    }


async def _run_brief_generate_job(
    job_id: str, brief_type: str, as_of: Optional[str], *, rescore: bool = True
):
    job = _brief_jobs.get(job_id)
    if not job:
        return
    job.status = "running"
    t0 = asyncio.get_event_loop().time()
    brief = None
    try:
        brief = await generate_market_brief(
            brief_type, as_of=as_of, rescore_accuracy=rescore
        )
        doc_id = save_market_brief(brief)
        job.result = {
            "ok": True,
            "id": doc_id,
            "signal": brief["signal"],
            "date": brief["date"],
            "as_of": as_of,
        }
        job.status = "done"
        elapsed = asyncio.get_event_loop().time() - t0
        print(
            f"[market_brief] 수동 생성 완료: {doc_id} "
            f"(SIGNAL:{brief['signal']}, {elapsed:.0f}s)"
        )
    except RuntimeError as e:
        job.status = "error"
        job.error = str(e)
        elapsed = asyncio.get_event_loop().time() - t0
        print(f"[market_brief] 수동 생성 스킵 ({elapsed:.0f}s): {e}")
    except Exception as e:
        job.status = "error"
        job.error = str(e)
        elapsed = asyncio.get_event_loop().time() - t0
        print(f"[market_brief] 수동 생성 오류 ({elapsed:.0f}s): {e}")
    finally:
        brief = None
        release_job_memory()
        await asyncio.sleep(3600)
        _brief_jobs.pop(job_id, None)


@app.get("/market/brief/generate/status/{job_id}")
async def brief_generate_status(
    job_id: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """수동 시황 생성 진행 상태 (관리자 전용)"""
    token = stockai_token or (
        authorization.replace("Bearer ", "") if authorization else None
    )
    if not token:
        raise HTTPException(status_code=401, detail="로그인 필요")
    user = decode_jwt(token)
    if not user or user.get("email", "").strip().lower() != ADMIN_EMAIL.strip().lower():
        raise HTTPException(status_code=403, detail="관리자 전용")

    job = _brief_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job.status == "done":
        return {"status": "done", "result": job.result}
    if job.status == "error":
        return {"status": "error", "error": job.error}
    return {"status": job.status}


@app.delete("/market/brief/{doc_id}")
async def delete_brief(
    doc_id: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """시황 삭제 (관리자 전용) — 잘못 생성된 브리프 제거용
    doc_id 형식: {type}_{date}  예: close_2026-07-02
    """
    token = stockai_token or (
        authorization.replace("Bearer ", "") if authorization else None
    )
    if not token:
        raise HTTPException(status_code=401, detail="로그인 필요")
    user = decode_jwt(token)
    if not user or user.get("email", "").strip().lower() != ADMIN_EMAIL.strip().lower():
        raise HTTPException(status_code=403, detail="관리자 전용")

    deleted = delete_market_brief(doc_id)
    return {"ok": deleted > 0, "deleted": deleted, "id": doc_id}


# ── 스케줄러 ───────────────────────────────────────────

async def _run_brief(brief_type: str, _retries: int = 1):
    # 주말/휴장 판정은 generate_market_brief 내부에서 데이터 기반으로 처리 후
    # RuntimeError로 던지므로, 여기서는 스킵과 오류만 구분해서 로깅한다.
    brief = None
    try:
        brief = await generate_market_brief(brief_type)
        doc_id = save_market_brief(brief)
        print(f"[scheduler] {brief_type} 시황 생성 완료: {doc_id} (SIGNAL:{brief['signal']})")
    except RuntimeError as e:
        # 휴장/주말/데이터 부족은 정상 스킵 — 에러 아님
        print(f"[scheduler] {brief_type} 스킵: {e}")
        brief = None
        release_job_memory()
        # 마감 봉 미확정이면 10분 후 1회 재시도 (Yahoo 지연 대비)
        if _retries > 0 and "마감 데이터 미확정" in str(e):
            print(f"[scheduler] {brief_type} 10분 후 재시도")
            await asyncio.sleep(600)
            await _run_brief(brief_type, _retries=_retries - 1)
    except Exception as e:
        print(f"[scheduler] {brief_type} 오류: {e}")
    finally:
        brief = None
        release_job_memory()


async def _repair_bad_us_close_0807():
    """버그로 저장된 us_close_2026-08-07(전날 봉)을 8/7 데이터로 1회 재생성."""
    try:
        from database import get_db
        doc = get_db()["market_briefs"].find_one({"_id": "us_close_2026-08-07"})
        if not doc:
            return
        spy = ((doc.get("market_data") or {}).get("미국") or {}).get("SPY") or {}
        last = spy.get("last_date") or ""
        if last.startswith("2026-08-07") and spy.get("price") is not None:
            print("[repair] us_close_2026-08-07 이미 정상 — 스킵")
            return
        print(f"[repair] us_close_2026-08-07 재생성 시작 (기존 last_date={last})")
        brief = await generate_market_brief("us_close", as_of="2026-08-07")
        doc_id = save_market_brief(brief)
        spy2 = ((brief.get("market_data") or {}).get("미국") or {}).get("SPY") or {}
        print(
            f"[repair] 완료 {doc_id} SIGNAL:{brief.get('signal')} "
            f"SPY last_date={spy2.get('last_date')} chg={spy2.get('change_pct')}"
        )
    except Exception as e:
        print(f"[repair] us_close_2026-08-07 실패: {e}")


async def _repair_kr_briefs_weekend_stale():
    """월요 한국 시황에서 금요 미국 데이터가 calendar-stale로 폐기된 문서를 재생성."""
    try:
        from database import get_db
        db = get_db()
        for doc_id, brief_type, as_of in (
            ("kr_premarket_2026-08-10", "kr_premarket", "2026-08-10"),
            ("kr_close_2026-08-10", "kr_close", "2026-08-10"),
        ):
            doc = db["market_briefs"].find_one({"_id": doc_id})
            if not doc:
                continue
            spy = ((doc.get("market_data") or {}).get("미국") or {}).get("SPY") or {}
            # 금요 데이터인데 stale=True 로 저장된 경우만 재생성
            if not (spy.get("last_date") or "").startswith("2026-08-07"):
                continue
            if not spy.get("stale"):
                print(f"[repair] {doc_id} 미국 데이터 이미 신선 — 스킵")
                continue
            print(f"[repair] {doc_id} 재생성 (금요 미국 stale 오판 교정)")
            brief = await generate_market_brief(brief_type, as_of=as_of)
            save_market_brief(brief)
            spy2 = ((brief.get("market_data") or {}).get("미국") or {}).get("SPY") or {}
            print(
                f"[repair] 완료 {doc_id} SPY stale={spy2.get('stale')} "
                f"last={spy2.get('last_date')} SIGNAL:{brief.get('signal')}"
            )
    except Exception as e:
        print(f"[repair] kr weekend-stale 실패: {e}")


@app.on_event("startup")
async def startup():
    ensure_indexes()
    print("[db] 인덱스 확인 완료")
    try:
        migrate_brief_types()
    except Exception as e:
        print(f"[db] 시황 타입 마이그레이션 실패: {e}")
    asyncio.create_task(_repair_bad_us_close_0807())
    asyncio.create_task(_repair_kr_briefs_weekend_stale())

@app.get("/performance/tracker")
async def get_performance_tracker(
    limit: int = 30,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """과거 분석 시그널 vs 현재 가격 자동 비교"""
    import yfinance as yf

    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")

    user_id = user.get("sub", "")
    analyses = get_user_analyses(user_id, limit=limit)

    results = []
    for doc in analyses:
        ticker      = doc.get("ticker", "")
        signal      = doc.get("signal", "")
        entry_price = doc.get("current_price")
        data_date   = doc.get("data_date") or (doc.get("created_at", "")[:10])

        if not ticker or not entry_price:
            continue

        current_price = None
        try:
            hist = yf.Ticker(ticker).history(period="2d")
            if hist is not None and not hist.empty:
                current_price = round(float(hist["Close"].iloc[-1]), 2)
        except Exception:
            pass

        if not current_price:
            continue

        pnl_pct = round((current_price - entry_price) / entry_price * 100, 2)

        is_correct = None
        if signal == "BUY"  and pnl_pct > 0:   is_correct = True
        if signal == "BUY"  and pnl_pct < -5:  is_correct = False
        if signal == "SELL" and pnl_pct < 0:   is_correct = True
        if signal == "SELL" and pnl_pct > 5:   is_correct = False

        results.append({
            "ticker":        ticker,
            "signal":        signal,
            "data_date":     data_date,
            "entry_price":   entry_price,
            "current_price": current_price,
            "pnl_pct":       pnl_pct,
            "is_correct":    is_correct,
            "doc_id":        str(doc.get("_id", "")),
        })

    total   = len(results)
    correct = sum(1 for r in results if r["is_correct"] is True)
    wrong   = sum(1 for r in results if r["is_correct"] is False)

    return {
        "results": results,
        "summary": {
            "total":        total,
            "correct":      correct,
            "wrong":        wrong,
            "accuracy_pct": round(correct / total * 100, 1) if total else 0,
            "avg_pnl_pct":  round(sum(r["pnl_pct"] for r in results) / total, 2) if total else 0,
        },
    }


# ── Phase 1 Baseline: 고정 horizon 사후성과 ────────────────
def _run_baseline_backfill(limit: int = 5000, save_report: bool = True) -> dict:
    """analyses → signal_outcomes 재계산 + 성적표. 반환 뒤 주가 캐시를 놓는다."""
    try:
        return _run_baseline_backfill_body(limit, save_report)
    finally:
        release_job_memory()


def _run_baseline_backfill_body(limit: int = 5000, save_report: bool = True) -> dict:
    docs = list_analyses_for_backfill(limit=limit)
    outcomes = []
    for doc in docs:
        try:
            o = outcome_from_analysis_doc(doc)
            if o and o.get("analysis_id"):
                upsert_signal_outcome(o)
                outcomes.append(o)
        except Exception as e:
            print(f"[baseline] backfill error {doc.get('_id')}: {e}")
    report = summarize_baseline(outcomes)
    report_id = None
    if save_report:
        report_id = save_baseline_report(report, source="scheduler_or_api")
    return {
        "n_docs": len(docs),
        "n_outcomes": len(outcomes),
        "report_id": report_id,
        "report": report,
        "engine_version": ENGINE_VERSION,
    }


@app.get("/baseline/report")
async def get_baseline_report(
    refresh: bool = False,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """Baseline 성적표. refresh=true면 outcomes로 재집계(가격 재다운로드 없음)."""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")

    if not refresh:
        latest = get_latest_baseline_report()
        if latest:
            return latest

    outcomes = list_signal_outcomes(engine_version=ENGINE_VERSION)
    if not outcomes:
        raise HTTPException(status_code=404, detail="signal_outcomes 없음 — /baseline/backfill 먼저 실행")
    report = summarize_baseline(outcomes)
    rid = save_baseline_report(report, source="api_refresh")
    return {"_id": rid, "report": report, "engine_version": ENGINE_VERSION}


@app.get("/baseline/outcomes")
async def get_baseline_outcomes(
    signal: Optional[str] = None,
    limit: int = 500,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    return {
        "engine_version": ENGINE_VERSION,
        "items": list_signal_outcomes(signal=signal, engine_version=ENGINE_VERSION, limit=limit),
    }


@app.post("/baseline/backfill")
async def post_baseline_backfill(
    limit: int = 5000,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """전체 analyses 사후성과 재계산 (관리자 권장, 수 분 소요 가능)."""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    if ADMIN_EMAIL and user.get("email") != ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="관리자만 실행 가능")

    result = await asyncio.to_thread(_run_baseline_backfill, limit, True)
    return result


@app.get("/features/{analysis_id}")
async def get_features_by_id(
    analysis_id: str,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    doc = get_signal_features(analysis_id)
    if not doc:
        raise HTTPException(status_code=404, detail="features 없음")
    return doc


@app.get("/features")
async def list_features(
    ticker: Optional[str] = None,
    limit: int = 100,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    return {
        "features_version": FEATURES_VERSION,
        "items": list_signal_features(
            ticker=ticker, features_version=FEATURES_VERSION, limit=limit
        ),
    }


@app.post("/features/backfill")
async def post_features_backfill(
    limit: int = 5000,
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """analyses → signal_features 백필 (관리자)."""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    if ADMIN_EMAIL and user.get("email") != ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="관리자만 실행 가능")

    def _job():
        try:
            return _features_backfill_body(limit)
        finally:
            release_job_memory()

    return await asyncio.to_thread(_job)


def _features_backfill_body(limit: int) -> dict:
    from signal_features import features_from_analysis_doc, clear_feature_cache
    clear_feature_cache()
    docs = list_analyses_for_backfill(limit=limit)
    ok, err = 0, 0
    for doc in docs:
        try:
            feat = features_from_analysis_doc(doc)
            upsert_signal_features(feat)
            ok += 1
        except Exception as e:
            err += 1
            print(f"[features] backfill fail {doc.get('ticker')}: {e}")
    return {"n_docs": len(docs), "ok": ok, "errors": err, "features_version": FEATURES_VERSION}


@app.get("/engine/config")
async def get_engine_config(
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """Walk-forward로 학습된 threshold·calibration 설정."""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    from signal_calibration import load_engine_config
    cfg = load_engine_config()
    if not cfg:
        raise HTTPException(status_code=404, detail="engine_config.json 없음 — scripts/train_engine.py 실행")
    return cfg


@app.get("/engine/report")
async def get_engine_report(
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """엔진 vs Baseline 요약 (config에 저장된 walk-forward OOS)."""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    from signal_calibration import load_engine_config
    cfg = load_engine_config()
    if not cfg:
        raise HTTPException(status_code=404, detail="engine_config.json 없음")
    return {
        "engine_version": cfg.get("engine_version"),
        "trained_at": cfg.get("trained_at"),
        "thresholds": cfg.get("thresholds"),
        "walk_forward_oos": (cfg.get("walk_forward") or {}).get("oos"),
        "in_sample": cfg.get("in_sample"),
        "calibration": cfg.get("calibration"),
        "n_rows": cfg.get("n_rows"),
    }


@app.post("/engine/retrain")
async def post_engine_retrain(
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    """Mongo features×outcomes로 Walk-forward 재학습 (관리자)."""
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    if ADMIN_EMAIL and user.get("email") != ADMIN_EMAIL:
        raise HTTPException(status_code=403, detail="관리자만 실행 가능")

    def _job():
        try:
            return _engine_retrain_body()
        finally:
            release_job_memory()

    return await asyncio.to_thread(_job)


def _engine_retrain_body() -> dict:
    from signal_calibration import train_engine
    from pathlib import Path
    features = list_signal_features(features_version=FEATURES_VERSION, limit=5000)
    outcomes = list_signal_outcomes(limit=5000)
    if len(features) < 20 or len(outcomes) < 20:
        return {"ok": False, "error": "features/outcomes 부족", "n_feat": len(features), "n_out": len(outcomes)}
    path = Path(__file__).resolve().parent / "data" / "engine_config.json"
    cfg = train_engine(features, outcomes, path)
    run_id = None
    try:
        run_id = save_engine_training_run(cfg, source="api_retrain")
    except Exception as e:
        print(f"[engine] training history save failed: {e}")
    import signal_engine as se
    se._CONFIG_CACHE = None
    se._CONFIG_MTIME = None
    return {
        "ok": True,
        "engine_version": cfg.get("engine_version"),
        "thresholds": cfg.get("thresholds"),
        "deploy_flags": cfg.get("deploy_flags"),
        "oos": (cfg.get("walk_forward") or {}).get("oos"),
        "in_sample": cfg.get("in_sample"),
        "run_id": run_id,
        "path": str(path),
    }


def _run_daily_engine_learn() -> dict:
    """성과 백필 → feature 보강 → Walk-forward 재학습 (BUY 품질 최우선)."""
    try:
        return _run_daily_engine_learn_body()
    finally:
        release_job_memory()


def _run_daily_engine_learn_body() -> dict:
    from pathlib import Path
    from signal_calibration import train_engine
    from signal_features import features_from_analysis_doc, clear_feature_cache
    import signal_engine as se
    from analysis_feedback import score_pending_feedbacks

    print("[engine] daily learn: baseline backfill")
    base = _run_baseline_backfill(5000, True)

    print("[engine] daily learn: feedback outcome scoring")
    fb_score = {"checked": 0}
    try:
        fb_score = score_pending_feedbacks(min_age_days=10, limit=500)
        print(f"[engine] feedback scored={fb_score}")
    except Exception as e:
        print(f"[engine] feedback score failed: {e}")

    transition_stats = {}
    try:
        transition_stats = aggregate_transition_stats(limit=2000)
        print(
            f"[engine] transition_stats n={transition_stats.get('n_feedback')} "
            f"scored={transition_stats.get('n_scored')} "
            f"matrix_keys={len(transition_stats.get('matrix') or {})}"
        )
    except Exception as e:
        print(f"[engine] transition_stats failed: {e}")

    print("[engine] daily learn: feature backfill")
    clear_feature_cache()
    docs = list_analyses_for_backfill(limit=5000)
    feat_ok = feat_err = 0
    for doc in docs:
        try:
            feat = features_from_analysis_doc(doc)
            upsert_signal_features(feat)
            feat_ok += 1
        except Exception as e:
            feat_err += 1
            if feat_err <= 5:
                print(f"[engine] feature fail {doc.get('ticker')}: {e}")

    features = list_signal_features(limit=5000)
    outcomes = list_signal_outcomes(limit=5000)
    if len(features) < 20 or len(outcomes) < 20:
        return {
            "ok": False,
            "error": "insufficient data",
            "n_feat": len(features),
            "n_out": len(outcomes),
            "baseline": base,
            "feedback_score": fb_score,
            "transition_stats": transition_stats,
        }

    path = Path(__file__).resolve().parent / "data" / "engine_config.json"
    cfg = train_engine(features, outcomes, path)
    # 전환 통계를 config에 첨부 (임계값 강제 변경 없이 관측용)
    try:
        cfg["transition_stats"] = transition_stats
        path.write_text(
            __import__("json").dumps(cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        print(f"[engine] transition_stats write failed: {e}")

    run_id = None
    try:
        run_id = save_engine_training_run(cfg, source="daily_scheduler")
    except Exception as e:
        print(f"[engine] training history save failed: {e}")

    se._CONFIG_CACHE = None
    se._CONFIG_MTIME = None

    oos = (cfg.get("walk_forward") or {}).get("oos") or {}
    flags = cfg.get("deploy_flags") or {}
    print(
        f"[engine] daily learn done buy_enabled={flags.get('buy_enabled')} "
        f"buy_min={cfg.get('thresholds', {}).get('buy_min')} "
        f"oos_buy={oos.get('buy_precision_pct')}% n={oos.get('n_buy')} "
        f"run={run_id}"
    )
    return {
        "ok": True,
        "run_id": run_id,
        "thresholds": cfg.get("thresholds"),
        "deploy_flags": flags,
        "oos": oos,
        "n_feat": len(features),
        "n_out": len(outcomes),
        "baseline_outcomes": base.get("n_outcomes"),
        "features_upserted": feat_ok,
        "feature_errors": feat_err,
        "feedback_score": fb_score,
        "transition_stats": transition_stats,
    }


@app.get("/engine/training/latest")
async def get_engine_training_latest(
    authorization: Optional[str] = Header(None),
    stockai_token: Optional[str] = Cookie(None),
):
    user = get_current_user(token=stockai_token, authorization=authorization)
    if not user:
        raise HTTPException(status_code=401, detail="로그인 필요")
    doc = get_latest_engine_training_run()
    if not doc:
        raise HTTPException(status_code=404, detail="학습 이력 없음")
    return doc


@app.on_event("startup")
async def start_scheduler():
    import pytz
    from datetime import datetime

    # ⚠️ timezone은 반드시 각 시장 현지 기준 — 서머타임 자동 처리
    #   (id, hour, minute, timezone)
    jobs = [
        ("kr_premarket", 8,  0,  "Asia/Seoul"),        # 한국 개장(09:00) 1시간 전
        ("kr_close",     16, 0,  "Asia/Seoul"),        # 한국 마감(15:30) 30분 후
        ("us_premarket", 8,  30, "America/New_York"),  # 미국 개장(09:30) 1시간 전
        ("us_close",     16, 30, "America/New_York"),  # 미국 마감(16:00) 30분 후
    ]
    for job_id, h, m, tz in jobs:
        scheduler.add_job(
            _run_brief,
            CronTrigger(hour=h, minute=m, day_of_week="mon-fri", timezone=tz),
            args=[job_id],
            id=job_id,
            replace_existing=True,
        )

    # Phase 1: US 마감 후 사후성과 백필 (매일 17:30 ET)
    async def _baseline_job():
        print("[baseline] daily backfill start")
        try:
            result = await asyncio.to_thread(_run_baseline_backfill, 5000, True)
            print(
                f"[baseline] done outcomes={result.get('n_outcomes')} "
                f"report={result.get('report_id')}"
            )
        except Exception as e:
            print(f"[baseline] daily backfill failed: {e}")

    scheduler.add_job(
        _baseline_job,
        CronTrigger(hour=17, minute=30, day_of_week="mon-fri", timezone="America/New_York"),
        id="baseline_backfill",
        replace_existing=True,
    )

    # Phase 6–8: 매일 자동 학습 (성과 채운 뒤 BUY 품질 최적화)
    async def _engine_learn_job():
        print("[engine] daily auto-learn start")
        try:
            result = await asyncio.to_thread(_run_daily_engine_learn)
            print(f"[engine] daily auto-learn result ok={result.get('ok')} "
                  f"buy_enabled={(result.get('deploy_flags') or {}).get('buy_enabled')}")
        except Exception as e:
            print(f"[engine] daily auto-learn failed: {e}")

    scheduler.add_job(
        _engine_learn_job,
        CronTrigger(hour=18, minute=0, day_of_week="mon-fri", timezone="America/New_York"),
        id="engine_daily_learn",
        replace_existing=True,
    )

    ig_token = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip()
    ig_user = os.getenv("INSTAGRAM_USER_ID", "").strip()
    ig_daily = os.getenv("INSTAGRAM_DAILY", "").strip().lower() in ("1", "true", "yes")
    if ig_daily and ig_token and ig_user:
        try:
            ig_hour = int(os.getenv("INSTAGRAM_POST_HOUR", "7"))
            ig_minute = int(os.getenv("INSTAGRAM_POST_MINUTE", "40"))
        except ValueError:
            ig_hour, ig_minute = 7, 40
        scheduler.add_job(
            _instagram_daily_job,
            CronTrigger(
                hour=ig_hour,
                minute=ig_minute,
                day_of_week="mon-fri",
                timezone="Asia/Seoul",
            ),
            id="instagram_daily",
            replace_existing=True,
        )
    else:
        print("[instagram] 매일 자동 게시는 꺼져 있음", flush=True)

    # 구버전/테스트 job 잔재 제거
    for old in ("premarket_brief", "closing_brief", "korea_close_brief",
                "premarket_brief_test"):
        try:
            scheduler.remove_job(old)
        except Exception:
            pass

    scheduler.start()
    for j in scheduler.get_jobs():
        print(f"[scheduler] {j.id} → next: {j.next_run_time}")

    asyncio.create_task(_instagram_test_once())

    async def _suspect_earnings_reconcile_job():
        from earnings import reconcile_all_suspect_earnings
        try:
            n = await asyncio.to_thread(reconcile_all_suspect_earnings, 40)
            if n:
                print(f"[scheduler] suspect earnings reconciled: {n} tickers")
        except Exception as e:
            print(f"[scheduler] suspect earnings reconcile failed: {e}")
        finally:
            release_job_memory()

    scheduler.add_job(
        _suspect_earnings_reconcile_job,
        CronTrigger(hour=6, minute=15, day_of_week="mon-sun", timezone="America/New_York"),
        id="earnings_suspect_reconcile",
        replace_existing=True,
    )
    asyncio.create_task(_suspect_earnings_reconcile_job())

    # ── 재배포 후 누락된 오늘 시황 자동 보완 (현지 시각 기준) ──
    from datetime import timezone, timedelta as _td

    def _is_fresh(brief, hours=14):
        """UTC 기준 지정 시간 이내에 생성된 브리프인지 확인"""
        if not brief:
            return False
        created = brief.get("created_at", "")
        if not created:
            return False
        try:
            from datetime import datetime as _dt
            bt = _dt.fromisoformat(created.replace("Z", "+00:00"))
            if bt.tzinfo is None:
                bt = bt.replace(tzinfo=timezone.utc)
            cutoff = datetime.now(timezone.utc) - _td(hours=hours)
            return bt > cutoff
        except Exception:
            return False

    def _mins(dt):
        return dt.hour * 60 + dt.minute

    now_kst = datetime.now(pytz.timezone("Asia/Seoul"))
    now_et  = datetime.now(pytz.timezone("America/New_York"))

    # (brief_type, 현지 now, 정규 생성 분(현지))
    backfill = [
        ("kr_premarket", now_kst, 8 * 60),
        ("kr_close",     now_kst, 16 * 60),
        ("us_premarket", now_et,  8 * 60 + 30),
        ("us_close",     now_et,  16 * 60 + 30),
    ]
    for bt, now_local, sched_min in backfill:
        if now_local.weekday() >= 5:
            continue
        if _mins(now_local) >= sched_min:
            latest = get_latest_market_brief(bt)
            if not _is_fresh(latest):
                print(f"[scheduler] 오늘 {bt} 시황 누락 감지 → 즉시 생성")
                asyncio.create_task(_run_brief(bt))


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
