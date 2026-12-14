# core/order_manager.py
"""미체결 지정가 주문의 안전한 수명주기 관리(원자적 정정 · 만료 취소) 모듈.

안전 불변식 (Fail-Safe Invariants):
1. 이중체결 원천 차단:
   - 국내(KIS): 취소+재주문이 아닌 거래소 원자적 정정(`RVSE_CNCL_DVSN_CD="01"`)만 수행한다.
     이미 체결된 주문은 거래소가 정정을 거절하므로 절대 이중 체결이 발생하지 않는다.
   - 해외(메리츠): 원자적 정정 API가 없으므로 블라인드 취소-재주문을 절대 금지한다.
     오래된 미체결 주문의 만료 취소만 수행하고, 다음 정상 사이클에서 최신 잔고로 재평가한다.
2. 킬스위치 오작동 방지:
   - 정정/취소 거절(예: 직전 밀리초 체결 완료)은 `risk.record_order_rejection()`을 호출하지 않는다.
3. SHADOW_MODE 보호:
   - 메리츠 `SHADOW_MODE=True` 또는 `SHADOW_*` 가상 주문번호는 건드리지 않는다.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

import aiosqlite

from core import db, kis_domestic, meritz_overseas
from core.config import settings
from core.execution import parse_kis_asking_price
from core.kis_common import KisApiError
from core.meritz_client import MeritzApiError
from core.utils.tick_size import adjust_to_tick_size, is_krx_etf

logger = logging.getLogger(__name__)


def _normalize_odno(odno: Optional[str]) -> str:
    return (odno or "").strip().lstrip("0")


def _compute_price_drift_pct(side: str, order_price: float, current_price: float) -> float:
    """주문가 대비 현재가가 불리하게 이탈한 비율(양수 = 도망감, 음수 = 유리한 방향)."""
    if order_price <= 0 or current_price <= 0:
        return 0.0
    if side == "buy":
        return (current_price - order_price) / order_price
    return (order_price - current_price) / order_price


async def _manage_domestic_open_orders(
    client: Any,
    conn: aiosqlite.Connection,
    open_intents: List[Dict[str, Any]],
    *,
    now_ts: float,
    revise_after_sec: int,
    stale_cancel_sec: int,
    max_chase_pct: float,
) -> Dict[str, int]:
    summary = {"checked": 0, "revised": 0, "cancelled": 0, "skipped": 0}
    if not open_intents:
        return summary

    try:
        cancelable_rows = await kis_domestic.get_cancelable_orders(client)
    except Exception as e:
        logger.warning(f"[OrderManager] KIS 정정취소가능주문 조회 실패 - 이번 사이클 스킵: {e}")
        return summary

    by_odno: Dict[str, Dict[str, Any]] = {}
    for row in cancelable_rows or []:
        odno_norm = _normalize_odno(row.get("odno") or row.get("ODNO"))
        if odno_norm:
            by_odno[odno_norm] = row

    for intent in open_intents:
        summary["checked"] += 1
        odno_norm = _normalize_odno(intent.get("kis_order_no"))
        if not odno_norm or odno_norm not in by_odno:
            summary["skipped"] += 1
            continue

        broker_row = by_odno[odno_norm]
        psbl_qty = float(broker_row.get("psbl_qty") or 0)
        orgno = str(broker_row.get("ord_gno_brno") or broker_row.get("krx_fwdg_ord_orgno") or "").strip()
        if psbl_qty <= 0 or not orgno:
            summary["skipped"] += 1
            continue

        symbol = intent["symbol"]
        side = intent["side"]
        order_price = float(intent.get("price") or 0)
        age_sec = now_ts - float(intent.get("created_at") or now_ts)
        revise_count = int(intent.get("revise_count") or 0)

        # 1. 장기 미체결 만료 취소 (다음 사이클에 최신 조건으로 재평가)
        if age_sec >= stale_cancel_sec:
            try:
                await kis_domestic.cancel_order(client, symbol, orgno, intent["kis_order_no"])
                await db.update_order_intent(conn, intent["intent_id"], status="CANCELLED")
                summary["cancelled"] += 1
                logger.info(
                    f"[OrderManager] '{symbol}' 장기 미체결({age_sec:.0f}s) 만료 취소 완료 (odno={intent['kis_order_no']})"
                )
            except KisApiError as e:
                # 이미 체결되었을 가능성이 있으므로 킬스위치 카운트 없이 로그만 기록
                logger.info(f"[OrderManager] '{symbol}' 만료 취소 거절(체결 완료 가능성): {e.msg1}")
                summary["skipped"] += 1
            continue

        # 2. Passive 지정가 원자적 정정 (1회 한정, 허용 추격폭 이내일 때만)
        is_passive = (intent.get("execution_style") == "PASSIVE_ADAPTIVE")
        if not is_passive or age_sec < revise_after_sec or order_price <= 0:
            summary["skipped"] += 1
            continue

        current_price = 0.0
        target_price = 0.0
        try:
            if settings.EXECUTION_USE_ORDERBOOK:
                ask_raw = await kis_domestic.get_asking_price(client, symbol)
                quote = parse_kis_asking_price(ask_raw)
                if quote is not None and quote.is_valid:
                    current_price = quote.mid_price or quote.ask1
                    target_price = quote.ask1 if side == "buy" else quote.bid1
            if current_price <= 0:
                price_info = await kis_domestic.get_price(client, symbol)
                current_price = float(price_info.get("stck_prpr") or 0)
                target_price = current_price
        except Exception as e:
            logger.debug(f"[OrderManager] '{symbol}' 정정용 시세 조회 실패: {e}")
            summary["skipped"] += 1
            continue

        if current_price <= 0 or target_price <= 0:
            summary["skipped"] += 1
            continue

        drift_pct = _compute_price_drift_pct(side, order_price, target_price)

        # 추격 허용폭 초과 시 무리하게 따라가지 않고 깔끔하게 취소
        if drift_pct > max_chase_pct:
            try:
                await kis_domestic.cancel_order(client, symbol, orgno, intent["kis_order_no"])
                await db.update_order_intent(conn, intent["intent_id"], status="CANCELLED")
                summary["cancelled"] += 1
                logger.info(
                    f"[OrderManager] '{symbol}' 추격 한도 초과({drift_pct:+.2%} > {max_chase_pct:+.2%}) 미체결 취소"
                )
            except KisApiError as e:
                logger.info(f"[OrderManager] '{symbol}' 추격초과 취소 거절(체결 완료 가능성): {e.msg1}")
                summary["skipped"] += 1
            continue

        # 0 < drift <= max_chase_pct 이고 아직 정정 이력 없음 -> 거래소 원자적 정정 1회 실행
        if drift_pct > 0 and revise_count < 1:
            clean_new_price = int(
                adjust_to_tick_size(
                    target_price,
                    market="domestic",
                    is_etf=is_krx_etf(symbol),
                    side=side,
                    round_mode="ceil" if side == "buy" else "floor",
                )
            )
            if clean_new_price > 0 and clean_new_price != int(order_price):
                try:
                    rev_res = await kis_domestic.revise_order(
                        client, symbol, orgno, intent["kis_order_no"], clean_new_price
                    )
                    new_odno = rev_res.get("ODNO") or rev_res.get("odno")
                    await db.record_order_revision(
                        conn, intent["intent_id"], float(clean_new_price), new_order_no=new_odno
                    )
                    summary["revised"] += 1
                    logger.info(
                        f"[OrderManager] '{symbol}' 원자적 정정 완료: {order_price:,.0f} -> {clean_new_price:,.0f}원"
                    )
                except KisApiError as e:
                    logger.info(f"[OrderManager] '{symbol}' 원자적 정정 거절(체결 완료 가능성): {e.msg1}")
                    summary["skipped"] += 1
                continue

        summary["skipped"] += 1

    return summary


async def _manage_overseas_open_orders(
    client: Any,
    conn: aiosqlite.Connection,
    open_intents: List[Dict[str, Any]],
    *,
    now_ts: float,
    stale_cancel_sec: int,
) -> Dict[str, int]:
    """해외(메리츠) 미체결 관리: 이중체결 방지를 위해 만료 취소만 수행(재주문 금지)."""
    summary = {"checked": 0, "revised": 0, "cancelled": 0, "skipped": 0}
    if not open_intents or getattr(settings, "SHADOW_MODE", False):
        return summary

    symbol_info = await db.get_portfolio_symbol_info(conn)
    for intent in open_intents:
        summary["checked"] += 1
        odno = str(intent.get("kis_order_no") or "").strip()
        if not odno or odno.startswith("SHADOW_"):
            summary["skipped"] += 1
            continue

        age_sec = now_ts - float(intent.get("created_at") or now_ts)
        if age_sec < stale_cancel_sec:
            summary["skipped"] += 1
            continue

        symbol = intent["symbol"]
        exchange = (symbol_info.get(symbol) or {}).get("exchange") or "NASD"
        qty = int(float(intent.get("qty") or 0))
        if qty <= 0:
            summary["skipped"] += 1
            continue

        try:
            await meritz_overseas.cancel_order(
                client, exchange, symbol, odno, qty, shadow=False
            )
            await db.update_order_intent(conn, intent["intent_id"], status="CANCELLED")
            summary["cancelled"] += 1
            logger.info(f"[OrderManager] 해외 '{symbol}' 장기 미체결({age_sec:.0f}s) 만료 취소 완료 (odno={odno})")
        except (MeritzApiError, ValueError) as e:
            logger.info(f"[OrderManager] 해외 '{symbol}' 만료 취소 거절(체결/취소 완료 가능성): {e}")
            summary["skipped"] += 1

    return summary


async def manage_open_orders(
    client: Any,
    conn: aiosqlite.Connection,
    *,
    is_meritz: bool,
    now_ts: Optional[float] = None,
    revise_after_sec: Optional[int] = None,
    stale_cancel_sec: Optional[int] = None,
    max_chase_pct: Optional[float] = None,
) -> Dict[str, int]:
    """미체결 주문(SUBMITTED/PARTIALLY_FILLED)을 점검해 원자적 정정 또는 만료 취소를 수행한다."""
    ts = now_ts if now_ts is not None else time.time()
    eff_revise_after = settings.EXECUTION_REVISE_AFTER_SEC if revise_after_sec is None else revise_after_sec
    eff_stale_cancel = settings.EXECUTION_STALE_CANCEL_SEC if stale_cancel_sec is None else stale_cancel_sec
    eff_max_chase = settings.EXECUTION_MAX_CHASE_PCT if max_chase_pct is None else max_chase_pct

    cur = await conn.execute(
        "SELECT * FROM order_intents WHERE status IN ('SUBMITTED', 'PARTIALLY_FILLED') "
        "AND order_type = 'limit' AND kis_order_no IS NOT NULL"
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return {"checked": 0, "revised": 0, "cancelled": 0, "skipped": 0}

    if is_meritz:
        overseas_rows = [r for r in rows if (r.get("market") or "domestic") == "overseas"]
        return await _manage_overseas_open_orders(
            client, conn, overseas_rows, now_ts=ts, stale_cancel_sec=eff_stale_cancel
        )

    domestic_rows = [r for r in rows if (r.get("market") or "domestic") != "overseas"]
    return await _manage_domestic_open_orders(
        client,
        conn,
        domestic_rows,
        now_ts=ts,
        revise_after_sec=eff_revise_after,
        stale_cancel_sec=eff_stale_cancel,
        max_chase_pct=eff_max_chase,
    )
