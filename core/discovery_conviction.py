# core/discovery_conviction.py
"""종목 발굴 다일 숙성도(Persistence / Conviction) 순수 도메인 모듈.

설계 원칙 (Clean Architecture & SRP):
- I/O 없음, DB/네트워크/전역 시계(`time.time()`) 의존성 없음.
- 불변 Value Object(`ScoreObservation`, `ConvictionConfig`, `ConvictionSummary`)만 사용한다.
- 하루 4회 Agile 수집 결과를 거래일 단위로 숙성시켜 1일 반짝 하입 노이즈를 감쇠하고,
  여러 거래일에 걸쳐 지속적으로 확인된 주도주에 정상 자격(`is_matured=True`)을 부여한다.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional


@dataclass(frozen=True)
class ScoreObservation:
    scored_date: str
    score: float
    angle: str = ""


@dataclass(frozen=True)
class ConvictionConfig:
    window_days: int = 5            # 최근 관측 거래일 윈도우
    half_life_days: float = 2.5     # 시간 감쇠 반감기 (최신일 가중)
    min_appearance_days: int = 2    # 숙성 판정 최소 유효 등장 거래일
    min_valid_score: float = 0.35   # 유효 등장 인정 최소 점수
    unmatured_floor: float = 0.65   # 미숙성 시 기본 보존 비율


@dataclass(frozen=True)
class ConvictionSummary:
    symbol: str
    latest_score: float
    persistence_score: float
    appearance_days: int
    window_observed_days: int
    streak_days: int
    score_trend: float
    is_matured: bool
    cold_start: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "latest_score": round(self.latest_score, 4),
            "persistence_score": round(self.persistence_score, 4),
            "appearance_days": self.appearance_days,
            "window_observed_days": self.window_observed_days,
            "streak_days": self.streak_days,
            "score_trend": round(self.score_trend, 4),
            "is_matured": self.is_matured,
            "cold_start": self.cold_start,
        }


def compute_conviction_map(
    history_rows: Iterable[Dict[str, Any]],
    *,
    config: Optional[ConvictionConfig] = None,
) -> Dict[str, ConvictionSummary]:
    """거래일 정규화 발굴 점수 이력으로부터 종목별 숙성도 요약을 순수 계산한다."""
    cfg = config if config is not None else ConvictionConfig()
    rows = list(history_rows)
    if not rows:
        return {}

    unique_dates = sorted(
        {str(r["scored_date"]) for r in rows if r.get("scored_date")},
        reverse=True,
    )
    if not unique_dates:
        return {}

    window_dates = unique_dates[: max(1, int(cfg.window_days))]
    window_set = set(window_dates)
    observed_days = len(window_dates)
    cold_start = observed_days < max(1, int(cfg.min_appearance_days))

    by_symbol: Dict[str, Dict[str, float]] = {}
    for r in rows:
        sym = str(r.get("symbol") or "").strip().upper()
        dt_str = str(r.get("scored_date") or "")
        if not sym or dt_str not in window_set:
            continue
        try:
            score_val = max(0.0, min(1.0, float(r.get("score") or 0.0)))
        except (TypeError, ValueError):
            continue
        by_symbol.setdefault(sym, {})[dt_str] = score_val

    half_life = max(float(cfg.half_life_days), 0.1)
    min_days = max(1, int(cfg.min_appearance_days))
    floor = max(0.0, min(1.0, float(cfg.unmatured_floor)))

    result: Dict[str, ConvictionSummary] = {}
    for sym, date_scores in by_symbol.items():
        present_scores = [date_scores[d] for d in window_dates if d in date_scores]
        if not present_scores:
            continue

        latest_score = date_scores[window_dates[0]] if window_dates[0] in date_scores else present_scores[0]
        appearance_days = sum(1 for d in window_dates if date_scores.get(d, 0.0) >= cfg.min_valid_score)

        streak_days = 0
        for d in window_dates:
            if date_scores.get(d, 0.0) >= cfg.min_valid_score:
                streak_days += 1
            else:
                break

        score_trend = round(present_scores[0] - present_scores[1], 4) if len(present_scores) >= 2 else 0.0

        weighted_sum = 0.0
        weight_total = 0.0
        for idx, d in enumerate(window_dates):
            if d in date_scores:
                w = 0.5 ** (idx / half_life)
                weighted_sum += w * date_scores[d]
                weight_total += w
        ewma_observed = (weighted_sum / weight_total) if weight_total > 0 else latest_score

        if cold_start:
            is_matured = True
            persistence_score = round(latest_score, 4)
        else:
            is_matured = appearance_days >= min_days
            coverage = min(1.0, appearance_days / min_days)
            mult = floor + (1.0 - floor) * coverage
            persistence_score = round(ewma_observed * mult, 4)

        result[sym] = ConvictionSummary(
            symbol=sym,
            latest_score=round(latest_score, 4),
            persistence_score=persistence_score,
            appearance_days=appearance_days,
            window_observed_days=observed_days,
            streak_days=streak_days,
            score_trend=score_trend,
            is_matured=is_matured,
            cold_start=cold_start,
        )

    return result


def apply_conviction_to_entries(
    entries: List[Dict[str, Any]],
    conviction_map: Dict[str, ConvictionSummary],
    *,
    config: Optional[ConvictionConfig] = None,
) -> List[Dict[str, Any]]:
    """발굴 후보 목록에 숙성도 정보를 비파괴(shallow copy)로 주입하고 `score`를 숙성 점수로 교체한다.

    - `conviction_map`이 비어 있으면(초기 이력 적재 전 완전 콜드스타트) 기존 점수를 그대로 유지하고
      `is_matured=True`로 안전 폴백한다.
    - 이력이 충분히 쌓인 상태에서 처음 등장한 신규 종목은 1일차 미숙성(`is_matured=False`)으로
      표시하고 기본 보존 계수로 감쇠한다.
    """
    cfg = config if config is not None else ConvictionConfig()
    min_days = max(1, int(cfg.min_appearance_days))
    floor = max(0.0, min(1.0, float(cfg.unmatured_floor)))
    is_cold_global = (not conviction_map) or next(iter(conviction_map.values())).cold_start
    observed_days_global = next(iter(conviction_map.values())).window_observed_days if conviction_map else 0

    enriched: List[Dict[str, Any]] = []
    for raw_entry in entries:
        entry = dict(raw_entry)
        sym = str(entry.get("symbol") or "").strip().upper()
        raw_score = float(entry.get("raw_score") if entry.get("raw_score") is not None else (entry.get("score") or 0.0))
        entry["raw_score"] = round(raw_score, 4)

        summary = conviction_map.get(sym)
        if summary is not None:
            entry["conviction"] = summary.to_dict()
            entry["persistence_score"] = summary.persistence_score
            entry["appearance_days"] = summary.appearance_days
            entry["window_observed_days"] = summary.window_observed_days
            entry["streak_days"] = summary.streak_days
            entry["is_matured"] = summary.is_matured
            entry["score"] = summary.persistence_score
        elif not conviction_map:
            entry["persistence_score"] = round(raw_score, 4)
            entry["appearance_days"] = 1
            entry["window_observed_days"] = 0
            entry["streak_days"] = 1
            entry["is_matured"] = True
        else:
            is_mat = is_cold_global
            if is_mat:
                p_score = round(raw_score, 4)
            else:
                mult = floor + (1.0 - floor) * min(1.0, 1.0 / min_days)
                p_score = round(raw_score * mult, 4)
            entry["persistence_score"] = p_score
            entry["appearance_days"] = 1
            entry["window_observed_days"] = observed_days_global
            entry["streak_days"] = 1
            entry["is_matured"] = is_mat
            entry["score"] = p_score

        enriched.append(entry)

    return enriched
