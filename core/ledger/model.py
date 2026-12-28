"""Normalize brokerage responses without relying on rounded average prices."""
from dataclasses import dataclass
from core.meritz_symbols import normalize_symbol, venue
from decimal import Decimal, InvalidOperation
from datetime import datetime
import hashlib
import json
from zoneinfo import ZoneInfo


class Conflict(ValueError):
    """Cannot prove the effect of an observation. Never guess a fill."""

    def __init__(self, message: str, *, adjustment: dict | None = None):
        super().__init__(message)
        self.adjustment = adjustment


def currency_quantum(market: str) -> Decimal:
    """통화 최소 정산 단위: 국장(KRW)=1원, 미장(USD)=0.01달러."""
    return Decimal("0.01") if market == "overseas" else Decimal("1")


def canonical_payload_hash(records) -> str:
    encoded = json.dumps(records, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def number(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation as e:
        raise Conflict("invalid number") from e
    if not n.is_finite() or n < 0:
        raise Conflict("invalid amount")
    return n


def shares(value):
    n = number(value)
    if n != int(n):
        raise Conflict("fractional quantity")
    return int(n)


def key(value):
    return str(value or "").strip().lstrip("0")


def zone(market):
    return ZoneInfo("America/New_York" if market == "overseas" else "Asia/Seoul")


def trading_day(ts, market):
    return datetime.fromtimestamp(ts, zone(market)).strftime("%Y%m%d")


@dataclass(frozen=True)
class Order:
    no: str
    parent: str
    symbol: str
    side: str
    ordered: int
    executed: int
    amount: Decimal
    status: str
    execution: str = ""
    exchange: str = ""


def normalize(row, market):
    us = market == "overseas"
    side = {"01": "sell", "02": "buy"}.get(row.get("sll_buy_dvsn_cd"))
    no = key(row.get("odno"))
    parent = key(row.get("orgl_oder_no") or row.get("orgn_odno"))
    ordered = shares(row.get("ft_ord_qty" if us else "ord_qty"))
    done = shares(row.get("ft_ccld_qty" if us else "tot_ccld_qty"))
    if not no or not side or not row.get("pdno") or not ordered or done > ordered:
        raise Conflict("identity or quantity")
    gross = row.get("cntg_camt" if us else "tot_ccld_amt")
    if gross in (None, ""):
        gross = number(row.get("ft_ccld_unpr3" if us else "avg_prvs") or 0) * done
    amount = number(gross)
    if bool(amount) != bool(done):
        raise Conflict("quantity and amount disagree")
    cancelled = row.get("cncl_yn") == "Y" or row.get("rctf_cncl_cls_name") == "취소"
    rejected = key(row.get("rjct_rson")) if us else shares(row.get("rjct_qty") or 0)
    remaining = row.get("ncnt_odqt" if us else "rmn_qty")
    if remaining not in (None, "") and shares(remaining) + done > ordered:
        raise Conflict("remaining quantity exceeds order")
    status = ("FILLED" if done == ordered else "CANCELLED" if cancelled else
              "REJECTED" if rejected and not done else "PARTIALLY_FILLED" if done else "SUBMITTED")
    raw_excg = (
        row.get("ovrs_excg_cd") or row.get("excg_cd")
        if us
        else row.get("excg_id_dvsn_cd") or row.get("ord_excg_id_dvsn_cd") or row.get("excg_dvsn_cd")
    )
    exchange = str(raw_excg or "").strip().upper()
    if us:
        exchange = venue(row)
    symbol = normalize_symbol(row["pdno"], exchange) if us else row["pdno"]
    return Order(no, parent if parent != no else "", symbol, side, ordered,
                 done, amount, status, key(row.get("cntg_no")) if done else "", exchange)


def chain(orders, root):
    """Only a single unambiguous path may be applied automatically."""
    path = []
    while root:
        if root in path or root not in orders:
            raise Conflict("broken revision chain")
        path.append(root)
        children = [k for k, order in orders.items() if order.parent == root]
        if len(children) > 1:
            raise Conflict("branching revision chain")
        root = children[0] if children else None
    return [orders[k] for k in path]
