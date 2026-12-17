"""국장 AI 편출 승인 직전 제안 입력과 주문·잔고를 다시 대조한다."""
import json
import logging
import math
from datetime import datetime

from core import db, kis_domestic
from core.config import settings
from core.utils.krx_calendar import KST

logger = logging.getLogger(__name__)


def holdings(balance: dict) -> dict[str, tuple[float, float]]:
    result = {}
    for row in balance["holdings"]:
        symbol = row["pdno"].strip()
        qty = float(row["hldg_qty"])
        avg = float(row["pchs_avg_pric"]) if qty else 0.0
        if not symbol or symbol in result or not math.isfinite(qty) or qty < 0 or not math.isfinite(avg):
            raise ValueError("잔고 응답 오류")
        result[symbol] = qty, avg
    return result


async def check_local(conn, event, exits: set[str], since: float) -> str | None:
    prior = json.loads(event["prior_snapshot_json"])["weights"]
    current = await db.get_active_target_weights(conn)
    if prior != current:
        return "제안 이후 목표 비중 변경. 최신 포트폴리오로 재평가가 필요합니다."
    rows = await conn.execute(
        "SELECT symbol, side, status FROM order_intents WHERE market='domestic' "
        "AND (status IN ('PENDING','SUBMITTED','PARTIALLY_FILLED','UNKNOWN') OR updated_at>=?)",
        (since,),
    )
    for row in await rows.fetchall():
        if row["symbol"] in exits:
            return f"{row['symbol']} 주문 확인 필요 ({row['side']} {row['status']}). 체결 대조 후 재평가하세요."
    return None


async def check_broker(conn, event, exits: set[str], client) -> str | None:
    conflict = await check_local(conn, event, exits, event["created_at"])
    if conflict:
        return conflict
    if client is None:
        return "브로커 연결이 없어 편출을 보류합니다."
    try:
        positions = json.loads(event["context_json"])["input"]["current_positions"]
        before = {p["symbol"]: p for p in positions}
        if settings.IS_MOCK:
            day = datetime.now(KST).strftime("%Y%m%d")
            orders = await kis_domestic.get_daily_ccld(client, day, day, strict=True)
        else:
            orders = await kis_domestic.get_cancelable_orders(client, strict=True)
        for order in orders:
            symbol = order["pdno"].strip()
            if symbol in exits and order.get("cncl_yn") != "Y":
                remaining = float(order["rmn_qty" if settings.IS_MOCK else "psbl_qty"])
                if not math.isfinite(remaining) or remaining != 0:
                    return f"{symbol} 브로커 미체결 주문 존재. 체결 대조 후 재평가하세요."
        live = holdings(await kis_domestic.get_balance(client, strict=True))
        for symbol in sorted(exits):
            if symbol not in before:
                return f"{symbol} 편출 전 보유 정보 누락. 재평가가 필요합니다."
            qty, avg = live.get(symbol, (0.0, 0.0))
            old_qty = float(before[symbol]["qty"])
            if old_qty != qty:
                return f"{symbol} 보유량 변경 ({old_qty:g}주 → {qty:g}주). 재평가가 필요합니다."
            if qty and not math.isclose(float(before[symbol]["avg_price"]), avg, abs_tol=0.0001):
                return f"{symbol} 매입 평단 변경. 재평가가 필요합니다."
    except Exception:
        logger.warning("편출 전 잔고·주문 대조 실패", exc_info=True)
        return "잔고 또는 미체결 주문을 검증할 수 없어 편출을 보류합니다. 다시 제안하세요."
    return None
