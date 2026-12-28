# core/portfolio_agent.py
"""AI 포트폴리오 에이전트 오케스트레이터.

현재 승인된 포트폴리오(active_target_weights)의 맥락과 종목 발굴 후보 숏리스트를 모아
LLM에게 재비중/편입/제외를 제안받고, 안전 범위를 통과하면 PROPOSED target_weights
행으로 저장한다. 자동·수동 승인 모두 적용 직전에 편출 주문과 잔고를 다시 검증한다.
"""
import json
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import aiosqlite
import pandas as pd

from core import (
    db, discovery, indicators, kis_domestic, meritz_overseas, macro, portfolio_risk, proxy_mapping, quant_metrics, rebalance_policy,
)
from core.ai_rebalance_guard import (
    compute_effective_add_weight_cap,
    compute_effective_max_symbols,
    compute_effective_turnover_cap,
    validate_proposal,
)
from core.config import get_effective_proxy_trading, settings
from core.kis_client import AsyncKISClient
from core.llm.factory import get_llm_provider
from core.utils import symbol_mapper


logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")
CHART_LOOKBACK_DAYS = 90


async def _build_current_positions(
    client: Optional[AsyncKISClient],
    active_weights: Dict[str, float],
    positions: Dict[str, Dict[str, Any]],
    benchmark_returns: Optional[pd.Series],
    returns_out: Optional[Dict[str, pd.Series]] = None,
) -> List[Dict[str, Any]]:
    today = datetime.now(tz=KST)
    start_date = (today - timedelta(days=CHART_LOOKBACK_DAYS)).strftime("%Y%m%d")
    end_date = today.strftime("%Y%m%d")

    result = []
    for symbol, weight in active_weights.items():
        pos = positions.get(symbol, {})
        avg_price = pos.get("avg_price", 0.0)
        entry: Dict[str, Any] = {
            "symbol": symbol,
            "weight": weight,
            "qty": pos.get("qty", 0.0),
            "avg_price": avg_price,
        }
        opened_at = pos.get("entry_opened_at")
        if opened_at:
            entry["days_held"] = round(max((today.timestamp() - float(opened_at)) / 86400.0, 0.0), 1)
        if client is not None:
            try:
                if symbol_mapper.is_overseas_symbol(symbol):
                    chart_rows = []
                    for ex in ["NASD", "NYSE", "AMEX"]:
                        try:
                            chart_rows = await meritz_overseas.get_daily_chart(client, ex, symbol)
                            if chart_rows:
                                break
                        except Exception:
                            continue
                    df = indicators.chart_rows_to_dataframe_overseas(chart_rows)
                else:
                    chart_rows = await kis_domestic.get_daily_chart(client, symbol, start_date, end_date)
                    df = indicators.chart_rows_to_dataframe(chart_rows)
                entry.update(quant_metrics.compute_price_based_metrics(df, benchmark_returns))
                entry.update(indicators.compute_technical_detail(df))
                if returns_out is not None and not df.empty and "close" in df.columns and "date" in df.columns:
                    s_ret = df.set_index("date")["close"].astype(float).pct_change().dropna()
                    if len(s_ret) >= 5:
                        returns_out[symbol] = s_ret
                if not df.empty:
                    current_price = float(df["close"].iloc[-1])
                    if current_price > 0:
                        entry["current_price"] = current_price
                    if avg_price > 0:
                        entry.update(
                            quant_metrics.compute_position_return(avg_price, current_price, pos.get("entry_opened_at"))
                        )
            except Exception:
                logger.exception(f"'{symbol}' 성과/리스크 지표 계산 실패 - 비중/평단만으로 계속")

        result.append(entry)
    return result


async def get_portfolio_performance(
    conn: aiosqlite.Connection, client: Optional[AsyncKISClient] = None,
) -> List[Dict[str, Any]]:
    """대시보드 성과지표 탭용 - propose_rebalance와 같은 지표 계산 경로를 재사용하되
    LLM 호출/rebalance_event 생성 없이 현재 보유종목의 성과/리스크/기술 지표만 반환한다."""
    active_weights = await db.get_active_target_weights(conn)
    positions = await db.get_positions(conn)
    benchmark_returns = await quant_metrics.fetch_benchmark_return_series(client) if client is not None else None
    return await _build_current_positions(client, active_weights, positions, benchmark_returns)


async def _resolve_total_equity(
    conn: aiosqlite.Connection,
    client: Optional[AsyncKISClient],
    is_meritz: bool,
    positions: Dict[str, Dict[str, Any]],
) -> Optional[float]:
    """계좌 총자산(KRW)을 조회한다. 실계좌 조회 실패 시 최근 decision_log의 total_equity로 폴백."""
    if client is None:
        return None
    total_equity = 0.0
    try:
        if is_meritz:
            present = await meritz_overseas.get_present_balance_krw(client)
            if isinstance(present, dict):
                total_equity = float(((present.get("totals") or {}).get("tot_asst_amt")) or 0)
        else:
            from core.rebalance_check import holdings
            balance = await kis_domestic.get_balance(client, strict=True)
            total_equity = float((balance.get("summary") or {}).get("nass_amt") or 0)
            # AI 입력용 사본만 갱신한다. 엔진의 평단·고점 추적에는 쓰지 않는다.
            live = holdings(balance)
            for symbol in set(positions) | set(live):
                if positions.get(symbol, {}).get("currency", "KRW") != "KRW":
                    continue
                qty, avg = live.get(symbol, (0.0, 0.0))
                positions.setdefault(symbol, {}).update(qty=qty, avg_price=avg)
    except Exception:
        logger.debug("리밸런싱용 총자산 실시간 조회 실패 - decision_log 폴백 시도", exc_info=True)

    if total_equity > 0:
        return total_equity

    try:
        cur = await conn.execute(
            "SELECT context_json FROM decision_log WHERE context_json IS NOT NULL ORDER BY id DESC LIMIT 1"
        )
        row = await cur.fetchone()
        if row and row["context_json"]:
            ctx = json.loads(row["context_json"])
            logged_eq = float(ctx.get("total_equity") or 0)
            if logged_eq > 0:
                return logged_eq
    except Exception:
        pass
    return None


async def _validate_adds(
    client: AsyncKISClient,
    adds: List[Dict[str, Any]],
    candidate_pool: List[Dict[str, Any]],
    max_add_price: Optional[float] = None,
    add_prices: Optional[Dict[str, float]] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """LLM이 제안한 adds를 다시 한 번 KIS로 검증한다 (candidate_pool에 있었어도 스크리닝과
    제안 사이에 VI가 새로 발동했을 수 있어 방어적으로 재확인). 통과분/반려분을 나눠 반환."""
    candidate_by_symbol = {c["symbol"]: c for c in candidate_pool}
    proxy_by_symbol = {}
    for c in candidate_pool:
        if c.get("proxy_symbol"):
            proxy_by_symbol[c["proxy_symbol"]] = c

    valid, rejected = [], []
    for add in adds:
        symbol = add.get("symbol")
        candidate = candidate_by_symbol.get(symbol) or proxy_by_symbol.get(symbol)
        if not candidate:
            rejected.append({**add, "reject_reason": "candidate_pool 밖의 종목 - 채택 불가"})
            continue
        outcome = await discovery.validate_candidate_symbol(client, symbol, claimed_name=add.get("name"))
        if not outcome.ok:
            rejected.append({**add, "reject_reason": outcome.reason})
            continue
        resolved_price = outcome.price or candidate.get("last_close")
        if resolved_price and float(resolved_price) > 0:
            px = float(resolved_price)
            if max_add_price is not None and max_add_price > 0 and px > max_add_price:
                rejected.append({
                    **add,
                    "reject_reason": f"1주 가격({px:,.0f}원)이 신규 편입 가능 금액({max_add_price:,.0f}원)을 초과하여 1주 매수 불가",
                })
                continue
            if add_prices is not None and symbol:
                add_prices[symbol] = px
        valid.append(add)
    return valid, rejected



async def propose_rebalance(
    conn: aiosqlite.Connection,
    client: Optional[AsyncKISClient] = None,
    trigger_type: str = "MANUAL",
    trigger_detail: str = "",
) -> Dict[str, Any]:
    active_weights = await db.get_active_target_weights(conn)
    positions = await db.get_positions(conn)
    symbols = list(active_weights.keys())

    is_auto = settings.AI_REBALANCE_AUTO_APPLY
    state_val = await db.get_state(conn, "ai_rebalance_auto_apply")
    if state_val is not None:
        is_auto = (state_val == "1")
    autonomy_mode = "autonomous" if is_auto else "approval_gated"

    prior_snapshot = json.dumps({"weights": active_weights, "symbols": symbols}, ensure_ascii=False)
    event_id = await db.create_rebalance_event(
        conn,
        trigger_type=trigger_type,
        trigger_detail=trigger_detail,
        autonomy_mode=autonomy_mode,
        prior_snapshot_json=prior_snapshot,
    )
    try:
        return await _propose_rebalance_inner(
            conn, client=client, trigger_type=trigger_type, trigger_detail=trigger_detail,
            event_id=event_id, active_weights=active_weights, positions=positions, symbols=symbols,
        )
    except Exception as exc:
        logger.exception(f"AI 리밸런싱 이벤트(#{event_id}) 처리 중 예외 — FAILED 종결")
        try:
            await db.finish_rebalance_event(conn, event_id, status="FAILED", error=str(exc)[:500])
        except Exception:
            pass
        raise


async def _propose_rebalance_inner(
    conn: aiosqlite.Connection,
    *,
    client: Optional[Any],
    trigger_type: str,
    trigger_detail: str,
    event_id: int,
    active_weights: Dict[str, float],
    positions: Dict[str, Any],
    symbols: List[str],
) -> Dict[str, Any]:

    if not symbols:
        await db.finish_rebalance_event(conn, event_id, status="SKIPPED", error="관찰 중인 종목 없음")
        return {"event_id": event_id, "status": "SKIPPED", "reason": "관찰 중인 종목 없음"}

    is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
    # 해외(Meritz) 전용 심볼 집합이면 국내 AI 리밸런싱 파이프라인으로 진입하지 않는다(통화/벤치마크 혼입 방지).
    if is_meritz and not any(s.isdigit() for s in symbols):
        msg = "해외(Meritz) 계좌는 국내 AI 리밸런싱 대신 US Rebalance 파이프라인을 사용해야 합니다."
        await db.finish_rebalance_event(conn, event_id, status="SKIPPED", error=msg)
        return {"event_id": event_id, "status": "SKIPPED", "reason": msg}
    total_equity = await _resolve_total_equity(conn, client, is_meritz, positions)

    # 벤치마크(KODEX 200) 수익률 시계열은 베타 계산에 쓰이며, 보유종목/후보종목 전체에서
    # 공유해 재사용한다 (종목마다 다시 조회하면 그만큼 KIS 호출이 늘어남).
    benchmark_returns = await quant_metrics.fetch_benchmark_return_series(client) if client is not None else None

    returns_by_symbol: Dict[str, pd.Series] = {}
    current_positions = await _build_current_positions(
        client, active_weights, positions, benchmark_returns, returns_out=returns_by_symbol
    )
    cur = await conn.execute(
        "SELECT symbol, name FROM candidate_universe WHERE name IS NOT NULL AND name != '' "
        "UNION "
        "SELECT symbol, name FROM stock_master WHERE name IS NOT NULL AND name != ''"
    )
    name_map = {row["symbol"]: row["name"] for row in await cur.fetchall()}
    for p in current_positions:
        p["name"] = name_map.get(p["symbol"], "")

    # 실제 보유 중이거나 목표 비중이 있는 유효 포지션만 LLM에 현재 포트폴리오로 노출 (비중 0% & 잔고 0인 청산 완료 종목 제외)
    current_positions = [
        p for p in current_positions
        if (p.get("weight") or 0.0) > 0 or float(p.get("qty") or 0.0) > 0
    ]
    current_signals: Dict[str, Any] = {}
    for p in current_positions:
        sym = p["symbol"]
        prof = await db.get_symbol_semantic_profile(conn, sym)
        parts = []
        if prof.get("news_count", 0) > 0 and prof.get("avg_news_sentiment") is not None:
            parts.append(f"최근뉴스감성 {prof['avg_news_sentiment']:+.2f}")
        if prof.get("latest_report_stance"):
            parts.append(f"리포트 {prof['latest_report_stance']}")
        if parts:
            current_signals[sym] = " / ".join(parts)

    candidate_pool: List[Dict[str, Any]] = []
    effective_max_symbols = compute_effective_max_symbols(
        settings.AI_REBALANCE_MAX_PORTFOLIO_SYMBOLS,
        total_equity,
        settings.AI_REBALANCE_MIN_POSITION_VALUE_KRW,
        settings.AI_REBALANCE_MIN_PORTFOLIO_SYMBOLS_FLOOR,
    )
    active_held_count = sum(1 for p in current_positions if (p.get("weight") or 0.0) > 0)
    expose_candidates = rebalance_policy.should_expose_discovery_candidates(
        trigger_type, hide_on_defense=settings.AI_REBALANCE_DEFENSE_HIDE_CANDIDATES
    )
    effective_max_added = settings.AI_REBALANCE_MAX_SYMBOLS_ADDED if expose_candidates else 0
    if active_held_count > effective_max_symbols:
        effective_max_removed = max(
            settings.AI_REBALANCE_MAX_SYMBOLS_REMOVED,
            active_held_count - effective_max_symbols + 1,
        )
    else:
        effective_max_removed = settings.AI_REBALANCE_MAX_SYMBOLS_REMOVED

    max_add_weight = compute_effective_add_weight_cap(
        effective_max_symbols, settings.AI_REBALANCE_MAX_WEIGHT_DELTA_PCT, settings.MAX_POSITION_PCT
    )
    effective_max_turnover_pct = compute_effective_turnover_cap(
        settings.AI_REBALANCE_MAX_TURNOVER_PCT, effective_max_symbols
    )
    max_add_price = (total_equity * max_add_weight) if (total_equity and total_equity > 0) else None

    if expose_candidates and client is not None and not is_meritz:
        try:
            # 사용자가 삭제하거나 청산된 종목이 동적 발굴로 즉시 되살아나 재편입 제안되지 않도록 쿨다운 동안 제외한다.
            recently_removed = set(
                await db.list_recently_removed_symbols(
                    conn, settings.AI_REBALANCE_REMOVED_COOLDOWN_DAYS
                )
            )
            # 쿨다운 면제는 다일 숙성(is_matured=True)을 통과한 지속 강세 종목에만 적용한다.
            cache = await discovery.load_scored_cache(conn)
            if cache and cache.get("entries"):
                convicted_entries = await discovery.apply_conviction(conn, list(cache["entries"]))
                high_score_exemptions = {
                    e["symbol"]
                    for e in convicted_entries
                    if e.get("is_matured", True)
                    and float(e.get("score") or 0.0) >= settings.AI_REBALANCE_DISCOVERY_TRIGGER_SCORE
                }
                recently_removed -= high_score_exemptions

            candidate_pool = await discovery.screen_candidates(
                conn,
                client,
                exclude_symbols=list(set(symbols) | recently_removed),
                benchmark_returns=benchmark_returns,
                max_affordable_price=max_add_price,
            )
        except Exception:
            logger.exception("후보종목 스크리닝 실패 - 발굴 없이 재비중만 제안")

    macro_context = await macro.get_fear_greed_context(conn)
    reserve_market = "overseas" if is_meritz else "domestic"
    reserve_plan_row = await db.get_active_cash_reserve_plan(conn, market=reserve_market)
    max_total_weight_pct = 1.02
    if reserve_plan_row and total_equity and total_equity > 0:
        reserved_amt = float(reserve_plan_row.get("target_cash_amount") or 0.0)
        reserve_ratio = min(1.0, max(0.0, reserved_amt / total_equity))
        max_total_weight_pct = max(0.0, min(1.02, (1.0 - reserve_ratio) + 0.02))
        ccy = reserve_plan_row.get("currency") or ("USD" if is_meritz else "KRW")
        reserve_note = (
            f"[현금 유보 제약] 출금용 현금 {ccy} {reserved_amt:,.0f} ({reserve_ratio:.1%}) 유보 중 — "
            f"전체 종목 목표비중 합은 최대 {max(0.0, 1.0 - reserve_ratio):.1%} 이하로 유지하라."
        )
        macro_context = f"{reserve_note}\n\n{macro_context}" if macro_context else reserve_note
    if not expose_candidates:
        defense_note = (
            "[트랙: 방어·위험관리 전용(DEFENSE)] 이번 검토는 국면 급변·악재·드리프트 대응 전용이다. "
            "신규 종목 편입(adds) 없이 기존 보유 종목의 위험 축소·비중 조절·제외만 검토하라."
        )
        macro_context = f"{defense_note}\n\n{macro_context}" if macro_context else defense_note
    else:
        slot_status = (
            f"[포트폴리오 슬롯 현황] 현재 활성 {active_held_count}/{effective_max_symbols}종목 "
            + (
                "(만석 — 신규 편입 시 기존 종목 퇴출이 필요하므로 숙성도·기대수익 우위가 명확할 때만 교체하라)"
                if active_held_count >= effective_max_symbols
                else f"(여유 슬롯 {effective_max_symbols - active_held_count}개)"
            )
        )
        macro_context = f"{slot_status}\n\n{macro_context}" if macro_context else slot_status
    latest_digest = await db.get_latest_insight_digest(conn)

    # [Phase 3] 공분산·HRP 포트폴리오 리스크 진단을 AI 리밸런싱 컨텍스트에 주입 (추가 API 호출 0회)
    if getattr(settings, "AI_REBALANCE_HRP_CONTEXT_ENABLED", True) and len(returns_by_symbol) >= 2:
        try:
            cov_est = portfolio_risk.estimate_shrunk_covariance(returns_by_symbol, lookback=60)
            risk_summary = portfolio_risk.compute_portfolio_risk_summary(
                active_weights,
                cov_est,
                high_corr_th=getattr(settings, "RISK_CORR_CLUSTER_THRESHOLD", 0.70),
                min_weight=settings.AI_REBALANCE_MIN_SYMBOL_WEIGHT_PCT,
                max_weight=settings.MAX_POSITION_PCT,
            )
            hrp_text = portfolio_risk.format_risk_context_for_llm(risk_summary, name_map=name_map)
            macro_context = f"{macro_context}\n\n{hrp_text}" if macro_context else hrp_text
        except Exception:
            logger.debug("HRP 리스크 컨텍스트 생성 실패 - 기본 컨텍스트 유지", exc_info=True)

    # [모드 2] 미래전략실 거시 브리핑·총노출 상한 정책 로드
    from core import market_regime
    from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

    prof_type = (
        ("us_core_sgov" if settings.US_CORE_SGOV_ENABLED else "us_3sleeve")
        if is_meritz
        else (
            "isa_accumulation"
            if (settings.PROFILE_NAME == "isa" or getattr(settings, "ACCUMULATION_MODE", False))
            else "kr_swing"
        )
    )
    wr_policy = await load_active_war_room_policy(profile_type=prof_type)
    if not wr_policy.is_stale and wr_policy.macro_context_text:
        if wr_policy.is_active_mode2:
            macro_context = (
                f"{wr_policy.macro_context_text}\n\n[참고: CNN 심리 지표]\n{macro_context}"
                if macro_context
                else wr_policy.macro_context_text
            )
        elif wr_policy.is_shadow:
            await log_war_room_shadow_event(
                profile=settings.PROFILE_NAME,
                integration_mode="shadow",
                stage="MODE2_REBALANCE",
                rule_name="MACRO_CONTEXT_INJECT",
                symbol="PORTFOLIO",
                market="US" if is_meritz else "KR",
                baseline_action="CNN Fear&Greed 단일 컨텍스트",
                war_room_action=f"미래전략실 컨텍스트 주입 (DEFCON {wr_policy.defcon_level}, 상한 {wr_policy.gross_equity_cap:.0%})",
                defcon_level=wr_policy.defcon_level,
                regime=wr_policy.current_regime,
                reason=f"trigger={trigger_type}",
            )

    provider = get_llm_provider()
    result = await provider.propose_portfolio_changes(
        current_positions=current_positions,
        current_signals=current_signals,
        candidate_pool=candidate_pool,
        macro_context=macro_context,
        insight_digest=latest_digest,
        max_symbols=effective_max_symbols,
        min_weight=settings.AI_REBALANCE_MIN_SYMBOL_WEIGHT_PCT,
        max_weight=settings.MAX_POSITION_PCT,
        max_symbols_added=effective_max_added,
        max_symbols_removed=effective_max_removed,
        max_weight_delta_pct=settings.AI_REBALANCE_MAX_WEIGHT_DELTA_PCT,
        max_turnover_pct=effective_max_turnover_pct,
        total_equity=total_equity,
    )

    if result.get("degraded"):
        context_json = json.dumps(
            {"input": {"current_positions": current_positions, "candidate_pool": candidate_pool}, "output": result},
            ensure_ascii=False, default=str,
        )
        await db.finish_rebalance_event(
            conn, event_id, status="FAILED", error=result.get("error_kind", "llm_error"),
            context_json=context_json,
        )
        return {"event_id": event_id, "status": "FAILED", "reason": result.get("rationale", "")}

    proxy_enabled = await get_effective_proxy_trading(conn)
    if proxy_enabled:
        # LLM이 해외 원주(GOOGL, NVDA 등)를 제안한 경우 국장 대체 ETF로 자동 매핑
        new_adds = []
        for a in result.get("adds", []):
            sym = a.get("symbol", "")
            proxy_info = proxy_mapping.get_proxy_etf(sym)
            if proxy_info:
                p_sym = proxy_info["proxy_symbol"]
                p_name = proxy_info["proxy_name"]
                new_adds.append({
                    "symbol": p_sym,
                    "name": p_name,
                    "rationale": f"[{sym} 원주 인사이트 ➔ 국장 대체ETF {p_name}] " + a.get("rationale", ""),
                })
            else:
                new_adds.append(a)
        result["adds"] = new_adds

        new_weights = {}
        for s, w in result.get("weights", {}).items():
            proxy_info = proxy_mapping.get_proxy_etf(s)
            if proxy_info:
                new_weights[proxy_info["proxy_symbol"]] = w
            else:
                new_weights[s] = w
        result["weights"] = new_weights

    add_prices: Dict[str, float] = {}
    valid_adds, rejected_adds = ([], result.get("adds", []))
    if client is not None and result.get("adds"):
        valid_adds, rejected_adds = await _validate_adds(
            client, result["adds"], candidate_pool, max_add_price=max_add_price, add_prices=add_prices,
        )
    valid_add_symbols = [a["symbol"] for a in valid_adds]


    # removes는 candidate_pool 검증 대상이 아니라 "이미 보유 중인" 종목이어야 의미가 있다.
    valid_removes = [r for r in result.get("removes", []) if r.get("symbol") in active_weights]
    remove_symbols = [r["symbol"] for r in valid_removes]

    active_held_symbols = {
        s for s, w in active_weights.items()
        if w > 0 or float((positions.get(s) or {}).get("qty") or 0) > 0
    }
    allowed_symbols = active_held_symbols | set(valid_add_symbols)
    raw_weights = result.get("weights", {})
    # LLM이 비중을 백분율(예: 15.0%, 65.0%)로 반환했을 때 0.0~1.0 소수점 단위로 자동 정규화
    total_raw_w = sum(raw_weights.values()) if raw_weights else 0.0
    scale = 100.0 if total_raw_w > 1.02 else 1.0
    proposed_weights = {
        s: round(w / scale, 4) for s, w in raw_weights.items() if s in allowed_symbols
    }
    for symbol in remove_symbols:
        proposed_weights[symbol] = 0.0  # 제외 = 목표비중 0

    symbol_prices: Dict[str, float] = {}
    for p in current_positions:
        if p.get("current_price") and float(p["current_price"]) > 0:
            symbol_prices[p["symbol"]] = float(p["current_price"])
    for c in candidate_pool:
        if c.get("last_close") and float(c["last_close"]) > 0:
            symbol_prices.setdefault(c["symbol"], float(c["last_close"]))
    symbol_prices.update(add_prices)
    held_quantities = {
        s: float((positions.get(s) or {}).get("qty") or 0.0)
        for s in (allowed_symbols | set(active_weights))
    }

    context_json = json.dumps(
        {
            "input": {"current_positions": current_positions, "candidate_pool": candidate_pool},
            "output": result,
            "rejected_adds": rejected_adds,
        },
        ensure_ascii=False, default=str,
    )

    defensive_syms = {
        s for s in (set(proposed_weights) | set(active_weights))
        if market_regime.is_defensive_asset(s, name_map.get(s, ""))
    }
    enforce_gross_cap = (
        wr_policy.gross_equity_cap
        if (wr_policy.is_active_mode2 and not wr_policy.is_stale and wr_policy.gross_equity_cap < 0.999)
        else None
    )

    remove_exit_types = {
        r["symbol"]: str(r.get("exit_type") or "UNKNOWN").upper()
        for r in valid_removes
        if r.get("symbol")
    }
    holding_days = {
        p["symbol"]: float(p["days_held"])
        for p in current_positions
        if p.get("days_held") is not None
    }
    position_returns = {
        p["symbol"]: float(p["roi_pct"]) / 100.0
        for p in current_positions
        if p.get("roi_pct") is not None
    }

    validation = validate_proposal(
        proposed_weights,
        active_weights,
        adds=valid_add_symbols,
        removes=remove_symbols,
        max_turnover_pct=effective_max_turnover_pct,
        max_weight_delta_pct=settings.AI_REBALANCE_MAX_WEIGHT_DELTA_PCT,
        max_symbols_added=effective_max_added,
        max_symbols_removed=effective_max_removed,
        min_symbol_weight_pct=settings.AI_REBALANCE_MIN_SYMBOL_WEIGHT_PCT,
        max_symbol_weight_pct=settings.MAX_POSITION_PCT,
        max_portfolio_symbols=effective_max_symbols,
        total_equity=total_equity,
        symbol_prices=symbol_prices,
        held_quantities=held_quantities,
        max_add_weight_pct=max_add_weight,
        max_non_defensive_equity_pct=enforce_gross_cap,
        defensive_symbols=defensive_syms,
        remove_exit_types=remove_exit_types,
        holding_days=holding_days,
        position_returns=position_returns,
        min_hold_days=settings.AI_REBALANCE_MIN_HOLD_DAYS,
        min_hold_loss_bypass_pct=settings.AI_REBALANCE_MIN_HOLD_LOSS_BYPASS_PCT,
        max_total_weight_pct=max_total_weight_pct,
    )
    # Shadow 모드: 실제로는 차단하지 않고, 모드 2 총량 상한이 켜져 있었다면 차단됐을 제안을 감사 원장에 기록
    if validation.ok and wr_policy.is_shadow and not wr_policy.is_stale and wr_policy.gross_equity_cap < 0.999:
        shadow_check = validate_proposal(
            dict(proposed_weights),
            active_weights,
            adds=valid_add_symbols,
            removes=remove_symbols,
            max_turnover_pct=effective_max_turnover_pct,
            max_weight_delta_pct=settings.AI_REBALANCE_MAX_WEIGHT_DELTA_PCT,
            max_symbols_added=effective_max_added,
            max_symbols_removed=effective_max_removed,
            min_symbol_weight_pct=settings.AI_REBALANCE_MIN_SYMBOL_WEIGHT_PCT,
            max_symbol_weight_pct=settings.MAX_POSITION_PCT,
            max_portfolio_symbols=effective_max_symbols,
            total_equity=total_equity,
            symbol_prices=symbol_prices,
            held_quantities=held_quantities,
            max_add_weight_pct=max_add_weight,
            max_non_defensive_equity_pct=wr_policy.gross_equity_cap,
            defensive_symbols=defensive_syms,
            remove_exit_types=remove_exit_types,
            holding_days=holding_days,
            position_returns=position_returns,
            min_hold_days=settings.AI_REBALANCE_MIN_HOLD_DAYS,
            min_hold_loss_bypass_pct=settings.AI_REBALANCE_MIN_HOLD_LOSS_BYPASS_PCT,
            max_total_weight_pct=max_total_weight_pct,
        )
        if not shadow_check.ok:
            await log_war_room_shadow_event(
                profile=settings.PROFILE_NAME,
                integration_mode="shadow",
                stage="MODE2_REBALANCE",
                rule_name="GROSS_EQUITY_CAP",
                symbol="PORTFOLIO",
                market="US" if is_meritz else "KR",
                baseline_action=f"PROPOSED (비중합 {sum(proposed_weights.values()):.0%})",
                war_room_action=f"BLOCKED (공격형 상한 {wr_policy.gross_equity_cap:.0%})",
                defcon_level=wr_policy.defcon_level,
                regime=wr_policy.current_regime,
                reason=shadow_check.reason,
            )
    if not validation.ok:
        await db.finish_rebalance_event(
            conn, event_id, status="BLOCKED", error=validation.reason, context_json=context_json,
        )
        return {"event_id": event_id, "status": "BLOCKED", "reason": validation.reason}

    proposal_ids = []
    for symbol, weight in proposed_weights.items():
        proposal_id = await db.propose_target_weight(
            conn, symbol, weight, proposed_by="llm",
            rationale=result.get("rationale", ""), rebalance_event_id=event_id,
        )
        proposal_ids.append(proposal_id)

    proposed_snapshot = json.dumps(
        {"weights": proposed_weights, "symbols": list(set(symbols) | set(valid_add_symbols))},
        ensure_ascii=False,
    )
    await db.finish_rebalance_event(
        conn, event_id, status="PROPOSED", proposed_snapshot_json=proposed_snapshot,
        rationale=result.get("rationale", ""), context_json=context_json,
        symbols_added_json=json.dumps(valid_adds, ensure_ascii=False) if valid_adds else None,
        symbols_removed_json=json.dumps(valid_removes, ensure_ascii=False) if valid_removes else None,
    )
    return {
        "event_id": event_id,
        "status": "PROPOSED",
        "proposal_ids": proposal_ids,
        "adds": valid_add_symbols,
        "removes": remove_symbols,
        "rationale": result.get("rationale", ""),
    }
