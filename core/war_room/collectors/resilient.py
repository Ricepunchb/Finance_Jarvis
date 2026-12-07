# core/war_room/collectors/resilient.py
"""미래전략실 외부 전문 API용 재시도(Retry) & 우선순위 폴백 체인(Chain-of-Responsibility) 프레임워크.

소프트웨어 공학 설계 원칙:
1. Transient(일시적 타임아웃·429·5xx) 오류는 지수 백오프(Exponential Backoff + Jitter)로 자동 재시도한다.
2. Permanent(인증 실패 401/403, 키 미설정, 잘못된 요청 400) 오류는 즉시 실패(Fast-Fail)해
   불필요한 대기 없이 다음 우선순위 프로바이더로 폴백한다.
3. 모든 도메인 수집 결과에 `data_lineage`(실제 채택된 1순위 공식 출처 vs 폴백 여부·오류 이력)를 기록해
   대시보드와 브리핑에서 데이터 출처 투명성을 보장한다.
"""
from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiohttp

logger = logging.getLogger(__name__)


class TransientAPIError(RuntimeError):
    """재시도 가치가 있는 일시적 네트워크·서버·속도제한 오류."""


class PermanentAPIError(RuntimeError):
    """재시도해도 해결되지 않는 인증 실패·파라미터 오류·키 미설정."""


async def fetch_with_retry(
    session: aiohttp.ClientSession,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout_sec: float = 12.0,
    max_attempts: int = 3,
    base_delay_sec: float = 0.5,
    expect_json: bool = False,
    validator: Optional[Callable[[Any], None]] = None,
    label: str = "api",
) -> Any:
    """일시적 오류 시 지수 백오프로 재시도하고 영구 오류 시 즉시 예외를 전파하는 공통 HTTP 클라이언트."""
    last_exc: Exception = TransientAPIError(f"{label}: unknown failure")

    for attempt in range(1, max_attempts + 1):
        try:
            async with session.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                status = resp.status
                if status in (401, 403):
                    raise PermanentAPIError(f"{label}: HTTP {status} 인증/권한 오류")
                if status == 400 or status == 404:
                    raise PermanentAPIError(f"{label}: HTTP {status} 요청 오류")
                if status == 429 or status >= 500:
                    raise TransientAPIError(f"{label}: HTTP {status} 일시 장애")
                if status != 200:
                    raise TransientAPIError(f"{label}: 예상치 못한 HTTP {status}")

                payload = (
                    await resp.json(content_type=None)
                    if expect_json
                    else await resp.text(errors="ignore")
                )
                if validator is not None:
                    validator(payload)
                return payload
        except PermanentAPIError:
            raise
        except (asyncio.TimeoutError, aiohttp.ClientError, TransientAPIError) as exc:
            last_exc = exc
            if attempt < max_attempts:
                delay = base_delay_sec * (2 ** (attempt - 1)) + random.uniform(0.0, 0.25)
                logger.debug(f"[war_room][retry] {label} 시도 {attempt}/{max_attempts} 실패({exc}) -> {delay:.2f}s 후 재시도")
                await asyncio.sleep(delay)
        except Exception as exc:
            last_exc = exc
            if attempt < max_attempts:
                delay = base_delay_sec * (2 ** (attempt - 1))
                await asyncio.sleep(delay)

    raise TransientAPIError(f"{label}: {max_attempts}회 재시도 후 실패 ({last_exc})") from last_exc


@dataclass
class ProviderSpec:
    """우선순위 폴백 체인의 단일 데이터 제공자 명세."""

    name: str
    source_code: str
    is_fallback: bool
    fetcher: Callable[[], Awaitable[List[Any]]]


@dataclass
class FallbackChainResult:
    """도메인별 폴백 체인 실행 결과 및 출처 계보(Data Lineage)."""

    domain: str
    items: List[Any] = field(default_factory=list)
    active_provider: str = "none"
    active_source_code: str = "none"
    used_fallback: bool = False
    errors: List[str] = field(default_factory=list)

    def to_lineage_dict(self) -> Dict[str, Any]:
        return {
            "domain": self.domain,
            "active_provider": self.active_provider,
            "active_source_code": self.active_source_code,
            "used_fallback": self.used_fallback,
            "count": len(self.items),
            "errors": self.errors,
        }


async def execute_fallback_chain(
    domain: str,
    providers: List[ProviderSpec],
) -> FallbackChainResult:
    """등록된 프로바이더를 우선순위대로 실행하고, 성공(비어 있지 않은 결과) 시 즉시 반환한다.

    상위 공식 API가 오류·재시도 소진·키 미설정으로 실패하면 자동으로 다음 하위 프로바이더
    (최후에는 yfinance 프록시)로 안전하게 폴백한다.
    """
    errors: List[str] = []
    for spec in providers:
        try:
            items = await spec.fetcher()
            if items:
                return FallbackChainResult(
                    domain=domain,
                    items=items,
                    active_provider=spec.name,
                    active_source_code=spec.source_code,
                    used_fallback=spec.is_fallback,
                    errors=errors,
                )
            errors.append(f"{spec.name}: 빈 응답")
        except PermanentAPIError as exc:
            logger.info(f"[war_room][chain:{domain}] {spec.name} 스킵(영구/미설정): {exc}")
            errors.append(f"{spec.name}: {exc}")
        except Exception as exc:
            logger.warning(f"[war_room][chain:{domain}] {spec.name} 실패 -> 하위 폴백 시도: {exc}")
            errors.append(f"{spec.name}: {exc}")

    return FallbackChainResult(
        domain=domain,
        items=[],
        active_provider="unavailable",
        active_source_code="none",
        used_fallback=True,
        errors=errors,
    )


def resolve_preferred_metric(
    m_map: Dict[str, Dict[str, Any]],
    candidates: Tuple[Tuple[str, str], ...],
    *,
    max_stale_sec: float = 7 * 86400,
    now_ts: Optional[float] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """단일 경제 개념에 대해 전문 API 우선순위로 지표를 선택한다 (이중 가중 및 오래된 캐시 오염 방지).

    1순위 공식 API가 장애로 `max_stale_sec`(기본 7일) 이상 갱신되지 못하고 2순위/폴백만
    신선하게 갱신된 경우, 오래된 1순위 대신 신선한 하위 폴백을 자동 채택한다.
    """
    import math
    import time as _time

    ts_now = now_ts if now_ts is not None else _time.time()
    stale_fallback: Optional[Tuple[Dict[str, Any], str]] = None

    for series_id, label in candidates:
        item = m_map.get(series_id)
        if item is None or item.get("value") is None:
            continue
        try:
            v = float(item["value"])
            if not math.isfinite(v):
                continue
        except (TypeError, ValueError):
            continue

        upd = item.get("updated_at")
        if upd is not None:
            try:
                age = ts_now - float(upd)
                if age > max_stale_sec:
                    if stale_fallback is None:
                        stale_fallback = (item, f"{label} [지연 캐시]")
                    continue
            except (TypeError, ValueError):
                pass
        return item, label

    if stale_fallback is not None:
        return stale_fallback
    return None, "미수집"
