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
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import aiosqlite

from core import db, kis_domestic, meritz_overseas
from core.config import settings
from core.order_safety import TradingHalted, _send_lock, guarded_send
from core.execution import parse_kis_asking_price
from core.kis_common import KisApiError
from core.meritz_client import MeritzApiError
from core.utils.tick_size import adjust_to_tick_size, is_krx_etf

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")


def _normalize_odno(odno: Optional[str]) -> str:
    return (odno or "").strip().lstrip("0")


def _compute_price_drift_pct(side: str, order_price: float, current_price: float) -> float:
    """주문가 대비 현재가가 불리하게 이탈한 비율(양수 = 도망감, 음수 = 유리한 방향)."""
    if order_price <= 0 or current_price <= 0:
        return 0.0
    if side == "buy":
        return (current_price - order_price) / order_price
    return (order_price - current_price) / order_price


async def _mark_unverified_open_order(
    conn: aiosqlite.Connection,
    intent: Dict[str, Any],
    reason_code: str,
    detail: str,
) -> None:
    """원주문 조회 누락 또는 거래소 경로 미확인 시 재전송을 막고 원장 대조를 기다린다."""
    if not settings.ORDER_LEDGER_ENABLED:
        return
    await conn.execute(
        "UPDATE order_intents SET status='UNKNOWN', updated_at=unixepoch() "
        "WHERE intent_id=? AND status IN ('SUBMITTED','PARTIALLY_FILLED')",
        (intent["intent_id"],),
    )
    await conn.execute(
        "INSERT INTO ledger_holds(market,symbol,reason,detail,since) VALUES(?,?,?,?,unixepoch()) "
        "ON CONFLICT(market,symbol,reason) DO UPDATE SET detail=excluded.detail",
        (intent.get("market") or "domestic", intent["symbol"], reason_code, detail),
    )
    await conn.commit()


def _resolve_domestic_route(broker_row: Dict[str, Any], intent: Dict[str, Any]) -> Optional[str]:
    """원주문의 거래소 경로(KRX/NXT/SOR)를 검증한다.
    브로커 응답에 거래소 필드가 존재하지만 유효하지 않으면 None을 반환(임의 KRX 폴백 차단).
    """
    present, excg = kis_domestic.extract_order_exchange(broker_row)
    if present:
        return excg
    intent_excg = kis_domestic.normalize_exchange_code(intent.get("exchange_code"), allow_all=False)
    return intent_excg or "KRX"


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
        cancelable_rows = await kis_domestic.get_cancelable_orders(client, strict=True)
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
        age_sec = now_ts - float(intent.get("created_at") or now_ts)
        if not odno_norm or odno_norm not in by_odno:
            if age_sec >= stale_cancel_sec:
                await _mark_unverified_open_order(
                    conn,
                    intent,
                    "UNVERIFIED_OPEN_ORDER",
                    f"odno={intent.get('kis_order_no') or 'missing'} absent from cancelable list after {age_sec:.0f}s",
                )
            summary["skipped"] += 1
            continue

        broker_row = by_odno[odno_norm]
        psbl_qty = float(broker_row.get("psbl_qty") or 0)
        orgno = str(broker_row.get("ord_gno_brno") or broker_row.get("krx_fwdg_ord_orgno") or "").strip()
        if (psbl_qty <= 0 or not orgno or psbl_qty > intent["qty"]
                or broker_row.get("pdno") not in ("", None, intent["symbol"])):
            summary["skipped"] += 1
            continue

        excg_route = _resolve_domestic_route(broker_row, intent)
        if not excg_route:
            await _mark_unverified_open_order(
                conn,
                intent,
                "UNVERIFIED_ROUTE",
                f"odno={intent.get('kis_order_no')} unverified exchange route in cancelable row",
            )
            logger.warning(
                f"[OrderManager] '{intent['symbol']}' 원주문 거래소 경로 미확인 — 정정/취소 보류 (odno={intent.get('kis_order_no')})"
            )
            summary["skipped"] += 1
            continue

        symbol = intent["symbol"]
        side = intent["side"]
        order_price = float(intent.get("price") or 0)
        revise_count = int(intent.get("revise_count") or 0)

        # 1. 장기 미체결 만료 취소 (다음 사이클에 최신 조건으로 재평가)
        if age_sec >= stale_cancel_sec:
            try:
                ack = await kis_domestic.cancel_order(
                    client, symbol, orgno, intent["kis_order_no"], excg_id_dvsn_cd=excg_route
                )
                await _cancel_ack(conn, intent["intent_id"], ack)
                summary["cancelled"] += 1
                logger.info(
                    f"[OrderManager] '{symbol}' 장기 미체결({age_sec:.0f}s) 만료 취소 요청 접수 "
                    f"(odno={intent['kis_order_no']}, excg={excg_route})"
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
                ack = await kis_domestic.cancel_order(
                    client, symbol, orgno, intent["kis_order_no"], excg_id_dvsn_cd=excg_route
                )
                await _cancel_ack(conn, intent["intent_id"], ack)
                summary["cancelled"] += 1
                logger.info(
                    f"[OrderManager] '{symbol}' 추격 한도 초과({drift_pct:+.2%} > {max_chase_pct:+.2%}) 미체결 취소 (excg={excg_route})"
                )
            except KisApiError as e:
                logger.info(f"[OrderManager] '{symbol}' 추격초과 취소 거절(체결 완료 가능성): {e.msg1}")
                summary["skipped"] += 1
            continue

        # 0 < drift <= max_chase_pct 이고 아직 정정 이력 없음 -> 거래소 원자적 정정 1회 실행
        # 단, PARTIALLY_FILLED 주문은 정정 시 신규 ODNO가 발급되어 기존 fills 누적 차감 회계와 충돌하므로 정정 제외
        if (drift_pct > 0 and revise_count < 1 and psbl_qty == intent["qty"]
                and intent.get("status") != "PARTIALLY_FILLED"):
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
                    rev_res = await guarded_send(conn, None, kis_domestic.revise_order,
                        client, symbol, orgno, intent["kis_order_no"], clean_new_price,
                        excg_id_dvsn_cd=excg_route,
                        revision_id=intent["intent_id"], original_no=intent["kis_order_no"],
                    )
                    new_odno = rev_res.get("ODNO") or rev_res.get("odno")
                    await db.record_order_revision(
                        conn, intent["intent_id"], float(clean_new_price), new_order_no=new_odno
                    )
                    summary["revised"] += 1
                    logger.info(
                        f"[OrderManager] '{symbol}' 원자적 정정 완료({excg_route}): {order_price:,.0f} -> {clean_new_price:,.0f}원"
                    )
                except TradingHalted:
                    summary["skipped"] += 1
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
        from core.ledger.model import key, trading_day
        day = trading_day(intent["created_at"], "overseas")
        try:
            records = await meritz_overseas.get_ccnl(client, start_date=day, end_date=day, strict=True)
            matches = [r for r in records if key(r.get("odno")) == key(odno) and r.get("pdno") == symbol
                       and str(r.get("ord_dt") or "").replace("-", "") == day]
            if len(matches) != 1 or any(key(r.get("orgl_oder_no")) == key(odno) for r in records):
                summary["skipped"] += 1
                continue
            from core.ledger.model import shares
            remaining_qty = shares(matches[0].get("nccs_qty"))
            if not 0 < remaining_qty <= intent["qty"]:
                summary["skipped"] += 1
                continue
            oder_date = day
            ack = await meritz_overseas.cancel_order(
                client, exchange, symbol, odno, remaining_qty, oder_date=oder_date, shadow=False
            )
            await _cancel_ack(conn, intent["intent_id"], ack)
            summary["cancelled"] += 1
            logger.info(
                f"[OrderManager] 해외 '{symbol}' 장기 미체결({age_sec:.0f}s) 만료 취소 요청 접수 "
                f"(odno={odno}, qty={remaining_qty}, oder_date={oder_date})"
            )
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
        "AND order_type = 'limit' AND kis_order_no IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM ledger_holds h WHERE h.market=order_intents.market "
        "AND h.symbol=order_intents.symbol AND ?)", (settings.ORDER_LEDGER_ENABLED,)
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


async def _cancel_ack(conn, intent_id, ack=None):
    """A cancellation acknowledgement can race with the final fill."""
    if settings.ORDER_LEDGER_ENABLED and isinstance(ack, dict):
        number = ack.get("ODNO") or ack.get("odno")
        if number:
            await conn.execute(
                "INSERT INTO order_events(intent_id,kind,order_no,parent_no,qty,price,created_at) "
                "SELECT intent_id,'CANCEL_ACK',?,kis_order_no,qty,price,unixepoch() "
                "FROM order_intents WHERE intent_id=?", (str(number), intent_id),
            )
    if not settings.ORDER_LEDGER_ENABLED:
        return await db.update_order_intent(conn, intent_id, status="CANCELLED")
    await conn.execute(
        "UPDATE order_intents SET status='UNKNOWN', updated_at=unixepoch() "
        "WHERE intent_id=? AND status IN ('SUBMITTED','PARTIALLY_FILLED')", (intent_id,),
    )
    await conn.commit()


async def cancel_open_orders_by_reasons(
    client: Any,
    conn: aiosqlite.Connection,
    *,
    market: str,
    reasons: Iterable[str],
    is_meritz: bool,
) -> Dict[str, Any]:
    """지정 reason 집합의 미체결 매도 주문만 선택적으로 브로커 취소한다.

    실행 순서:
    1. `_send_lock` 대기 후 전송 중인 `guarded_send`가 마무리되길 기다린다.
    2. 대상 `open_intents`가 없으면 브로커 API를 호출하지 않고 즉시 반환한다.
    3. 브로커 미체결 목록에 이미 없거나 잔량 0이면 `already_closed`로 분류한다(체결 가능성 보존).
    4. 취소 ACK를 받은 주문은 반드시 `_cancel_ack()`로 처리해 원장 대조 불변식을 유지한다.
    """
    result: Dict[str, Any] = {
        "found": 0,
        "cancelled": [],
        "already_closed": [],
        "failed": [],
        "broker_query_error": None,
    }
    async with _send_lock:
        pass

    open_intents = await db.list_open_order_intents_by_reasons(
        conn, market=market, side="sell", reasons=reasons
    )
    result["found"] = len(open_intents)
    if not open_intents:
        return result

    if client is None:
        result["broker_query_error"] = "브로커 클라이언트 미연결"
        for intent in open_intents:
            result["failed"].append({
                "intent_id": intent["intent_id"],
                "symbol": intent["symbol"],
                "order_no": intent.get("kis_order_no"),
                "error": "브로커 클라이언트 미연결",
            })
        return result

    if is_meritz:
        from core.ledger.model import key, shares, trading_day

        symbol_info = await db.get_portfolio_symbol_info(conn)
        by_day: Dict[str, List[Dict[str, Any]]] = {}
        for intent in open_intents:
            odno_raw = str(intent.get("kis_order_no") or "").strip()
            symbol = intent["symbol"]
            if getattr(settings, "SHADOW_MODE", False) or odno_raw.startswith("SHADOW_"):
                exchange = (
                    intent.get("exchange_code")
                    or (symbol_info.get(symbol) or {}).get("exchange")
                    or "NASD"
                )
                try:
                    ack = await meritz_overseas.cancel_order(
                        client, exchange, symbol, odno_raw, int(float(intent["qty"])), shadow=True
                    )
                    await _cancel_ack(conn, intent["intent_id"], ack)
                    result["cancelled"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "qty": int(float(intent["qty"])),
                    })
                except Exception as e:
                    result["failed"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "error": str(e),
                    })
                continue
            day = trading_day(intent["created_at"], "overseas")
            by_day.setdefault(day, []).append(intent)

        query_errors: List[str] = []
        for day, day_intents in by_day.items():
            try:
                records = await meritz_overseas.get_ccnl(
                    client, start_date=day, end_date=day, strict=True
                )
            except Exception as e:
                err_msg = f"해외 미체결 조회 실패({day}): {e}"
                logger.warning("[OrderManager] %s", err_msg)
                query_errors.append(err_msg)
                for intent in day_intents:
                    result["failed"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": intent["symbol"],
                        "order_no": intent.get("kis_order_no"),
                        "error": err_msg,
                    })
                continue

            for intent in day_intents:
                odno_raw = str(intent.get("kis_order_no") or "").strip()
                symbol = intent["symbol"]
                matches = [
                    r for r in (records or [])
                    if key(r.get("odno")) == key(odno_raw)
                    and r.get("pdno") == symbol
                    and str(r.get("ord_dt") or "").replace("-", "") == day
                ]
                has_cancel_child = any(
                    key(r.get("orgl_oder_no")) == key(odno_raw) for r in (records or [])
                )
                if not matches or has_cancel_child:
                    result["already_closed"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "detail": "브로커 미체결 목록에 없음(체결 또는 취소 완료 가능성)",
                    })
                    continue
                if len(matches) != 1:
                    result["failed"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "error": f"동일 주문번호 다건 매칭({len(matches)}건)",
                    })
                    continue
                try:
                    remaining_qty = shares(matches[0].get("nccs_qty"))
                except Exception as e:
                    result["failed"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "error": f"잔량 파싱 실패: {e}",
                    })
                    continue
                if remaining_qty <= 0:
                    result["already_closed"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "detail": "잔여 미체결 수량 0(체결 완료 가능성)",
                    })
                    continue
                exchange = (
                    intent.get("exchange_code")
                    or (symbol_info.get(symbol) or {}).get("exchange")
                    or "NASD"
                )
                try:
                    ack = await meritz_overseas.cancel_order(
                        client, exchange, symbol, odno_raw, int(remaining_qty),
                        oder_date=day, shadow=False,
                    )
                    await _cancel_ack(conn, intent["intent_id"], ack)
                    result["cancelled"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "qty": int(remaining_qty),
                    })
                    logger.info(
                        "[OrderManager] 선택 취소 요청 접수(해외): %s odno=%s qty=%d",
                        symbol, odno_raw, int(remaining_qty),
                    )
                except (MeritzApiError, Exception) as e:
                    result["failed"].append({
                        "intent_id": intent["intent_id"],
                        "symbol": symbol,
                        "order_no": odno_raw,
                        "error": str(e),
                    })
                    logger.warning(
                        "[OrderManager] 선택 취소 실패(해외): %s odno=%s err=%s",
                        symbol, odno_raw, e,
                    )
        if query_errors:
            result["broker_query_error"] = "; ".join(query_errors)
        return result

    # 국내 (KIS)
    try:
        cancelable_rows = await kis_domestic.get_cancelable_orders(client, strict=True)
    except Exception as e:
        err_msg = f"국내 정정취소가능주문 조회 실패: {e}"
        logger.warning("[OrderManager] %s", err_msg)
        result["broker_query_error"] = err_msg
        for intent in open_intents:
            result["failed"].append({
                "intent_id": intent["intent_id"],
                "symbol": intent["symbol"],
                "order_no": intent.get("kis_order_no"),
                "error": err_msg,
            })
        return result

    by_odno: Dict[str, Dict[str, Any]] = {}
    for row in cancelable_rows or []:
        odno_norm = _normalize_odno(row.get("odno") or row.get("ODNO"))
        if odno_norm:
            by_odno[odno_norm] = row

    for intent in open_intents:
        odno_raw = str(intent.get("kis_order_no") or "").strip()
        odno_norm = _normalize_odno(odno_raw)
        symbol = intent["symbol"]
        if not odno_norm or odno_norm not in by_odno:
            result["already_closed"].append({
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "order_no": odno_raw,
                "detail": "브로커 정정취소가능 목록에 없음(체결 또는 취소 완료 가능성)",
            })
            continue
        broker_row = by_odno[odno_norm]
        psbl_qty = float(broker_row.get("psbl_qty") or 0)
        if psbl_qty <= 0:
            result["already_closed"].append({
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "order_no": odno_raw,
                "detail": "취소 가능 수량 0(체결 완료 가능성)",
            })
            continue
        orgno = str(
            broker_row.get("ord_gno_brno") or broker_row.get("krx_fwdg_ord_orgno") or ""
        ).strip()
        if not orgno:
            result["failed"].append({
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "order_no": odno_raw,
                "error": "원주문 조직번호(ord_gno_brno) 누락",
            })
            continue
        excg_route = _resolve_domestic_route(broker_row, intent)
        if not excg_route:
            result["failed"].append({
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "order_no": odno_raw,
                "error": "원주문 거래소 경로 미확인(KRX 임의 폴백 차단)",
            })
            continue
        try:
            ack = await kis_domestic.cancel_order(
                client, symbol, orgno, odno_raw, excg_id_dvsn_cd=excg_route
            )
            await _cancel_ack(conn, intent["intent_id"], ack)
            result["cancelled"].append({
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "order_no": odno_raw,
                "qty": int(psbl_qty),
            })
            logger.info(
                "[OrderManager] 선택 취소 요청 접수(국내): %s odno=%s qty=%d excg=%s",
                symbol, odno_raw, int(psbl_qty), excg_route,
            )
        except KisApiError as e:
            err_msg = getattr(e, "msg1", None) or str(e)
            result["failed"].append({
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "order_no": odno_raw,
                "error": err_msg,
            })
            logger.warning(
                "[OrderManager] 선택 취소 거절/실패(국내): %s odno=%s err=%s",
                symbol, odno_raw, err_msg,
            )
        except Exception as e:
            result["failed"].append({
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "order_no": odno_raw,
                "error": str(e),
            })
            logger.warning(
                "[OrderManager] 선택 취소 예외(국내): %s odno=%s err=%s",
                symbol, odno_raw, e,
            )

    return result
