# api/main.py
"""자동매매 엔진 제어 플레인. 엔진은 이 프로세스 안에서 /engine/start 호출 시에만
백그라운드 asyncio 태스크로 기동한다 (프로세스 부팅 시 자동시작 안 함).

실행: uvicorn api.main:app --port 8800
"""
import asyncio
from datetime import datetime
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from core import (
    analytics, db, discovery, discovery_signals, discovery_sources, kis_domestic, portfolio_agent,
    kr_sell_shadow, reconciliation, signal_engine,
)
from core.config import (
    get_effective_domestic_only, get_effective_proxy_trading, set_effective_proxy_trading, settings,
)
from core.engine import CYCLE_INTERVAL_SEC, TradingEngine
from core.ledger import service as ledger
from core.lock import EngineAlreadyRunningError
from core.portfolio_scheduler import PortfolioScheduler
from core.risk import RiskManager

engine = TradingEngine()
# TradingEngine과 별개의 라이프사이클로 도는 AI 포트폴리오 에이전트 트리거 루프.
# engine.client를 그대로 공유한다 (KIS 토큰 재발급마다 카카오톡 알림이 가므로, 별도
# 클라이언트를 새로 만들어 불필요한 토큰을 추가 발급받지 않기 위함).
portfolio_scheduler = PortfolioScheduler(
    engine.client, engine._cycle_lock, lambda: engine.ws_client is not None and engine.ws_client.is_connected
)
from core.us_market.service import USMarketMonitorScheduler
us_scheduler = USMarketMonitorScheduler(client=engine.client)

# 국내 종목 한글명 캐시. 이름은 사실상 불변이므로 프로세스 수명 동안 재조회하지 않는다
# (엔진의 KIS 클라이언트를 그대로 재사용 — 대시보드 표시용으로 별도 토큰을 새로 발급하지 않기 위함).
_symbol_name_cache: dict[str, str] = {}

if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
# yfinance 내부의 404 HTTPError 및 quoteSummary 스크래핑 파싱 에러 노이즈 로그를 억제
logging.getLogger("yfinance").setLevel(logging.CRITICAL)
logger = logging.getLogger(__name__)
# create_task 결과를 참조로 붙잡아 두지 않으면 실행 도중 GC될 수 있다
_discovery_refresh_task: Optional[asyncio.Task] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_db()
    portfolio_scheduler.start()
    is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
    is_domestic_only = getattr(settings, "DOMESTIC_ONLY", False)
    if is_meritz and not is_domestic_only:
        us_scheduler.start()
    worker = asyncio.create_task(ledger.run(engine.client)) if settings.ORDER_LEDGER_ENABLED else None
    try:
        yield
    finally:
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await _shutdown_services(is_meritz and not is_domestic_only)


async def _shutdown_services(overseas: bool) -> None:
    if engine.is_running:
        await engine.stop()
    if overseas:
        await us_scheduler.stop()
    await portfolio_scheduler.stop()
    if engine.client is not None:
        await engine.client.close()


app = FastAPI(title="Finance Jarvis - KIS 자동매매 제어", lifespan=lifespan)


class AddSymbolRequest(BaseModel):
    symbol: str
    market: str = "domestic"
    exchange: Optional[str] = None  # market="overseas"일 때만: NASD/NYSE/AMEX 등


class SetWeightRequest(BaseModel):
    symbol: str
    weight: float


class DecideProposalRequest(BaseModel):
    approve: bool


class AddCandidateRequest(BaseModel):
    symbol: str
    name: Optional[str] = None  # 대조용 - 생략 시 KIS 조회 결과를 그대로 신뢰


class SchedulerToggleRequest(BaseModel):
    enabled: Optional[bool] = None
    auto_apply: Optional[bool] = None


class DomesticOnlyRequest(BaseModel):
    domestic_only: bool


class ProxyTradingRequest(BaseModel):
    enabled: bool



@app.post("/engine/start")
async def start_engine():
    try:
        await engine.start()
        conn = await db.get_connection()
        try:
            await db.set_state(conn, "manual_resume_required", "0")
        finally:
            await conn.close()
    except EngineAlreadyRunningError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:  # 실전투자 이중가드 미충족 등
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "started"}


@app.post("/engine/stop")
async def stop_engine():
    await engine.stop()
    return {"status": "stopped"}


@app.post("/engine/kill")
async def kill_engine():
    """비상정지: 신규주문 차단 + 미체결 주문 전량취소 + 정지."""
    result = await engine.kill()
    if result["failed"] or result["remaining"] != []:
        raise HTTPException(503, detail={"status": "stopped_check_orders", **result})
    return {"status": "killed", **result}


@app.post("/engine/clear-kill-switch")
async def clear_kill_switch():
    """자동 복구는 없다 — 사람이 명시적으로 호출해야만 kill switch가 해제된다."""
    conn = await db.get_connection()
    try:
        await RiskManager(conn).clear_kill_switch()
    finally:
        await conn.close()
    return {"status": "kill_switch_cleared"}


@app.get("/health")
@app.get("/")
async def health_check():
    """헬스체크 및 서비스 상태 엔드포인트."""
    return {
        "status": "ok",
        "app": "Finance Jarvis",
        "profile": settings.PROFILE_NAME,
        "engine_running": engine.is_running,
    }


@app.get("/engine/ledger")
async def ledger_report():
    conn = await db.get_connection()
    try:
        result = await ledger.report(conn)
        if engine.is_meritz:
            from core.us_market import allocation
            if allocation.enabled():
                result["us_ledger_blocks"] = await allocation.ledger_blocks(conn)
                result["us_last_block"] = json.loads(await db.get_state(conn, "us_rebalance_block") or "{}")
        return result
    finally:
        await conn.close()


@app.get("/engine/status")
async def engine_status():
    conn = await db.get_connection()
    try:
        heartbeat_at = await db.get_state(conn, "heartbeat_at")
        last_ws = await db.get_state(conn, "last_ws_message_at")
        db_running = (await db.get_state(conn, "engine_running")) == "1"
        return {
            "profile_name": settings.PROFILE_NAME,
            "profile_display_name": settings.PROFILE_DISPLAY_NAME,
            "account_no": settings.KIS_ACCOUNT_NO,
            "api_port": settings.API_PORT,
            "front_port": settings.FRONT_PORT,
            "is_mock": settings.IS_MOCK,
            "engine_running": db_running and engine.is_running,
            "manual_resume_required": await db.get_state(conn, "manual_resume_required") == "1",
            "pid": await db.get_state(conn, "pid"),
            "heartbeat_age_sec": (time.time() - float(heartbeat_at)) if heartbeat_at else None,
            "ws_last_message_age_sec": (time.time() - float(last_ws)) if last_ws else None,
            "kill_switch_active": (await db.get_state(conn, "kill_switch_active")) == "1",
            "kill_switch_reason": await db.get_state(conn, "kill_switch_reason"),
        }
    finally:
        await conn.close()


@app.get("/engine/config")
async def get_config():
    """UI가 리스크/LLM 설정값을 보여주기 위한 읽기전용 엔드포인트. 비밀값(API 키 원문)은 노출하지 않는다."""
    conn = await db.get_connection()
    try:
        is_domestic = await get_effective_domestic_only(conn)
        is_proxy = await get_effective_proxy_trading(conn)
    finally:
        await conn.close()

    return {
        "is_mock": settings.IS_MOCK,
        "domestic_only": is_domestic,
        "proxy_trading_enabled": is_proxy,
        "cycle_interval_sec": CYCLE_INTERVAL_SEC,
        "us_managed_allocation": settings.US_MANAGED_ALLOCATION,
        "us_strategy_mode": settings.us_strategy_mode if settings.BROKER == "meritz" else None,
        "us_allocation": {
            "core": settings.US_CORE_BUDGET_PCT,
            "income": settings.US_INCOME_BUDGET_PCT,
            "sgov_floor": settings.US_SGOV_FLOOR_PCT,
        } if settings.us_allocation_enabled else None,
        "us_core_position_cap": settings.US_CORE_POSITION_CAP,
        "us_rebalance_sessions": settings.US_REBALANCE_TRADING_DAYS,
        "profit_protection": {
            "rebuy_pause": settings.PROFIT_REBUY_PAUSE,
            "ratchet": settings.PROFIT_RATCHET,
            "trend_lock": settings.PROFIT_TREND_LOCK,
            "fast_scan": settings.PROFIT_FAST_SCAN,
        },
        "rebalance_band_pct": settings.REBALANCE_BAND_PCT,
        "max_position_pct": settings.MAX_POSITION_PCT,
        "max_order_notional_krw": settings.MAX_ORDER_NOTIONAL_KRW,
        "max_daily_loss_pct": settings.MAX_DAILY_LOSS_PCT,
        "order_cooldown_sec": settings.ORDER_COOLDOWN_SEC,
        "ws_staleness_threshold_sec": settings.WS_STALENESS_THRESHOLD_SEC,
        "llm_provider": settings.LLM_PROVIDER,
        "gemini_model": getattr(settings, "GEMINI_FAST_MODEL", None) or settings.GEMINI_MODEL,
        "gemini_fast_model": getattr(settings, "GEMINI_FAST_MODEL", None) or settings.GEMINI_MODEL,
        "gemini_smart_model": getattr(settings, "GEMINI_SMART_MODEL", None) or settings.GEMINI_MODEL,
        "gemini_fallback_model": getattr(settings, "GEMINI_FAST_FALLBACK_MODEL", None) or settings.GEMINI_FALLBACK_MODEL,
        "open_jev_mode": getattr(settings, "OPEN_JEV_MODE", "off"),
        "open_jev_model": getattr(settings, "OPEN_JEV_MODEL", "laya-router"),
        "gemini_configured": bool(settings.GEMINI_API_KEY),
        "news_lookback_hours": settings.NEWS_LOOKBACK_HOURS,
        "news_max_articles_per_symbol": settings.NEWS_MAX_ARTICLES_PER_SYMBOL,
        "stop_loss_pct": settings.STOP_LOSS_PCT,
        "trailing_take_profit_pct": settings.TRAILING_TAKE_PROFIT_PCT,
        "swing_signal_threshold": signal_engine.SWING_SIGNAL_THRESHOLD,
        "swing_trade_max_equity_fraction": signal_engine.SWING_TRADE_MAX_EQUITY_FRACTION,
        "band_ceiling_buffer_pct": signal_engine.BAND_CEILING_BUFFER_PCT,
        "intraday_bar_minutes": settings.INTRADAY_BAR_MINUTES,
        "intraday_lookback_calendar_days": settings.INTRADAY_LOOKBACK_CALENDAR_DAYS,
        "enable_fundamental_valuation": settings.ENABLE_FUNDAMENTAL_VALUATION,
        "ai_rebalance_max_turnover_pct": settings.AI_REBALANCE_MAX_TURNOVER_PCT,
        "ai_rebalance_max_weight_delta_pct": settings.AI_REBALANCE_MAX_WEIGHT_DELTA_PCT,
        "ai_rebalance_max_symbols_added": settings.AI_REBALANCE_MAX_SYMBOLS_ADDED,
        "ai_rebalance_max_symbols_removed": settings.AI_REBALANCE_MAX_SYMBOLS_REMOVED,
        "ai_rebalance_min_symbol_weight_pct": settings.AI_REBALANCE_MIN_SYMBOL_WEIGHT_PCT,
        "ai_rebalance_max_portfolio_symbols": settings.AI_REBALANCE_MAX_PORTFOLIO_SYMBOLS,
        "discovery_top_n": settings.DISCOVERY_TOP_N,
        "discovery_min_score": settings.DISCOVERY_MIN_SCORE,
        "ai_rebalance_min_interval_sec": settings.AI_REBALANCE_MIN_INTERVAL_SEC,
        "ai_rebalance_periodic_interval_days": settings.AI_REBALANCE_PERIODIC_INTERVAL_DAYS,
        "ai_rebalance_drift_trigger_buffer_pct": settings.AI_REBALANCE_DRIFT_TRIGGER_BUFFER_PCT,
        "ai_rebalance_news_trigger_strength": settings.AI_REBALANCE_NEWS_TRIGGER_STRENGTH,
        "ai_rebalance_discovery_trigger_score": settings.AI_REBALANCE_DISCOVERY_TRIGGER_SCORE,
        "risk_free_rate_annual": settings.RISK_FREE_RATE_ANNUAL,
        "winddown_max_days": settings.WINDDOWN_MAX_DAYS,
    }


@app.post("/engine/domestic-only")
async def set_domestic_only(req: DomesticOnlyRequest):
    """국내 전용 모드를 켜거나 끈다 (Streamlit 프론트 토글 연동)."""
    conn = await db.get_connection()
    try:
        await db.set_state(conn, "domestic_only", "1" if req.domestic_only else "0")
    finally:
        await conn.close()
    return {"status": "ok", "domestic_only": req.domestic_only}


@app.post("/engine/proxy-trading")
async def set_proxy_trading(req: ProxyTradingRequest):
    """해외 종목 발굴 ➔ 국내 대체 ETF 대리 매매 모드를 켜거나 끈다 (Streamlit 토글 연동)."""
    conn = await db.get_connection()
    try:
        await set_effective_proxy_trading(conn, req.enabled)
    finally:
        await conn.close()
    return {"status": "ok", "proxy_trading_enabled": req.enabled}


@app.get("/engine/proxy-mappings")
async def get_proxy_mappings_api():
    """현재 정의된 해외 종목 ↔ 국내 대체 ETF 매핑 정보 조회."""
    from core import proxy_mapping
    return proxy_mapping.load_proxy_mappings()



@app.post("/portfolio/symbols")
async def add_symbol(req: AddSymbolRequest):
    sym = req.symbol.strip()
    if not sym or " " in sym or any("\uac00" <= ch <= "\ud7a3" for ch in sym):
        raise HTTPException(
            status_code=400,
            detail=f"유효하지 않은 종목코드입니다: '{req.symbol}'. 종목명이 아닌 6자리 종목코드(예: 005930)를 입력하세요."
        )
    conn = await db.get_connection()
    try:
        is_domestic = await get_effective_domestic_only(conn)
        if is_domestic and req.market != "domestic":
            raise HTTPException(status_code=400, detail="국내 전용 모드(DOMESTIC_ONLY)라 해외 종목은 등록할 수 없습니다")
        if settings.US_CORE_SGOV_ENABLED and req.market == "overseas":
            from core.us_market.rebalance import verify_core_addition
            await verify_core_addition(sym)
        await db.add_portfolio_symbol(conn, sym, req.market, req.exchange)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await conn.close()
    return {"status": "added", "symbol": sym}



@app.get("/portfolio/symbols")
async def list_symbols():
    conn = await db.get_connection()
    try:
        return await db.list_portfolio_symbols(conn)
    finally:
        await conn.close()


@app.delete("/portfolio/symbols/{symbol}")
async def remove_symbol(symbol: str):
    """포트폴리오에서 종목을 삭제한다. 즉시 매도하지 않는다.

    보유분이 없으면 바로 제거한다. 보유분이 있으면 목표비중을 0으로 내려 신규매수를 막고
    "정리 대기"로 표시한다 — 엔진이 매도 신호가 오거나 WINDDOWN_MAX_DAYS가 지나면 전량 매도하고,
    잔고에서 사라진 것을 확인한 뒤 포트폴리오에서 완전히 제거한다."""
    conn = await db.get_connection()
    try:
        rows = {r["symbol"]: r for r in await db.list_portfolio_symbols(conn)}
        if symbol not in rows:
            raise HTTPException(status_code=404, detail=f"등록된 종목이 아닙니다: {symbol}")
        position = await db.get_position(conn, symbol)
        if settings.US_CORE_SGOV_ENABLED:
            from core.us_market.rebalance import remove_us_portfolio_symbol
            try:
                await remove_us_portfolio_symbol(conn, symbol, winddown=True)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"status": "winding_down", "symbol": symbol, "qty": position["qty"] if position else None}
        # 해외 종목은 관리 중일 때만 잔고가 동기화되어 positions가 낡았을 수 있으므로 0이어도 믿지 않는다 —
        # 정리 대기로 넘기고, 엔진이 실제 잔고를 보고 보유가 없으면 제거한다.
        if rows[symbol]["market"] != "overseas" and (not position or float(position["qty"] or 0) <= 0):
            await db.finish_symbol_removal(conn, symbol)
            return {"status": "removed", "symbol": symbol}

        proposal_id = await db.propose_target_weight(
            conn, symbol, 0.0, proposed_by="manual", rationale="사용자 삭제 - 정리 대기(매도 신호 시 전량 매도)",
        )
        await db.decide_target_weight(conn, proposal_id, approve=True)
        await db.start_symbol_winddown(conn, symbol)
    finally:
        await conn.close()
    return {"status": "winding_down", "symbol": symbol, "qty": position["qty"] if position else None}


@app.post("/portfolio/weights")
async def set_weight(req: SetWeightRequest):
    """Phase 1: 목표비중을 수동으로 입력 -> 즉시 승인 (LLM 제안/승인 워크플로는 Phase 2)."""
    conn = await db.get_connection()
    try:
        if settings.US_CORE_SGOV_ENABLED:
            from core.us_market.rebalance import add_us_portfolio_symbol, remove_us_portfolio_symbol
            if req.weight == 0:
                await remove_us_portfolio_symbol(conn, req.symbol, winddown=True)
            else:
                await add_us_portfolio_symbol(conn, req.symbol, req.weight)
        else:
            proposal_id = await db.propose_target_weight(conn, req.symbol, req.weight, proposed_by="manual")
            await db.decide_target_weight(conn, proposal_id, approve=True)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await conn.close()
    return {"status": "approved", "symbol": req.symbol, "weight": req.weight}


@app.get("/portfolio/weights")
async def get_weights(market: Optional[str] = None):
    conn = await db.get_connection()
    try:
        active = await db.get_active_target_weights(conn)
        is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
        cur = await conn.execute("SELECT symbol, market FROM portfolio_symbols")
        rows = await cur.fetchall()
        market_by_sym = {r["symbol"].upper(): r["market"] for r in rows}

        target_market = market
        if target_market is None:
            target_market = "overseas" if is_meritz else "domestic"

        filtered = {}
        for sym, w in active.items():
            sym_u = sym.upper()
            m = market_by_sym.get(sym_u)
            if not m:
                m = "domestic" if (len(sym) == 6 and sym[:5].isdigit()) else "overseas"
            if target_market == "all" or m == target_market:
                filtered[sym] = w
        return filtered
    finally:
        await conn.close()


@app.post("/portfolio/weights/propose")
async def propose_weights_via_llm():
    """AI 포트폴리오 에이전트에게 현재 활성 포트폴리오의 재비중 초안을 요청한다
    (core/portfolio_agent.py — 비중/평단 등 실제 맥락을 넘겨 propose_portfolio_changes를 호출).

    응답은 rebalance_events에 감사로그로 남고, 검증을 통과한 경우에만 PROPOSED 상태의
    target_weights 행이 생성된다. 사람이 /portfolio/rebalance-events/{id}/decide로
    승인해야만 active_target_weights에 반영되어 실제 매매에 쓰인다 (approval_gated 고정).
    """
    if not settings.GEMINI_API_KEY:
        raise HTTPException(status_code=400, detail="GEMINI_API_KEY가 설정되지 않았습니다.")

    conn = await db.get_connection()
    try:
        result = await portfolio_agent.propose_rebalance(conn, client=engine.client, trigger_type="MANUAL")
        if result["status"] != "PROPOSED":
            raise HTTPException(status_code=422, detail=result.get("reason", result["status"]))
        return {
            "status": "proposed",
            "event_id": result["event_id"],
            "proposal_ids": result["proposal_ids"],
            "adds": result.get("adds", []),
            "removes": result.get("removes", []),
            "rationale": result.get("rationale", ""),
        }
    finally:
        await conn.close()


@app.get("/decisions/kr-sell-shadow")
async def kr_sell_shadow_report(limit: int = 50):
    conn = await db.get_connection()
    try:
        return await kr_sell_shadow.report(conn, limit=max(1, min(limit, 200)))
    finally:
        await conn.close()


@app.get("/portfolio/rebalance-events")
async def list_rebalance_events(limit: int = 50):
    """AI 포트폴리오 에이전트의 리밸런싱 제안 이력 (감사로그 — 승인/거부와 무관하게 전부 기록됨)."""
    conn = await db.get_connection()
    try:
        return await db.list_rebalance_events(conn, limit)
    finally:
        await conn.close()


@app.post("/portfolio/rebalance-events/{event_id}/decide")
async def decide_rebalance_event(event_id: int, req: DecideProposalRequest):
    """이벤트에 묶인 비중변경 + 종목추가/제외를 한 번에 승인/거부한다 (개별 종목 단위인
    /portfolio/weights/proposals/{id}/decide와 달리, 종목 추가가 걸린 제안은 반드시 이
    엔드포인트로 승인해야 portfolio_symbols에도 함께 반영된다)."""
    conn = await db.get_connection()
    try:
        try:
            await db.apply_rebalance_event(conn, event_id, req.approve, decided_by="human", client=engine.client)
        except db.RebalanceConflict as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    finally:
        await conn.close()
    return {"status": "approved" if req.approve else "rejected", "event_id": event_id}


@app.get("/portfolio/weights/proposals")
async def list_weight_proposals():
    conn = await db.get_connection()
    try:
        return await db.get_pending_weight_proposals(conn)
    finally:
        await conn.close()


@app.post("/portfolio/weights/proposals/{proposal_id}/decide")
async def decide_weight_proposal(proposal_id: int, req: DecideProposalRequest):
    conn = await db.get_connection()
    try:
        await db.decide_target_weight(conn, proposal_id, req.approve)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        await conn.close()
    return {"status": "approved" if req.approve else "rejected", "proposal_id": proposal_id}


@app.get("/portfolio/symbol-names")
async def get_symbol_names():
    """국내 종목의 코드->한글종목명 매핑 (대시보드 표시용, 매매 로직과 무관).

    이름은 DB(종목 마스터 -> 후보 풀)에서 먼저 찾고, 거기에 없는 종목만 KIS 시세 조회로 보충한다.
    예전엔 KIS 호출에만 의존해서, 호출이 실패하면(장외/레이트리밋/토큰) 이름이 통째로 빈칸이 됐다.
    비활성 종목과 보유(positions) 종목도 포함한다.
    """
    conn = await db.get_connection()
    try:
        portfolio_rows = await db.list_all_portfolio_symbols(conn)
        positions = await db.get_positions(conn)
        master = await db.get_stock_master(conn)
        cur = await conn.execute("SELECT symbol, name FROM candidate_universe WHERE name IS NOT NULL AND name != ''")
        candidate_names = {r["symbol"]: r["name"] for r in await cur.fetchall()}
    finally:
        await conn.close()

    wanted = {r["symbol"] for r in portfolio_rows if r["market"] == "domestic"}
    wanted |= {sym for sym, p in positions.items() if p.get("currency") == "KRW"}
    names: dict[str, str] = {}
    for symbol in wanted:
        name = (master.get(symbol) or {}).get("name") or candidate_names.get(symbol) or _symbol_name_cache.get(symbol)
        if name:
            names[symbol] = name
    for symbol in wanted - names.keys():  # DB에 없는 종목(드묾)만 KIS로 보충
        try:
            price_info = await kis_domestic.get_price(engine.client, symbol)
            name = price_info.get("hts_kor_isnm")
            if name:
                _symbol_name_cache[symbol] = names[symbol] = name
        except Exception:
            pass
    return names


@app.get("/portfolio/positions")
async def get_positions():
    conn = await db.get_connection()
    try:
        return await db.get_positions(conn)
    finally:
        await conn.close()


@app.post("/portfolio/positions/sync")
async def sync_positions():
    """한투 API로부터 최신 잔고를 즉시 재조회하여 positions 테이블을 강제 재동기화한다 (더블 체크)."""
    conn = await db.get_connection()
    try:
        await reconciliation.reconcile_positions(engine.client, conn)
        return await db.get_positions(conn)
    finally:
        await conn.close()


@app.get("/portfolio/performance")
async def get_portfolio_performance():
    """보유종목의 성과/리스크/기술 지표(ROI/CAGR/MDD/변동성/샤프/소티노/베타 + RSI/MACD/CCI/BB%B).
    AI 리밸런싱 제안이 LLM에 넘기는 것과 같은 지표를 대시보드 표시용으로 재사용한다
    (매매 판단(signal_engine.decide)에는 전혀 관여하지 않음). 종목마다 일봉 조회가 있어
    보유종목이 많으면 시간이 걸릴 수 있다."""
    conn = await db.get_connection()
    try:
        return await portfolio_agent.get_portfolio_performance(conn, client=engine.client)
    finally:
        await conn.close()


@app.get("/decisions/recent")
async def recent_decisions(limit: int = 50):
    conn = await db.get_connection()
    try:
        return await db.get_recent_decisions(conn, limit)
    finally:
        await conn.close()


# --- 분석 대시보드(app.py)용 읽기 전용 조회. 계산은 core/analytics.py, 여기서는 얇게 감싼다. ---

async def _with_conn(fn, *args, **kwargs):
    conn = await db.get_connection()
    try:
        return await fn(conn, *args, **kwargs)
    finally:
        await conn.close()


@app.get("/analytics/overview")
async def analytics_overview(days: int = 30, refresh: bool = False, fetch_prices: bool = True):
    """성과 오버뷰: KPI + 종목별 요약 + 날짜별 포트폴리오 + 종목x날짜 행렬.
    refresh=true면 일봉 캐시를 무시하고 KIS에서 다시 받는다 (모의계좌는 1 req/s라 오래 걸릴 수 있음)."""
    return await _with_conn(analytics.build_overview, engine.client, days=days, refresh=refresh, fetch_prices=fetch_prices)


@app.get("/analytics/realized")
async def analytics_realized(start: str, end: str, symbol: Optional[str] = None):
    return await _with_conn(analytics.build_realized, start, end, symbol)


@app.get("/analytics/prices")
async def analytics_prices(symbol: str, interval: str = "1d", days: int = 60):
    if interval not in ("1d", "30m"):
        raise HTTPException(status_code=422, detail="interval은 1d 또는 30m 입니다")
    return await _with_conn(analytics.get_prices, engine.client, symbol, interval, days)


@app.get("/analytics/decisions")
async def analytics_decisions(start: str, end: str, symbol: Optional[str] = None, include_noop: bool = False):
    return await _with_conn(analytics.list_decisions, symbol, start, end, include_noop)


@app.get("/analytics/decisions/{decision_id}")
async def analytics_decision_detail(decision_id: int):
    row = await _with_conn(analytics.get_decision_detail, decision_id)
    if row is None:
        raise HTTPException(status_code=404, detail="해당 결정 기록이 없습니다")
    return row


@app.get("/analytics/rebalance-history")
async def analytics_rebalance_history(limit: int = 50, with_returns: bool = False):
    return await _with_conn(analytics.build_rebalance_history, engine.client, limit=limit, with_returns=with_returns)


@app.get("/analytics/execution-quality")
async def analytics_execution_quality(days: int = 30):
    """P0-4: 자동 주문 vs 수동 매매 실행 품질(기준가 기록률, 시세 나이, 슬리피지 bps, 비용)."""
    return await _with_conn(analytics.build_execution_quality, days=days)


@app.get("/analytics/twr")
async def analytics_twr(start_date: Optional[str] = None, end_date: Optional[str] = None):
    """P1-5: 증권사 대조 일일 순자산 + 외부 현금흐름 기반 GIPS 시간가중수익률(TWR)."""
    from core import pnl
    market = "overseas" if settings.BROKER.lower() == "meritz" else "domestic"

    async def _calc(conn):
        navs = await db.list_daily_nav_snapshots(conn, market, start_date=start_date, end_date=end_date)
        flows = await db.list_cash_flows(conn, market, start_date=start_date, end_date=end_date)
        return {"market": market, **pnl.compute_gips_twr(navs, flows)}

    return await _with_conn(_calc)


@app.get("/analytics/exposure-stress")
async def analytics_exposure_stress(fx_rate: float = 1400.0):
    """P1-5: 현재 계좌의 단일 종목 집중·스트레스 테스트."""
    from core.exposure_stress import AccountExposureInput, HoldingExposure, analyze_consolidated_exposure

    async def _calc(conn):
        is_usd = settings.BROKER.lower() == "meritz" or settings.PROFILE_NAME.lower() == "meritz"
        positions = await db.get_positions(conn)
        holdings = []
        holdings_val = 0.0
        for sym, p in positions.items():
            q = float(p.get("qty") or 0.0)
            px = float(p.get("avg_price") or 0.0)
            if q <= 0:
                continue
            mv = q * px
            holdings_val += mv
            holdings.append(HoldingExposure(symbol=sym, market_value_local=mv, qty=q))
        last_nav = await db.get_state(conn, "cf_last_nav")
        nav_local = float(last_nav) if last_nav and float(last_nav) > holdings_val else holdings_val
        acc = AccountExposureInput(
            account_name=settings.PROFILE_NAME or ("meritz" if is_usd else "domestic"),
            currency="USD" if is_usd else "KRW",
            nav_local=nav_local,
            fx_to_krw=float(fx_rate) if is_usd else 1.0,
            holdings=holdings,
        )
        return analyze_consolidated_exposure([acc])

    return await _with_conn(_calc)


@app.get("/portfolio/override-policies")
async def get_override_policies():
    """P1-3: 종목별 수동 개입·처분 담당자·수동 매도 후 재진입 정책 목록."""
    return await _with_conn(db.list_symbol_override_policies)


@app.put("/portfolio/override-policies/{symbol}")
async def put_override_policy(symbol: str, payload: dict):
    """P1-3: 종목별 수동 개입·재진입 제어 정책 설정."""
    market = str(payload.get("market") or ("overseas" if settings.BROKER.lower() == "meritz" else "domestic"))
    return await _with_conn(
        db.upsert_symbol_override_policy,
        symbol,
        market=market,
        disposal_owner=str(payload.get("disposal_owner") or "AGENT"),
        allow_new_buy=bool(payload.get("allow_new_buy", True)),
        allow_reentry_after_manual_sell=bool(payload.get("allow_reentry_after_manual_sell", False)),
        expires_at=payload.get("expires_at"),
        reason=payload.get("reason"),
    )


@app.delete("/portfolio/override-policies/{symbol}")
async def remove_override_policy(symbol: str):
    await _with_conn(db.delete_symbol_override_policy, symbol)
    return {"deleted": symbol.strip().upper()}


@app.post("/discovery/seed")
async def seed_discovery_universe():
    """data/candidate_universe_seed.json을 KIS로 검증하며 candidate_universe에 적재한다.
    반려된 항목은 조용히 버려지지 않고 결과에 사유와 함께 반환된다."""
    conn = await db.get_connection()
    try:
        return await discovery.seed_candidate_universe(conn, engine.client)
    finally:
        await conn.close()


@app.get("/discovery/candidates")
async def list_discovery_candidates():
    conn = await db.get_connection()
    try:
        return await db.list_candidate_universe(conn)
    finally:
        await conn.close()


@app.post("/discovery/candidates")
async def add_discovery_candidate(req: AddCandidateRequest):
    """사용자가 후보 하나를 수동으로 추가한다 - 시드와 동일하게 KIS 실재성 검증을 거친다."""
    outcome = await discovery.validate_candidate_symbol(engine.client, req.symbol, claimed_name=req.name)
    if not outcome.ok:
        raise HTTPException(status_code=400, detail=outcome.reason)
    resolved_name = outcome.kis_name or req.name or req.symbol
    conn = await db.get_connection()
    try:
        await db.add_candidate_symbol(
            conn, req.symbol, name=resolved_name, universe_tag="MANUAL_WATCHLIST",
        )
    finally:
        await conn.close()
    return {"status": "added", "symbol": req.symbol, "name": resolved_name}


@app.delete("/discovery/candidates/{symbol}")
async def remove_discovery_candidate(symbol: str):
    """후보에서 뺀다. 동적 후보라도 다음 갱신에서 다시 켜지지 않는다 (다시 넣으려면 수동 추가)."""
    conn = await db.get_connection()
    try:
        removed = await db.disable_candidate_symbol(conn, symbol)
    finally:
        await conn.close()
    if not removed:
        raise HTTPException(status_code=404, detail=f"활성 후보 중에 {symbol} 없음")
    return {"status": "removed", "symbol": symbol}


async def _run_discovery_refresh() -> None:
    conn = await db.get_connection()
    try:
        await discovery_sources.refresh_dynamic_universe(conn, engine.client, trigger_type="MANUAL")
    except Exception:
        logger.exception("수동 종목 발굴 갱신 실패")
    finally:
        await conn.close()


@app.post("/discovery/refresh")
async def refresh_discovery():
    """전종목 마스터 → 발굴 소스 → 후보 갱신 → 점수 재계산 및 AI 인사이트 묶음 생성을 백그라운드로 시작한다.
    모의투자에서는 수 분 걸리므로 응답을 기다리지 않는다 - 진행 여부는 GET /discovery/shortlist의 refreshing으로 확인.
    (평소에는 스케줄러가 매일 09시, 12시, 15시, 21시 정기적으로 돈다)."""
    global _discovery_refresh_task
    if discovery_sources.is_refreshing():
        raise HTTPException(status_code=409, detail="종목 발굴 갱신이 이미 진행 중")
    _discovery_refresh_task = asyncio.create_task(_run_discovery_refresh())
    return {"status": "started"}


@app.get("/discovery/shortlist")
async def get_discovery_shortlist():
    """마지막 점수 캐시 기준 숏리스트 (현재 보유 종목 제외). KIS를 호출하지 않는다."""
    conn = await db.get_connection()
    try:
        cache = await discovery.load_scored_cache(conn)
        held = {row["symbol"] for row in await db.list_portfolio_symbols(conn)}
        enabled = {c["symbol"] for c in await db.list_candidate_universe(conn)}
        refreshed_at = await db.get_state(conn, discovery_sources.STATE_REFRESHED_AT)
        summary_raw = await db.get_state(conn, discovery_sources.STATE_REFRESH_SUMMARY)
    finally:
        await conn.close()
    entries = [e for e in (cache or {}).get("entries", []) if e["symbol"] in enabled]
    return {
        "refreshing": discovery_sources.is_refreshing(),
        "scored_at": (cache or {}).get("scored_at"),
        "refreshed_at": float(refreshed_at) if refreshed_at else None,
        "refresh_summary": json.loads(summary_raw) if summary_raw else None,
        "scored_count": len(entries),
        "shortlist": discovery_signals.select_with_quota(
            entries, settings.DISCOVERY_TOP_N, settings.DISCOVERY_ANGLE_QUOTA, exclude=held,
            min_score=settings.DISCOVERY_MIN_SCORE,
        ),
    }


@app.get("/ai-rebalance/scheduler")
async def get_scheduler_status():
    conn = await db.get_connection()
    try:
        enabled = (await db.get_state(conn, "ai_rebalance_scheduler_enabled")) == "1"
        auto_apply_state = await db.get_state(conn, "ai_rebalance_auto_apply")
        auto_apply = (auto_apply_state == "1") if auto_apply_state is not None else settings.AI_REBALANCE_AUTO_APPLY
        last_decision_at = await db.get_state(conn, "ai_rebalance_last_decision_at")
        last_scheduled_run_at = await db.get_state(conn, "ai_rebalance_last_scheduled_run_at")
    finally:
        await conn.close()
    return {
        "enabled": enabled,
        "auto_apply": auto_apply,
        "last_decision_at": float(last_decision_at) if last_decision_at else None,
        "last_scheduled_run_at": float(last_scheduled_run_at) if last_scheduled_run_at else None,
        "periodic_interval_days": settings.AI_REBALANCE_PERIODIC_INTERVAL_DAYS,
        "min_interval_sec": settings.AI_REBALANCE_MIN_INTERVAL_SEC,
        "discovery_trigger_score": settings.AI_REBALANCE_DISCOVERY_TRIGGER_SCORE,
    }


@app.post("/ai-rebalance/scheduler")
async def set_scheduler_enabled(req: SchedulerToggleRequest):
    """AI 포트폴리오 에이전트의 정기/드리프트/뉴스이벤트 트리거 루프 및 자동 반영(auto_apply)을 켜고 끈다."""
    conn = await db.get_connection()
    try:
        if req.enabled is not None:
            await db.set_state(conn, "ai_rebalance_scheduler_enabled", "1" if req.enabled else "0")
        if req.auto_apply is not None:
            await db.set_state(conn, "ai_rebalance_auto_apply", "1" if req.auto_apply else "0")
        enabled = (await db.get_state(conn, "ai_rebalance_scheduler_enabled")) == "1"
        auto_apply_state = await db.get_state(conn, "ai_rebalance_auto_apply")
        auto_apply = (auto_apply_state == "1") if auto_apply_state is not None else settings.AI_REBALANCE_AUTO_APPLY
    finally:
        await conn.close()
    return {"status": "ok", "enabled": enabled, "auto_apply": auto_apply}


class RunBacktestRequest(BaseModel):
    symbols: list[str] = ["005930", "000660", "017670"]
    start_date: str = "2025-01-01"
    end_date: str = "2026-09-30"
    initial_cash: float = 10_000_000.0
    benchmark_symbol: str = settings.BACKTEST_DEFAULT_BENCHMARK  # 360750
    benchmark_market: str = "domestic"
    benchmark_exchange: Optional[str] = None
    target_weights: Optional[dict[str, float]] = None
    fee_rate: float = getattr(settings, "BACKTEST_DEFAULT_FEE_PCT", 0.00015)
    tax_rate: float = getattr(settings, "BACKTEST_DEFAULT_TAX_PCT", 0.0018)
    slippage_pct: float = getattr(settings, "BACKTEST_DEFAULT_SLIPPAGE_PCT", 0.0005)
    stop_loss_pct: float = getattr(settings, "STOP_LOSS_PCT", 0.06)
    stop_loss_cooldown_days: int = getattr(settings, "STOP_LOSS_COOLDOWN_DAYS", 5)
    onboarding_days: int = getattr(settings, "ONBOARDING_DAYS", 3)
    require_uptrend_for_onboarding: bool = getattr(settings, "REQUIRE_UPTREND_FOR_ONBOARDING", True)
    require_sma20_for_buy: bool = getattr(settings, "REQUIRE_SMA20_FOR_BUY", True)
    strategy_mode: str = "auto"


@app.post("/backtest/run")
async def run_backtest_endpoint(req: RunBacktestRequest):
    """지정 기간과 종목들에 대해 Finance Jarvis 트레이딩 전략(손절/ATR익절/지표시그널/온보딩)을
    과거 데이터로 시뮬레이션하고 동기간 S&P 500 ETF(기본: 360750) 벤치마크와 비교 검증합니다."""
    from core.backtest import BacktestConfig, BacktestRunner

    config = BacktestConfig(
        symbols=req.symbols,
        start_date=req.start_date,
        end_date=req.end_date,
        initial_cash=req.initial_cash,
        benchmark_symbol=req.benchmark_symbol,
        benchmark_market=req.benchmark_market,
        benchmark_exchange=req.benchmark_exchange,
        target_weights=req.target_weights,
        fee_rate=req.fee_rate,
        tax_rate=req.tax_rate,
        slippage_pct=req.slippage_pct,
        stop_loss_pct=req.stop_loss_pct,
        stop_loss_cooldown_days=req.stop_loss_cooldown_days,
        onboarding_days=req.onboarding_days,
        require_uptrend_for_onboarding=req.require_uptrend_for_onboarding,
        require_sma20_for_buy=req.require_sma20_for_buy,
        strategy_mode=req.strategy_mode,
    )
    conn = await db.get_connection()
    try:
        runner = BacktestRunner(conn, client=engine.client)
        return await runner.run(config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as e:
        logger.exception("백테스트 실행 실패")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        await conn.close()


# --- AI 리포트/뉴스 인사이트 묶음 엔드포인트 ---


@app.get("/insights/batches")
async def get_insight_batches(limit: int = 30):
    """최근 생성된 인사이트 묶음 목록을 반환한다."""
    conn = await db.get_connection()
    try:
        batches = await db.list_insight_batches(conn, limit=limit)
        res = []
        for b in batches:
            b_dict = dict(b)
            if b_dict.get("counts_json"):
                try:
                    b_dict["counts"] = json.loads(b_dict["counts_json"])
                except Exception:
                    b_dict["counts"] = {}
            else:
                b_dict["counts"] = {}
            res.append(b_dict)
        return res
    finally:
        await conn.close()


@app.get("/insights/batches/{batch_id}")
async def get_insight_batch_detail(batch_id: int, kind: Optional[str] = None):
    """특정 인사이트 묶음의 메타데이터와 하위 항목(리포트/헤드라인/뉴스/후보)을 반환한다."""
    conn = await db.get_connection()
    try:
        batch = await db.get_insight_batch(conn, batch_id)
        if not batch:
            raise HTTPException(status_code=404, detail="Batch not found")
        b_dict = dict(batch)
        if b_dict.get("counts_json"):
            try:
                b_dict["counts"] = json.loads(b_dict["counts_json"])
            except Exception:
                b_dict["counts"] = {}
        else:
            b_dict["counts"] = {}

        if b_dict.get("digest_json"):
            try:
                b_dict["digest"] = json.loads(b_dict["digest_json"])
            except Exception:
                b_dict["digest"] = None
        else:
            b_dict["digest"] = None

        raw_items = await db.list_insight_items(conn, batch_id, kind=kind)
        grouped_items: dict[str, list] = {
            "broker_report": [],
            "market_headline": [],
            "holding_news": [],
            "candidate": [],
        }
        for it in raw_items:
            it_dict = dict(it)
            if it_dict.get("payload_json"):
                try:
                    it_dict["payload"] = json.loads(it_dict["payload_json"])
                except Exception:
                    it_dict["payload"] = {}
            else:
                it_dict["payload"] = {}
            k = it_dict.get("kind")
            if k in grouped_items:
                grouped_items[k].append(it_dict)
            else:
                grouped_items.setdefault(k, []).append(it_dict)

        b_dict["items"] = grouped_items
        return b_dict
    finally:
        await conn.close()


@app.get("/insights/symbols/{symbol}")
async def get_symbol_insights(symbol: str, limit: int = 50):
    """특정 종목에 대한 시계열 인사이트(리포트, 뉴스, 후보 변동) 항목을 반환한다."""
    conn = await db.get_connection()
    try:
        items = await db.list_symbol_insights(conn, symbol, limit=limit)
        res = []
        for it in items:
            it_dict = dict(it)
            if it_dict.get("payload_json"):
                try:
                    it_dict["payload"] = json.loads(it_dict["payload_json"])
                except Exception:
                    it_dict["payload"] = {}
            else:
                it_dict["payload"] = {}
            res.append(it_dict)
        return res
    finally:
        await conn.close()


@app.get("/llm/usage/daily")
async def get_llm_usage_daily(days: int = 7):
    """최근 N일간 일일/주간 LLM 토큰 사용량·추정 비용·예산 서킷브레이커 상태를 반환한다."""
    from core.intel.usage_tracker import UsageTracker

    tracker = UsageTracker()
    return await tracker.get_daily_summary(days=max(1, min(90, days)))


@app.post("/insights/batches/{batch_id}/digest")
async def regenerate_batch_digest(batch_id: int):
    """특정 인사이트 묶음의 종합 AI 다이제스트를 Gemini로 재생성한다."""
    conn = await db.get_connection()
    try:
        from core.insights import generate_batch_digest
        from core.llm.factory import get_llm_provider

        llm = get_llm_provider()
        digest = await generate_batch_digest(conn, batch_id, llm)
        if digest:
            return {"status": "ok", "digest": digest}
        else:
            return {"status": "error", "message": "Failed to generate digest"}
    finally:
        await conn.close()


# --- Dividends Endpoints ---


class DividendCreateRequest(BaseModel):
    symbol: str
    market: str = "domestic"
    dividend_type: str = "CASH"
    record_date: Optional[str] = None
    payment_date: str
    qty: Optional[float] = 0.0
    dps: Optional[float] = None
    gross_amount: Optional[float] = 0.0
    tax_amount: Optional[float] = 0.0
    net_amount: Optional[float] = None
    currency: str = "KRW"
    fx_rate: float = 1.0
    notes: Optional[str] = None
    source: str = "MANUAL"


class DividendUpdateRequest(BaseModel):
    symbol: Optional[str] = None
    market: Optional[str] = None
    dividend_type: Optional[str] = None
    record_date: Optional[str] = None
    payment_date: Optional[str] = None
    qty: Optional[float] = None
    dps: Optional[float] = None
    gross_amount: Optional[float] = None
    tax_amount: Optional[float] = None
    net_amount: Optional[float] = None
    currency: Optional[str] = None
    fx_rate: Optional[float] = None
    notes: Optional[str] = None


@app.post("/dividends")
async def create_dividend(req: DividendCreateRequest):
    conn = await db.get_connection()
    try:
        div_id = await db.add_dividend(conn, req.model_dump())
        return {"status": "ok", "id": div_id}
    finally:
        await conn.close()


@app.get("/dividends")
async def get_dividends(
    symbol: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    conn = await db.get_connection()
    try:
        rows = await db.list_dividends(conn, symbol=symbol, start_date=start_date, end_date=end_date)
        return rows
    finally:
        await conn.close()


@app.get("/dividends/summary")
async def get_dividends_summary():
    conn = await db.get_connection()
    try:
        by_sym = await db.get_dividend_summary_by_symbol(conn)
        monthly = await db.get_monthly_dividends(conn)
        total_net = sum(v["total_net_krw"] for v in by_sym.values())
        total_gross = sum(v["total_gross"] for v in by_sym.values())
        total_tax = sum(v["total_tax"] for v in by_sym.values())
        total_count = sum(v["count"] for v in by_sym.values())
        is_usd = getattr(settings, "BROKER", "kis").lower() == "meritz" or getattr(settings, "PROFILE_NAME", "").lower() == "meritz"
        return {
            "currency": "USD" if is_usd else "KRW",
            "totals": {
                "total_net_krw": total_net,
                "total_gross_krw": total_gross,
                "total_tax_krw": total_tax,
                "count": total_count,
            },
            "by_symbol": [
                {"symbol": s, "net_amount_krw": v["total_net_krw"], **v}
                for s, v in sorted(by_sym.items(), key=lambda x: x[1]["total_net_krw"], reverse=True)
            ],
            "by_month": [
                {"net_amount_krw": m["total_net_krw"], **m}
                for m in monthly
            ],
        }
    finally:
        await conn.close()


@app.get("/dividends/{dividend_id}")
async def get_dividend_endpoint(dividend_id: int):
    conn = await db.get_connection()
    try:
        row = await db.get_dividend(conn, dividend_id)
        if not row:
            raise HTTPException(status_code=404, detail="Dividend not found")
        return row
    finally:
        await conn.close()


@app.put("/dividends/{dividend_id}")
async def update_dividend_endpoint(dividend_id: int, req: DividendUpdateRequest):
    conn = await db.get_connection()
    try:
        data = {k: v for k, v in req.model_dump().items() if v is not None}
        ok = await db.update_dividend(conn, dividend_id, data)
        if not ok:
            raise HTTPException(status_code=404, detail="Dividend not found")
        return {"status": "ok"}
    finally:
        await conn.close()


@app.delete("/dividends/{dividend_id}")
async def delete_dividend_endpoint(dividend_id: int):
    conn = await db.get_connection()
    try:
        ok = await db.delete_dividend(conn, dividend_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Dividend not found")
        return {"status": "ok"}
    finally:
        await conn.close()


@app.post("/dividends/import-csv")
async def import_dividends_csv(request: Request):
    import csv
    import io

    body = await request.body()
    text = body.decode("utf-8")
    reader = csv.DictReader(io.StringIO(text))
    conn = await db.get_connection()
    try:
        inserted = 0
        for row in reader:
            if not row.get("symbol") or not row.get("payment_date"):
                continue
            data = {
                "symbol": row["symbol"].strip(),
                "payment_date": row["payment_date"].strip(),
                "net_amount": float(row.get("net_amount") or 0.0),
                "dividend_type": row.get("dividend_type", "CASH").strip(),
                "notes": row.get("notes", "").strip(),
                "currency": row.get("currency", "KRW").strip(),
                "source": "CSV_IMPORT",
            }
            if row.get("gross_amount"):
                data["gross_amount"] = float(row["gross_amount"])
            if row.get("tax_amount"):
                data["tax_amount"] = float(row["tax_amount"])
            if row.get("qty"):
                data["qty"] = float(row["qty"])
            if row.get("dps"):
                data["dps"] = float(row["dps"])
            await db.add_dividend(conn, data)
            inserted += 1
        return {"status": "ok", "inserted_count": inserted}
    finally:
        await conn.close()


class DividendSyncRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    symbol: Optional[str] = None


@app.post("/dividends/sync")
async def sync_dividends_endpoint(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    symbol: Optional[str] = None,
    req: Optional[DividendSyncRequest] = None,
):
    """KIS OpenAPI(CTRGA011R)를 통해 계좌의 기간별 권리(배당/분배금)를 조회하여 DB에 동기화합니다."""
    s_date = (start_date or (req.start_date if req else None) or "").replace("-", "").strip()
    e_date = (end_date or (req.end_date if req else None) or "").replace("-", "").strip()
    sym = (symbol or (req.symbol if req else None) or "").strip()

    if not s_date:
        s_date = f"{datetime.now().year - 1}0101"
    if not e_date:
        e_date = datetime.now().strftime("%Y%m%d")

    try:
        rows = await kis_domestic.get_period_rights(
            engine.client,
            start_date=s_date,
            end_date=e_date,
            symbol=sym,
        )
    except kis_domestic.KisApiError as e:
        logger.warning("KIS 권리조회 API 실패: %s", e)
        msg = e.msg1 or str(e)
        if "모의투자" in msg or settings.IS_MOCK:
            detail_msg = f"모의투자 계좌에서는 KIS 계좌 권리조회(CTRGA011R)가 지원되지 않습니다 ({msg}). 실전투자 계좌를 이용하시거나 상단의 'CSV 파일 일괄 등록'을 이용해주세요."
        else:
            detail_msg = f"KIS API 오류: {msg}"
        raise HTTPException(status_code=400, detail=detail_msg)
    except Exception as e:
        logger.error("KIS 권리조회 중 예외 발생: %s", e)
        raise HTTPException(status_code=500, detail=f"KIS 권리조회 실패: {str(e)}")
    parsed_items = []
    for r in rows:
        pdno = (r.get("shtn_pdno") or r.get("pdno") or "").strip()
        if not pdno:
            continue
        if pdno.startswith("00000A"):
            pdno = pdno[6:]
        elif pdno.startswith("A") and len(pdno) == 7 and pdno[1:].isdigit():
            pdno = pdno[1:]

        cash_dfrm_dt = (r.get("cash_dfrm_dt") or "").strip().replace("-", "")
        bass_dt = (r.get("bass_dt") or "").strip().replace("-", "")

        # 지급일 (YYYY-MM-DD)
        if len(cash_dfrm_dt) == 8 and cash_dfrm_dt.isdigit():
            pay_date = f"{cash_dfrm_dt[:4]}-{cash_dfrm_dt[4:6]}-{cash_dfrm_dt[6:]}"
        elif len(bass_dt) == 8 and bass_dt.isdigit():
            pay_date = f"{bass_dt[:4]}-{bass_dt[4:6]}-{bass_dt[6:]}"
        else:
            pay_date = time.strftime("%Y-%m-%d")

        # 기준일 (YYYY-MM-DD)
        rec_date = f"{bass_dt[:4]}-{bass_dt[4:6]}-{bass_dt[6:]}" if len(bass_dt) == 8 and bass_dt.isdigit() else None

        qty = float(r.get("cblc_qty") or r.get("tot_alct_qty") or r.get("last_alct_qty") or 0.0)
        gross_amt = float(r.get("last_alct_amt") or 0.0)
        tax_amt = float(r.get("tax_amt") or 0.0)
        net_amt = gross_amt - tax_amt if gross_amt >= tax_amt else 0.0

        dps = float(r.get("sbsc_unpr") or 0.0)
        if dps <= 0 and qty > 0 and gross_amt > 0:
            dps = round(gross_amt / qty, 2)

        prdt_name = (r.get("prdt_name") or "").strip()
        etf_keywords = ("TIGER", "KODEX", "ACE", "RISE", "SOL", "PLUS", "KOSEF", "KBSTAR", "ETF")
        if any(k in prdt_name.upper() for k in etf_keywords):
            div_type = "ETF_DIST"
        elif gross_amt == 0 and qty > 0 and (r.get("last_alct_qty") or r.get("tot_alct_qty")):
            div_type = "STOCK"
        else:
            div_type = "CASH"

        acno10 = (r.get("acno10") or "").strip()
        rght_type_cd = (r.get("rght_type_cd") or "").strip()
        mgmt_no = f"KIS_{acno10}_{pdno}_{pay_date}_{bass_dt}_{rght_type_cd}_{int(gross_amt)}"

        parsed_items.append({
            "symbol": pdno,
            "market": "domestic",
            "dividend_type": div_type,
            "record_date": rec_date,
            "payment_date": pay_date,
            "qty": qty,
            "dps": dps if dps > 0 else None,
            "gross_amount": gross_amt,
            "tax_amount": tax_amt,
            "net_amount": net_amt,
            "currency": "KRW",
            "fx_rate": 1.0,
            "net_amount_krw": net_amt,
            "source": "AUTO_KIS",
            "kis_mgmt_no": mgmt_no,
            "notes": f"{prdt_name} (KIS 계좌 권리조회)" if prdt_name else "KIS 계좌 권리조회",
        })

    conn = await db.get_connection()
    try:
        inserted, skipped = await db.upsert_kis_dividends(conn, parsed_items)
        return {
            "status": "ok",
            "total_fetched": len(rows),
            "inserted_count": inserted,
            "skipped_count": skipped,
        }
    finally:
        await conn.close()


# =========================================================================
# 미국장 전용 30분 모니터링 & 시그널 API 엔드포인트
# =========================================================================

from core.us_market.client import (
    get_us_market_status,
    get_us_quote,
    get_us_30m_bars,
    get_us_daily_bars,
    get_us_consensus_and_news,
)
from core.us_market.service import scan_all_us_watchlist, scan_single_symbol
from core.us_market.notifier import send_telegram_message_async, get_telegram_config


class USWatchlistUpsertRequest(BaseModel):
    symbol: str
    name: Optional[str] = None
    sector: Optional[str] = None
    avg_entry_price: Optional[float] = None
    held_qty: Optional[float] = 0.0
    target_weight: Optional[float] = None
    alert_enabled: int = 1
    notes: Optional[str] = None


class USScanRequest(BaseModel):
    symbols: Optional[list[str]] = None
    send_notifications: bool = False


class USNewsScanRequest(BaseModel):
    symbols: Optional[list[str]] = None
    threshold: int = Field(default=75, ge=0, le=100)
    send_notifications: bool = True


class USNewsWatchlistAddRequest(BaseModel):
    symbol: str
    name: Optional[str] = None


class USRebalancePlanRequest(BaseModel):
    band_pct: float = 0.05
    force_inflow_rebalance: bool = False


class USRebalanceExecuteRequest(BaseModel):
    plan: Optional[Dict[str, Any]] = None
    force_inflow_rebalance: bool = False
    shadow_mode: Optional[bool] = None


class USWeightsUpdateRequest(BaseModel):
    weights: Dict[str, float]


class USPortfolioSymbolAddRequest(BaseModel):
    symbol: str
    target_weight: float = 0.05
    exchange: Optional[str] = None
    auto_normalize: bool = True


class USDiscoveryProposalRequest(BaseModel):
    max_new_additions: int = 2
    new_pick_weight_each: float = 0.08
    min_discovery_score: float = 55.0


class USTelegramTestRequest(BaseModel):
    token: Optional[str] = None
    chat_id: Optional[str] = None


class USTelegramSaveRequest(BaseModel):
    token: str
    chat_id: str


@app.get("/us-market/status")
async def get_us_status():
    """미국 정규장/프리마켓/휴장 상태 및 백그라운드 스케줄러 상태 반환."""
    mkt = get_us_market_status()
    mkt["scheduler_running"] = us_scheduler.is_running
    mkt["scheduler_last_scan_at"] = us_scheduler.last_scan_at
    mkt["scheduler_last_scan_count"] = us_scheduler.last_scan_count
    return mkt


@app.get("/us-market/watchlist")
async def get_us_watchlist():
    """모니터링 대상 종목 목록 및 각 종목의 최신 시그널 조회."""
    conn = await db.get_connection()
    try:
        items = await db.list_us_watchlist(conn)
        latest_signals = await db.get_latest_us_signals(conn)

        # 종목 정보와 최신 시그널 매핑
        enriched = []
        for it in items:
            sym = it["symbol"]
            it_copy = dict(it)
            it_copy["latest_signal"] = latest_signals.get(sym)
            enriched.append(it_copy)
        return enriched
    finally:
        await conn.close()


@app.post("/us-market/watchlist")
async def upsert_us_watchlist(req: USWatchlistUpsertRequest):
    """모니터링 종목 추가 또는 보유 정보 수정."""
    clean_sym = req.symbol.strip().upper()
    if not clean_sym:
        raise HTTPException(status_code=400, detail="유효한 티커를 입력하세요.")

    conn = await db.get_connection()
    try:
        # 이름이 없는 경우 실시간 호가에서 자동 조회
        name = req.name
        sector = req.sector
        if not name or name == clean_sym:
            q = await get_us_quote(clean_sym)
            name = q.get("name") or clean_sym
            sector = sector or q.get("sector")

        await db.upsert_us_watchlist_item(
            conn=conn,
            symbol=clean_sym,
            name=name,
            sector=sector,
            avg_entry_price=req.avg_entry_price,
            held_qty=req.held_qty,
            target_weight=req.target_weight,
            alert_enabled=req.alert_enabled,
            notes=req.notes,
        )

        # 등록 즉시 초기 스캔 수행 (실시간 시세 및 30분봉 시그널 즉시 산출)
        try:
            await scan_single_symbol(conn, clean_sym, send_notification=False)
        except Exception as e:
            logger.warning(f"'{clean_sym}' 초기 스캔 오류: {e}")

        return {"status": "ok", "symbol": clean_sym, "name": name}
    finally:
        await conn.close()


@app.delete("/us-market/watchlist/{symbol}")
async def delete_us_watchlist(symbol: str):
    """모니터링 종목 삭제."""
    conn = await db.get_connection()
    try:
        deleted = await db.delete_us_watchlist_item(conn, symbol)
        if not deleted:
            raise HTTPException(status_code=404, detail="해당 종목을 찾을 수 없습니다.")
        return {"status": "deleted", "symbol": symbol.upper()}
    finally:
        await conn.close()


@app.post("/us-market/scan")
async def trigger_us_scan(req: USScanRequest):
    """모니터링 종목 30분 시그널 전체(또는 지정) 즉시 스캔."""
    results = await scan_all_us_watchlist(
        send_notifications=req.send_notifications,
        target_symbols=req.symbols,
    )
    return {
        "status": "ok",
        "scanned_count": len(results),
        "items": results,
    }


@app.get("/us-market/news-watchlist")
async def get_us_news_watchlist():
    """글로벌 뉴스 모니터링 종목 목록 조회 (포트폴리오 활성 해외 종목 자동 동기화 포함)."""
    conn = await db.get_connection()
    try:
        items = await db.list_us_news_watchlist(conn, sync_portfolio=True)
        return items
    finally:
        await conn.close()


@app.post("/us-market/news-watchlist")
async def add_us_news_watchlist(req: USNewsWatchlistAddRequest):
    """글로벌 뉴스 모니터링 종목 수동 추가."""
    clean_sym = (req.symbol or "").strip().upper()
    if not clean_sym or " " in clean_sym or any("\uac00" <= ch <= "\ud7a3" for ch in clean_sym):
        raise HTTPException(status_code=400, detail="유효한 미국 주식 티커 심볼(예: AAPL, SPY, NVDA)을 입력하세요.")

    conn = await db.get_connection()
    try:
        name = (req.name or "").strip()
        if not name or name == clean_sym:
            try:
                q = await get_us_quote(clean_sym)
                name = (q.get("name") or clean_sym).strip()
            except Exception:
                name = clean_sym
        item = await db.upsert_us_news_watchlist_item(
            conn=conn,
            symbol=clean_sym,
            name=name,
            source="manual",
            enabled=1,
        )
        return {"status": "ok", **item}
    finally:
        await conn.close()


@app.delete("/us-market/news-watchlist/{symbol}")
async def delete_us_news_watchlist(symbol: str):
    """글로벌 뉴스 모니터링 종목 삭제 (포트폴리오 등록 종목은 자동 유지 대상이므로 삭제 불가)."""
    conn = await db.get_connection()
    try:
        deleted, reason = await db.delete_us_news_watchlist_item(conn, symbol)
        if reason == "PORTFOLIO_LOCKED":
            raise HTTPException(
                status_code=400,
                detail="포트폴리오에 등록된 종목은 자동으로 뉴스 모니터링에 유지되어 삭제할 수 없습니다. 포트폴리오에서 먼저 제외해 주세요.",
            )
        if not deleted:
            raise HTTPException(status_code=404, detail="뉴스 모니터링 목록에 해당 종목이 없습니다.")
        return {"status": "deleted", "symbol": symbol.strip().upper()}
    finally:
        await conn.close()


@app.get("/us-market/news-alerts")
async def get_us_news_alerts(
    limit: int = 50,
    symbol: Optional[str] = None,
    only_monitored: bool = False,
):
    """최근 포착된 미국장 글로벌 뉴스 서프라이즈 알림 목록 조회 (계좌 DB + 공유 인텔 DB 병합)."""
    conn = await db.get_connection()
    try:
        clean_sym = None if not symbol or symbol.upper() == "ALL" else symbol.strip().upper()
        monitored_set: Optional[set[str]] = None
        if only_monitored and not clean_sym:
            wl = await db.list_us_news_watchlist(conn, sync_portfolio=True)
            monitored_set = {it["symbol"].upper() for it in wl if it.get("enabled", 1)}

        alerts = await db.list_us_news_alerts(conn, limit=limit * 2, symbol=clean_sym)
    finally:
        await conn.close()

    # 공유 인텔 DB(jarvis_intel.db)의 75점 이상 US 서프라이즈 사건 노드도 병합
    seen_keys = {
        (str(a.get("symbol", "")).upper(), str(a.get("title", "")).strip().lower())
        for a in alerts
    }
    try:
        from core.intel import db as intel_db
        intel_path = intel_db.resolve_intel_db_path()
        if intel_path.exists():
            iconn = await intel_db.get_intel_connection()
            try:
                if clean_sym:
                    cur = await iconn.execute(
                        """
                        SELECT node_id, symbol, canonical_title, surprise_score, impact_type,
                               affected_sector, summary_ko, created_at
                        FROM news_event_nodes
                        WHERE market = 'US' AND surprise_score >= 75 AND symbol = ?
                        ORDER BY created_at DESC LIMIT ?
                        """,
                        (clean_sym, limit),
                    )
                else:
                    cur = await iconn.execute(
                        """
                        SELECT node_id, symbol, canonical_title, surprise_score, impact_type,
                               affected_sector, summary_ko, created_at
                        FROM news_event_nodes
                        WHERE market = 'US' AND surprise_score >= 75
                        ORDER BY created_at DESC LIMIT ?
                        """,
                        (limit * 2,),
                    )
                for r in await cur.fetchall():
                    sym_u = str(r["symbol"] or "").upper()
                    title_s = str(r["canonical_title"] or "").strip()
                    key = (sym_u, title_s.lower())
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    alerts.append({
                        "id": r["node_id"],
                        "cluster_id": r["node_id"],
                        "symbol": sym_u,
                        "title": title_s,
                        "surprise_score": int(r["surprise_score"] or 0),
                        "impact_type": r["impact_type"] or "중립",
                        "affected_sector": r["affected_sector"] or "글로벌 거시경제",
                        "summary": r["summary_ko"] or "",
                        "source": "외신 종합 (Intel)",
                        "cluster_count": 1,
                        "published_at": r["created_at"],
                        "sent_at": r["created_at"],
                    })
            finally:
                await iconn.close()
    except Exception:
        pass

    if monitored_set is not None:
        alerts = [a for a in alerts if str(a.get("symbol", "")).upper() in monitored_set]

    alerts.sort(key=lambda a: float(a.get("sent_at") or 0.0), reverse=True)
    return alerts[:limit]


@app.post("/us-market/scan-news")
async def trigger_us_news_scan(req: USNewsScanRequest):
    """글로벌 뉴스 수집, 동일 사건 군집화 및 서프라이즈 분석 즉시 실행."""
    from core.us_market.service import scan_us_market_news

    conn = await db.get_connection()
    try:
        result = await scan_us_market_news(
            conn=conn,
            target_symbols=req.symbols,
            threshold=req.threshold,
            send_notifications=req.send_notifications,
        )
        return {
            "status": "ok",
            "threshold": req.threshold,
            **result,
        }
    finally:
        await conn.close()


@app.get("/us-market/rebalance/status")
async def get_us_rebalance_status(band_pct: float = 0.05):
    """미국장 포트폴리오 비중, 드리프트 및 가용 달러 상태 진단."""
    from core.us_market.rebalance import analyze_us_portfolio_drift
    conn = await db.get_connection()
    try:
        client = engine.client if getattr(engine, "is_meritz", False) else None
        drift = await analyze_us_portfolio_drift(conn, client=client, band_pct=band_pct)
        return drift
    finally:
        await conn.close()


@app.post("/us-market/rebalance/plan")
async def create_us_rebalance_plan_endpoint(req: USRebalancePlanRequest):
    """드리프트 진단 기반 미국장 리밸런싱 계획 생성."""
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        return {
            "trigger_type": "SKIPPED_DOMESTIC_ONLY",
            "status": "SKIPPED",
            "total_equity_usd": 0.0,
            "available_usd": 0.0,
            "items": [],
            "rationale": "국내 주식 전용 계좌에서는 미국장 리밸런싱을 수립하지 않습니다.",
        }
    from core.us_market.rebalance import analyze_us_portfolio_drift, build_us_rebalance_plan
    conn = await db.get_connection()
    try:
        client = engine.client if getattr(engine, "is_meritz", False) else None
        drift = await analyze_us_portfolio_drift(conn, client=client, band_pct=req.band_pct)
        plan = build_us_rebalance_plan(drift, force_inflow_rebalance=req.force_inflow_rebalance)
        return plan.model_dump()
    finally:
        await conn.close()


@app.post("/us-market/rebalance/execute")
async def execute_us_rebalance_endpoint(req: USRebalanceExecuteRequest):
    """수립된 미국장 리밸런싱 계획을 실제 정규장 주문으로 집행."""
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        raise HTTPException(status_code=400, detail="국내 주식 전용 계좌에서는 미국장 리밸런싱을 실행할 수 없습니다.")
    from core.us_market.rebalance import (
        analyze_us_portfolio_drift,
        build_us_rebalance_plan,
        execute_us_rebalance_plan,
        USRebalancePlan,
    )
    async with engine._cycle_lock:
        conn = await db.get_connection()
        try:
            client = engine.client if getattr(engine, "is_meritz", False) else None
            drift = await analyze_us_portfolio_drift(conn, client=client)
            plan = build_us_rebalance_plan(drift, force_inflow_rebalance=req.force_inflow_rebalance)
            if req.plan:
                previous = USRebalancePlan.model_validate(req.plan)
                if previous.items != plan.items or not 0 <= time.time() - previous.created_at <= 120:
                    raise HTTPException(409, "잔고·시세 변동 또는 계획 만료 — 새 계획을 확인하세요")
            if plan.status == "BLOCKED":
                raise HTTPException(409, plan.warning)

            res = await execute_us_rebalance_plan(
                conn, plan, client=client, shadow_mode=req.shadow_mode
            )
            return res
        finally:
            await conn.close()


@app.post("/us-market/rebalance/notify")
async def notify_us_rebalance_endpoint(req: USRebalancePlanRequest):
    """[비활성화] 단순 리밸런싱 계획 브리핑은 텔레그램 허용 이벤트 트리거가 아니므로 발송하지 않는다."""
    return {
        "status": "disabled",
        "detail": "단순 리밸런싱 계획 브리핑은 비활성화되었습니다. 실제 리밸런싱 실행/반영 시 자동으로 텔레그램 알림이 발송됩니다.",
    }


@app.post("/us-market/rebalance/weights")
async def update_us_weights_endpoint(req: USWeightsUpdateRequest):
    """미국장 포트폴리오 목표 비중 업데이트."""
    from core.us_market.rebalance import set_us_target_weights
    conn = await db.get_connection()
    try:
        raw_sum = sum(req.weights.values()) if req.weights else 0.0
        try:
            updated = await set_us_target_weights(conn, req.weights)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        was_norm = abs(raw_sum - 1.0) > 0.001 and abs(raw_sum - 100.0) > 0.1
        return {
            "status": "ok",
            "weights": updated,
            "raw_sum": round(raw_sum, 4),
            "was_normalized": was_norm,
        }
    finally:
        await conn.close()


@app.post("/us-market/rebalance/symbols")
async def add_us_portfolio_symbol_endpoint(req: USPortfolioSymbolAddRequest):
    """미국장 실제 계좌 포트폴리오(portfolio_symbols & active_target_weights)에 종목을 수동 편입."""
    from core.us_market.rebalance import add_us_portfolio_symbol
    conn = await db.get_connection()
    try:
        try:
            result = await add_us_portfolio_symbol(
                conn,
                symbol=req.symbol,
                target_weight=req.target_weight,
                exchange=req.exchange,
                auto_normalize=req.auto_normalize,
            )
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        return {"status": "ok", **result}
    finally:
        await conn.close()


@app.delete("/us-market/rebalance/symbols/{symbol}")
async def remove_us_portfolio_symbol_endpoint(symbol: str, auto_normalize: bool = True):
    """미국장 실제 계좌 포트폴리오에서 특정 종목을 수동 제외 및 선택적 100% 재정규화."""
    from core.us_market.rebalance import remove_us_portfolio_symbol
    conn = await db.get_connection()
    try:
        try:
            result = await remove_us_portfolio_symbol(
                conn, symbol=symbol, auto_normalize=auto_normalize
            )
        except LookupError as le:
            raise HTTPException(status_code=404, detail=str(le))
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        return {"status": "removed", **result}
    finally:
        await conn.close()


class USSortinoOptimizeRequest(BaseModel):
    top_k: int = 3
    apply_immediately: bool = False


@app.post("/us-market/rebalance/optimize-sortino")
async def optimize_us_sortino_weights_endpoint(req: USSortinoOptimizeRequest):
    """백테스트 검증 국면 적응형 Dual-Sortino 전략 기반 현재 포트폴리오 최적 목표 비중 진단 및 즉시 적용."""
    from core.us_market.rebalance import propose_us_sortino_optimal_weights
    conn = await db.get_connection()
    try:
        client = engine.client if getattr(engine, "is_meritz", False) else None
        try:
            result = await propose_us_sortino_optimal_weights(
                conn,
                client=client,
                top_k=req.top_k,
                apply_immediately=req.apply_immediately,
            )
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        return result
    finally:
        await conn.close()


@app.get("/us-market/discovery")
async def get_us_discovery_endpoint(refresh: bool = False):
    """점수 기반 글로벌 유망 종목 발굴 랭킹(5대 멀티팩터 100점 만점) 및 S&P 500 주도 섹터 리더보드 조회."""
    from core.us_market.discovery import score_us_discovery_universe
    conn = await db.get_connection()
    try:
        data = await score_us_discovery_universe(conn, force_refresh=refresh)
        data["evolution"] = json.loads(await db.get_state(conn, "us_evolution") or "{}")
        return data
    finally:
        await conn.close()


@app.post("/us-market/discovery/propose-weights")
async def propose_us_discovery_weights_endpoint(req: USDiscoveryProposalRequest):
    """현재 고정 포트폴리오(Init)에 발굴 엔진 상위 글로벌 주도주를 편입(ADD)하는 진화 비중 제안 생성."""
    from core.us_market.discovery import propose_us_discovery_portfolio_weights
    conn = await db.get_connection()
    try:
        proposal = await propose_us_discovery_portfolio_weights(
            conn,
            max_new_additions=req.max_new_additions,
            new_pick_weight_each=req.new_pick_weight_each,
            min_discovery_score=req.min_discovery_score,
        )
        return proposal.model_dump()
    finally:
        await conn.close()


@app.get("/us-market/history/{symbol}")
async def get_us_history(symbol: str, limit: int = 50):
    """특정 종목의 30분 시그널 판정 이력 조회."""
    conn = await db.get_connection()
    try:
        sym_arg = None if symbol.upper() == "ALL" else symbol.upper()
        history = await db.list_us_signal_history(conn, symbol=sym_arg, limit=limit)
        return history
    finally:
        await conn.close()


@app.get("/us-market/chart/{symbol}")
async def get_us_chart(symbol: str):
    """특정 종목의 30분봉 및 일봉 캔들스틱 데이터 조회."""
    clean_sym = symbol.strip().upper()
    df_30m = await get_us_30m_bars(clean_sym, period="1mo")
    df_daily = await get_us_daily_bars(clean_sym, period="3mo")

    # JSON 호환 변환
    def df_to_json(df):
        if df.empty:
            return []
        df_copy = df.copy()
        if "date" in df_copy.columns:
            df_copy["date"] = df_copy["date"].astype(str)
        return df_copy.to_dict(orient="records")

    return {
        "symbol": clean_sym,
        "bars_30m": df_to_json(df_30m),
        "bars_daily": df_to_json(df_daily),
    }


@app.post("/us-market/scheduler/toggle")
async def toggle_us_scheduler(enable: bool):
    """미국장 30분 백그라운드 스케줄러 켜기/끄기."""
    if enable:
        us_scheduler.start()
    else:
        await us_scheduler.stop()
    return {"status": "ok", "scheduler_running": us_scheduler.is_running}


@app.post("/us-market/telegram/test")
async def test_us_telegram(req: USTelegramTestRequest):
    """텔레그램 알림 발송 테스트."""
    env_token, env_chat_id = get_telegram_config()
    token = req.token or env_token
    chat_id = req.chat_id or env_chat_id

    if not token or not chat_id:
        raise HTTPException(status_code=400, detail="텔레그램 토큰 및 채팅 ID가 설정되지 않았습니다.")

    test_msg = (
        "[Finance Jarvis] 텔레그램 연동 테스트\n\n"
        "• 상태: 정상 연결 완료\n"
        "• 안내: 30분 주기 모니터링 시그널(매수, 매도, 손절, 익절)이 이 방으로 전달됩니다."
    )
    ok, err_desc = await send_telegram_message_async(token, chat_id, test_msg)
    if not ok:
        raise HTTPException(status_code=400, detail=f"텔레그램 발송 실패: {err_desc}")
    return {"status": "ok", "message": "텔레그램 테스트 메시지가 성공적으로 발송되었습니다."}


@app.post("/us-market/telegram/save")
async def save_us_telegram(req: USTelegramSaveRequest):
    """텔레그램 토큰 및 채팅 ID를 설정 파일(.env 및 현재 프로필)에 저장."""
    from pathlib import Path
    token = req.token.strip()
    chat_id = req.chat_id.strip()

    try:
        # 메모리 및 환경변수 즉시 반영
        settings.TELEGRAM_BOT_TOKEN = token
        settings.TELEGRAM_CHAT_ID = chat_id
        os.environ["TELEGRAM_BOT_TOKEN"] = token
        os.environ["TELEGRAM_CHAT_ID"] = chat_id

        # .env 파일 영구 저장 헬퍼
        def update_env_file(filepath: Path):
            if not filepath.exists():
                return
            lines = filepath.read_text(encoding="utf-8").splitlines()
            token_found = False
            chat_found = False
            new_lines = []
            for line in lines:
                if line.startswith("TELEGRAM_BOT_TOKEN="):
                    new_lines.append(f'TELEGRAM_BOT_TOKEN="{token}"')
                    token_found = True
                elif line.startswith("TELEGRAM_CHAT_ID="):
                    new_lines.append(f'TELEGRAM_CHAT_ID="{chat_id}"')
                    chat_found = True
                else:
                    new_lines.append(line)
            if not token_found:
                new_lines.append(f'TELEGRAM_BOT_TOKEN="{token}"')
            if not chat_found:
                new_lines.append(f'TELEGRAM_CHAT_ID="{chat_id}"')
            filepath.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

        root = Path(__file__).resolve().parent.parent
        update_env_file(root / ".env")
        for p_file in root.glob(".env.*"):
            if p_file.name == ".env.war_room" or p_file.name.endswith((".template", ".example", ".bak")):
                continue
            update_env_file(p_file)

        return {"status": "ok", "message": "텔레그램 설정이 .env에 성공적으로 저장되었습니다."}
    except Exception as e:
        logger.exception("텔레그램 설정 저장 중 오류")
        raise HTTPException(status_code=500, detail=f"설정 저장 실패: {e}")





