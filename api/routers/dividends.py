"""배당 이력 및 KIS 권리조회 동기화 API 라우터."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from core import db, kis_domestic
from core.config import settings

logger = logging.getLogger(__name__)
router = APIRouter()


def _engine():
    import api.main as api_main

    return api_main.engine


def _currency():
    return (
        "USD"
        if settings.BROKER.lower() == "meritz"
        or settings.PROFILE_NAME.lower() == "meritz"
        else "KRW"
    )


def _validate_currency(currency):
    if currency != _currency():
        raise HTTPException(status_code=422, detail="계좌 통화와 배당 통화가 다릅니다.")
    return currency


class DividendCreateRequest(BaseModel):
    symbol: str
    market: str = Field(
        default_factory=lambda: "overseas" if _currency() == "USD" else "domestic"
    )
    dividend_type: str = "CASH"
    record_date: Optional[str] = None
    payment_date: str
    qty: Optional[float] = 0.0
    dps: Optional[float] = None
    gross_amount: Optional[float] = 0.0
    tax_amount: Optional[float] = 0.0
    net_amount: Optional[float] = None
    currency: str = Field(default_factory=_currency)
    fx_rate: float = 1.0
    notes: Optional[str] = None
    source: str = "MANUAL"


class DividendUpdateRequest(BaseModel):
    symbol: Optional[str] = None
    market: Optional[str] = None
    dividend_type: Optional[str] = None
    record_date: Optional[str] = None
    payment_date: Optional[str] = None
    qty: Optional[float] = None
    dps: Optional[float] = None
    gross_amount: Optional[float] = None
    tax_amount: Optional[float] = None
    net_amount: Optional[float] = None
    currency: Optional[str] = None
    fx_rate: Optional[float] = None
    notes: Optional[str] = None


@router.post("/dividends")
async def create_dividend(req: DividendCreateRequest):
    _validate_currency(req.currency)
    conn = await db.get_connection()
    try:
        div_id = await db.add_dividend(conn, req.model_dump())
        return {"status": "ok", "id": div_id}
    finally:
        await conn.close()


@router.get("/dividends")
async def get_dividends(
    symbol: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
):
    conn = await db.get_connection()
    try:
        rows = await db.list_dividends(
            conn, symbol=symbol, start_date=start_date, end_date=end_date
        )
        return [r for r in rows if r["currency"] == _currency()]
    finally:
        await conn.close()


@router.get("/dividends/summary")
async def get_dividends_summary():
    conn = await db.get_connection()
    try:
        currency = _currency()
        by_sym = await db.get_dividend_summary_by_symbol(conn, currency)
        monthly = await db.get_monthly_dividends(conn, currency)
        totals = {
            k: sum(v[k] for v in by_sym.values())
            for k in ("total_net", "total_gross", "total_tax", "count")
        }
        if currency == "KRW":
            totals.update({k + "_krw": v for k, v in totals.items() if k != "count"})

        def local(v):
            return {
                **v,
                "net_amount": v["total_net"],
                "net_amount_krw": v["total_net_krw"],
            }

        return {
            "currency": currency,
            "totals": totals,
            "by_symbol": [
                {"symbol": s, **local(v)}
                for s, v in sorted(
                    by_sym.items(), key=lambda item: -item[1]["total_net"]
                )
            ],
            "by_month": [local(v) for v in monthly],
        }
    finally:
        await conn.close()


@router.get("/dividends/{dividend_id}")
async def get_dividend_endpoint(dividend_id: int):
    conn = await db.get_connection()
    try:
        row = await db.get_dividend(conn, dividend_id)
        if not row:
            raise HTTPException(status_code=404, detail="Dividend not found")
        return row
    finally:
        await conn.close()


@router.put("/dividends/{dividend_id}")
async def update_dividend_endpoint(dividend_id: int, req: DividendUpdateRequest):
    conn = await db.get_connection()
    try:
        if req.currency:
            _validate_currency(req.currency)
        data = {k: v for k, v in req.model_dump().items() if v is not None}
        ok = await db.update_dividend(conn, dividend_id, data)
        if not ok:
            raise HTTPException(status_code=404, detail="Dividend not found")
        return {"status": "ok"}
    finally:
        await conn.close()


@router.delete("/dividends/{dividend_id}")
async def delete_dividend_endpoint(dividend_id: int):
    conn = await db.get_connection()
    try:
        ok = await db.delete_dividend(conn, dividend_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Dividend not found")
        return {"status": "ok"}
    finally:
        await conn.close()


@router.post("/dividends/import-csv")
async def import_dividends_csv(request: Request):
    import csv
    import io

    max_bytes = 2 * 1024 * 1024
    body = await request.body()
    if len(body) > max_bytes:
        raise HTTPException(status_code=413, detail="CSV 파일 크기가 2MB 상한을 초과했습니다.")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as e:
        raise HTTPException(status_code=400, detail=f"UTF-8 디코딩 실패: {e}")

    parsed_rows = []
    try:
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            if not row.get("symbol") or not row.get("payment_date"):
                continue
            data = {
                "symbol": row["symbol"].strip(),
                "payment_date": row["payment_date"].strip(),
                "net_amount": float(row.get("net_amount") or 0.0),
                "dividend_type": row.get("dividend_type", "CASH").strip(),
                "notes": row.get("notes", "").strip(),
                "currency": _validate_currency(row.get("currency", _currency()).strip()),
                "market": "overseas" if _currency()=="USD" else "domestic",
                "source": "CSV_IMPORT",
            }
            if row.get("gross_amount"):
                data["gross_amount"] = float(row["gross_amount"])
            if row.get("tax_amount"):
                data["tax_amount"] = float(row["tax_amount"])
            if row.get("qty"):
                data["qty"] = float(row["qty"])
            if row.get("dps"):
                data["dps"] = float(row["dps"])
            parsed_rows.append(data)
    except (ValueError, csv.Error) as e:
        raise HTTPException(status_code=400, detail=f"CSV 파싱 오류: {e}")

    conn = await db.get_connection()
    try:
        inserted = 0
        for data in parsed_rows:
            await db.add_dividend(conn, data)
            inserted += 1
        return {"status": "ok", "inserted_count": inserted}
    finally:
        await conn.close()


class DividendSyncRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    symbol: Optional[str] = None


@router.post("/dividends/sync")
async def sync_dividends_endpoint(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    symbol: Optional[str] = None,
    req: Optional[DividendSyncRequest] = None,
):
    """KIS OpenAPI(CTRGA011R)를 통해 계좌의 기간별 권리(배당/분배금)를 조회하여 DB에 동기화합니다."""
    if _currency() != 'KRW':
        raise HTTPException(status_code=422, detail='KIS 계좌만 동기화할 수 있습니다.')
    s_date = (start_date or (req.start_date if req else None) or "").replace("-", "").strip()
    e_date = (end_date or (req.end_date if req else None) or "").replace("-", "").strip()
    sym = (symbol or (req.symbol if req else None) or "").strip()

    if not s_date:
        s_date = f"{datetime.now().year - 1}0101"
    if not e_date:
        e_date = datetime.now().strftime("%Y%m%d")

    try:
        rows = await kis_domestic.get_period_rights(
            _engine().client,
            start_date=s_date,
            end_date=e_date,
            symbol=sym,
        )
    except kis_domestic.KisApiError as e:
        logger.warning("KIS 권리조회 API 실패: %s", e)
        msg = e.msg1 or str(e)
        if "모의투자" in msg or settings.IS_MOCK:
            detail_msg = f"모의투자 계좌에서는 KIS 계좌 권리조회(CTRGA011R)가 지원되지 않습니다 ({msg}). 실전투자 계좌를 이용하시거나 상단의 'CSV 파일 일괄 등록'을 이용해주세요."
        else:
            detail_msg = f"KIS API 오류: {msg}"
        raise HTTPException(status_code=400, detail=detail_msg)
    except Exception as e:
        logger.error("KIS 권리조회 중 예외 발생: %s", e)
        raise HTTPException(status_code=500, detail=f"KIS 권리조회 실패: {str(e)}")
    parsed_items = []
    for r in rows:
        pdno = (r.get("shtn_pdno") or r.get("pdno") or "").strip()
        if not pdno:
            continue
        if pdno.startswith("00000A"):
            pdno = pdno[6:]
        elif pdno.startswith("A") and len(pdno) == 7 and pdno[1:].isdigit():
            pdno = pdno[1:]

        cash_dfrm_dt = (r.get("cash_dfrm_dt") or "").strip().replace("-", "")
        bass_dt = (r.get("bass_dt") or "").strip().replace("-", "")

        # 지급일 (YYYY-MM-DD)
        if len(cash_dfrm_dt) == 8 and cash_dfrm_dt.isdigit():
            pay_date = f"{cash_dfrm_dt[:4]}-{cash_dfrm_dt[4:6]}-{cash_dfrm_dt[6:]}"
        elif len(bass_dt) == 8 and bass_dt.isdigit():
            pay_date = f"{bass_dt[:4]}-{bass_dt[4:6]}-{bass_dt[6:]}"
        else:
            pay_date = time.strftime("%Y-%m-%d")

        # 기준일 (YYYY-MM-DD)
        rec_date = f"{bass_dt[:4]}-{bass_dt[4:6]}-{bass_dt[6:]}" if len(bass_dt) == 8 and bass_dt.isdigit() else None

        qty = float(r.get("cblc_qty") or r.get("tot_alct_qty") or r.get("last_alct_qty") or 0.0)
        gross_amt = float(r.get("last_alct_amt") or 0.0)
        tax_amt = float(r.get("tax_amt") or 0.0)
        net_amt = gross_amt - tax_amt if gross_amt >= tax_amt else 0.0

        dps = float(r.get("sbsc_unpr") or 0.0)
        if dps <= 0 and qty > 0 and gross_amt > 0:
            dps = round(gross_amt / qty, 2)

        prdt_name = (r.get("prdt_name") or "").strip()
        etf_keywords = ("TIGER", "KODEX", "ACE", "RISE", "SOL", "PLUS", "KOSEF", "KBSTAR", "ETF")
        if any(k in prdt_name.upper() for k in etf_keywords):
            div_type = "ETF_DIST"
        elif gross_amt == 0 and qty > 0 and (r.get("last_alct_qty") or r.get("tot_alct_qty")):
            div_type = "STOCK"
        else:
            div_type = "CASH"

        acno10 = (r.get("acno10") or "").strip()
        rght_type_cd = (r.get("rght_type_cd") or "").strip()
        mgmt_no = f"KIS_{acno10}_{pdno}_{pay_date}_{bass_dt}_{rght_type_cd}_{int(gross_amt)}"

        parsed_items.append({
            "symbol": pdno,
            "market": "domestic",
            "dividend_type": div_type,
            "record_date": rec_date,
            "payment_date": pay_date,
            "qty": qty,
            "dps": dps if dps > 0 else None,
            "gross_amount": gross_amt,
            "tax_amount": tax_amt,
            "net_amount": net_amt,
            "currency": "KRW",
            "fx_rate": 1.0,
            "net_amount_krw": net_amt,
            "source": "AUTO_KIS",
            "kis_mgmt_no": mgmt_no,
            "notes": f"{prdt_name} (KIS 계좌 권리조회)" if prdt_name else "KIS 계좌 권리조회",
        })

    conn = await db.get_connection()
    try:
        inserted, skipped = await db.upsert_kis_dividends(conn, parsed_items)
        return {
            "status": "ok",
            "total_fetched": len(rows),
            "inserted_count": inserted,
            "skipped_count": skipped,
        }
    finally:
        await conn.close()

