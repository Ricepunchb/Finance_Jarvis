"""Meritz instrument identity at REST, WS and ledger boundaries."""

VENUES = {"0537": "NASD", "0321": "NYSE", "0066": "AMEX"}
SUFFIXES = {"NASD": {"OQ", "O", "NASD"}, "NYSE": {"N", "NYSE"}, "AMEX": {"AMEX"}}
ALIASES = {
    "NASDAQ": "NASD",
    "NAS": "NASD",
    "OQ": "NASD",
    "NY": "NYSE",
    "NYS": "NYSE",
    "AX": "AMEX",
    "AMS": "AMEX",
    **VENUES,
}


def normalize_symbol(raw: str, exchange: str = "") -> str:
    symbol = (raw or "").upper().strip()
    base, _, suffix = symbol.rpartition(".")
    code = (exchange or "").strip().upper()
    venue = ALIASES.get(code, code)
    if base and (
        suffix == "US"
        or (not venue and suffix in SUFFIXES)
        or suffix in SUFFIXES.get(venue, ())
    ):
        return base
    return symbol


def venue(row: dict) -> str:
    explicit = str(row.get("ovrs_excg_cd") or row.get("excg_cd") or "").strip().upper()
    vendor = VENUES.get(str(row.get("ovrs_exch_vndr_idno") or "").strip())
    if explicit and vendor and vendor != ALIASES.get(explicit, explicit):
        raise ValueError("Conflicting Meritz venue")
    return vendor or ALIASES.get(explicit, explicit)
