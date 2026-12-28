# core/us_market/rebalance.py
"""미국 주식 전용 계좌(순수 USD) 자동 리밸런싱 엔진.

핵심 원칙:
1. 현금 유입형 리밸런싱 (Cash-Inflow Rebalancing):
   - 사용자가 모바일 앱에서 달러를 환전/입금했을 때, 기존 보유 주식을 1주도 팔지 않고
     (해외주식 양도소득세 22% 원천 방지) 부족한 종목부터 채워 넣는 세금 절감형 매수 리밸런싱.
2. 밴드 드리프트 리밸런싱 (Band Drift Rebalancing):
   - 특정 종목이 급등하여 목표 비중 대비 +5.0%p 이상 초과(Overweight) 시에만
     초과분만큼 분할 매도하여 이익을 확정하고 소외주에 재투자.
3. 순수 USD 회계 및 원화 자동환전 원천 방지:
   - intg_marg_iqry_yn='N' 강제 및 실시간 available_usd 가드로 순수 달러만 사용.
4. 미국 정규장(22:30~05:00 KST) 정수 1주 단위 분할 집행 (TWAP).
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import math
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from core import db
from core.us_market import allocation
from core.config import settings
from core.us_market.client import get_us_quote
from core.us_market.surprise import strip_all_emojis

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")

# 기본 미국장 포트폴리오 목표 비중 (총합 1.0 = 100%)
DEFAULT_US_TARGET_WEIGHTS: Dict[str, float] = {
    "VOO": 0.20,   # S&P500 대표 지수 (Core)
    "SCHD": 0.20,  # 미국 배당 다우존스 (Core Dividend)
    "NVDA": 0.20,  # AI 하드웨어 대장주 (Growth)
    "PLTR": 0.15,  # 엔터프라이즈 AI 소프트웨어 (Growth)
    "SPCX": 0.08,  # S&P500 고배당 인컴 ETF (Income)
    "TSLW": 0.07,  # 테슬라 연계 커버드콜 인컴 ETF (Income)
    "SGOV": 0.10,  # 미국 초단기 국채 (Cash Yield Buffer)
}

# 기본 허용 오차 밴드 (±5.0%p)
DEFAULT_REBALANCE_BAND_PCT = 0.05

# 3-Sleeve 영속 상태 키 (코어 앵커 비중·국면 전환 감지·정기 리밸런싱 주기)
STATE_US_CORE_ANCHOR = "us_core_anchor_weights_json"
STATE_US_LAST_REGIME = "us_3sleeve_last_regime"
STATE_US_LAST_3SLEEVE_REBAL = "us_3sleeve_last_rebal_at"

# 종목별 기본 거래소 매핑 (seed 파일 동적 로드 + 기본값)
def _load_symbol_exchange_map() -> Dict[str, str]:
    mapping: Dict[str, str] = {
        "NVDA": "NASD",
        "PLTR": "NASD",
        "SPCX": "NASD",
        "WMT": "NASD",
        "VOO": "AMEX",
        "SCHD": "AMEX",
        "TSLW": "AMEX",
        "SGOV": "NYSE",
        "GLD": "AMEX",
        "SPY": "AMEX",
        "QQQ": "NASD",
        "AMZY": "AMEX",
        "FBY": "AMEX",
        "XDTE": "AMEX",
        "QDTE": "AMEX",
        "SDTY": "NASD",
        "QDTY": "NASD",
        "JEPI": "AMEX",
        "JEPQ": "NASD",
    }
    seed_path = Path("data/us_candidate_universe_seed.json")
    if seed_path.exists():
        try:
            with open(seed_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                for item in data:
                    sym = item.get("symbol")
                    ex = item.get("exchange")
                    if sym and ex:
                        mapping[sym.strip().upper()] = ex.strip().upper()
        except Exception as e:
            logger.warning("Failed to load US candidate seed exchange map: %s", e)
    return mapping


SYMBOL_EXCHANGE_MAP: Dict[str, str] = _load_symbol_exchange_map()


class USPositionStatus(BaseModel):
    symbol: str
    name: str = ""
    exchange: str = "NASD"
    qty: float = 0.0
    avg_price: float = 0.0
    current_price: float = 0.0
    eval_value_usd: float = 0.0
    pnl_pct: float = 0.0
    current_weight: float = 0.0
    target_weight: float = 0.0
    drift_pct: float = 0.0  # current_weight - target_weight
    status: str = "BALANCED"  # EXCESS | DEFICIT | BALANCED | EXCESS_LOCKED | EXCESS_LOSS_LOCKED | UNMANAGED | STANDBY


class USRebalanceItem(BaseModel):
    symbol: str
    exchange: str = "NASD"
    action: str  # BUY | SELL
    qty: int  # 정수 1주 단위
    estimated_price: float
    estimated_amount_usd: float
    reason: str
    pre_weight: float
    post_weight: float


class USRebalancePlan(BaseModel):
    trigger_type: str  # CASH_INFLOW | BAND_DRIFT | SCHEDULED | MANUAL | BALANCED
    status: str = "PROPOSED"  # PROPOSED | EXECUTED | SKIPPED | REJECTED
    total_equity_usd: float
    available_usd: float
    inflow_detected_usd: float = 0.0
    items: List[USRebalanceItem] = Field(default_factory=list)
    total_buy_usd: float = 0.0
    total_sell_usd: float = 0.0
    projected_residual_usd: float = 0.0
    positions: List[USPositionStatus] = Field(default_factory=list)
    rationale: str = ""
    warning: Optional[str] = None
    created_at: float = Field(default_factory=time.time)


async def get_us_target_weights(conn) -> Dict[str, float]:
    """DB에 저장된 미국장 종목들의 목표 비중을 조회한다. 없으면 기본값을 세팅(메리츠 해외 전용 계좌일 때만)."""
    # 국내 전용 계좌(DOMESTIC_ONLY=True 또는 BROKER != 'meritz')에서는 미국장 비중 자동 주입 및 조회를 원천 차단
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        return {}

    active = await db.get_active_target_weights(conn)
    # overseas 종목만 필터
    overseas_symbols = set(DEFAULT_US_TARGET_WEIGHTS.keys())
    try:
        cur = await conn.execute("SELECT symbol FROM portfolio_symbols WHERE market = 'overseas' AND enabled = 1")
        rows = await cur.fetchall()
        if rows:
            overseas_symbols = {r["symbol"].upper() for r in rows}
    except Exception:
        pass

    us_weights = {k.upper(): v for k, v in active.items() if k.upper() in overseas_symbols and v > 0}
    if not us_weights and not allocation.enabled():
        # 메리츠 해외 전용 계좌일 때만 초기 기본값 저장 및 반환
        for sym, w in DEFAULT_US_TARGET_WEIGHTS.items():
            prop_id = await db.propose_target_weight(
                conn, sym, w, proposed_by="system", rationale="미국장 기본 자산배분 목표 비중"
            )
            await db.decide_target_weight(conn, prop_id, approve=True)
        return dict(DEFAULT_US_TARGET_WEIGHTS)
    return us_weights


async def get_us_core_anchor_weights(conn) -> Dict[str, float]:
    """3-Sleeve 코어 슬리브(65%)의 영속 기준 비중(User Core Anchor)을 조회한다.

    Risk-Off 대피나 인컴 ETF 일시 로테이션으로 active_target_weights가 변동되어도
    사용자가 설정·편입·제외한 코어 종목의 상대 비중을 영속 보존한다.
    저장된 앵커가 없으면 현재 active_target_weights의 코어 종목에서 자동 부트스트랩한다.
    """
    from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf

    raw = await db.get_state(conn, STATE_US_CORE_ANCHOR)
    if raw:
        try:
            parsed = json.loads(raw)
            clean = {
                k.strip().upper(): float(v)
                for k, v in parsed.items()
                if k.strip() and float(v) > 0
                and k.strip().upper() not in CASH_PARKING_ETFS
                and not is_income_covered_call_etf(k)
            }
            if clean:
                tot = sum(clean.values())
                return {k: round(v / tot, 4) for k, v in clean.items()}
        except Exception:
            pass

    active = await get_us_target_weights(conn)
    core_only = {
        k.upper(): float(v)
        for k, v in active.items()
        if float(v) > 0
        and k.upper() not in CASH_PARKING_ETFS
        and not is_income_covered_call_etf(k)
    }
    if core_only:
        tot = sum(core_only.values())
        normed = {k: round(v / tot, 4) for k, v in core_only.items()}
        await db.set_state(conn, STATE_US_CORE_ANCHOR, json.dumps(normed, ensure_ascii=False))
        return normed
    return {}


async def save_us_core_anchor_weights(conn, weights: Dict[str, float], *, commit: bool = True) -> Dict[str, float]:
    """전달된 목표 비중 중 코어 종목의 상대 비중을 정규화해 코어 앵커로 영속 저장한다."""
    from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf

    core_only = {
        k.strip().upper(): float(v)
        for k, v in weights.items()
        if k.strip() and float(v) > 0
        and k.strip().upper() not in CASH_PARKING_ETFS
        and not is_income_covered_call_etf(k)
    }
    if not core_only:
        return {}
    tot = sum(core_only.values())
    normed = {k: round(v / tot, 4) for k, v in core_only.items()}
    await db.set_state(conn, STATE_US_CORE_ANCHOR, json.dumps(normed, ensure_ascii=False), commit=commit)
    return normed


async def verify_core_addition(symbol: str) -> None:
    """For manual additions outside the curated list, verify stock status before writing."""
    from core.us_market.discovery import load_us_seed_candidates
    from core.us_market.dynamic_universe import _equity_details
    from core.us_market.strategy import core_sgov_allowed

    symbol = symbol.strip().upper()
    if not core_sgov_allowed(symbol):
        raise ValueError(f"Core/SGOV 편입 불가 {symbol}")
    if symbol == "SGOV" or any(row["symbol"] == symbol and allocation.eligible_candidate(row)
                               for row in load_us_seed_candidates()):
        return
    try:
        details = await asyncio.wait_for(asyncio.to_thread(_equity_details, symbol), timeout=8)
    except Exception as exc:
        raise ValueError(f"{symbol} 본주 여부 확인 실패") from exc
    if (not details or details.get("quoteType") != "EQUITY" or details.get("symbol") != symbol
            or not core_sgov_allowed(symbol, details.get("longName") or details.get("shortName") or "")):
        raise ValueError(f"{symbol} 본주 여부 확인 실패")


async def _publish_core_sgov(conn, weights, prior, *, exchange=None, winddown=None):
    """Publish a complete manual change with the same checks as scheduled rotation."""
    allocation.check_weights(weights)
    if prior.keys() - weights.keys():
        raise ValueError("기존 종목은 목표 비중을 명시하세요. 제외할 종목은 0으로 입력하세요.")
    for sym, weight in weights.items():
        if sym not in prior and weight > 0:
            await verify_core_addition(sym)
    await conn.execute("BEGIN IMMEDIATE")
    try:
        active = await db.get_active_target_weights(conn)
        if {s:w for s,w in active.items() if w > 0} != prior or await allocation.pending(conn):
            raise ValueError("목표 변경 또는 미체결 주문으로 비중 갱신 보류")
        for sym, weight in weights.items():
            if sym not in prior and weight == 0:
                continue
            if weight > 0 and sym not in prior:
                exch = (exchange or {}).get(sym) or SYMBOL_EXCHANGE_MAP.get(sym, "NASD")
                await db.add_portfolio_symbol(conn, sym, "overseas", exch, commit=False)
                await db.upsert_us_watchlist_item(conn, sym, target_weight=weight, commit=False)
            proposal = await db.propose_target_weight(
                conn, sym, weight, "manual", "Core 65 / SGOV 35", commit=False)
            await db.decide_target_weight(conn, proposal, True, commit=False)
            if weight == 0:
                if sym == winddown:
                    await db.start_symbol_winddown(conn, sym, commit=False)
                else:
                    await db.finish_symbol_removal(conn, sym, commit=False)
        allocation.check_weights(await db.get_active_target_weights(conn))
        await save_us_core_anchor_weights(conn, weights, commit=False)
        await allocation.sync_watchlist(conn)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return {s:w for s,w in weights.items() if w > 0}


async def set_us_target_weights(
    conn,
    weights: Dict[str, float],
    *,
    preserve_universe: bool = False,
    update_core_anchor: bool = True,
) -> Dict[str, float]:
    """미국장 포트폴리오 목표 비중을 업데이트하고 정규화한다 (신규 편입 종목은 portfolio_symbols/us_watchlist에 자동 등록).

    - preserve_universe=True: 3-Sleeve 동적 로테이션/Risk-Off로 인컴 ETF가 일시적으로 0%가 되더라도
      `finish_symbol_removal`을 호출하지 않아 `portfolio_symbols.enabled=1`을 유지(향후 재편입 가능).
    - update_core_anchor=True: 수동 비중 설정/발굴 승인 시 코어 종목 상대 비중을 코어 앵커에 동기화.
    """
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        raise ValueError("국내 전용 계좌에서는 미국장 목표 비중을 설정할 수 없습니다.")

    if settings.US_CORE_SGOV_ENABLED and any(not math.isfinite(v) or v < 0 for v in weights.values()):
        raise ValueError("목표 비중은 0 이상의 유한한 값이어야 합니다.")
    clean = {k.strip().upper(): max(0.0, float(v)) for k, v in weights.items() if k.strip()}
    total = sum(clean.values())
    if total <= 0:
        raise ValueError("최소 1개 이상의 종목 비중이 0보다 커야 합니다.")

    # 합계가 1.0(또는 100%)이 아닌 경우 경고 로깅 및 100% 비례 정규화
    if abs(total - 1.0) > 0.0001:
        logger.info(f"미국장 목표 비중 입력 합계({total*100:.2f}%) ➔ 100.0%로 비례 정규화하여 저장합니다.")
        clean = {k: round(v / total, 4) for k, v in clean.items()}

    if settings.US_CORE_SGOV_ENABLED:
        if len(clean) != len(weights):
            raise ValueError("종목 누락 또는 중복")
        if abs(sum(clean.values()) - 1.) > 1e-9 and "SGOV" in clean:
            clean["SGOV"] = round(1 - sum(w for s,w in clean.items() if s != "SGOV"), 4)
        return await _publish_core_sgov(conn, clean, await get_us_target_weights(conn))
    existing_wl = {it["symbol"].upper(): it for it in await db.list_us_watchlist(conn)}
    for sym, w in clean.items():
        if w > 0:
            exch = SYMBOL_EXCHANGE_MAP.get(sym, "NASD")
            await db.add_portfolio_symbol(conn, sym, market="overseas", exchange=exch)
            if sym not in existing_wl:
                await db.upsert_us_watchlist_item(
                    conn=conn,
                    symbol=sym,
                    name=sym,
                    sector="AI 발굴 편입",
                    target_weight=w,
                    alert_enabled=True,
                )
            else:
                it = existing_wl[sym]
                await db.upsert_us_watchlist_item(
                    conn=conn,
                    symbol=sym,
                    name=it.get("name") or sym,
                    sector=it.get("sector"),
                    avg_entry_price=it.get("avg_entry_price"),
                    held_qty=it.get("held_qty"),
                    target_weight=w,
                    alert_enabled=bool(it.get("alert_enabled", True)),
                    notes=it.get("notes"),
                )

        prop_id = await db.propose_target_weight(
            conn, sym, w, proposed_by="user" if not preserve_universe else "system_3sleeve",
            rationale="미국장 3-Sleeve 동적 목표 비중 갱신" if preserve_universe else "미국장 포트폴리오 목표 비중 설정",
        )
        await db.decide_target_weight(conn, prop_id, approve=True)
        if w <= 0 and not preserve_universe:
            await db.finish_symbol_removal(conn, sym)

    if update_core_anchor:
        await save_us_core_anchor_weights(conn, clean)

    return {k: v for k, v in clean.items() if v > 0}


async def add_us_portfolio_symbol(
    conn,
    symbol: str,
    target_weight: float,
    exchange: Optional[str] = None,
    auto_normalize: bool = True,
) -> Dict[str, Any]:
    """미국장 실제 계좌 포트폴리오(portfolio_symbols & active_target_weights)에 종목을 수동 편입한다.

    모니터링 알림 전용 테이블(us_watchlist)과 관심사를 분리하여 계좌 포트폴리오 테이블만 독립적으로 갱신하며,
    auto_normalize=True 시 기존 편입 종목들의 비중을 (1 - target_weight)로 비례 조정해 총합 100% 불변성을 보장한다.
    """
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        raise ValueError("국내 전용 계좌에서는 미국장 포트폴리오에 종목을 편입할 수 없습니다.")

    clean_sym = (symbol or "").strip().upper()
    if not clean_sym or " " in clean_sym or any("\uac00" <= ch <= "\ud7a3" for ch in clean_sym):
        raise ValueError("유효한 미국 주식 티커 심볼(영문/숫자, 예: AAPL, NVDA)을 입력하세요.")

    w = float(target_weight)
    if 1.0 < w <= 100.0:
        w = w / 100.0
    if w <= 0.0 or w > 1.0:
        raise ValueError("목표 비중은 0% 초과 ~ 100%(0.0 초과 ~ 1.0) 이하여야 합니다.")

    clean_exch = (exchange or "").strip().upper()
    if clean_exch not in ("NASD", "NYSE", "AMEX"):
        clean_exch = SYMBOL_EXCHANGE_MAP.get(clean_sym, "NASD")
    if not settings.US_CORE_SGOV_ENABLED:
        SYMBOL_EXCHANGE_MAP[clean_sym] = clean_exch

    from core.us_market.strategy import CASH_PARKING_ETFS, classify_us_symbol_role, is_income_covered_call_etf

    current_weights = await get_us_target_weights(conn)
    other_weights = {k: v for k, v in current_weights.items() if k != clean_sym and v > 0}
    use_3sleeve = bool(settings.us_allocation_enabled)
    added_role = classify_us_symbol_role(clean_sym)

    if auto_normalize and other_weights:
        if w >= 1.0:
            new_weights = {clean_sym: 1.0}
        elif use_3sleeve and added_role not in ("CASH_PARKING",):
            # 3-Sleeve 슬리브 보존 편입: 같은 슬리브 내부 비중만 비례 조정하여 타 슬리브(코어/인컴/SGOV) 구조를 보존
            if added_role == "TACTICAL_HIGH_BETA":
                same_sleeve = {k: v for k, v in other_weights.items() if is_income_covered_call_etf(k)}
                other_sleeve = {k: v for k, v in other_weights.items() if k not in same_sleeve}
                sleeve_budget = sum(same_sleeve.values()) if same_sleeve else float(getattr(settings, "US_INCOME_BUDGET_PCT", 0.30))
            else:
                same_sleeve = {k: v for k, v in other_weights.items() if k not in CASH_PARKING_ETFS and not is_income_covered_call_etf(k)}
                other_sleeve = {k: v for k, v in other_weights.items() if k not in same_sleeve}
                sleeve_budget = sum(same_sleeve.values()) if same_sleeve else float(getattr(settings, "US_CORE_BUDGET_PCT", 0.65))

            if same_sleeve and w < sleeve_budget:
                rem_sleeve = round(sleeve_budget - w, 4)
                same_sum = sum(same_sleeve.values())
                new_weights = {k: round(v, 4) for k, v in other_sleeve.items()}
                for k, v in same_sleeve.items():
                    new_weights[k] = round(v / same_sum * rem_sleeve, 4)
                new_weights[clean_sym] = round(w, 4)
                diff = round(1.0 - sum(new_weights.values()), 4)
                if abs(diff) > 0:
                    anchor = max(same_sleeve, key=lambda k: new_weights.get(k, 0.0))
                    new_weights[anchor] = round(new_weights[anchor] + diff, 4)
            else:
                rem_budget = round(1.0 - w, 4)
                other_sum = sum(other_weights.values())
                new_weights = {k: round(v / other_sum * rem_budget, 4) for k, v in other_weights.items()}
                new_weights[clean_sym] = round(w, 4)
                diff = round(1.0 - sum(new_weights.values()), 4)
                if abs(diff) > 0:
                    anchor = max(other_weights, key=lambda k: new_weights.get(k, 0.0))
                    new_weights[anchor] = round(new_weights[anchor] + diff, 4)
        else:
            rem_budget = round(1.0 - w, 4)
            other_sum = sum(other_weights.values())
            new_weights = {k: round(v / other_sum * rem_budget, 4) for k, v in other_weights.items()}
            new_weights[clean_sym] = round(w, 4)
            diff = round(1.0 - sum(new_weights.values()), 4)
            if abs(diff) > 0:
                anchor = max(other_weights, key=lambda k: new_weights.get(k, 0.0))
                new_weights[anchor] = round(new_weights[anchor] + diff, 4)
    else:
        new_weights = {k: round(v, 4) for k, v in other_weights.items()}
        new_weights[clean_sym] = round(w, 4)

    if settings.US_CORE_SGOV_ENABLED:
        if clean_sym == "SGOV":
            raise ValueError("SGOV 목표는 일괄 비중 편집에서 변경하세요.")
        updated = await _publish_core_sgov(conn, new_weights, current_weights, exchange={clean_sym:clean_exch})
        return {"symbol": clean_sym, "exchange": clean_exch, "target_weight": updated[clean_sym],
                "weights": updated, "total_weight": round(sum(updated.values()), 4)}
    await db.add_portfolio_symbol(conn, clean_sym, market="overseas", exchange=clean_exch)
    for sym_k, weight_v in new_weights.items():
        prop_id = await db.propose_target_weight(
            conn, sym_k, weight_v, proposed_by="manual", rationale=f"미국장 포트폴리오 수동 편입 ({clean_sym}, {added_role})"
        )
        await db.decide_target_weight(conn, prop_id, approve=True)

    # 코어 앵커 영속 동기화 (향후 3-Sleeve 리밸런싱·국면 복귀 시 신규 편입 코어 종목 자동 반영)
    await save_us_core_anchor_weights(conn, new_weights)

    if auto_normalize and w >= 1.0:
        for old_sym in other_weights:
            prop_id = await db.propose_target_weight(
                conn, old_sym, 0.0, proposed_by="manual", rationale=f"{clean_sym} 100% 단독 편입에 따른 제외"
            )
            await db.decide_target_weight(conn, prop_id, approve=True)
            await db.finish_symbol_removal(conn, old_sym)

    return {
        "symbol": clean_sym,
        "exchange": clean_exch,
        "target_weight": new_weights[clean_sym],
        "weights": new_weights,
        "total_weight": round(sum(new_weights.values()), 4),
    }


async def remove_us_portfolio_symbol(
    conn,
    symbol: str,
    auto_normalize: bool = True,
    *,
    winddown: bool = False,
) -> Dict[str, Any]:
    """미국장 실제 계좌 포트폴리오에서 특정 종목을 수동 제외하고, 선택적으로 잔여 종목 비중을 100%로 재정규화한다."""
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        raise ValueError("국내 전용 계좌에서는 미국장 포트폴리오를 수정할 수 없습니다.")

    clean_sym = (symbol or "").strip().upper()
    if not clean_sym:
        raise ValueError("제외할 종목 티커를 입력하세요.")

    current_weights = await get_us_target_weights(conn)
    cur = await conn.execute("SELECT symbol FROM portfolio_symbols WHERE market = 'overseas' AND enabled = 1")
    enabled_overseas = {r["symbol"].upper() for r in await cur.fetchall()}

    if clean_sym not in current_weights and clean_sym not in enabled_overseas:
        raise LookupError(f"계좌 포트폴리오에 등록된 종목이 아닙니다: {clean_sym}")

    remaining = {k: v for k, v in current_weights.items() if k != clean_sym and v > 0}
    if not remaining:
        raise ValueError("포트폴리오에 최소 1개 이상의 목표 비중 종목이 남아있어야 합니다.")

    if settings.US_CORE_SGOV_ENABLED:
        if clean_sym == "SGOV":
            raise ValueError("Core/SGOV 전략에는 SGOV가 필요합니다.")
        # Keep the other targets intact. Never increase exposure during removal.
        remaining["SGOV"] = 1 - sum(w for s, w in remaining.items() if s != "SGOV")
        updated = await _publish_core_sgov(conn, remaining | {clean_sym:0.}, current_weights,
                                           winddown=clean_sym if winddown else None)
        return {"symbol":clean_sym, "weights":updated, "total_weight":round(sum(updated.values()),4)}

    prop_id = await db.propose_target_weight(
        conn, clean_sym, 0.0, proposed_by="manual", rationale=f"미국장 포트폴리오 수동 제외 ({clean_sym})"
    )
    await db.decide_target_weight(conn, prop_id, approve=True)
    await db.finish_symbol_removal(conn, clean_sym)

    if auto_normalize:
        rem_sum = sum(remaining.values())
        if rem_sum > 0:
            remaining = {k: round(v / rem_sum, 4) for k, v in remaining.items()}
            diff = round(1.0 - sum(remaining.values()), 4)
            if abs(diff) > 0:
                anchor = max(remaining, key=lambda k: remaining[k])
                remaining[anchor] = round(remaining[anchor] + diff, 4)
            for sym_k, weight_v in remaining.items():
                p_id = await db.propose_target_weight(
                    conn, sym_k, weight_v, proposed_by="manual", rationale=f"{clean_sym} 제외 후 100% 재정규화"
                )
                await db.decide_target_weight(conn, p_id, approve=True)

    await save_us_core_anchor_weights(conn, remaining)

    return {
        "symbol": clean_sym,
        "weights": remaining,
        "total_weight": round(sum(remaining.values()), 4),
    }


async def analyze_us_portfolio_drift(
    conn,
    client: Optional[Any] = None,
    band_pct: float = DEFAULT_REBALANCE_BAND_PCT,
    target_weights: Optional[Dict[str, float]] = None,
    persist_cash_baseline: bool = False,
) -> Dict[str, Any]:
    """미국 계좌의 현재 포지션, 가용 달러, 실시간 시세를 분석하여 비중 드리프트를 진단한다."""
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        return {
            "status": "SKIPPED",
            "message": "국내 전용 계좌에서는 미국장 리밸런싱을 지원하지 않습니다.",
            "total_equity_usd": 0.0,
            "total_stock_eval_usd": 0.0,
            "available_usd": 0.0,
            "inflow_detected_usd": 0.0,
            "positions": [],
            "excess_positions": [],
            "deficit_positions": [],
            "balanced_positions": [],
            "band_pct": band_pct,
        }

    targets = target_weights or await get_us_target_weights(conn)
    managed = allocation.enabled() and target_weights is None
    if managed:
        allocation.check_weights(targets)
        if {s:w for s,w in (await db.get_active_target_weights(conn)).items() if w>0} != targets:
            raise ValueError("활성 비중과 종목 목록 불일치")

    # 목표 비중 총합 검증: 100%가 아닌 경우 (예: 105%) 드리프트 왜곡 방지를 위해 100%로 보정
    total_target_w = sum(targets.values()) if targets else 0.0
    target_weight_warning: Optional[str] = None
    if total_target_w > 0 and abs(total_target_w - 1.0) > 0.005:
        target_weight_warning = (
            f"설정된 목표 비중의 합계({total_target_w*100:.1f}%)가 100%가 아닙니다. "
            f"100%로 비례 정규화하여 리밸런싱 계획을 산출합니다."
        )
        logger.warning(target_weight_warning)
        targets = {k: v / total_target_w for k, v in targets.items()}

    # 1. 메리츠 API 연동 잔고 및 순수 USD 주문가능금액 실시간 조회
    holdings_dict: Dict[str, Dict[str, Any]] = {}
    available_usd = 0.0
    live_cash_fetched = False
    holdings_fetched = False

    from core.meritz_overseas import get_buyable_cash, get_present_balance_usd
    is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"

    if is_meritz and client is not None:
        try:
            bal = await get_present_balance_usd(client)
            totals = bal.get("totals", {}) or {}
            # 키 이름 정합성: available_usd / avail_usd / cash_usd 순으로 추출
            for key in ("available_usd", "avail_usd", "cash_usd"):
                val = float(totals.get(key) or 0.0)
                if val > 0:
                    available_usd = val  # 조회 화면 참고값
                    break
            for h in bal["holdings"]:
                sym = str(h.get("symbol") or h.get("ovrs_pdno") or h.get("pdno") or "").upper().strip()
                if sym:
                    holdings_dict[sym] = h
            holdings_fetched = True
        except Exception as e:
            logger.warning(f"메리츠 잔고 실시간 조회 실패 - DB 캐시 사용: {e}")

        # 리밸런싱 직전 순수 USD 주문가능금액(intg_marg_iqry_yn="N") 실시간 정밀 조회로 우선 갱신
        try:
            probe = await get_buyable_cash(client, "NASD", "SGOV", 100.0)
            ord_psbl = float(probe.get("ovrs_ord_psbl_amt") or 0.0)
            if math.isfinite(ord_psbl) and ord_psbl >= 0 and probe.get("ovrs_ord_psbl_amt") not in (None, ""):
                available_usd = ord_psbl
                live_cash_fetched = True
        except Exception as e:
            logger.debug(f"메리츠 순수 USD 주문가능금액 정밀 조회 실패(잔고 폴백 유지): {e}")

    # 잔고 조회가 실패하거나 클라이언트가 없으면 DB positions 및 state 사용
    if not holdings_fetched:
        db_positions = await db.get_positions(conn)
        for sym_key, p in db_positions.items():
            sym = str(sym_key).upper()
            mkt = p.get("market") if isinstance(p, dict) else getattr(p, "market", "overseas")
            qty = float(p.get("qty", 0.0) if isinstance(p, dict) else getattr(p, "qty", 0.0))
            avg_p = float(p.get("avg_price") or p.get("avg_entry_price") or 0.0)
            if sym in targets or mkt == "overseas" or qty > 0:
                holdings_dict[sym] = {
                    "symbol": sym,
                    "qty": qty,
                    "avg_entry_price": avg_p,
                }

    if not live_cash_fetched and available_usd <= 0:
        saved_cash = await db.get_state(conn, "us_last_known_available_usd")
        if saved_cash:
            try:
                available_usd = float(saved_cash)
            except Exception:
                pass

    # 목표 비중에 포함된 종목 + 계좌에 실보유 중인 종목 + 3-Sleeve 일시 0% 대기 종목(enabled=1)을 모두 합산
    held_symbols = {
        sym for sym, h in holdings_dict.items()
        if float(h.get("cblc_qty13") or h.get("qty") or 0.0) > 0
    }
    enabled_universe: set[str] = set()
    if target_weights is None:
        try:
            cur_en = await conn.execute(
                "SELECT symbol FROM portfolio_symbols WHERE market = 'overseas' AND enabled = 1"
            )
            enabled_universe = {r["symbol"].upper() for r in await cur_en.fetchall()}
        except Exception:
            pass
    symbols = sorted(set(targets.keys()) | held_symbols | enabled_universe)

    # 2. 실시간 시세 비동기 수집 (yfinance 또는 client)
    broker_exchanges = {}
    if managed and client is not None:
        from core.meritz_overseas import get_price
        info = await db.get_portfolio_symbol_info(conn)
        quotes_list = []
        for sym in symbols:
            hint = (holdings_dict.get(sym, {}).get("ovrs_excg_cd")
                    or info.get(sym, {}).get("exchange") or "NASD")
            quote = {}
            for ex in dict.fromkeys([hint, "NASD", "NYSE", "AMEX"]):
                try:
                    live = await get_price(client, ex, sym)
                    value = float(live.get("last") or 0)
                    if math.isfinite(value) and value > 0 and live.get("currency", "USD") == "USD":
                        quote = {"price": value, "name": live.get("name")}
                        broker_exchanges[sym] = ex
                        break
                except Exception:
                    logger.warning("메리츠 시세 확인 실패 %s %s", sym, ex)
            quotes_list.append(quote)
    else:
        quote_tasks = [get_us_quote(sym) for sym in symbols]
        quotes_list = await asyncio.gather(*quote_tasks, return_exceptions=True)
    quotes: Dict[str, float] = {}
    names: Dict[str, str] = {}

    def _holding_avg_price(h_map: Dict[str, Any]) -> float:
        return float(
            h_map.get("avg_entry_price")
            or h_map.get("avg_price")
            or h_map.get("avg_unpr3")
            or h_map.get("avrg_unpr")
            or 0.0
        )

    missing_quotes = []
    for sym, q in zip(symbols, quotes_list):
        holding = holdings_dict.get(sym, {})
        quote = q if isinstance(q, dict) else {}
        if managed and sym not in broker_exchanges and (sym in held_symbols or targets.get(sym,0)>0):
            missing_quotes.append(sym)
        if quote.get("name"):
            names[sym] = quote["name"]
        for raw in (quote.get("price"), holding.get("psnt_prc"), holding.get("now_pric2"),
                    holding.get("ovrs_now_pric1"), holding.get("prpr")):
            try:
                price = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(price) and price > 0:
                quotes[sym] = price
                break
        else:
            # 평단은 참고 평가에만 사용한다. 현재가가 없는 보유·목표 종목은 주문을 막는다.
            quotes[sym] = _holding_avg_price(holding)
            if sym in held_symbols or targets.get(sym, 0) > 0:
                missing_quotes.append(sym)

    # 3. 각 종목별 평가금액 및 총 자산(Total Equity USD) 계산
    pos_evals: Dict[str, float] = {}
    pos_qtys: Dict[str, float] = {}

    for sym in symbols:
        h = holdings_dict.get(sym, {})
        qty = float(h.get("cblc_qty13") or h.get("qty") or 0.0)
        p = quotes.get(sym, 0.0)
        eval_usd = qty * p
        pos_qtys[sym] = qty
        pos_evals[sym] = eval_usd

    total_stock_eval_usd = sum(pos_evals.values())
    total_equity_usd = total_stock_eval_usd + available_usd
    if total_equity_usd <= 0:
        total_equity_usd = 0.0

    # 4. 이전 가용 달러 대비 입금(Inflow) 감지 (읽기 전용 조회에서는 기준값을 덮어쓰지 않음)
    last_known_cash_str = await db.get_state(conn, "us_last_known_available_usd")
    last_known_cash = float(last_known_cash_str) if last_known_cash_str else available_usd
    inflow_detected_usd = max(0.0, available_usd - last_known_cash)
    if holdings_fetched and live_cash_fetched and persist_cash_baseline:
        await db.set_state(conn, "us_last_known_available_usd", str(round(available_usd, 2)))

    # 5. 종목별 비중 및 드리프트 계산
    db_exchanges: Dict[str, str] = {}
    try:
        cur_ex = await conn.execute(
            "SELECT symbol, exchange FROM portfolio_symbols WHERE market = 'overseas' AND exchange IS NOT NULL"
        )
        for row_ex in await cur_ex.fetchall():
            if row_ex["exchange"]:
                db_exchanges[row_ex["symbol"].upper()] = str(row_ex["exchange"]).upper()
    except Exception:
        pass

    statuses: List[USPositionStatus] = []
    excess_list: List[USPositionStatus] = []
    deficit_list: List[USPositionStatus] = []

    from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf

    use_3sleeve = bool(settings.us_allocation_enabled)
    core_ceiling_band = float(getattr(settings, "US_CORE_BAND_CEILING_PCT", 0.12))
    income_drift_band = float(getattr(settings, "US_INCOME_DRIFT_BAND_PCT", 0.04))

    # 3-Sleeve 인컴 ETF 10일 손절/NAV 쿨다운 활성 심볼 조회 (리밸런싱 매수 재진입 방지)
    income_cooldown_symbols: set[str] = set()
    if use_3sleeve:
        now_ts = time.time()
        for sym in symbols:
            if not is_income_covered_call_etf(sym):
                continue
            try:
                cd_str = await db.get_state(conn, f"us_income_cooldown_until:{sym}")
                if cd_str and float(cd_str) > now_ts:
                    income_cooldown_symbols.add(sym)
            except Exception:
                pass

    rooms = {}
    for sym in symbols:
        cur_val = pos_evals.get(sym, 0.0)
        cur_w = (cur_val / total_equity_usd) if total_equity_usd > 0 else 0.0
        tgt_w = targets.get(sym, 0.0)
        drift = cur_w - tgt_w
        cur_qty = pos_qtys.get(sym, 0.0)
        cur_price = quotes.get(sym, 0.0)

        is_income_sym = is_income_covered_call_etf(sym)
        is_cash_sym = sym in CASH_PARKING_ETFS
        eff_upper_band = (
            income_drift_band if (use_3sleeve and (is_income_sym or is_cash_sym))
            else (max(band_pct, core_ceiling_band) if use_3sleeve else band_pct)
        )
        # 백테스트(us_strategy.py:456-463)와 1:1 정합:
        # - 3-Sleeve Core: +12%p 초과 시 target + 6%p(core_ceiling_band * 0.5)까지 축소, 평단 +1% 수익 보호
        # - 3-Sleeve Income/SGOV: +4%p 초과 시 target까지 축소
        # - 레거시: target + band_pct까지 축소
        if use_3sleeve and (is_income_sym or is_cash_sym):
            trim_target_w = tgt_w
        elif use_3sleeve:
            trim_target_w = tgt_w + core_ceiling_band * 0.5
        else:
            trim_target_w = tgt_w + band_pct
        excess_val = (cur_w - trim_target_w) * total_equity_usd

        h_info = holdings_dict.get(sym, {})
        avg_entry = _holding_avg_price(h_info)
        pnl = ((cur_price - avg_entry) / avg_entry * 100) if avg_entry > 0 and cur_price > 0 else 0.0

        if tgt_w == 0.0 and cur_qty > 0:
            # 3-Sleeve Risk-Off/NAV 이탈로 목표비중 0%가 된 인컴 ETF는 손실 여부와 무관하게 SGOV 대피 매도(EXCESS) 허용
            if use_3sleeve and is_income_sym:
                stat_label = "EXCESS"
            else:
                stat_label = "UNMANAGED"
        elif tgt_w == 0.0 and cur_qty <= 0:
            # 포트폴리오 유니버스(enabled=1)에 등록돼 있으나 3-Sleeve 국면/NAV 필터로 일시 0% 대기 중인 종목
            stat_label = "STANDBY"
        elif drift > eff_upper_band:
            # 1. 고단가 1주 보호: 실제 축소 대상 금액이 1주 단가보다 작거나, 보유 수량이 1주 이하인 경우 슬림화 매도 불가
            if cur_qty <= 1.0 or (cur_price > 0 and excess_val < cur_price):
                stat_label = "EXCESS_LOCKED"
            # 2. 손실/수익 보호 가드: 3-Sleeve 코어는 평단 대비 +1% 이상 수익(avg*1.01)일 때만 과비중 트림,
            #    레거시 코어는 -1% 초과 손실(avg*0.99) 시 바닥 손실 확정 방지
            elif (
                (not (use_3sleeve and (is_income_sym or is_cash_sym)))
                and avg_entry > 0
                and cur_price < avg_entry * (1.01 if use_3sleeve else 0.99)
            ):
                stat_label = "EXCESS_LOSS_LOCKED"
            else:
                stat_label = "EXCESS"
        elif drift < -band_pct:
            stat_label = "DEFICIT"
        else:
            stat_label = "BALANCED"

        if managed:
            rooms[sym] = await allocation.buy_room(conn, sym, cur_price, avg_entry, cur_qty,
                                                    total_equity_usd, tgt_w)
            if tgt_w == 0 and cur_qty > 0:
                policy = await db.get_symbol_override_policy(conn, sym)
                stat_label = "MANUAL" if policy and policy.get("disposal_owner") == "MANUAL" else "ENGINE_EXIT"
            elif is_income_sym:
                stat_label = "ENGINE_INCOME"
            elif not is_cash_sym and allocation.risk_trim(
                    cur_qty, cur_price, avg_entry, total_equity_usd,
                    allocation.core_cap(), settings.STOP_LOSS_PCT)[0]:
                stat_label = "ENGINE_RISK_TRIM"
            elif drift < 0 and (not cur_qty or stat_label == "DEFICIT"):
                if await db.check_buy_blocked_by_override_policy(conn, sym, market="overseas"):
                    stat_label = "REENTRY_HOLD"
                else:
                    stat_label = "DEFICIT" if rooms[sym] else "NO_BUY_ROOM"

        broker_exch = str(h_info.get("ovrs_excg_cd") or h_info.get("exchange") or "").strip().upper()
        resolved_exch = (
            broker_exch if broker_exch in ("NASD", "NYSE", "AMEX")
            else (db_exchanges.get(sym) or SYMBOL_EXCHANGE_MAP.get(sym, "NASD"))
        )
        status_obj = USPositionStatus(
            symbol=sym,
            name=names.get(sym, sym),
            exchange=broker_exchanges.get(sym, resolved_exch),
            qty=pos_qtys.get(sym, 0.0),
            avg_price=round(avg_entry, 2),
            current_price=round(quotes.get(sym, 0.0), 2),
            eval_value_usd=round(cur_val, 2),
            pnl_pct=round(pnl, 2),
            current_weight=round(cur_w, 4),
            target_weight=round(tgt_w, 4),
            drift_pct=round(drift, 4),
            status=stat_label,
        )
        statuses.append(status_obj)
        if stat_label == "EXCESS":
            excess_list.append(status_obj)
        elif stat_label == "DEFICIT":
            deficit_list.append(status_obj)

    missing_quotes = sorted(set(missing_quotes))
    from core.order_safety import live_block_reason
    verified = holdings_fetched and live_cash_fetched and total_equity_usd > 0 and not missing_quotes
    if managed and verified:
        broker_equity = float(totals.get("tot_asst_amt") or 0)
        verified = (math.isfinite(broker_equity) and broker_equity > 0 and
                    abs(total_equity_usd - broker_equity) <= .03 * broker_equity)
    blocked = await live_block_reason(conn, "overseas") if not settings.SHADOW_MODE else None
    us_reserve_plan = await db.get_active_cash_reserve_plan(conn, market="overseas")
    return {
        "managed": managed,
        "strategy_mode": settings.us_strategy_mode,
        "buy_rooms": rooms,
        "live_verified": verified,
        "execution_block": blocked,
        "order_shadow": settings.SHADOW_MODE,
        "missing_quotes": missing_quotes,
        "total_equity_usd": round(total_equity_usd, 2),
        "total_stock_eval_usd": round(total_stock_eval_usd, 2),
        "available_usd": round(available_usd, 2),
        "inflow_detected_usd": round(inflow_detected_usd, 2),
        "band_pct": band_pct,
        "use_3sleeve": use_3sleeve,
        "income_cooldown_symbols": sorted(income_cooldown_symbols),
        "positions": statuses,
        "excess_positions": excess_list,
        "deficit_positions": deficit_list,
        "quotes": quotes,
        "target_weight_warning": target_weight_warning,
        "target_weights_sum": round(total_target_w, 4),
        "cash_reserve_plan": us_reserve_plan,
    }


def build_us_rebalance_plan(
    drift_data: Dict[str, Any],
    force_inflow_rebalance: bool = False,
) -> USRebalancePlan:
    """드리프트 진단 결과를 바탕으로 세금 절감형 매매 계획을 수립한다."""
    if drift_data.get("live_verified") is False:
        missing = drift_data.get("missing_quotes")
        warning = "시세 확인 필요 · " + ", ".join(missing) if missing else "실시간 잔고·USD 주문가능액 확인 필요"
        return USRebalancePlan(trigger_type="MANUAL", status="BLOCKED",
                               total_equity_usd=drift_data["total_equity_usd"],
                               available_usd=drift_data["available_usd"], warning=warning)
    total_equity = drift_data["total_equity_usd"]
    available_usd = drift_data["available_usd"]
    inflow_usd = drift_data["inflow_detected_usd"]
    positions: List[USPositionStatus] = drift_data["positions"]
    excess_positions: List[USPositionStatus] = drift_data["excess_positions"]
    deficit_positions: List[USPositionStatus] = drift_data["deficit_positions"]
    band_pct = drift_data["band_pct"]
    use_3sleeve_explicit = drift_data.get("use_3sleeve")
    use_3sleeve_global = bool(settings.us_allocation_enabled)
    core_ceiling_band = float(getattr(settings, "US_CORE_BAND_CEILING_PCT", 0.12))
    income_drift_band = float(getattr(settings, "US_INCOME_DRIFT_BAND_PCT", 0.04))

    target_weight_warning = drift_data.get("target_weight_warning")

    # 트리거 판별
    items: List[USRebalanceItem] = []
    total_sell_usd = 0.0
    total_buy_usd = 0.0

    # 1. 밴드 상한 초과 종목이 있는 경우 (BAND_DRIFT) -> 과비중 종목만 정밀 슬림화 매도
    if excess_positions and not force_inflow_rebalance:
        from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf

        trigger = "BAND_DRIFT"
        rationale = f"일부 종목이 목표비중 대비 허용 오차를 초과하여 초과분 매도 및 저비중 재배치"

        for p in excess_positions:
            is_income_or_cash = is_income_covered_call_etf(p.symbol) or (p.symbol.upper() in CASH_PARKING_ETFS)
            if p.target_weight <= 0.0 and p.qty > 0 and p.current_price > 0:
                # 3-Sleeve Risk-Off 또는 NAV 이탈로 목표비중 0%가 된 인컴 ETF 전량 매도
                sell_qty = int(math.floor(p.qty))
                reason_label = f"3-Sleeve Risk-Off/NAV 이탈 전량 대피 ({p.current_weight*100:.1f}% -> 0.0%)"
            else:
                # 백테스트(us_strategy.py:456-463)와 동일하게 슬리브별 축소 목표 비중 적용
                if (use_3sleeve_explicit is True or (use_3sleeve_explicit is None and use_3sleeve_global)) and is_income_or_cash:
                    trim_target_w = p.target_weight
                elif use_3sleeve_explicit is True or (
                    use_3sleeve_explicit is None and use_3sleeve_global and p.drift_pct > core_ceiling_band
                ):
                    trim_target_w = p.target_weight + core_ceiling_band * 0.5
                else:
                    trim_target_w = p.target_weight + band_pct
                excess_pct = p.current_weight - trim_target_w
                sell_qty = int(math.floor((excess_pct * total_equity) / p.current_price)) if (excess_pct > 0 and p.current_price > 0) else 0
                action_desc = "이익실현" if p.pnl_pct >= 0 else "비중 축소"
                pnl_str = f"수익률 {p.pnl_pct:+.1f}%, " if p.avg_price > 0 else ""
                reason_label = None
            if sell_qty > 0 and sell_qty <= p.qty:
                amt = round(sell_qty * p.current_price, 2)
                total_sell_usd += amt
                post_w = round((p.eval_value_usd - amt) / total_equity, 4)
                final_reason = reason_label or f"밴드 상한 초과분 {action_desc} ({pnl_str}{p.current_weight*100:.1f}% -> {post_w*100:.1f}%)"
                items.append(
                    USRebalanceItem(
                        symbol=p.symbol,
                        exchange=p.exchange,
                        action="SELL",
                        qty=sell_qty,
                        estimated_price=p.current_price,
                        estimated_amount_usd=amt,
                        reason=final_reason,
                        pre_weight=p.current_weight,
                        post_weight=post_w,
                    )
                )

    # 2. 신규 가용 달러가 충분하고 저비중 종목이 있는 경우 (CASH_INFLOW) -> 세금 없는 매수 리밸런싱
    elif available_usd >= 30.0 and (inflow_usd >= 30.0 or deficit_positions or force_inflow_rebalance):
        trigger = "CASH_INFLOW"
        rationale = "가용 달러(USD) 유입에 따라 기존 주식 매도 없이(양도세 0원) 부족 종목 분할 매수"

    elif deficit_positions:
        trigger = "DEFICIT_REBALANCE"
        rationale = f"목표 비중 대비 -{int(band_pct*100)}%p 이상 미달 종목 보충"
    else:
        trigger = "BALANCED"
        rationale = f"모든 종목이 목표 비중 허용오차(±{int(band_pct*100)}%p) 이내로 균형 유지 중"
        return USRebalancePlan(
            trigger_type="BALANCED",
            status="SKIPPED",
            total_equity_usd=total_equity,
            available_usd=available_usd,
            inflow_detected_usd=inflow_usd,
            items=[],
            positions=positions,
            rationale=rationale,
            warning=target_weight_warning,
        )

    # 선언적 현금 확보(Cash Reserve, USD) 잠금 반영 — 출금용 달러는 매수 및 SGOV 파킹에서 제외한다.
    us_reserve_plan = drift_data.get("cash_reserve_plan")
    reserved_usd = float(us_reserve_plan.get("target_cash_amount") or 0.0) if us_reserve_plan else 0.0
    reserve_blocks_buys = bool(
        us_reserve_plan
        and us_reserve_plan.get("status") == "ACTIVE"
        and available_usd < reserved_usd
    )
    deployable_usd = 0.0 if reserve_blocks_buys else max(0.0, available_usd - reserved_usd)

    # 매수 예산 계산 = 유보금 차감 후 가용 달러 + 매도 예상 회수 달러
    managed = drift_data.get("managed", False)
    buy_budget = 0.0 if reserve_blocks_buys else (deployable_usd if managed else deployable_usd + total_sell_usd)

    # 저비중 종목들에게 결손액(gap) 비율로 매수 예산 배분 (10일 쿨다운 중인 인컴 ETF는 매수 제외)
    from core.us_market.strategy import CASH_PARKING_ETFS
    max_notional_usd = float(getattr(settings, "MAX_ORDER_NOTIONAL_USD", 0) or 0)
    cooldown_set = {str(s).strip().upper() for s in drift_data.get("income_cooldown_symbols", [])}
    raw_candidates = deficit_positions if deficit_positions or managed else [p for p in positions if p.drift_pct < 0]
    candidates = [p for p in raw_candidates if p.symbol.strip().upper() not in cooldown_set]
    total_deficit_usd = sum(abs(p.drift_pct) * total_equity for p in candidates)

    if buy_budget >= 15.0 and total_deficit_usd > 0:
        # 결손액이 큰 종목 순서로 정렬
        sorted_candidates = sorted(candidates, key=lambda p: abs(p.drift_pct), reverse=True)
        if managed:
            sorted_candidates.sort(key=lambda p: p.symbol in CASH_PARKING_ETFS)
        remaining_budget = buy_budget

        for p in sorted_candidates:
            if remaining_budget < 15.0 or p.current_price <= 0:
                continue

            is_cash_park = p.symbol.strip().upper() in CASH_PARKING_ETFS
            gap_usd = abs(p.drift_pct) * total_equity
            # 비례 배분 금액 (결손액 gap_usd 상한으로 단일 종목 몰빵 방지)
            weight_ratio = gap_usd / total_deficit_usd
            alloc_usd = min(remaining_budget, buy_budget * weight_ratio, gap_usd)
            if not is_cash_park and max_notional_usd > 0:
                alloc_usd = min(alloc_usd, max_notional_usd)

            # 정수 1주 단위 계산
            buy_qty = int(math.floor(alloc_usd / p.current_price))
            if (
                buy_qty <= 0
                and remaining_budget >= p.current_price
                and gap_usd >= p.current_price * 0.5
                and (is_cash_park or max_notional_usd <= 0 or p.current_price <= max_notional_usd)
            ):
                # 결손액의 절반 이상을 채우는 수준이고 주문 한도 이내면 최소 1주 매수
                buy_qty = 1

            if managed:
                buy_qty = min(buy_qty, drift_data["buy_rooms"].get(p.symbol, 0))
            if buy_qty > 0:
                cost = round(buy_qty * p.current_price, 2)
                if cost <= remaining_budget:
                    remaining_budget -= cost
                    total_buy_usd += cost
                    post_w = round((p.eval_value_usd + cost) / total_equity, 4)
                    items.append(
                        USRebalanceItem(
                            symbol=p.symbol,
                            exchange=p.exchange,
                            action="BUY",
                            qty=buy_qty,
                            estimated_price=p.current_price,
                            estimated_amount_usd=cost,
                            reason=f"저비중 채움 매수 ({p.current_weight*100:.1f}% -> {post_w*100:.1f}%)",
                            pre_weight=p.current_weight,
                            post_weight=post_w,
                        )
                    )

    # 3-Sleeve 유휴 달러(배당금/부분익절 잔여 현금) SGOV 자동 파킹 (현금 유보금 차감 필수)
    if (
        not managed
        and not reserve_blocks_buys
        and settings.us_allocation_enabled
        and getattr(settings, "US_PARK_IDLE_CASH_IN_SGOV", True)
    ):
        residual_after_buys = round(deployable_usd + total_sell_usd - total_buy_usd, 2)
        sgov_pos = next((p for p in positions if p.symbol in CASH_PARKING_ETFS and p.current_price > 0), None)
        existing_sgov_item = next(
            (it for it in items if it.symbol in CASH_PARKING_ETFS and it.action == "BUY"),
            None,
        )
        if sgov_pos is not None and residual_after_buys >= sgov_pos.current_price * 1.01:
            park_qty = int(math.floor(residual_after_buys / sgov_pos.current_price))
            if park_qty > 0:
                cost = round(park_qty * sgov_pos.current_price, 2)
                total_buy_usd += cost
                if existing_sgov_item is not None:
                    existing_sgov_item.qty += park_qty
                    existing_sgov_item.estimated_amount_usd = round(
                        existing_sgov_item.qty * sgov_pos.current_price, 2
                    )
                    new_post_w = round(
                        (sgov_pos.eval_value_usd + existing_sgov_item.estimated_amount_usd) / total_equity, 4
                    )
                    existing_sgov_item.post_weight = new_post_w
                    existing_sgov_item.reason = (
                        f"저비중 채움 매수 + 유휴 달러 SGOV 자동 파킹 "
                        f"({sgov_pos.current_weight*100:.1f}% -> {new_post_w*100:.1f}%)"
                    )
                else:
                    post_w = round((sgov_pos.eval_value_usd + cost) / total_equity, 4)
                    items.append(
                        USRebalanceItem(
                            symbol=sgov_pos.symbol,
                            exchange=sgov_pos.exchange,
                            action="BUY",
                            qty=park_qty,
                            estimated_price=sgov_pos.current_price,
                            estimated_amount_usd=cost,
                            reason=f"유휴 달러 SGOV 자동 파킹 ({sgov_pos.current_weight*100:.1f}% -> {post_w*100:.1f}%)",
                            pre_weight=sgov_pos.current_weight,
                            post_weight=post_w,
                        )
                    )

    projected_residual = round(available_usd + total_sell_usd - total_buy_usd, 2)

    return USRebalancePlan(
        trigger_type=trigger,
        status="PROPOSED" if items else "SKIPPED",
        total_equity_usd=total_equity,
        available_usd=available_usd,
        inflow_detected_usd=inflow_usd,
        items=items,
        total_buy_usd=round(total_buy_usd, 2),
        total_sell_usd=round(total_sell_usd, 2),
        projected_residual_usd=projected_residual,
        positions=positions,
        rationale=rationale,
        warning=target_weight_warning,
    )


def format_us_rebalance_telegram_message(plan: USRebalancePlan) -> str:
    """이모지를 완전히 배제하고 가독성을 극대화한 미국장 리밸런싱 계획 텔레그램 메시지."""
    now_kst = datetime.fromtimestamp(plan.created_at, tz=KST).strftime("%m-%d %H:%M KST")

    if plan.trigger_type == "CASH_INFLOW":
        trigger_label = "달러 신규 입금 감지 (세금 없는 매수 리밸런싱)"
    elif plan.trigger_type == "BAND_DRIFT":
        trigger_label = "비중 허용오차(±5%p) 이탈 감지"
    elif plan.trigger_type == "DEFICIT_REBALANCE":
        trigger_label = "목표 비중 미달 종목 보충"
    else:
        trigger_label = "포트폴리오 정기 재조정"

    sells = [it for it in plan.items if it.action == "SELL"]
    buys = [it for it in plan.items if it.action == "BUY"]

    lines = [
        "[미국장 포트폴리오 리밸런싱 계획]",
        f"- 감지 유형: {trigger_label}",
        f"- 총 평가자산: ${plan.total_equity_usd:,.2f}",
        f"- 가용 달러(USD): ${plan.available_usd:,.2f}",
    ]

    if sells:
        lines.append("\n[매도 예정 (과비중 슬림화)]")
        for idx, s in enumerate(sells, 1):
            lines.append(
                f"{idx}. {s.symbol}: {s.qty}주 (약 ${s.estimated_amount_usd:,.2f}, {s.pre_weight*100:.1f}% -> {s.post_weight*100:.1f}%)"
            )

    if buys:
        lines.append("\n[매수 예정 (저비중 채움)]")
        for idx, b in enumerate(buys, 1):
            lines.append(
                f"{idx}. {b.symbol}: {b.qty}주 (약 ${b.estimated_amount_usd:,.2f}, {b.pre_weight*100:.1f}% -> {b.post_weight*100:.1f}%)"
            )

    lines.extend([
        "",
        f"- 총 매도 회수액: ${plan.total_sell_usd:,.2f}",
        f"- 총 매수 투입액: ${plan.total_buy_usd:,.2f}",
        f"- 예상 잔여 달러: ${plan.projected_residual_usd:,.2f}",
        f"- 비고: {plan.rationale}",
        f"- 기준 시각: {now_kst}",
    ])

    return strip_all_emojis("\n".join(lines))


async def execute_us_rebalance_plan(
    conn,
    plan: USRebalancePlan,
    client: Optional[Any] = None,
    shadow_mode: Optional[bool] = None,
    require_market_open: bool = True,
) -> Dict[str, Any]:
    """리밸런싱 계획을 정규장 시간에 매도 우선 -> 매수 순서로 안전하게 집행한다."""
    if not plan.items:
        return {"status": "SKIPPED", "executed_count": 0, "message": "실행할 매매 내역 없음"}

    from core.order_safety import guarded_send, TradingHalted
    from core.meritz_overseas import get_buyable_cash, order
    from core.order_safety import live_block_reason
    from core.meritz_client import MeritzApiError
    is_shadow = settings.SHADOW_MODE or bool(shadow_mode)
    if settings.SHADOW_MODE and shadow_mode is False:
        return {"status": "BLOCKED", "executed_count": 0, "message": "계좌 Shadow 해제 불가"}
    if not is_shadow:
        reason = await live_block_reason(conn, "overseas")
        if client is None or reason or not 0 <= time.time() - plan.created_at <= 120:
            return {"status": "BLOCKED", "executed_count": 0, "message": reason or "잔고 또는 계획 재확인 필요"}
        from core.risk import RiskManager
        if plan.total_equity_usd <= 0 or await RiskManager(conn).is_daily_loss_limit_hit(plan.total_equity_usd):
            return {"status": "BLOCKED", "executed_count": 0, "message": "자산 또는 일일 손실 한도 확인 필요"}

    managed = allocation.enabled() and not is_shadow
    expected = {}
    if managed:
        active = await db.get_active_target_weights(conn)
        allocation.check_weights(active)
        symbols = [it.symbol for it in plan.items]
        expected = {p.symbol: active.get(p.symbol,0.) for p in plan.positions}
        if (plan.warning or await allocation.pending(conn)
                or any(w>0 and s not in expected for s,w in active.items()) or len(set(symbols)) != len(symbols)
                or not set(symbols).issubset(expected)
                or any(abs(expected[p.symbol]-p.target_weight) > .000051 for p in plan.positions)
                or any(it.qty <= 0 or not math.isfinite(it.estimated_price) or it.estimated_price <= 0
                       for it in plan.items)):
            return {"status":"BLOCKED","executed_count":0,"message":"목표 변경 또는 중복·대기 주문"}
        risk = RiskManager(conn)
        remaining = plan.available_usd

    cycle_id = await db.new_cycle(conn)

    sells = [it for it in plan.items if it.action == "SELL"]
    buys = [it for it in plan.items if it.action == "BUY"]

    executed_orders: List[Dict[str, Any]] = []
    failed_orders: List[Dict[str, Any]] = []

    # 1. 매도 주문 우선 집행 (현금 확보)
    for s in sells:
        intent_id = None
        try:
            if managed and await risk.is_cooldown_active(s.symbol):
                raise ValueError("최근 주문 대기")
            policy = await db.get_symbol_override_policy(conn, s.symbol)
            if policy and policy.get("disposal_owner") == "MANUAL":
                failed_orders.append({
                    "symbol": s.symbol, "action": "SELL",
                    "error": f"override_policy:disposal_owner=MANUAL ({policy.get('reason') or ''})",
                })
                continue
            if not is_shadow:
                from core.meritz_overseas import sellable_qty
                if s.qty <= 0 or s.qty > await sellable_qty(client, s.symbol):
                    raise ValueError("매도 가능수량 변동 — 계획 갱신 필요")
            try:
                intent_id = await db.create_order_intent(
                    conn,
                    cycle_id=cycle_id,
                    symbol=s.symbol,
                    expected_target=expected.get(s.symbol),
                    side="sell",
                    qty=float(s.qty),
                    order_type="limit",
                    price=s.estimated_price,
                    reason=f"US Rebalance ({plan.trigger_type}): {s.reason}",
                    market="overseas",
                    arrival_price=s.estimated_price,
                    execution_style="US_REBALANCE_LIMIT",
                    exchange_code=s.exchange,
                    decision_quote_ts=plan.created_at,
                )
            except Exception as ie:
                logger.warning(f"'{s.symbol}' 리밸런싱 매도 intent 생성 실패: {ie}")
                failed_orders.append({"symbol": s.symbol, "action": "SELL", "error": f"order_intent_failed: {ie}"})
                continue

            if client is not None and not is_shadow:
                res = await guarded_send(
                    conn, intent_id, order,
                    client=client,
                    ovrs_excg_cd=s.exchange,
                    symbol=s.symbol,
                    side="sell",
                    qty=s.qty,
                    price=s.estimated_price,
                    shadow=False,
                )
                odno = res.get("ODNO") or res.get("odno")
                if not odno:
                    raise ValueError("주문번호 누락 — 접수 확인 필요")
                await db.record_execution_telemetry(
                    conn, intent_id, ack_price=s.estimated_price, ack_ts=time.time(),
                    exchange_code=s.exchange, commit=False,
                )
            else:
                odno = f"SIM_SELL_{int(time.time())}"

            if intent_id:
                if is_shadow:
                    await db.record_rest_fill(conn, intent_id, float(s.qty), s.estimated_price)
                status = "FILLED" if is_shadow else "SUBMITTED"
                await db.update_order_intent(conn, intent_id, status=status, kis_order_no=odno)

            executed_orders.append({
                "symbol": s.symbol,
                "action": "SELL",
                "qty": s.qty,
                "price": s.estimated_price,
                "amount": s.estimated_amount_usd,
                "order_no": odno,
            })
            await asyncio.sleep(0.3)
        except Exception as e:
            logger.error(f"'{s.symbol}' 리밸런싱 매도 실패: {e}")
            if intent_id and not isinstance(e, TradingHalted):
                await db.update_order_intent(conn, intent_id,
                                             status="REJECTED" if isinstance(e, MeritzApiError) else "UNKNOWN")
            failed_orders.append({"symbol": s.symbol, "action": "SELL", "error": str(e)})

    # 2. 매수 주문 집행 (매도 체결 후 보유 달러 가드 적용)
    for b in buys:
        intent_id = None
        try:
            if managed:
                if await risk.is_cooldown_active(b.symbol):
                    raise ValueError("최근 주문 또는 손절 대기")
                pos = next(p for p in plan.positions if p.symbol == b.symbol)
                room = await allocation.buy_room(conn, b.symbol, b.estimated_price, pos.avg_price,
                                                 pos.qty, plan.total_equity_usd, expected[b.symbol])
                if b.qty > room or b.qty*b.estimated_price > remaining+1e-6:
                    raise ValueError("매수 한도 또는 원화환전 방지")
                remaining -= b.qty*b.estimated_price
            buy_block = await db.check_buy_blocked_by_override_policy(conn, b.symbol, market="overseas")
            if buy_block:
                failed_orders.append({"symbol": b.symbol, "action": "BUY", "error": buy_block})
                continue
            avail_usd = None
            if client is not None and not is_shadow:
                # 실시간 달러 예수금 재확인 (원화 자동환전 방지)
                chk = await get_buyable_cash(client, b.exchange, b.symbol, b.estimated_price)
                avail_usd = float(chk.get("ovrs_ord_psbl_amt") or 0.0)
                max_q = int(chk.get("max_ord_psbl_qty") or 0)
                if not math.isfinite(avail_usd) or avail_usd < 0:
                    raise ValueError("주문 가능 USD 확인 필요")
                actual_qty = min(b.qty, max_q)
                if actual_qty <= 0:
                    failed_orders.append({"symbol": b.symbol, "action": "BUY", "error": "가용 달러 부족"})
                    continue

                if actual_qty < b.qty:
                    failed_orders.append({"symbol": b.symbol, "action": "BUY", "error": "일부 수량만 가능"})
                try:
                    intent_id = await db.create_order_intent(
                        conn,
                        cycle_id=cycle_id,
                        symbol=b.symbol,
                        expected_target=expected.get(b.symbol),
                        side="buy",
                        qty=float(actual_qty),
                        order_type="limit",
                        price=b.estimated_price,
                        reason=f"US Rebalance ({plan.trigger_type}): {b.reason}",
                        market="overseas",
                        arrival_price=b.estimated_price,
                        execution_style="US_REBALANCE_LIMIT",
                        exchange_code=b.exchange,
                        decision_quote_ts=plan.created_at,
                    )
                except Exception as ie:
                    logger.warning(f"'{b.symbol}' 리밸런싱 매수 intent 생성 실패: {ie}")
                    failed_orders.append({"symbol": b.symbol, "action": "BUY", "error": f"order_intent_failed: {ie}"})
                    continue

                res = await guarded_send(
                    conn, intent_id, order,
                    client=client,
                    ovrs_excg_cd=b.exchange,
                    symbol=b.symbol,
                    side="buy",
                    qty=actual_qty,
                    price=b.estimated_price,
                    shadow=False,
                    available_usd=avail_usd,
                )
                odno = res.get("ODNO") or res.get("odno")
                if not odno:
                    raise ValueError("주문번호 누락 — 접수 확인 필요")
                await db.record_execution_telemetry(
                    conn, intent_id, ack_price=b.estimated_price, ack_ts=time.time(),
                    exchange_code=b.exchange, commit=False,
                )
            else:
                actual_qty = b.qty
                odno = f"SIM_BUY_{int(time.time())}"
                try:
                    intent_id = await db.create_order_intent(
                        conn,
                        cycle_id=cycle_id,
                        symbol=b.symbol,
                        expected_target=expected.get(b.symbol),
                        side="buy",
                        qty=float(actual_qty),
                        order_type="limit",
                        price=b.estimated_price,
                        reason=f"US Rebalance ({plan.trigger_type}): {b.reason}",
                        market="overseas",
                        arrival_price=b.estimated_price,
                        execution_style="US_REBALANCE_LIMIT",
                        exchange_code=b.exchange,
                        decision_quote_ts=plan.created_at,
                    )
                except Exception as ie:
                    failed_orders.append({"symbol": b.symbol, "action": "BUY", "error": str(ie)})
                    continue

            if intent_id:
                if is_shadow:
                    await db.record_rest_fill(conn, intent_id, float(actual_qty), b.estimated_price)
                status = "FILLED" if is_shadow else "SUBMITTED"
                await db.update_order_intent(conn, intent_id, status=status, kis_order_no=odno)

            executed_orders.append({
                "symbol": b.symbol,
                "action": "BUY",
                "qty": actual_qty,
                "price": b.estimated_price,
                "amount": round(actual_qty * b.estimated_price, 2),
                "order_no": odno,
            })
            await asyncio.sleep(0.3)
        except Exception as e:
            logger.error(f"'{b.symbol}' 리밸런싱 매수 실패: {e}")
            if intent_id and not isinstance(e, TradingHalted):
                await db.update_order_intent(conn, intent_id,
                                             status="REJECTED" if isinstance(e, MeritzApiError) else "UNKNOWN")
            failed_orders.append({"symbol": b.symbol, "action": "BUY", "error": str(e)})

    if executed_orders and not is_shadow:
        await db.set_state(conn, "us_last_rebalance_submitted_at", str(time.time()))

    # 실제 리밸런싱 주문이 집행되었을 때(가상 Shadow 제외) 텔레그램 리밸런싱 이벤트 알림 발송
    if executed_orders and not is_shadow:
        try:
            from core.us_market.notifier import notify_rebalance_event
            await notify_rebalance_event(
                title=f"미국장 리밸런싱 접수 {len(executed_orders)}건 · 실패/미확인 {len(failed_orders)}건 · 체결 확인 중 ({plan.trigger_type})",
                summary=plan.rationale,
                executed_orders=executed_orders,
            )
        except Exception as tg_err:
            logger.warning(f"미국장 리밸런싱 텔레그램 알림 발송 중 예외: {tg_err}")

    return {
        "status": ("FAILED" if not executed_orders else "PARTIAL" if failed_orders else
                   "SUCCESS" if is_shadow else "SUBMITTED"),
        "submitted_count": 0 if is_shadow else len(executed_orders),
        "trigger_type": plan.trigger_type,
        "executed_count": len(executed_orders) if is_shadow else 0,
        "failed_count": len(failed_orders),
        "executed_orders": executed_orders,
        "failed_orders": failed_orders,
    }


async def propose_us_sortino_optimal_weights(
    conn,
    client: Optional[Any] = None,
    top_k: int = 3,
    apply_immediately: bool = False,
) -> Dict[str, Any]:
    """미국장 3-Sleeve (User Core 65% + NAV-Guarded Income Top-2 30% + SGOV Shield 5%~35%)
    또는 Dual-Sortino 알고리즘으로 현재 계좌 포트폴리오의 실시간 최적 목표 비중을 진단하고, 선택적으로 즉시 적용한다.

    - 일봉은 배당 수정종가(adj_close) + 실제 종가(close)가 모두 포함된 `get_us_daily_bars(..., period="6mo")`를
      최우선으로 사용하여 토탈리턴 스코어링 및 NAV 안정성 검증의 실전 정합성을 보장한다.
    - `apply_immediately=True` 적용 시 `preserve_universe=True, update_core_anchor=False`로 저장하여
      Risk-Off나 로테이션으로 일시 0%가 된 인컴 ETF가 유니버스에서 영구 삭제되지 않고 향후 자동 복귀할 수 있게 한다.
    """
    if getattr(settings, "DOMESTIC_ONLY", False) or getattr(settings, "BROKER", "kis").lower() != "meritz":
        raise ValueError("국내 전용 계좌에서는 미국장 Dual-Sortino 최적 비중을 산출할 수 없습니다.")

    from datetime import timedelta
    import pandas as pd
    from core.backtest.data import HistoricalDataManager
    from core.us_market.strategy import (
        compute_us_live_optimal_weights,
        get_active_us_three_sleeve_config,
    )
    from core.us_market.client import get_us_daily_bars

    current_weights = await get_us_target_weights(conn)
    cur = await conn.execute("SELECT symbol FROM portfolio_symbols WHERE market = 'overseas' AND enabled = 1")
    enabled_rows = await cur.fetchall()
    universe = set(current_weights) | {r["symbol"].upper() for r in enabled_rows}
    # Core/SGOV discovery owns new entries. Periodic allocation only resizes
    # positive targets, while retaining zero rows needed for wind-down.
    symbols = sorted(current_weights if settings.US_CORE_SGOV_ENABLED else universe)
    if not symbols:
        if settings.US_CORE_SGOV_ENABLED:
            raise ValueError("Core/SGOV 활성 종목 누락")
        symbols = sorted(DEFAULT_US_TARGET_WEIGHTS.keys())
    if settings.US_CORE_SGOV_ENABLED:
        from core.us_market.strategy import validate_core_sgov_symbols
        validate_core_sgov_symbols(symbols)

    today_str = datetime.now(tz=KST).strftime("%Y-%m-%d")
    start_str = (datetime.now(tz=KST) - timedelta(days=120)).strftime("%Y-%m-%d")

    dm = HistoricalDataManager(conn, client)
    data_by_symbol: Dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = None
        # 1) Total Return(adj_close) + Raw Close(NAV)를 동시에 얻기 위해 yfinance 6mo 일봉 최우선 조회
        try:
            df_yf = await get_us_daily_bars(sym, period="6mo")
            if df_yf is not None and not df_yf.empty:
                df = df_yf.copy()
                if "date" not in df.columns:
                    df = df.reset_index().rename(columns={"Date": "date", "Datetime": "date", "index": "date"})
        except Exception:
            pass
        # 2) 실패 시 로컬 DB 캐시/브로커 OHLCV 폴백
        if df is None or df.empty or len(df) < 15:
            exch = SYMBOL_EXCHANGE_MAP.get(sym, "NASD")
            df_db = await dm.get_ohlcv(sym, start_str, today_str, market="overseas", exchange=exch, include_padding=False)
            if df_db is not None and not df_db.empty:
                df = df_db
        if df is not None and not df.empty:
            data_by_symbol[sym] = df

    use_3sleeve = bool(settings.us_allocation_enabled)
    if allocation.enabled():
        allocation.check_weights(current_weights)
        missing = [sym for sym in symbols if sym not in data_by_symbol or len(data_by_symbol[sym]) < 15]
        if missing:
            raise ValueError(f"일봉 누락으로 자동 목표 갱신 보류 {missing}")
    if use_3sleeve:
        ts_cfg = get_active_us_three_sleeve_config()
        core_anchor = await get_us_core_anchor_weights(conn)
        # 활성 인컴 ETF 쿨다운(TR 손절/NAV 붕괴 후 10일) 목록 로드
        now_ts = time.time()
        cooldown_syms = set()
        for sym in symbols:
            cd_str = await db.get_state(conn, f"us_income_cooldown_until:{sym}")
            if cd_str:
                try:
                    if float(cd_str) > now_ts:
                        cooldown_syms.add(sym)
                except ValueError:
                    pass
        # [모드 3-2] 미래전략실 미국장 3-Sleeve 인컴 선제 SGOV 대피 정책 조회
        from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

        wr_policy = await load_active_war_room_policy(profile_type=settings.us_strategy_mode)
        use_wr_us = bool(wr_policy.is_active_mode3 and not wr_policy.is_stale)

        diag = compute_us_live_optimal_weights(
            symbols,
            data_by_symbol,
            top_k=top_k,
            user_core_weights=core_anchor,
            three_sleeve_config=ts_cfg,
            sl_cooldown_symbols=cooldown_syms,
            war_room_income_scale=wr_policy.us_income_budget_scale if use_wr_us else 1.0,
            war_room_force_defensive_income=wr_policy.us_force_defensive_income if use_wr_us else False,
        )
        if ts_cfg.core_sgov:
            diag["full_weights"].update(dict.fromkeys(universe - set(symbols), 0.0))
        # Shadow 모드: 실비중은 기존 3-Sleeve 그대로 두고, 미래전략실 선제 SGOV 대피 시뮬레이션만 원장에 기록
        if not ts_cfg.core_sgov and wr_policy.is_shadow and not wr_policy.is_stale and (
            wr_policy.us_force_defensive_income or wr_policy.us_income_budget_scale < 0.999
        ):
            shadow_diag = compute_us_live_optimal_weights(
                symbols,
                data_by_symbol,
                top_k=top_k,
                user_core_weights=core_anchor,
                three_sleeve_config=ts_cfg,
                sl_cooldown_symbols=cooldown_syms,
                war_room_income_scale=wr_policy.us_income_budget_scale,
                war_room_force_defensive_income=wr_policy.us_force_defensive_income,
            )
            base_sgov = float((diag.get("sleeve_breakdown") or {}).get("sgov_weight", 0.0))
            sh_sgov = float((shadow_diag.get("sleeve_breakdown") or {}).get("sgov_weight", 0.0))
            if abs(sh_sgov - base_sgov) >= 0.04:
                await log_war_room_shadow_event(
                    profile=settings.PROFILE_NAME,
                    integration_mode="shadow",
                    stage="MODE3_US_3SLEEVE",
                    rule_name="US_INCOME_SGOV_EVAC",
                    symbol="SGOV",
                    market="US",
                    baseline_action=f"SGOV {base_sgov:.0%} (인컴 {float((diag.get('sleeve_breakdown') or {}).get('income_weight', 0)):.0%})",
                    war_room_action=f"SGOV {sh_sgov:.0%} (인컴 {float((shadow_diag.get('sleeve_breakdown') or {}).get('income_weight', 0)):.0%})",
                    defcon_level=wr_policy.defcon_level,
                    regime=wr_policy.current_regime,
                    reason=wr_policy.us_evac_reason,
                )
        full_weights_to_apply = diag.get("full_weights") or diag.get("recommended_weights", {})
    else:
        diag = compute_us_live_optimal_weights(symbols, data_by_symbol, top_k=top_k)
        full_weights_to_apply = diag.get("recommended_weights", {})

    applied = False
    if apply_immediately and full_weights_to_apply:
        if settings.US_CORE_SGOV_ENABLED:
            applied_weights = await allocation.apply_targets(
                conn, full_weights_to_apply, current_weights, diag["regime"])
        else:
            applied_weights = await set_us_target_weights(
                conn, full_weights_to_apply, preserve_universe=use_3sleeve,
                update_core_anchor=not use_3sleeve)
        if use_3sleeve and not settings.US_CORE_SGOV_ENABLED:
            await db.set_state(conn, STATE_US_LAST_REGIME, str(diag.get("regime", "")))
            await db.set_state(conn, STATE_US_LAST_3SLEEVE_REBAL, str(time.time()))
        applied = True
        try:
            from core.us_market.notifier import notify_rebalance_event
            await notify_rebalance_event(
                title="미국장 목표 비중 리밸런싱 반영",
                summary=str(diag.get("regime_label") or "포트폴리오 목표 비중 갱신"),
                weights=applied_weights,
            )
        except Exception as tg_err:
            logger.warning(f"미국장 목표 비중 리밸런싱 텔레그램 알림 발송 중 예외: {tg_err}")

    return {
        "status": "ok",
        "applied": applied,
        "symbols_evaluated": symbols,
        "prior_weights": current_weights,
        **diag,
    }

