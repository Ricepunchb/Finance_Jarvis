# core/reconciliation.py
"""엔진 시작 시(크래시 재기동 포함) 반드시 먼저 실행해야 하는 대조 절차.

접수 여부가 불명확한 주문은 종목, 방향, 수량, 거래일과 번호를 대조한다.
원장 모드에서는 주문번호가 없으면 보류한다. 조회 실패 시 재전송하지 않는다.
"""
import logging
import math
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import aiosqlite

from core import db, kis_domestic, meritz_overseas
from core.config import settings

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")

# intent 생성 시각과 KIS 체결내역의 주문시각(ord_tmd) 사이에 허용하는 오차.
MATCH_WINDOW_SEC = 180

_SIDE_TO_SLL_BUY_CD = {"sell": "01", "buy": "02"}

# 국내/해외 체결내역 조회 응답의 필드명이 달라서(ord_qty vs ft_ord_qty 등)
# market별로 어떤 필드를 볼지만 표로 관리하고, 매칭/상태판정 로직 자체는 공유한다.
_MARKET_FIELDS = {
    "domestic": {"qty": "ord_qty", "price": "ord_unpr", "ccld_qty": "tot_ccld_qty", "ccld_price": "avg_prvs"},
    "overseas": {"qty": "ft_ord_qty", "price": "ft_ord_unpr3", "ccld_qty": "ft_ccld_qty", "ccld_price": "ft_ccld_unpr3"},
}


def _ord_tmd_to_epoch(ord_tmd: str, reference_epoch: float) -> Optional[float]:
    """'HHMMSS' 형태의 KIS 주문시각을 reference_epoch와 같은 날짜의 epoch로 변환."""
    if not ord_tmd or len(ord_tmd) < 6:
        return None
    ref_dt_kst = datetime.fromtimestamp(reference_epoch, tz=KST)
    try:
        h, m, s = int(ord_tmd[0:2]), int(ord_tmd[2:4]), int(ord_tmd[4:6])
    except ValueError:
        return None
    if h > 23 or m > 59 or s > 59:
        return None
    combined = ref_dt_kst.replace(hour=h, minute=m, second=s, microsecond=0)
    return combined.timestamp()


def _resolve_status(row: Dict[str, Any], market: str = "domestic") -> str:
    fields = _MARKET_FIELDS[market]
    ccld_qty = float(row.get(fields["ccld_qty"]) or 0)
    ord_qty = float(row.get(fields["qty"]) or 0)

    if ccld_qty >= ord_qty and ord_qty > 0:
        return "FILLED"

    if market == "domestic":
        rjct_qty = float(row.get("rjct_qty") or 0)
        cncl_yn = row.get("cncl_yn") == "Y"
        if cncl_yn:  # 부분 체결 후 잔량 취소도 종결. 체결분은 별도로 기록한다.
            return "CANCELLED"
        if rjct_qty > 0 and ccld_qty == 0:
            return "REJECTED"
    else:
        # 해외 체결내역(inquire-ccnl)은 거부사유(rjct_rson)만 확인한다 — 정정취소구분(rvse_cncl_dvsn)의
        # 정확한 코드값 의미가 공식 문서에 명확히 나오지 않아 취소 자동판정은 v1에서 보류한다
        # (안전한 방향: 취소된 주문도 그냥 SUBMITTED로 남아 다음 재기동 때 다시 검토됨 - 중복주문으로는
        # 이어지지 않음).
        rjct_rson = (row.get("rjct_rson") or "").strip()
        if rjct_rson and rjct_rson != "0" and ccld_qty == 0:
            return "REJECTED"

    if ccld_qty > 0:
        return "PARTIALLY_FILLED"
    return "SUBMITTED"


async def _find_candidates(
    ccld_rows: List[Dict[str, Any]], intent: Dict[str, Any]
) -> List[Dict[str, Any]]:
    # 주문번호는 거래일마다 재사용될 수 있다. 번호가 있으면 추정 매칭 금지.
    kis_odno = str(intent.get("kis_order_no") or "").strip()
    dates = {datetime.fromtimestamp(intent["created_at"], tz=KST).strftime("%Y%m%d")}
    if intent.get("market") == "overseas":
        dates.add(datetime.fromtimestamp(intent["created_at"], ZoneInfo("America/New_York")).strftime("%Y%m%d"))
    market = intent.get("market", "domestic")
    fields = _MARKET_FIELDS[market]
    side_cd = _SIDE_TO_SLL_BUY_CD.get(intent["side"])
    candidates = []
    for row in ccld_rows:
        if row.get("pdno") != intent["symbol"]:
            continue
        if row.get("sll_buy_dvsn_cd") != side_cd:
            continue
        if float(row.get(fields["qty"]) or -1) != float(intent["qty"]):
            continue
        order_date = str(row.get("ord_dt") or "").replace("-", "")[:8]
        if order_date and order_date not in dates:
            continue
        if kis_odno:
            if str(row.get("odno") or "").strip().lstrip("0") == kis_odno.lstrip("0"):
                candidates.append(row)
            continue
        if intent["order_type"] == "limit":
            if float(row.get(fields["price"]) or -1) != float(intent["price"] or -1):
                continue
        ord_epoch = _ord_tmd_to_epoch(row.get("ord_tmd", ""), intent["created_at"])
        if ord_epoch is None:
            continue
        if abs(ord_epoch - intent["created_at"]) > MATCH_WINDOW_SEC:
            continue
        candidates.append(row)
    return candidates


async def reconcile_positions(client: Any, conn: aiosqlite.Connection) -> None:
    """잔고조회 결과를 ground truth로 삼아 positions 테이블을 강제 재동기화한다 (국내+해외).
    잔고에서 사라진(전량 청산된) 종목은 qty=0으로 내려 진입 상태를 초기화한다."""
    is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"

    if not is_meritz:
        try:
            balance = await kis_domestic.get_balance(client, strict=True)
            held = {
                h["pdno"]: (float(h.get("hldg_qty") or 0), float(h.get("pchs_avg_pric") or 0), "KRW")
                for h in balance["holdings"] if h.get("pdno")
            }
            await db.sync_positions_from_balance(conn, held, overseas=False)
            logger.info(f"KIS 국내 잔고 동기화(더블 체크) 완료: {list(held.keys())} ({len(held)}종목)")
        except Exception:
            logger.exception("국내 잔고 동기화 중 오류 발생")

    if settings.DOMESTIC_ONLY and not is_meritz:
        return  # 국내 전용 KIS 모드: 해외 잔고는 조회하지 않고 기존 해외 positions 행도 건드리지 않는다

    try:
        present = await meritz_overseas.get_present_balance_usd(client)
    except Exception:
        # 해외 잔고 조회 실패를 "보유 없음"으로 오인해 해외 포지션을 0으로 내리지 않도록 동기화도 건너뛴다.
        if is_meritz:
            logger.exception("메리츠 해외 잔고 동기화 실패 — 다음 대조에서 재시도")
        else:
            logger.debug("해외 잔고 조회 실패(국내 계좌 정상 스킵)", exc_info=True)
        return
    held_overseas = {
        h["pdno"]: (float(h.get("cblc_qty13") or 0), float(h.get("avg_unpr3") or 0), h.get("crcy_cd") or "USD")
        for h in present["holdings"] if h.get("pdno")
    }
    await db.sync_positions_from_balance(conn, held_overseas, overseas=True)
    logger.info(f"해외 잔고 동기화(더블 체크) 완료: {list(held_overseas.keys())} ({len(held_overseas)}종목)")


async def reconcile_unresolved_intents(
    client: Any, conn: aiosqlite.Connection, min_age_sec: float = 0.0
) -> None:
    """PENDING/SUBMITTED 상태로 남아있는 intent를 실제 브로커 기록과 대조하고, 체결분은 fills에 기록한다.

    재기동 시(min_age_sec=0)에는 이 함수가 끝나기 전까지 엔진이 신규 주문을 절대 내지 않아야 한다.
    사이클 중에도 주기적으로 호출한다(min_age_sec>0) — 웹소켓이 체결통보를 놓쳐도 다음 사이클에
    상태/체결가가 복구되도록. 조회 시작일은 가장 오래된 미해결 intent의 생성일이라, 날짜를 넘겨
    남은 주문도 대조된다.
    """
    unresolved = await db.get_unresolved_intents(conn, min_age_sec=min_age_sec)
    is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"

    market = "overseas" if is_meritz else "domestic"
    unresolved = [i for i in unresolved if i["market"] == market]
    if not unresolved:
        return

    if settings.ORDER_LEDGER_ENABLED:
        from core.ledger.service import poll_open
        await poll_open(client, conn, unresolved)
        return
    oldest = min(i["created_at"] for i in unresolved)
    start_tz = ZoneInfo("America/New_York") if is_meritz else KST
    start = datetime.fromtimestamp(oldest, tz=start_tz).strftime("%Y%m%d")
    today = datetime.now(tz=KST).strftime("%Y%m%d")

    fetch = meritz_overseas.get_ccnl if is_meritz else kis_domestic.get_daily_ccld
    rows = None
    if any(not str(i.get("kis_order_no")).startswith("SHADOW_") for i in unresolved):
        try:
            rows = await fetch(client, start_date=start, end_date=today, strict=True)
        except Exception:
            logger.exception("%s 체결내역 조회 실패 — 미해결 상태 유지", market)

    for intent in unresolved:
        odno = str(intent.get("kis_order_no") or "")
        # [SHADOW 모드 처리] 가상 주문번호(SHADOW_*)는 실제 브로커 내역에 없으므로 가상 체결로 완결
        if odno.startswith("SHADOW_"):
            fill_qty = float(intent["qty"])
            fill_price = float(intent.get("price") or 0.0)
            await db.record_rest_fill(conn, intent["intent_id"], fill_qty, fill_price)
            await db.update_order_intent(conn, intent["intent_id"], status="FILLED")
            logger.info(f"[SHADOW MODE] 가상 체결 확정 대조: intent={intent['intent_id']}, {intent['symbol']} {fill_qty}주 @ {fill_price}")
            continue

        if rows is None:
            if intent["status"] == "SUBMITTED":
                await db.update_order_intent(conn, intent["intent_id"], "UNKNOWN")
            continue
        try:
            candidates = await _find_candidates(rows, intent)
        except (TypeError, ValueError):
            logger.warning("주문내역 형식 오류 — 해당 종목만 대조 보류", exc_info=True)
            continue
        if not candidates:
            # 조회 지연이나 외부 거래가 있을 수 있어 잔고 차이로 체결을 만들지 않는다.
            if not odno:
                await db.update_order_intent(conn, intent["intent_id"], status="UNKNOWN")
                continue
            age = time.time() - intent["created_at"]
            expiry = 48 if intent["status"] == "PARTIALLY_FILLED" else 24
            if age > expiry * 3600:
                cur = await conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN o.side='buy' THEN f.qty ELSE -f.qty END),0) "
                    "FROM fills f JOIN order_intents o USING(intent_id) WHERE o.symbol=?",
                    (intent["symbol"],),
                )
                net = (await cur.fetchone())[0]
                pos = await db.get_position(conn, intent["symbol"])
                status = "CANCELLED" if pos and pos["qty"] == net else "UNKNOWN"
                await db.update_order_intent(conn, intent["intent_id"], status=status)
            continue
        if len(candidates) == 1:
            row = candidates[0]
            fields = _MARKET_FIELDS[market]
            try:
                status = _resolve_status(row, market=market)
                ccld_qty_val = float(row.get(fields["ccld_qty"]) or 0)
                ccld_price_val = float(row.get(fields["ccld_price"]) or 0)
                if not 0 <= ccld_qty_val <= intent["qty"] or (
                    ccld_qty_val and not (math.isfinite(ccld_price_val) and ccld_price_val > 0)
                ):
                    logger.warning("체결 수량/단가 오류 — 대조 보류")
                    continue
                delta_qty = await db.record_rest_fill(
                    conn, intent["intent_id"], ccld_qty_val, ccld_price_val,
                )
                await conn.execute(
                    "UPDATE order_intents SET status=?, kis_order_no=COALESCE(?,kis_order_no), updated_at=? "
                    "WHERE intent_id=? AND status IN ('PENDING','UNKNOWN','SUBMITTED','PARTIALLY_FILLED') "
                    "AND (SELECT COALESCE(SUM(qty),0) FROM fills WHERE intent_id=?)=?",
                    (status, row.get("odno"), time.time(), intent["intent_id"], intent["intent_id"], ccld_qty_val),
                )
                await conn.commit()
                if delta_qty > 0:
                    try:
                        from core.us_market.notifier import notify_trade_fill
                        await notify_trade_fill(
                            side=str(intent.get("side") or ""),
                            symbol=str(intent.get("symbol") or ""),
                            qty=delta_qty,
                            price=ccld_price_val,
                            market=str(intent.get("market") or "domestic"),
                            reason=str(intent.get("reason") or ""),
                            order_no=str(row.get("odno") or intent.get("kis_order_no") or ""),
                        )
                    except Exception:
                        logger.exception("REST 체결 대조 텔레그램 알림 발송 중 예외")
            except ValueError:
                logger.warning(f"체결내역 수치 파싱 실패 - fills 기록 생략 (intent={intent['intent_id']})")
        else:
            # 후보가 여러 개면 추측하지 않는다 — 사람이 확인할 때까지 이 종목은 매매 금지 대상.
            await db.update_order_intent(conn, intent["intent_id"], status="UNKNOWN")


async def run_startup_reconciliation(client: Any, conn: aiosqlite.Connection) -> None:
    await reconcile_unresolved_intents(client, conn)
    await reconcile_positions(client, conn)
    await db.set_state(conn, "last_reconciled_at", str(time.time()))
