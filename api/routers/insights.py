"""AI 인사이트 및 LLM 사용량 API 라우터."""
from __future__ import annotations

import json
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException

from core import db

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/insights/batches")
async def get_insight_batches(limit: int = 30):
    """최근 생성된 인사이트 묶음 목록을 반환한다."""
    conn = await db.get_connection()
    try:
        batches = await db.list_insight_batches(conn, limit=limit)
        res = []
        for b in batches:
            b_dict = dict(b)
            if b_dict.get("counts_json"):
                try:
                    b_dict["counts"] = json.loads(b_dict["counts_json"])
                except Exception:
                    b_dict["counts"] = {}
            else:
                b_dict["counts"] = {}
            res.append(b_dict)
        return res
    finally:
        await conn.close()


@router.get("/insights/batches/{batch_id}")
async def get_insight_batch_detail(batch_id: int, kind: Optional[str] = None):
    """특정 인사이트 묶음의 메타데이터와 하위 항목(리포트/헤드라인/뉴스/후보)을 반환한다."""
    conn = await db.get_connection()
    try:
        batch = await db.get_insight_batch(conn, batch_id)
        if not batch:
            raise HTTPException(status_code=404, detail="Batch not found")
        b_dict = dict(batch)
        if b_dict.get("counts_json"):
            try:
                b_dict["counts"] = json.loads(b_dict["counts_json"])
            except Exception:
                b_dict["counts"] = {}
        else:
            b_dict["counts"] = {}

        if b_dict.get("digest_json"):
            try:
                b_dict["digest"] = json.loads(b_dict["digest_json"])
            except Exception:
                b_dict["digest"] = None
        else:
            b_dict["digest"] = None

        raw_items = await db.list_insight_items(conn, batch_id, kind=kind)
        grouped_items: dict[str, list] = {
            "broker_report": [],
            "market_headline": [],
            "holding_news": [],
            "candidate": [],
        }
        for it in raw_items:
            it_dict = dict(it)
            if it_dict.get("payload_json"):
                try:
                    it_dict["payload"] = json.loads(it_dict["payload_json"])
                except Exception:
                    it_dict["payload"] = {}
            else:
                it_dict["payload"] = {}
            k = it_dict.get("kind")
            if k in grouped_items:
                grouped_items[k].append(it_dict)
            else:
                grouped_items.setdefault(k, []).append(it_dict)

        b_dict["items"] = grouped_items
        return b_dict
    finally:
        await conn.close()


@router.get("/insights/symbols/{symbol}")
async def get_symbol_insights(symbol: str, limit: int = 50):
    """특정 종목에 대한 시계열 인사이트(리포트, 뉴스, 후보 변동) 항목을 반환한다."""
    conn = await db.get_connection()
    try:
        items = await db.list_symbol_insights(conn, symbol, limit=limit)
        res = []
        for it in items:
            it_dict = dict(it)
            if it_dict.get("payload_json"):
                try:
                    it_dict["payload"] = json.loads(it_dict["payload_json"])
                except Exception:
                    it_dict["payload"] = {}
            else:
                it_dict["payload"] = {}
            res.append(it_dict)
        return res
    finally:
        await conn.close()


@router.get("/llm/usage/daily")
async def get_llm_usage_daily(days: int = 7):
    """최근 N일간 일일/주간 LLM 토큰 사용량·추정 비용·예산 서킷브레이커 상태를 반환한다."""
    from core.intel.usage_tracker import UsageTracker

    tracker = UsageTracker()
    return await tracker.get_daily_summary(days=max(1, min(90, days)))


@router.post("/insights/batches/{batch_id}/digest")
async def regenerate_batch_digest(batch_id: int):
    """특정 인사이트 묶음의 종합 AI 다이제스트를 Gemini로 재생성한다."""
    conn = await db.get_connection()
    try:
        from core.insights import generate_batch_digest
        from core.llm.factory import get_llm_provider

        llm = get_llm_provider()
        digest = await generate_batch_digest(conn, batch_id, llm)
        if digest:
            return {"status": "ok", "digest": digest}
        else:
            return {"status": "error", "message": "Failed to generate digest"}
    finally:
        await conn.close()


# --- Dividends Endpoints ---


