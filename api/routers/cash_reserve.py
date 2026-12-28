"""선언적 현금 확보(Cash Reserve) API 라우터."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from api.deps import with_conn
from core import cash_reserve, db, kis_domestic, market_regime, meritz_overseas, order_manager
from core.config import settings
from core.utils.krx_calendar import KST, add_krx_trading_days, count_krx_trading_days
from core.utils.tick_size import is_krx_etf
from core.utils.us_calendar import NY, add_us_trading_days, count_us_trading_days

logger = logging.getLogger(__name__)
router = APIRouter()


def _engine():
    import api.main as api_main
    return api_main.engine


class CashReserveCreateRequest(BaseModel):
    target_cash_amount: float = Field(..., gt=0, description="계좌 총 보유 현금 목표 (KRW 또는 USD)")
    days_horizon: int = Field(5, ge=1, le=30, description="매도 체결 완료 기한 (거래일)")
    note: str = Field("", max_length=200)


async def _load_reserve_account_snapshot(conn) -> dict:
    """현재 계좌(국내 KIS 또는 해외 Meritz)의 자산·정산현금·후보 스냅샷을 조회한다."""
    is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
    market = "overseas" if is_meritz else "domestic"
    currency = "USD" if is_meritz else "KRW"
    total_equity = 0.0
    settled_cash = 0.0
    d0_cash = 0.0
    live_holdings: dict[str, dict] = {}
    balance_live = False

    try:
        if is_meritz:
            present = await meritz_overseas.get_present_balance_usd(_engine().client)
            totals = present.get("totals") or {}
            total_equity = float(totals.get("tot_asst_amt") or 0)
            settled_cash = float(totals.get("cash_usd") or totals.get("available_usd") or 0)
            d0_cash = settled_cash
            for h in present.get("holdings") or []:
                sym = str(h.get("pdno") or "").upper().strip()
                if sym:
                    live_holdings[sym] = {
                        "qty": float(h.get("cblc_qty13") or 0),
                        "avg_price": float(h.get("avg_unpr3") or 0),
                        "price": float(h.get("now_pric2") or h.get("ovrs_now_pric1") or 0),
                        "exchange": h.get("ovrs_excg_cd") or "NASD",
                        "name": h.get("ovrs_item_name") or sym,
                    }
            balance_live = True
        else:
            bal = await kis_domestic.get_balance(_engine().client)
            summary = bal.get("summary") or {}
            total_equity = float(summary.get("nass_amt") or 0)
            d0_cash = float(summary.get("dnca_tot_amt") or 0)
            raw_d2 = summary.get("prvs_rcdl_excc_amt")
            settled_cash = float(raw_d2) if raw_d2 not in (None, "") else d0_cash
            for h in bal.get("holdings") or []:
                sym = str(h.get("pdno") or "").strip()
                if sym:
                    qty_v = float(h.get("hldg_qty") or 0)
                    evlu_v = float(h.get("evlu_amt") or 0)
                    px_v = float(h.get("prpr") or (evlu_v / qty_v if qty_v > 0 else 0))
                    live_holdings[sym] = {
                        "qty": qty_v,
                        "avg_price": float(h.get("pchs_avg_pric") or 0),
                        "price": px_v,
                        "name": h.get("prdt_name") or sym,
                    }
            balance_live = True
    except Exception:
        logger.debug("현금 확보 스냅샷 브로커 조회 실패 - DB 캐시 폴백", exc_info=True)

    positions = await db.get_positions(conn)
    active_weights = await db.get_active_target_weights(conn)
    override_rows = await db.list_symbol_override_policies(conn)
    override_map = {str(r["symbol"]).upper(): str(r.get("disposal_owner") or "AGENT") for r in override_rows}

    # 최근 decision_log의 시세/시그널 보조 데이터
    latest_dl: dict[str, dict] = {}
    cur_dl = await conn.execute(
        "SELECT symbol, context_json FROM decision_log WHERE id IN ("
        "SELECT MAX(id) FROM decision_log GROUP BY symbol)"
    )
    for row in await cur_dl.fetchall():
        try:
            latest_dl[str(row["symbol"]).upper()] = json.loads(row["context_json"] or "{}")
        except Exception:
            continue

    name_map: dict[str, str] = {}
    if not is_meritz:
        cur_nm = await conn.execute("SELECT symbol, name FROM stock_master")
        name_map = {str(r["symbol"]): str(r["name"] or "") for r in await cur_nm.fetchall()}

    # 총자산 DB 폴백
    if not balance_live:
        if is_meritz:
            saved_cash = await db.get_state(conn, "us_last_known_available_usd")
            if saved_cash:
                try:
                    settled_cash = d0_cash = float(saved_cash)
                except ValueError:
                    pass
        else:
            cur_nav = await conn.execute(
                "SELECT cash_balance, nav FROM daily_nav_snapshots WHERE market = 'domestic' AND currency='KRW' AND reconciled_with_broker=1 "
                "ORDER BY trading_day DESC LIMIT 1"
            )
            nav_row = await cur_nav.fetchone()
            if nav_row:
                settled_cash = d0_cash = float(nav_row["cash_balance"] or 0)
                total_equity = float(nav_row["nav"] or 0)
        if total_equity <= 0:
            est_hold = 0.0
            for sym, p in positions.items():
                q = float(p.get("qty") or 0)
                if q <= 0:
                    continue
                px = float((latest_dl.get(sym.upper()) or {}).get("price") or p.get("avg_price") or 0)
                est_hold += q * px
            total_equity = est_hold + settled_cash

    candidates: list[cash_reserve.HoldingCandidate] = []
    source_syms = set(live_holdings.keys()) if live_holdings else {
        s for s, p in positions.items() if float(p.get("qty") or 0) > 0
    }
    for sym in sorted(source_syms):
        if is_meritz:
            is_ovr = any(ch.isalpha() for ch in sym)
            if not is_ovr:
                continue
        else:
            if any(ch.isalpha() for ch in sym):
                continue
        lh = live_holdings.get(sym) or {}
        pos = positions.get(sym) or {}
        qty = float(lh.get("qty") if lh else (pos.get("qty") or 0))
        if qty < 1:
            continue
        ctx = latest_dl.get(sym.upper()) or {}
        avg_px = float(lh.get("avg_price") or pos.get("avg_price") or 0)
        px = float(lh.get("price") or ctx.get("price") or avg_px or 0)
        if px <= 0:
            continue
        cur_w = (qty * px / total_equity) if total_equity > 0 else 0.0
        tgt_w = float(active_weights.get(sym, 0.0))
        comb = ctx.get("kr_combined") or ctx.get("tech_signal") or {}
        nm = str(lh.get("name") or name_map.get(sym) or sym)
        is_park = is_meritz and sym.upper() in cash_reserve.CASH_PARKING_SYMBOLS
        is_def = is_park or market_regime.is_defensive_asset(sym, nm)
        is_etf = is_park if is_meritz else is_krx_etf(sym)
        candidates.append(
            cash_reserve.HoldingCandidate(
                symbol=sym,
                name=nm,
                qty=qty,
                price=px,
                avg_price=avg_px,
                current_weight=cur_w,
                target_weight=tgt_w,
                combined_dir=str(comb.get("direction") or "HOLD"),
                combined_strength=float(comb.get("strength") or 0.0),
                is_defensive=is_def,
                is_etf=is_etf,
                is_cash_parking=is_park,
                disposal_owner=override_map.get(sym.upper(), "AGENT"),
                exchange=lh.get("exchange") if is_meritz else None,
            )
        )

    pending_sell = await db.get_pending_sell_notional(conn, market=market)
    return {
        "market": market,
        "currency": currency,
        "total_equity": total_equity,
        "settled_cash": settled_cash,
        "d0_cash": d0_cash,
        "pending_sell_notional": pending_sell,
        "balance_live": balance_live,
        "candidates": candidates,
    }


def _compute_reserve_dates(market: str, days_horizon: int) -> tuple[str, str, int, int]:
    from datetime import date as _date

    if market == "overseas":
        now_loc = datetime.now(tz=NY)
        sell_by = add_us_trading_days(now_loc.date(), int(days_horizon))
        withdraw = add_us_trading_days(sell_by, 1)
        rem = count_us_trading_days(now_loc.date(), sell_by)
        return sell_by.isoformat(), withdraw.isoformat(), rem, now_loc.hour
    now_loc = datetime.now(tz=KST)
    sell_by = add_krx_trading_days(now_loc.date(), int(days_horizon))
    withdraw = add_krx_trading_days(sell_by, 2)
    rem = count_krx_trading_days(now_loc.date(), sell_by)
    return sell_by.isoformat(), withdraw.isoformat(), rem, now_loc.hour


@router.get("/cash-reserve")
async def get_cash_reserve_status():
    """선언적 현금 확보 계획 상태·정산예정금·남은 부족액·체결 내역·이력 조회."""
    from datetime import date as _date

    async def _run(conn):
        snap = await _load_reserve_account_snapshot(conn)
        market = snap["market"]
        plan_row = await db.get_active_cash_reserve_plan(conn, market=market)
        plan = cash_reserve.CashReservePlan.from_row(plan_row) if plan_row else None
        budget = cash_reserve.compute_reserve_budget(
            total_equity=snap["total_equity"],
            settled_cash=snap["settled_cash"],
            d0_cash=snap["d0_cash"],
            pending_sell_notional=snap["pending_sell_notional"],
            plan=plan,
        )
        phase = None
        rem_days = None
        if plan is not None:
            now_loc = datetime.now(tz=NY if market == "overseas" else KST)
            sell_by = _date.fromisoformat(plan.sell_by_date)
            rem_days = (
                count_us_trading_days(now_loc.date(), sell_by)
                if market == "overseas"
                else count_krx_trading_days(now_loc.date(), sell_by)
            )
            phase = cash_reserve.compute_urgency_phase(
                remaining_trading_days=rem_days, local_hour=now_loc.hour, market=market
            )

        cur_fills = await conn.execute(
            """
            SELECT o.symbol, o.qty, o.status, o.reason, f.qty AS fill_qty, f.price AS fill_price, f.filled_at
            FROM order_intents o
            LEFT JOIN fills f ON o.intent_id = f.intent_id
            WHERE o.market = ? AND o.reason IN ('cash_reserve_liquidation', 'cash_reserve_urgent')
            ORDER BY o.created_at DESC
            LIMIT 30
            """,
            (market,),
        )
        recent_fills = [dict(r) for r in await cur_fills.fetchall()]
        open_intents = await db.list_open_order_intents_by_reasons(
            conn,
            market=market,
            side="sell",
            reasons=cash_reserve.RESERVE_SELL_REASONS,
        )
        open_reserve_orders = [
            {
                "intent_id": r["intent_id"],
                "symbol": r["symbol"],
                "qty": r["qty"],
                "price": r.get("price"),
                "status": r["status"],
                "kis_order_no": r.get("kis_order_no"),
                "reason": r.get("reason"),
                "created_at": r.get("created_at"),
            }
            for r in open_intents
        ]
        history = await db.list_cash_reserve_plans(conn, market=market, limit=20)
        return {
            "market": market,
            "currency": snap["currency"],
            "settlement_label": "US T+1" if market == "overseas" else "KRX T+2",
            "balance_live": snap["balance_live"],
            "active_plan": plan.to_dict() if plan else None,
            "budget": budget.to_dict(),
            "phase": phase,
            "remaining_trading_days": rem_days,
            "external_withdrawal_suspected": cash_reserve.external_withdrawal_suspected(
                plan=plan, settled_cash=snap["settled_cash"]
            ),
            "open_reserve_orders": open_reserve_orders,
            "recent_fills": recent_fills,
            "history": history,
        }

    return await with_conn(_run)


@router.get("/cash-reserve/preview")
async def preview_cash_reserve(target_cash_amount: float, days_horizon: int = 5):
    """DB 변경 없이 목표 현금·기한에 따른 매도 우선순위 시뮬레이션 결과를 반환한다."""
    if target_cash_amount <= 0:
        raise HTTPException(status_code=400, detail="목표 현금은 0보다 커야 합니다.")
    if not (1 <= days_horizon <= 30):
        raise HTTPException(status_code=400, detail="확보 기한은 1~30 거래일 범위여야 합니다.")

    async def _run(conn):
        snap = await _load_reserve_account_snapshot(conn)
        market = snap["market"]
        sell_by_str, withdraw_str, rem_days, local_hour = _compute_reserve_dates(market, days_horizon)
        sim_plan = cash_reserve.CashReservePlan(
            id=0,
            market=market,
            currency=snap["currency"],
            target_cash_amount=float(target_cash_amount),
            sell_by_date=sell_by_str,
            withdraw_date=withdraw_str,
            status="ACTIVE",
            created_at=time.time(),
        )
        budget = cash_reserve.compute_reserve_budget(
            total_equity=snap["total_equity"],
            settled_cash=snap["settled_cash"],
            d0_cash=snap["d0_cash"],
            pending_sell_notional=snap["pending_sell_notional"],
            plan=sim_plan,
        )
        phase = cash_reserve.compute_urgency_phase(
            remaining_trading_days=rem_days, local_hour=local_hour, market=market
        )
        name_by_sym = {c.symbol: c.name for c in snap["candidates"]}
        plans_by_phase = {}
        for ph in ("OPPORTUNISTIC", "BALANCED", "FINAL_DEADLINE"):
            orders = cash_reserve.plan_reserve_sells(snap["candidates"], budget.shortfall, ph)  # type: ignore[arg-type]
            plans_by_phase[ph] = [
                {**o.to_dict(), "name": name_by_sym.get(o.symbol, o.symbol)} for o in orders
            ]
        return {
            "market": market,
            "currency": snap["currency"],
            "sell_by_date": sell_by_str,
            "withdraw_date": withdraw_str,
            "remaining_trading_days": rem_days,
            "initial_phase": phase,
            "budget": budget.to_dict(),
            "plans_by_phase": plans_by_phase,
        }

    return await with_conn(_run)


@router.post("/cash-reserve")
async def create_cash_reserve(req: CashReserveCreateRequest):
    """선언적 현금 확보 계획을 생성한다 (이미 목표 현금을 충족해도 잠금 보호를 위해 FULFILLED로 등록)."""
    async def _run(conn):
        snap = await _load_reserve_account_snapshot(conn)
        market = snap["market"]
        if snap["total_equity"] > 0 and req.target_cash_amount > snap["total_equity"] * 0.95:
            raise HTTPException(
                status_code=400,
                detail=f"목표 현금이 총자산의 95%({snap['total_equity'] * 0.95:,.2f} {snap['currency']})를 초과할 수 없습니다.",
            )
        existing = await db.get_active_cash_reserve_plan(conn, market=market)
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail=f"이미 진행 중인 현금 확보 계획(#{existing['id']}, {existing['status']})이 있습니다. 먼저 완료 또는 취소하세요.",
            )
        sell_by_str, withdraw_str, _, _ = _compute_reserve_dates(market, req.days_horizon)
        projected = snap["settled_cash"] + snap["pending_sell_notional"]
        init_status = "FULFILLED" if projected >= req.target_cash_amount else "ACTIVE"
        plan_id = await db.create_cash_reserve_plan(
            conn,
            market=market,
            currency=snap["currency"],
            target_cash_amount=req.target_cash_amount,
            sell_by_date=sell_by_str,
            withdraw_date=withdraw_str,
            status=init_status,
            note=req.note,
        )
        return {
            "id": plan_id,
            "market": market,
            "currency": snap["currency"],
            "status": init_status,
            "target_cash_amount": req.target_cash_amount,
            "sell_by_date": sell_by_str,
            "withdraw_date": withdraw_str,
        }

    return await with_conn(_run)


@router.post("/cash-reserve/{plan_id}/complete")
async def complete_cash_reserve(plan_id: int):
    """출금 완료 확인 후 유보 현금 잠금을 해제하고 정상 운용으로 복귀한다 (FULFILLED 상태 한정)."""
    async def _run(conn):
        plan_row = await db.get_cash_reserve_plan_by_id(conn, plan_id)
        if plan_row is None:
            raise HTTPException(status_code=404, detail="완료 처리할 현금 확보 계획을 찾을 수 없습니다.")
        prev_status = str(plan_row["status"])
        if not cash_reserve.can_transition_reserve_status(prev_status, "COMPLETED"):
            if prev_status == "ACTIVE":
                raise HTTPException(
                    status_code=409,
                    detail="목표 현금이 아직 확보되지 않은 계획은 출금 완료 처리할 수 없습니다. 취소하려면 요청 취소를 사용하세요.",
                )
            raise HTTPException(status_code=409, detail=f"이미 종료된 계획입니다({prev_status}).")
        ok = await db.close_cash_reserve_plan(conn, plan_id, "COMPLETED")
        if not ok:
            raise HTTPException(status_code=409, detail="계획 상태가 변경되어 완료 처리할 수 없습니다.")
        return {
            "id": plan_id,
            "market": plan_row["market"],
            "status": "COMPLETED",
            "previous_status": prev_status,
            "message": f"현금 확보 계획 #{plan_id} 출금 완료 처리됨 (정상 운용 복귀)",
        }

    return await with_conn(_run)


def _format_cancel_summary(plan_id: int, cancel_res: Dict[str, Any]) -> str:
    found = int(cancel_res.get("found") or 0)
    cancelled = len(cancel_res.get("cancelled") or [])
    already_closed = len(cancel_res.get("already_closed") or [])
    failed = len(cancel_res.get("failed") or [])
    q_err = cancel_res.get("broker_query_error")
    if found == 0:
        return f"계획 #{plan_id} 취소 완료 (미체결 현금확보 매도 주문 없음, 정상 운용 복귀)."
    parts = [f"계획 #{plan_id} 취소 완료"]
    detail = []
    if cancelled:
        detail.append(f"미체결 {cancelled}건 취소 요청 접수")
    if already_closed:
        detail.append(f"{already_closed}건 기종료(체결/취소 확인 필요)")
    if failed:
        detail.append(f"취소 실패 {failed}건")
    if q_err:
        detail.append(f"조회 오류: {q_err}")
    if detail:
        parts.append("(" + ", ".join(detail) + ")")
    return " ".join(parts)


@router.post("/cash-reserve/{plan_id}/cancel")
async def cancel_cash_reserve(plan_id: int):
    """현금 확보 계획을 취소하고 미체결 현금확보 매도 주문까지 선택 취소한다."""
    async def _run(conn):
        plan_row = await db.get_cash_reserve_plan_by_id(conn, plan_id)
        if plan_row is None:
            raise HTTPException(status_code=404, detail="취소할 현금 확보 계획을 찾을 수 없습니다.")
        prev_status = str(plan_row["status"])
        if not cash_reserve.can_transition_reserve_status(prev_status, "CANCELLED"):
            raise HTTPException(status_code=409, detail=f"이미 종료된 계획입니다({prev_status}).")
        # 1단계: DB 계획을 먼저 CANCELLED로 종료해 신규 매도 차단을 최우선 보장
        ok = await db.close_cash_reserve_plan(conn, plan_id, "CANCELLED")
        if not ok:
            raise HTTPException(status_code=409, detail="계획 상태가 변경되어 취소할 수 없습니다.")
        # 2단계: 이미 접수된 미체결 현금확보 매도 주문만 선택 취소 (실패해도 DB CANCELLED 유지)
        cancel_res = await order_manager.cancel_open_orders_by_reasons(
            _engine().client,
            conn,
            market=str(plan_row["market"]),
            reasons=cash_reserve.RESERVE_SELL_REASONS,
            is_meritz=bool(getattr(_engine(), "is_meritz", False)),
        )
        manual_check_required = bool(cancel_res.get("failed") or cancel_res.get("broker_query_error"))
        msg = _format_cancel_summary(plan_id, cancel_res)
        return {
            "id": plan_id,
            "market": plan_row["market"],
            "status": "CANCELLED",
            "previous_status": prev_status,
            "open_orders": cancel_res,
            "manual_check_required": manual_check_required,
            "message": msg,
        }

    return await with_conn(_run)

