"""P1-5: 계좌별 현지통화 집중 위험 + 원화 환산 통합 노출·중복 종목·ETF 중복·환율 스트레스 테스트.

단일 종목 급락(예: 미장 WMT 41.7% 비중 × −10% = 계좌 −4.17%),
계좌 간 동일 종목 중복(예: 일반 + ISA 028050), ETF 구성 종목 중복(look-through),
원/달러 환율 변동 충격을 함께 산출한다.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class HoldingExposure:
    symbol: str
    market_value_local: float
    qty: float = 0.0
    is_etf: bool = False
    constituents: Dict[str, float] = field(default_factory=dict)  # {underlying_symbol: weight_in_etf}


@dataclass(frozen=True)
class AccountExposureInput:
    account_name: str
    currency: str  # 'KRW' | 'USD'
    nav_local: float
    fx_to_krw: float = 1.0  # KRW 계좌는 1.0, USD 계좌는 USDKRW 환율
    holdings: List[HoldingExposure] = field(default_factory=list)


def analyze_consolidated_exposure(
    accounts: List[AccountExposureInput],
    *,
    single_name_shocks: Tuple[float, ...] = (-0.10, -0.20),
    fx_shocks: Tuple[float, ...] = (-0.10, -0.05, 0.05, 0.10),
    concentration_warn_pct: float = 0.25,
) -> Dict[str, Any]:
    """계좌별 현지통화 위험과 원화 환산 통합 노출·스트레스 테스트 결과를 산출한다."""
    total_nav_krw = sum(max(0.0, a.nav_local) * max(0.0, a.fx_to_krw) for a in accounts)
    per_account: List[Dict[str, Any]] = []

    # 통합 종목별(직접 + ETF look-through) 원화 노출
    direct_krw_by_symbol: Dict[str, float] = defaultdict(float)
    lookthrough_krw_by_symbol: Dict[str, float] = defaultdict(float)
    symbol_accounts: Dict[str, List[str]] = defaultdict(list)
    etf_overlap_sources: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    usd_exposure_krw = 0.0

    for acc in accounts:
        nav_local = max(0.0, float(acc.nav_local))
        fx = float(acc.fx_to_krw) if acc.currency.upper() != "KRW" else 1.0
        nav_krw = nav_local * fx
        if acc.currency.upper() == "USD":
            usd_exposure_krw += nav_krw

        holdings_report = []
        top_single_stress = []
        for h in acc.holdings:
            mv_local = max(0.0, float(h.market_value_local))
            mv_krw = mv_local * fx
            w_local = (mv_local / nav_local) if nav_local > 0 else 0.0
            direct_krw_by_symbol[h.symbol] += mv_krw
            if acc.account_name not in symbol_accounts[h.symbol]:
                symbol_accounts[h.symbol].append(acc.account_name)

            if h.is_etf and h.constituents:
                for underlying, c_w in h.constituents.items():
                    contrib_krw = mv_krw * float(c_w)
                    lookthrough_krw_by_symbol[underlying] += contrib_krw
                    etf_overlap_sources[underlying].append({
                        "account": acc.account_name,
                        "via_etf": h.symbol,
                        "weight_in_etf": float(c_w),
                        "value_krw": contrib_krw,
                    })
            else:
                lookthrough_krw_by_symbol[h.symbol] += mv_krw

            shocks = {
                f"{int(round(s * 100))}%": {
                    "account_impact_pct": w_local * s,
                    "account_impact_local": mv_local * s,
                    "consolidated_impact_pct": (mv_krw * s / total_nav_krw) if total_nav_krw > 0 else 0.0,
                    "consolidated_impact_krw": mv_krw * s,
                }
                for s in single_name_shocks
            }
            entry = {
                "symbol": h.symbol,
                "qty": h.qty,
                "market_value_local": mv_local,
                "market_value_krw": mv_krw,
                "weight_in_account": w_local,
                "concentration_warning": w_local >= concentration_warn_pct,
                "shocks": shocks,
            }
            holdings_report.append(entry)
            top_single_stress.append(entry)

        holdings_report.sort(key=lambda x: x["weight_in_account"], reverse=True)
        per_account.append({
            "account_name": acc.account_name,
            "currency": acc.currency.upper(),
            "nav_local": nav_local,
            "fx_to_krw": fx,
            "nav_krw": nav_krw,
            "share_of_total_krw": (nav_krw / total_nav_krw) if total_nav_krw > 0 else 0.0,
            "max_single_weight": holdings_report[0]["weight_in_account"] if holdings_report else 0.0,
            "top_holdings": holdings_report,
        })

    # 계좌 간 중복 보유 종목 탐지 (예: 일반 + ISA 028050)
    cross_account_duplicates = [
        {
            "symbol": sym,
            "accounts": sorted(accs),
            "combined_value_krw": direct_krw_by_symbol[sym],
            "combined_weight_krw": (direct_krw_by_symbol[sym] / total_nav_krw) if total_nav_krw > 0 else 0.0,
        }
        for sym, accs in sorted(symbol_accounts.items())
        if len(accs) > 1
    ]

    # ETF Look-through 포함 통합 집중도
    consolidated_symbols = []
    for sym, val_krw in sorted(lookthrough_krw_by_symbol.items(), key=lambda kv: kv[1], reverse=True):
        w_tot = (val_krw / total_nav_krw) if total_nav_krw > 0 else 0.0
        direct_val = direct_krw_by_symbol.get(sym, 0.0)
        etf_sources = etf_overlap_sources.get(sym, [])
        consolidated_symbols.append({
            "symbol": sym,
            "direct_value_krw": direct_val,
            "lookthrough_value_krw": val_krw,
            "lookthrough_weight_krw": w_tot,
            "has_etf_overlap": bool(direct_val > 0 and etf_sources) or len(etf_sources) > 1,
            "etf_sources": etf_sources,
            "shocks": {
                f"{int(round(s * 100))}%": {
                    "consolidated_impact_pct": w_tot * s,
                    "consolidated_impact_krw": val_krw * s,
                }
                for s in single_name_shocks
            },
        })

    # 환율 스트레스 테스트
    usd_share = (usd_exposure_krw / total_nav_krw) if total_nav_krw > 0 else 0.0
    fx_stress = {
        f"{int(round(s * 100)):+}%": {
            "usd_exposure_krw": usd_exposure_krw,
            "consolidated_impact_krw": usd_exposure_krw * s,
            "consolidated_impact_pct": usd_share * s,
        }
        for s in fx_shocks
    }

    return {
        "total_nav_krw": total_nav_krw,
        "usd_exposure_krw": usd_exposure_krw,
        "usd_exposure_weight": usd_share,
        "accounts": per_account,
        "cross_account_duplicates": cross_account_duplicates,
        "consolidated_symbols": consolidated_symbols,
        "fx_stress": fx_stress,
    }
