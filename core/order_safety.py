"""동일 API 프로세스의 엔진과 예약 주문에 공통으로 적용하는 전송 게이트."""
import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core import db, kis_domestic, meritz_overseas
from core.config import settings

logger = logging.getLogger(__name__)
_send_lock = asyncio.Lock()


class TradingHalted(RuntimeError):
    pass


def uncertain(exc):
    """A transport failure is not proof of rejection."""
    code = str(getattr(exc, "msg_cd", "") or getattr(exc, "rsp_cd", ""))
    status = getattr(exc, "status", None) or (getattr(exc, "raw", {}) or {}).get("_http_status")
    return not code or code == "BAD_RESPONSE" or code.startswith("HTTP_") or (status is not None and int(status) >= 500)


async def live_block_reason(conn, market):
    from core.us_market.client import get_us_market_status
    from core.utils.krx_calendar import is_krx_market_open_now
    try:
        settings.assert_trading_allowed()
    except RuntimeError as e:
        return str(e)
    if await db.get_state(conn, "kill_switch_active") == "1":
        return "긴급정지"
    if await db.get_state(conn, "manual_resume_required") == "1":
        return "수동 재개 대기"
    if await db.get_state(conn, "engine_running") != "1":
        return "매매 엔진 정지"
    owner = await db.get_state(conn, "pid")
    if owner and owner != str(os.getpid()):
        return "매매 엔진 프로세스 불일치"
    if market == "overseas":
        if settings.BROKER.lower() != "meritz" or settings.DOMESTIC_ONLY or settings.SHADOW_MODE:
            return "계좌의 해외 실주문 비활성"
        if not get_us_market_status().get("is_regular_open"):
            return "미국 정규장 외 시간"
    elif settings.BROKER.lower() != "kis" or not is_krx_market_open_now():
        return "국내 주문 불가 또는 정규장 외 시간"
    return None


async def guarded_send(conn, intent_id, send, *args, revision_id=None, original_no=None, **kwargs):
    async with _send_lock:
        if settings.ORDER_LEDGER_ENABLED and intent_id:
            cur = await conn.execute(
                "SELECT status,EXISTS(SELECT 1 FROM ledger_holds h WHERE h.symbol=o.symbol AND h.market=o.market) "
                "FROM order_intents o WHERE intent_id=?", (intent_id,),
            )
            state = await cur.fetchone()
            if not state or state[0] != "PENDING":
                raise TradingHalted("이미 처리된 주문 의도")
            if state[1]:
                await db.update_order_intent(conn, intent_id, "NOT_SUBMITTED")
                raise TradingHalted("원장 대조 보류 종목")
        if await db.get_state(conn, "kill_switch_active") == "1":
            if intent_id:  # 정정 차단 시에는 기존 주문 상태 유지
                await db.update_order_intent(conn, intent_id, "NOT_SUBMITTED")
            raise TradingHalted("긴급정지로 주문 전송 차단")
        if intent_id or revision_id:
            state = await (await conn.execute(
                "SELECT market,status,kis_order_no,EXISTS(SELECT 1 FROM ledger_holds h "
                "WHERE h.market=o.market AND h.symbol=o.symbol) FROM order_intents o WHERE intent_id=?",
                (intent_id or revision_id,),
            )).fetchone()
            if not state or (revision_id and (state[1] != "SUBMITTED" or not original_no or state[2] != original_no or state[3])):
                raise TradingHalted("정정 대상 상태 변경 또는 보류")
            if not settings.IS_MOCK or settings.BROKER.lower() == "meritz":
                if not (settings.SHADOW_MODE and kwargs.get("shadow") is True):
                    reason = await live_block_reason(conn, state[0])
                    if reason:
                        if intent_id:
                            await db.update_order_intent(conn, intent_id, "NOT_SUBMITTED")
                        raise TradingHalted(reason)
        if settings.ORDER_LEDGER_ENABLED and intent_id:
            claim = await conn.execute(
                "INSERT OR IGNORE INTO ledger_dispatches SELECT intent_id,unixepoch() FROM order_intents o "
                "WHERE intent_id=? AND status='PENDING' AND NOT EXISTS (SELECT 1 FROM ledger_holds h "
                "WHERE h.symbol=o.symbol AND h.market=o.market)", (intent_id,),
            )
            await conn.commit()
            if claim.rowcount != 1:
                raise TradingHalted("중복 전송 또는 미확정 원장")
        try:
            result = await send(*args, **kwargs)
            if not str(result.get("ODNO") or result.get("odno") or "").strip().lstrip("0"):
                raise TradingHalted("주문 접수번호 미확인")
            return result
        except Exception as exc:
            if isinstance(exc, (kis_domestic.KisApiError, meritz_overseas.MeritzApiError)) and not uncertain(exc):
                raise
            await conn.execute("UPDATE order_intents SET status='UNKNOWN',updated_at=unixepoch() "
                               "WHERE intent_id=? AND status IN ('PENDING','SUBMITTED')", (intent_id or revision_id,))
            await conn.commit()
            logger.exception("전송 결과 불명 — 재전송 차단")
            if isinstance(exc, (kis_domestic.KisApiError, meritz_overseas.MeritzApiError)):
                raise TradingHalted("증권사 접수 여부 미확인") from exc
            raise


async def cancel_outstanding(client, overseas):
    """정지 플래그 설정 전 전송을 마친 뒤 취소하고, 실패와 잔여 주문을 구분한다."""
    async with _send_lock:
        pass
    now = datetime.now(ZoneInfo("Asia/Seoul"))

    async def outstanding():
        if overseas:
            rows = await meritz_overseas.get_ccnl(
                client, start_date=(now - timedelta(days=1)).strftime("%Y%m%d"),
                end_date=now.strftime("%Y%m%d"), strict=True,
            )
        else:
            rows = await kis_domestic.get_cancelable_orders(client, strict=True)
        field = "nccs_qty" if overseas else "psbl_qty"
        return [r for r in rows if float(r[field]) > 0]

    result = {"failed": [], "remaining": None}
    try:
        for row in await outstanding():
            try:
                if overseas:
                    if settings.SHADOW_MODE:
                        raise TradingHalted("가상 모드에서 실주문 취소 불가")
                    await meritz_overseas.cancel_order(
                        client, row["ovrs_excg_cd"], row["pdno"], row["odno"],
                        int(float(row["nccs_qty"])), float(row.get("ft_ord_unpr3") or 0),
                        oder_date=str(row.get("ord_dt") or row.get("oder_date") or "").replace("-", "")[:8],
                    )
                else:
                    present, excg = kis_domestic.extract_order_exchange(row)
                    if present and not excg:
                        raise ValueError(f"미확인 국내 원주문 거래소 경로: odno={row.get('odno')}")
                    await kis_domestic.cancel_order(
                        client, row["pdno"], row["ord_gno_brno"], row["odno"],
                        excg_id_dvsn_cd=excg or "KRX",
                    )
            except Exception:
                result["failed"].append(row.get("odno"))
                logger.exception("긴급정지 개별 취소 실패")
        result["remaining"] = [r["odno"] for r in await outstanding()]
    except Exception:
        logger.exception("긴급정지 미체결 조회 실패 — 수동 확인 필요")
    return result
