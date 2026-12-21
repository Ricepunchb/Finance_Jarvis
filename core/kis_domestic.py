# core/kis_domestic.py
"""국내주식(KOSPI/KOSDAQ) KIS API를 감싸는 typed 함수들.

모든 함수는 AsyncKISClient 인스턴스를 받아 dict를 그대로 반환한다 (raw KIS 응답의
output/output1/output2를 꺼내는 정도만 처리). 실패 판단(rt_cd)은 호출자가 명시적으로
KisApiError 를 통해 확인할 수 있게 한다 — 조용히 삼키는 에러 처리는 자동매매에서
가장 위험한 패턴이기 때문.
"""
from typing import Any, Dict, List, Literal, Optional, Tuple

from core import tr_ids
from core.config import settings
from core.kis_client import AsyncKISClient
from core.kis_common import KisApiError, ensure_ok as _ensure_ok

Side = Literal["buy", "sell"]

VALID_ORDER_EXCHANGES = frozenset({"KRX", "NXT", "SOR"})
VALID_QUERY_EXCHANGES = frozenset({"ALL", "KRX", "NXT", "SOR"})
_EXCHANGE_ROW_KEYS = (
    "excg_id_dvsn_cd",
    "EXCG_ID_DVSN_CD",
    "ord_excg_id_dvsn_cd",
    "ORD_EXCG_ID_DVSN_CD",
    "excg_dvsn_cd",
    "EXCG_DVSN_CD",
)


class PagedRows(list):
    """list 호환 반환 타입: 연속 조회 페이지 수, 완료 여부, 거래소 범위를 함께 보관한다."""

    def __init__(
        self,
        items: List[Dict[str, Any]],
        *,
        pages: int = 1,
        complete: bool = True,
        exchange_scope: str = "",
    ):
        super().__init__(items)
        self.pages = pages
        self.complete = complete
        self.exchange_scope = exchange_scope


def normalize_exchange_code(value: Optional[str], *, allow_all: bool = False) -> Optional[str]:
    if value is None:
        return None
    code = str(value).strip().upper()
    if not code:
        return None
    allowed = VALID_QUERY_EXCHANGES if allow_all else VALID_ORDER_EXCHANGES
    return code if code in allowed else None


def extract_order_exchange(row: Optional[Dict[str, Any]]) -> Tuple[bool, Optional[str]]:
    """브로커 주문 행에서 거래소 구분을 추출한다.

    반환: (행에 거래소 필드가 명시됐는지 여부, 검증된 거래소 코드 또는 None).
    필드가 명시됐는데 값이 비어있거나 미지원 코드면 (True, None)을 반환해
    호출부가 임의 KRX 폴백을 막고 미확정(UNKNOWN/hold) 처리할 수 있게 한다.
    """
    if not isinstance(row, dict):
        return False, None
    present = False
    for k in _EXCHANGE_ROW_KEYS:
        if k in row:
            present = True
            norm = normalize_exchange_code(row.get(k), allow_all=False)
            if norm:
                return True, norm
    return present, None


__all__ = [
    "KisApiError",
    "PagedRows",
    "Side",
    "VALID_ORDER_EXCHANGES",
    "VALID_QUERY_EXCHANGES",
    "extract_order_exchange",
    "normalize_exchange_code",
]  # kis_overseas.py 등 다른 모듈이 그대로 재사용


async def get_price(client: AsyncKISClient, symbol: str) -> Dict[str, Any]:
    """주식 현재가 시세 조회."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-price",
        tr_id=tr_ids.INQUIRE_PRICE_TR_ID,
        params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
    )
    return _ensure_ok(response).get("output", {})


async def get_asking_price(client: AsyncKISClient, symbol: str) -> Dict[str, Any]:
    """주식 현재가 호가/예상체결 조회 (최우선 매도/매수 호가 askp1/bidp1 산출용)."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
        tr_id=tr_ids.INQUIRE_ASKING_PRICE_TR_ID,
        params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
    )
    return _ensure_ok(response).get("output1", {})


async def get_daily_chart(
    client: AsyncKISClient,
    symbol: str,
    start_date: str,
    end_date: str,
    period: str = "D",
) -> List[Dict[str, Any]]:
    """국내주식 기간별(일/주/월/년) 시세. 지표 계산용 OHLCV를 반환한다."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
        tr_id=tr_ids.INQUIRE_DAILY_ITEMCHARTPRICE_TR_ID,
        params={
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": symbol,
            "FID_INPUT_DATE_1": start_date,
            "FID_INPUT_DATE_2": end_date,
            "FID_PERIOD_DIV_CODE": period,
            "FID_ORG_ADJ_PRC": "1",
        },
    )
    return _ensure_ok(response).get("output2", [])


async def get_vi_status(client: AsyncKISClient, symbol: str) -> List[Dict[str, Any]]:
    """종목별 변동성완화장치(VI) 발동 현황. 비어 있으면 VI 미발동."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-vi-status",
        tr_id=tr_ids.INQUIRE_VI_STATUS_TR_ID,
        params={
            "FID_DIV_CLS_CODE": "0",
            "FID_COND_SCR_DIV_CODE": "20139",
            "FID_MRKT_CLS_CODE": "0",
            "FID_INPUT_ISCD": symbol,
            "FID_RANK_SORT_CLS_CODE": "0",
            "FID_INPUT_DATE_1": "",
            "FID_TRGT_CLS_CODE": "",
            "FID_TRGT_EXLS_CLS_CODE": "",
        },
    )
    return _ensure_ok(response).get("output", [])


async def get_minute_chart_today(
    client: AsyncKISClient, symbol: str, hour_1: str, include_past: str = "Y",
) -> List[Dict[str, Any]]:
    """당일 분봉조회. 당일 데이터만 최대 30건/회, 최신순으로 반환된다.

    hour_1(HHMMSS)을 과거로 옮겨가며 호출하면 더 이전 구간을 페이지네이션할 수 있다.
    """
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
        tr_id=tr_ids.INQUIRE_TIME_ITEMCHARTPRICE_TR_ID,
        params={
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": symbol,
            "FID_INPUT_HOUR_1": hour_1,
            "FID_PW_DATA_INCU_YN": include_past,
            "FID_ETC_CLS_CODE": "",
        },
    )
    return _ensure_ok(response).get("output2", [])


async def get_minute_chart_historical(
    client: AsyncKISClient, symbol: str, date_1: str, hour_1: str = "153000",
) -> List[Dict[str, Any]]:
    """과거 분봉조회(최대 120건/회, 최신순). date_1(YYYYMMDD)일자 기준 hour_1(HHMMSS)
    이전 구간을 반환한다 — 여러 날짜로 반복 호출해 백필한다."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice",
        tr_id=tr_ids.INQUIRE_TIME_DAILYCHARTPRICE_TR_ID,
        params={
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": symbol,
            "FID_INPUT_HOUR_1": hour_1,
            "FID_INPUT_DATE_1": date_1,
            "FID_PW_DATA_INCU_YN": "N",
            "FID_FAKE_TICK_INCU_YN": "",
        },
    )
    return _ensure_ok(response).get("output2", [])


async def get_invest_opinion(
    client: AsyncKISClient, symbol: str, date_from: str, date_to: str,
) -> List[Dict[str, Any]]:
    """증권사별 투자의견(목표주가 포함) 조회. 집계값이 아니라 개별 리포트 리스트."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/invest-opinion",
        tr_id=tr_ids.INVEST_OPINION_TR_ID,
        params={
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_COND_SCR_DIV_CODE": "16633",
            "FID_INPUT_ISCD": symbol,
            "FID_INPUT_DATE_1": date_from,
            "FID_INPUT_DATE_2": date_to,
        },
    )
    return _ensure_ok(response).get("output", [])


async def get_financial_ratio(client: AsyncKISClient, symbol: str, div_cls: str = "0") -> List[Dict[str, Any]]:
    """분기/연간 재무비율(ROE/부채비율/성장률 등) 조회.
    (참고: 한국투자증권 정책에 따라 2026년 11월 1일부로 OpenAPI 재무분석 서비스가 공식 종료되어 빈 목록을 반환할 수 있음)"""
    try:
        response = await client.request(
            method="GET",
            path="/uapi/domestic-stock/v1/finance/financial-ratio",
            tr_id=tr_ids.FINANCE_FINANCIAL_RATIO_TR_ID,
            params={
                "FID_DIV_CLS_CODE": div_cls,
                "fid_cond_mrkt_div_code": "J",
                "fid_input_iscd": symbol,
            },
        )
        return _ensure_ok(response).get("output", [])
    except Exception:
        return []


# 제외 마스크 10자리: 투자위험/경고/주의, 관리종목, 정리매매, 불성실공시, 우선주, 거래정지, ETF, ETN, 신용주문불가, SPAC
# ETF(7번째)는 포함, ETN(8번째)은 제외. 레버리지/인버스 ETF는 이름 기준으로 마스터 파일 단계(is_excluded)에서 걸러진다.
_RANK_EXCLUDE_MASK = "1111110101"


async def get_fluctuation_rank(
    client: AsyncKISClient, period_days: int = 0, min_volume: int = 100_000, min_rise_pct: float = 0.0,
) -> List[Dict[str, Any]]:
    """등락률 상승 순위 (KRX 전체, 최대 30행). 행의 종목코드는 stck_shrn_iscd, 등락률은 prdy_ctrt.
    fid_input_cnt_1은 '조회 건수'가 아니라 누적일수다 (0=당일) - 모의투자에서 확인됨."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/ranking/fluctuation",
        tr_id=tr_ids.RANKING_FLUCTUATION_TR_ID,
        params={
            "fid_cond_mrkt_div_code": "J",
            "fid_cond_scr_div_code": "20170",
            "fid_input_iscd": "0000",
            "fid_rank_sort_cls_code": "0",
            "fid_input_cnt_1": str(period_days),
            "fid_prc_cls_code": "0",
            "fid_input_price_1": "",
            "fid_input_price_2": "",
            "fid_vol_cnt": str(min_volume),
            "fid_trgt_cls_code": "0",
            "fid_trgt_exls_cls_code": _RANK_EXCLUDE_MASK,
            "fid_div_cls_code": "0",
            "fid_rsfl_rate1": str(min_rise_pct),
            "fid_rsfl_rate2": "",
        },
    )
    return _ensure_ok(response).get("output", [])


async def get_volume_rank(client: AsyncKISClient, blng_cls: str = "1") -> List[Dict[str, Any]]:
    """거래량 순위 (KRX 전체, 보통주). blng_cls: 0=평균거래량 1=거래증가율 3=거래금액순.
    행의 종목코드는 mksc_shrn_iscd."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/volume-rank",
        tr_id=tr_ids.RANKING_VOLUME_TR_ID,
        params={
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_COND_SCR_DIV_CODE": "20171",
            "FID_INPUT_ISCD": "0000",
            "FID_DIV_CLS_CODE": "1",
            "FID_BLNG_CLS_CODE": blng_cls,
            "FID_TRGT_CLS_CODE": "111111111",
            "FID_TRGT_EXLS_CLS_CODE": _RANK_EXCLUDE_MASK,
            "FID_INPUT_PRICE_1": "",
            "FID_INPUT_PRICE_2": "",
            "FID_VOL_CNT": "",
            "FID_INPUT_DATE_1": "",
        },
    )
    return _ensure_ok(response).get("output", [])


async def get_news_titles(
    client: AsyncKISClient, date: str = "", hour: str = "", serial_no: str = "",
) -> List[Dict[str, Any]]:
    """시장 전체 시황/공시 뉴스 제목 (종목 미지정). date(YYYYMMDD)/hour(HHMMSS) 이전 40건을
    최신순으로 반환한다. 행: hts_pbnt_titl_cntt(제목), iscd1~iscd5(관련 종목코드, 주로 공시에만
    채워짐), data_dt, data_tm."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/news-title",
        tr_id=tr_ids.NEWS_TITLE_TR_ID,
        params={
            "FID_NEWS_OFER_ENTP_CODE": "",
            "FID_COND_MRKT_CLS_CODE": "",
            "FID_INPUT_ISCD": "",
            "FID_TITL_CNTT": "",
            "FID_INPUT_DATE_1": date,
            "FID_INPUT_HOUR_1": hour,
            "FID_RANK_SORT_CLS_CODE": "",
            "FID_INPUT_SRNO": serial_no,
        },
    )
    return _ensure_ok(response).get("output", [])


async def _trading_pages(client, key, *, strict, **request):
    """Only publish an entire validated set. Do not mutate the original request."""
    result, seen = [], set()
    for page in range(1, 101):
        body = _ensure_ok(await client.request(**request))
        headers = body.get("_resp_headers") or {}
        more = any(k.lower() == "tr_cont" and str(v).strip() in ("M", "F") for k, v in headers.items())
        if not strict:
            return {**body, "_pages": page, "_complete": not more}
        if not isinstance(body.get(key), list):
            raise ValueError("KIS 응답 누락")
        result.extend(body[key])
        if not more:
            return {**body, key: result, "_pages": page, "_complete": True}
        cursor = tuple(body.get(k) or "" for k in ("ctx_area_fk100", "ctx_area_nk100"))
        if cursor in seen or not any(str(x).strip() for x in cursor):
            raise ValueError("KIS 연속 조회 커서 누락 또는 반복")
        seen.add(cursor)
        request["params"] = dict(request["params"], CTX_AREA_FK100=cursor[0], CTX_AREA_NK100=cursor[1])
        request["headers"] = {"tr_cont": "N"}
    raise ValueError("KIS 연속 조회 페이지 한도 초과")


async def get_balance(client: AsyncKISClient, *, strict: bool = False) -> Dict[str, Any]:
    """계좌 잔고조회. {"holdings": [...], "summary": {...}} 형태로 반환한다."""
    body = await _trading_pages(client, "output1", strict=strict,
        method="GET",
        path="/uapi/domestic-stock/v1/trading/inquire-balance",
        tr_id=tr_ids.inquire_balance_tr_id(),
        params={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "AFHR_FLPR_YN": "N",
            "OFL_YN": "",
            "INQR_DVSN": "02",  # 종목별
            "UNPR_DVSN": "01",
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN": "00",  # 전일매매포함
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        },
    )
    if strict:
        seen = set()
        for row in body["output1"]:
            symbol = row.get("pdno")
            if not symbol or symbol in seen or row.get("hldg_qty") in (None, ""):
                raise ValueError("국내 보유내역 누락 또는 중복")
            seen.add(symbol)
        if not body.get("output2"):
            raise ValueError("KIS 잔고 요약 누락")
    return {"holdings": body.get("output1", []), "summary": (body.get("output2") or [{}])[0]}


async def get_buyable_cash(
    client: AsyncKISClient, symbol: str, price: int, order_dvsn: str = "01"
) -> Dict[str, Any]:
    """매수가능금액조회. 주문 직전에 항상 새로 조회해서 사용해야 한다 (캐시 금지)."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/trading/inquire-psbl-order",
        tr_id=tr_ids.inquire_psbl_order_tr_id(),
        params={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "PDNO": symbol,
            "ORD_UNPR": str(price),
            "ORD_DVSN": order_dvsn,
            "CMA_EVLU_AMT_ICLD_YN": "N",
            "OVRS_ICLD_YN": "N",
        },
    )
    return _ensure_ok(response).get("output", {})


async def get_sellable_qty(client: AsyncKISClient, symbol: str) -> Dict[str, Any]:
    """매도가능수량조회. 매도 주문 직전에 항상 새로 조회해서 사용해야 한다 (캐시 금지)."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/trading/inquire-psbl-sell",
        tr_id=tr_ids.INQUIRE_PSBL_SELL_TR_ID,
        params={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "PDNO": symbol,
        },
    )
    return _ensure_ok(response).get("output", {})


async def order_cash(
    client: AsyncKISClient,
    symbol: str,
    side: Side,
    qty: int,
    price: Optional[int] = None,
    *,
    excg_id_dvsn_cd: str = "KRX",
) -> Dict[str, Any]:
    """현금 주식 주문. price=None이면 시장가(01), 지정하면 지정가(00).

    반환값은 KIS output ({"ODNO": ..., "ORD_TMD": ..., ...}) — 호출자는 반드시
    이 ODNO를 order_intents에 즉시 기록해야 한다 (idempotency의 유일한 근거).
    """
    excg = normalize_exchange_code(excg_id_dvsn_cd, allow_all=False)
    if not excg:
        raise ValueError(f"유효하지 않은 국내 주문 거래소 코드: {excg_id_dvsn_cd!r}")
    order_dvsn = "01" if price is None else "00"
    tr_id = tr_ids.order_cash_buy_tr_id() if side == "buy" else tr_ids.order_cash_sell_tr_id()
    response = await client.request(
        method="POST",
        path="/uapi/domestic-stock/v1/trading/order-cash",
        tr_id=tr_id,
        data={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "PDNO": symbol,
            "ORD_DVSN": order_dvsn,
            "ORD_QTY": str(qty),
            "ORD_UNPR": str(price) if price is not None else "0",
            "EXCG_ID_DVSN_CD": excg,
            "SLL_TYPE": "01" if side == "sell" else "",
            "CNDT_PRIC": "",
        },
    )
    return _ensure_ok(response).get("output", {})


async def get_cancelable_orders(client: AsyncKISClient, *, strict: bool = False) -> List[Dict[str, Any]]:
    """정정취소가능주문조회. 긴급정지(전량취소) 시 취소 대상 목록을 얻는 데 사용."""
    body = await _trading_pages(client, "output", strict=strict,
        method="GET",
        path="/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl",
        tr_id=tr_ids.INQUIRE_PSBL_RVSECNCL_TR_ID,
        params={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "INQR_DVSN_1": "0",
            "INQR_DVSN_2": "0",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        },
    )
    return PagedRows(
        body.get("output", []),
        pages=int(body.get("_pages", 1)),
        complete=bool(body.get("_complete", not strict)),
        exchange_scope="ALL",
    )


async def cancel_order(
    client: AsyncKISClient,
    symbol: str,
    krx_fwdg_ord_orgno: str,
    orgn_odno: str,
    *,
    excg_id_dvsn_cd: str = "KRX",
) -> Dict[str, Any]:
    """미체결 주문 전량취소. 원주문의 거래소 경로(KRX/NXT/SOR)를 검증 후 전송한다."""
    excg = normalize_exchange_code(excg_id_dvsn_cd, allow_all=False)
    if not excg:
        raise ValueError(f"미확인 원주문 거래소 경로로 취소 불가: {excg_id_dvsn_cd!r}")
    response = await client.request(
        method="POST",
        path="/uapi/domestic-stock/v1/trading/order-rvsecncl",
        tr_id=tr_ids.order_rvsecncl_tr_id(),
        data={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "KRX_FWDG_ORD_ORGNO": krx_fwdg_ord_orgno,
            "ORGN_ODNO": orgn_odno,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "02",  # 02: 취소
            "ORD_QTY": "0",
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",  # 잔량 전부 취소
            "EXCG_ID_DVSN_CD": excg,
        },
    )
    return _ensure_ok(response).get("output", {})


async def revise_order(
    client: AsyncKISClient,
    symbol: str,
    krx_fwdg_ord_orgno: str,
    orgn_odno: str,
    new_price: int,
    *,
    excg_id_dvsn_cd: str = "KRX",
) -> Dict[str, Any]:
    """미체결 잔량 전량에 대한 거래소 원자적 가격 정정(RVSE_CNCL_DVSN_CD='01')."""
    excg = normalize_exchange_code(excg_id_dvsn_cd, allow_all=False)
    if not excg:
        raise ValueError(f"미확인 원주문 거래소 경로로 정정 불가: {excg_id_dvsn_cd!r}")
    response = await client.request(
        method="POST",
        path="/uapi/domestic-stock/v1/trading/order-rvsecncl",
        tr_id=tr_ids.order_rvsecncl_tr_id(),
        data={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "KRX_FWDG_ORD_ORGNO": krx_fwdg_ord_orgno,
            "ORGN_ODNO": orgn_odno,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "01",  # 01: 정정
            "ORD_QTY": "0",
            "ORD_UNPR": str(int(new_price)),
            "QTY_ALL_ORD_YN": "Y",  # 잔량 전부 정정
            "EXCG_ID_DVSN_CD": excg,
        },
    )
    return _ensure_ok(response).get("output", {})


async def get_daily_ccld_with_meta(
    client: AsyncKISClient,
    start_date: str,
    end_date: str,
    symbol: str = "",
    *,
    strict: bool = False,
    excg_id_dvsn_cd: Optional[str] = None,
) -> Dict[str, Any]:
    """일별주문체결조회 + 연속 조회 메타데이터(pages, complete, exchange_scope).

    실전 계좌는 기본 EXCG_ID_DVSN_CD='ALL'로 KRX/NXT/SOR 전체를 조회해 SOR 체결 누락을 막는다.
    모의 계좌는 기본 'KRX'를 사용한다.
    """
    default_scope = "KRX" if settings.IS_MOCK else "ALL"
    exchange_scope = normalize_exchange_code(excg_id_dvsn_cd or default_scope, allow_all=True)
    if not exchange_scope:
        raise ValueError(f"유효하지 않은 일별조회 거래소 구분: {excg_id_dvsn_cd!r}")
    body = await _trading_pages(
        client, "output1", strict=strict,
        method="GET",
        path="/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
        tr_id=tr_ids.inquire_daily_ccld_tr_id(),
        params={
            "CANO": settings.cano,
            "ACNT_PRDT_CD": settings.acnt_prdt_cd,
            "INQR_STRT_DT": start_date,
            "INQR_END_DT": end_date,
            "SLL_BUY_DVSN_CD": "00",  # 00: 전체
            "PDNO": symbol,
            "CCLD_DVSN": "00",  # 00: 전체(체결+미체결)
            "INQR_DVSN": "00",
            "INQR_DVSN_3": "00",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "INQR_DVSN_1": "",
            "EXCG_ID_DVSN_CD": exchange_scope,
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        },
    )
    pages = int(body.get("_pages", 1))
    complete = bool(body.get("_complete", not strict))
    rows = PagedRows(
        body.get("output1", []),
        pages=pages,
        complete=complete,
        exchange_scope=exchange_scope,
    )
    return {
        "rows": rows,
        "pages": pages,
        "complete": complete,
        "exchange_scope": exchange_scope,
    }


async def get_daily_ccld(
    client: AsyncKISClient,
    start_date: str,
    end_date: str,
    symbol: str = "",
    *,
    strict: bool = False,
    excg_id_dvsn_cd: Optional[str] = None,
) -> PagedRows:
    """일별주문체결조회 (3개월 이내). 재기동 시 order_intents 대조(reconciliation)에 사용.

    ccld_dvsn="00"(전체: 체결+미체결), 실전 excg_id_dvsn_cd="ALL"(전체 거래소)로 조회한다.
    """
    meta = await get_daily_ccld_with_meta(
        client,
        start_date=start_date,
        end_date=end_date,
        symbol=symbol,
        strict=strict,
        excg_id_dvsn_cd=excg_id_dvsn_cd,
    )
    return meta["rows"]


async def get_period_rights(
    client: AsyncKISClient,
    start_date: str,
    end_date: str,
    symbol: str = "",
    right_type: str = "",
    max_pages: int = 5,
) -> List[Dict[str, Any]]:
    """기간별계좌권리현황조회 (CTRGA011R). 배당, 분배금, 무상, 유상 등 권리 및 현금 입금 내역.

    모의투자는 권리조회가 지원되지 않을 수 있으므로 실패 시 빈 목록을 반환하거나 KisApiError를 발생시킨다.
    """
    all_rows: List[Dict[str, Any]] = []
    fk100 = ""
    nk100 = ""
    tr_cont = ""

    for _ in range(max_pages):
        headers = {"tr_cont": tr_cont} if tr_cont in ("M", "F") else None
        response = await client.request(
            method="GET",
            path="/uapi/domestic-stock/v1/trading/period-rights",
            tr_id=tr_ids.INQUIRE_PERIOD_RIGHTS_TR_ID,
            headers=headers,
            params={
                "CANO": settings.cano,
                "ACNT_PRDT_CD": settings.acnt_prdt_cd,
                "INQR_STRT_DT": start_date,
                "INQR_END_DT": end_date,
                "INQR_DVSN": "03",  # 03: 권리/배당
                "CUST_RNCNO25": "",
                "HMID": "",
                "RGHT_TYPE_CD": right_type,
                "PDNO": symbol,
                "PRDT_TYPE_CD": "",
                "CTX_AREA_FK100": fk100,
                "CTX_AREA_NK100": nk100,
            },
        )
        data = _ensure_ok(response)
        rows = data.get("output", [])
        if isinstance(rows, list):
            all_rows.extend(rows)

        resp_headers = response.get("_resp_headers") or {}
        tr_cont = resp_headers.get("tr_cont", "")
        if tr_cont not in ("M", "F"):
            break
        fk100 = data.get("ctx_area_fk100", "")
        nk100 = data.get("ctx_area_nk100", "")
        if not fk100 and not nk100:
            break

    return all_rows


# --- 고래/수급 탐지용 시세분석 API (모의투자 일부 미지원 시 호출측에서 Layer A 폴백) ---

async def get_recent_executions(client: AsyncKISClient, symbol: str) -> List[Dict[str, Any]]:
    """주식현재가 체결(FHKST01010300). 최근 체결 내역 및 체결강도(tday_rltv) 조회."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-ccnl",
        tr_id=tr_ids.INQUIRE_CCNL_TR_ID,
        params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
    )
    out = _ensure_ok(response).get("output", [])
    return out if isinstance(out, list) else []


async def get_investor_trend(client: AsyncKISClient, symbol: str) -> List[Dict[str, Any]]:
    """종목별 투자자(외인/기관/개인) 매매동향(FHKST01010900). 최근 일별·당일 가집계 순매수."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/inquire-investor",
        tr_id=tr_ids.INQUIRE_INVESTOR_TR_ID,
        params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
    )
    out = _ensure_ok(response).get("output", [])
    return out if isinstance(out, list) else []


async def get_program_trade_by_stock(client: AsyncKISClient, symbol: str) -> List[Dict[str, Any]]:
    """종목별 프로그램매매 추이(체결)(FHPPG04650100). 당일 장중 프로그램 순매수 수량/금액."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/program-trade-by-stock",
        tr_id=tr_ids.PROGRAM_TRADE_BY_STOCK_TR_ID,
        params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol},
    )
    out = _ensure_ok(response).get("output", [])
    return out if isinstance(out, list) else []


async def get_market_program_today(
    client: AsyncKISClient, mrkt_cls_code: str = "1", exch_div_cls_code: str = "J",
) -> List[Dict[str, Any]]:
    """프로그램매매 투자자매매동향(당일)(HHPPG046600C1). mrkt_cls_code: '1'=코스피, '4'=코스닥."""
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/investor-program-trade-today",
        tr_id=tr_ids.INVESTOR_PROGRAM_TODAY_TR_ID,
        params={
            "MRKT_DIV_CLS_CODE": mrkt_cls_code,
            "EXCH_DIV_CLS_CODE": exch_div_cls_code,
        },
    )
    ok = _ensure_ok(response)
    # KIS 실제 응답은 output1에 투자자별 목록을 반환한다 (구 목/문서 output 호환 폴백 유지)
    out = ok.get("output1")
    if not isinstance(out, list):
        out = ok.get("output", [])
    return out if isinstance(out, list) else []


async def get_foreign_institution_total(
    client: AsyncKISClient,
    market_code: str = "0001",
    investor_code: str = "0",
    sort_by_amount: bool = True,
) -> List[Dict[str, Any]]:
    """국내기관_외국인 매매종목 가집계(FHPTJ04400000).

    market_code: '0000'=전체, '0001'=코스피, '1001'=코스닥
    investor_code: '0'=전체(외인+기관), '1'=외국인, '2'=기관계
    """
    response = await client.request(
        method="GET",
        path="/uapi/domestic-stock/v1/quotations/foreign-institution-total",
        tr_id=tr_ids.FOREIGN_INST_TOTAL_TR_ID,
        params={
            "FID_COND_MRKT_DIV_CODE": "V",
            "FID_COND_SCR_DIV_CODE": "16449",
            "FID_INPUT_ISCD": market_code,
            "FID_DIV_CLS_CODE": "0" if sort_by_amount else "1",
            "FID_RANK_SORT_CLS_CODE": "0",  # 0: 순매수 상위
            "FID_ETC_CLS_CODE": investor_code,
        },
    )
    out = _ensure_ok(response).get("output", [])
    return out if isinstance(out, list) else []


