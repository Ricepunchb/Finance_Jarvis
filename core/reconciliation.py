# core/reconciliation.py
"""엔진 시작 시(크래시 재기동 포함) 반드시 먼저 실행해야 하는 대조 절차.

KIS 주문 API는 클라이언트가 지정하는 idempotency key를 지원하지 않는다 (확인됨).
따라서 "이 intent가 실제로 브로커에 도달했는가"는 이번 사이클의 일별체결내역과
symbol/side/qty/price/시간창으로 fuzzy-match 하는 방법밖에 없다. 후보가 정확히
하나면 그 주문으로 확정하고, 0개면 "도달 안 함"으로 안전하게 결론 내리지만,
2개 이상이면 절대 추측하지 않고 UNKNOWN으로 멈춰 사람이 확인하게 한다.
"""
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import aiosqlite

from core import db, kis_domestic, meritz_overseas
from core.config import settings
from core.kis_client import AsyncKISClient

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
    # 1) intent에 kis_order_no가 이미 있는 경우: 주문번호(odno)로 우선 정확히 1:1 대조
    kis_odno = (intent.get("kis_order_no") or "").strip()
    if kis_odno:
        by_odno = [
            row for row in ccld_rows
            if (row.get("odno") or "").strip() == kis_odno
            or (row.get("odno") or "").strip().lstrip("0") == kis_odno.lstrip("0")
        ]
        if by_odno:
            return by_odno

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
            balance = await kis_domestic.get_balance(client)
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
        present = await meritz_overseas.get_present_balance_krw(client)
    except Exception:
        # 해외 잔고 조회가 실패해도(예: 보유 종목이 없어 계좌 자체가 해외 서비스 미이용) 국내
        # positions 재동기화는 이미 끝났으니 여기서 조용히 넘어간다 - 다음 재기동 때 다시 시도.
        # (조회 실패를 "보유 없음"으로 오인해 해외 포지션을 0으로 내리지 않도록 동기화도 건너뛴다.)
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

    if settings.DOMESTIC_ONLY and not is_meritz:
        # 국내 전용 모드: 해외 intent는 대조하지 않는다 (조회를 안 하면 기록에 없다고 오판해 NOT_SUBMITTED로 바꿔버리기 때문)
        unresolved = [i for i in unresolved if (i.get("market") or "domestic") != "overseas"]
    if not unresolved:
        return

    oldest = min(i["created_at"] for i in unresolved)
    start = datetime.fromtimestamp(oldest, tz=KST).strftime("%Y%m%d")
    today = datetime.now(tz=KST).strftime("%Y%m%d")

    domestic_rows: List[Dict[str, Any]] = []
    overseas_rows: List[Dict[str, Any]] = []

    if not is_meritz:
        try:
            domestic_rows = await kis_domestic.get_daily_ccld(client, start_date=start, end_date=today)
        except Exception:
            logger.warning("국내 체결내역 조회 실패")

    if is_meritz or not settings.DOMESTIC_ONLY:
        try:
            overseas_rows = await meritz_overseas.get_ccnl(client, start_date=start, end_date=today)
        except Exception:
            logger.warning("해외 체결내역 조회 실패 - 국내 intent만 대조하고 해외는 다음 재기동에 재시도")

    for intent in unresolved:
        odno = str(intent.get("kis_order_no") or "")
        # [SHADOW 모드 처리] 가상 주문번호(SHADOW_*)는 실제 브로커 내역에 없으므로 가상 체결로 완결
        if odno.startswith("SHADOW_"):
            fill_qty = float(intent["qty"])
            fill_price = float(intent.get("price") or 0.0)
            await db.update_order_intent(conn, intent["intent_id"], status="FILLED")
            await db.record_rest_fill(conn, intent["intent_id"], fill_qty, fill_price)
            logger.info(f"[SHADOW MODE] 가상 체결 확정 대조: intent={intent['intent_id']}, {intent['symbol']} {fill_qty}주 @ {fill_price}")
            continue

        rows = overseas_rows if intent.get("market") == "overseas" else domestic_rows
        candidates = await _find_candidates(rows, intent)
        if len(candidates) == 0:
            if intent["status"] == "PARTIALLY_FILLED":
                continue  # 조회 실패나 페이지 누락으로 잔량을 추정하지 않는다.
            if intent.get("kis_order_no"):
                # 주문 생성 후 24시간 이상 경과한 과거 주문인데 당일 체결내역에 없는 경우:
                # 잔고에 이미 수량이 반영되어 있는지 확인하여 FILLED 종결 또는 CANCELLED 처리
                age_hours = (time.time() - float(intent.get("created_at") or time.time())) / 3600.0
                if age_hours > 24.0:
                    pos = await db.get_position(conn, intent["symbol"])
                    pos_qty = float(pos.get("qty") or 0.0) if pos else 0.0
                    # 이미 fills에 기록된 순체결수량과 현재 잔고의 차이(delta)로만 미기록 체결을 판정한다.
                    # 단순 `pos_qty >= intent_qty` 비교는 기존 보유분 때문에 미체결 만료 매수를 유령 체결로 오판한다.
                    cur_net = await conn.execute(
                        "SELECT COALESCE(SUM(CASE WHEN oi.side = 'buy' THEN f.qty ELSE -f.qty END), 0.0) AS net_qty "
                        "FROM fills f JOIN order_intents oi ON oi.intent_id = f.intent_id "
                        "WHERE oi.symbol = ?",
                        (intent["symbol"],),
                    )
                    recorded_net_qty = float((await cur_net.fetchone())["net_qty"] or 0.0)
                    intent_qty = float(intent["qty"])
                    side = str(intent.get("side") or "").lower()
                    inferred_filled = (
                        (side == "buy" and (pos_qty - recorded_net_qty) >= intent_qty - 1e-6)
                        or (side == "sell" and (recorded_net_qty - pos_qty) >= intent_qty - 1e-6)
                    )
                    if inferred_filled:
                        logger.info(
                            f"과거 주문(intent={intent['intent_id']}, odno={intent['kis_order_no']})은 당일 내역에 없으나 "
                            f"계좌 잔고({pos_qty}주)와 기록 순체결({recorded_net_qty}주) 차이로 체결 반영이 확인되어 FILLED 확정합니다."
                        )
                        await db.update_order_intent(conn, intent["intent_id"], status="FILLED")
                        fill_price = float(intent.get("price") or 0.0)
                        delta_qty = await db.record_rest_fill(
                            conn, intent["intent_id"], intent_qty, fill_price
                        )
                        if delta_qty > 0:
                            try:
                                from core.us_market.notifier import notify_trade_fill
                                await notify_trade_fill(
                                    side=str(intent.get("side") or ""),
                                    symbol=str(intent.get("symbol") or ""),
                                    qty=delta_qty,
                                    price=fill_price,
                                    market=str(intent.get("market") or "domestic"),
                                    reason=str(intent.get("reason") or ""),
                                    order_no=str(intent.get("kis_order_no") or ""),
                                )
                            except Exception:
                                logger.exception("잔고 대조 체결 텔레그램 알림 발송 중 예외")
                    else:
                        logger.warning(
                            f"과거 주문(intent={intent['intent_id']}, odno={intent['kis_order_no']})이 24시간 이상 경과하고 "
                            f"체결내역 및 잔고 증감(pos={pos_qty}, recorded_net={recorded_net_qty})에 미반영이므로 CANCELLED로 종결합니다."
                        )
                        await db.update_order_intent(conn, intent["intent_id"], status="CANCELLED")
                    continue

                # 당일 주문 건: 지연 등으로 일시 매칭이 안 될 수 있으므로 상태 유지
                logger.warning(
                    f"미해결 intent({intent['intent_id']})에 주문번호({intent['kis_order_no']})가 존재하나 "
                    f"체결내역에서 찾지 못했습니다. 상태({intent.get('status', 'SUBMITTED')})를 유지합니다."
                )
                continue
            # 기록에 없고 주문번호도 없음 -> 브로커에 도달하지 못했다고 결론. 재시도는 다음 사이클에 새 intent로.
            await db.update_order_intent(conn, intent["intent_id"], status="NOT_SUBMITTED")
        elif len(candidates) == 1:
            row = candidates[0]
            status = _resolve_status(row, market=intent.get("market", "domestic"))
            await db.update_order_intent(
                conn, intent["intent_id"], status=status, kis_order_no=row.get("odno")
            )
            fields = _MARKET_FIELDS[intent.get("market", "domestic")]
            try:
                ccld_qty_val = float(row.get(fields["ccld_qty"]) or 0)
                ccld_price_val = float(row.get(fields["ccld_price"]) or 0)
                delta_qty = await db.record_rest_fill(
                    conn, intent["intent_id"], ccld_qty_val, ccld_price_val,
                )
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
