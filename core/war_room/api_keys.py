# core/war_room/api_keys.py
"""미래전략실 외부 공식 API 키 해석기 및 연동 상태 리포터.

프로필별 `.env.{profile}`에 키가 비어 있어도 루트 `.env`에 한 번만 붙여넣으면
모든 프로필(isa, real, mock, meritz)과 intel-master가 공통으로 읽을 수 있게 한다.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional

from core.config import settings

# API 키별 메타데이터 (대시보드 상태 안내 및 발급 링크용)
WAR_ROOM_API_SPECS: List[Dict[str, str]] = [
    {
        "env_key": "BOK_ECOS_API_KEY",
        "name": "한국은행 ECOS OpenAPI",
        "priority": "1순위 추천",
        "coverage": "한국 기준금리, 국내 CPI·근원물가, 고용률, 경기선행·동행지수",
        "signup_url": "https://ecos.bok.or.kr/api/",
        "fallback": "미설정 시 yfinance(^KS11, KRW=X) + KIS 수급으로 대체",
    },
    {
        "env_key": "CUSTOMS_API_KEY",
        "name": "관세청 수출 주요국가별 10일 단위 잠정치 통계 (cntyMmUtPrviExpAcrs)",
        "priority": "2순위 추천",
        "coverage": "10일·20일·말일 전체 및 대미·대중·대만(AI 반도체) 초선행 수출 잠정치 YoY",
        "signup_url": "https://www.data.go.kr/",
        "fallback": "장애/미설정 시 2순위 한은 ECOS 월간 수출 → 최후 yfinance(^SOX·구리)로 자동 폴백",
    },
    {
        "env_key": "DART_API_KEY",
        "name": "금융감독원 Open DART API",
        "priority": "3순위 추천",
        "coverage": "국내 기업 공식 잠정실적·분기보고서·횡령/배임/소송 주요사항 공시",
        "signup_url": "https://opendart.fss.or.kr/",
        "fallback": "미설정 시 네이버 금융 리포트·컨센서스 + 미국 빅테크 어닝 브레드스로 대체",
    },
    {
        "env_key": "FINNHUB_API_KEY",
        "name": "Finnhub Economic Calendar API",
        "priority": "선택 사항",
        "coverage": "거시 발표 일정·이전치·예상치·실제치 (Finnhub Economic Calendar 유료 권한 필요)",
        "signup_url": "https://finnhub.io/",
        "fallback": "미설정 시 연간 공식 FOMC/금통위/CPI/고용 일정 + FRED 실제치로 동작",
    },
    {
        "env_key": "FRED_API_KEY",
        "name": "미국 연준 FRED Official API",
        "priority": "선택 사항",
        "coverage": "미국 CPI·PCE·고용·유동성·스프레드 공식 JSON 및 발표일 메타데이터",
        "signup_url": "https://fred.stlouisfed.org/docs/api/api_key.html",
        "fallback": "미설정 시 FRED 무인증 공개 CSV(fredgraph.csv)로 이미 자동 수집 중",
    },
]


def _read_key_from_env_files(env_key: str) -> Optional[str]:
    """공용 `.env.war_room` -> 루트 `.env` -> 프로필 `.env.*` 순으로 키를 보조 탐색한다 (pytest 중에는 차단)."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    root = Path(__file__).resolve().parent.parent.parent
    candidates = [root / ".env.war_room", root / ".env"] + sorted(root.glob(".env.*"))
    seen: set[Path] = set()
    for path in candidates:
        if path in seen or path.name.endswith(".template") or path.name.endswith(".bak") or not path.is_file():
            continue
        seen.add(path)
        try:
            for raw_line in path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith(f"{env_key}="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val and val.lower() not in ("str", "your_api_key", "changeme"):
                        return val
        except Exception:
            continue
    return None


def resolve_war_room_api_key(env_key: str) -> str:
    """settings -> OS 환경변수 -> 루트 `.env` 순서로 유효한 API 키를 반환한다."""
    val = str(getattr(settings, env_key, "") or "").strip()
    if val and val.lower() not in ("str", "your_api_key", "changeme"):
        return val
    env_val = str(os.getenv(env_key, "") or "").strip()
    if env_val and env_val.lower() not in ("str", "your_api_key", "changeme"):
        return env_val
    file_val = _read_key_from_env_files(env_key)
    return file_val or ""


def get_api_integration_status() -> List[Dict[str, str | bool]]:
    """대시보드 및 상태 리포트용 외부 API 활성화 현황 목록을 반환한다."""
    rows: List[Dict[str, str | bool]] = []
    for spec in WAR_ROOM_API_SPECS:
        key = resolve_war_room_api_key(spec["env_key"])
        rows.append(
            {
                **spec,
                "configured": bool(key),
                "status_label": "연동 활성" if key else "미설정 (대체 수집 동작 중)",
            }
        )
    return rows
