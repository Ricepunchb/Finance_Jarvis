"""Meritz instrument identity at REST, WS and ledger boundaries."""

VENUES = {"0537": "NASD", "0321": "NYSE", "0066": "AMEX"}
SUFFIXES = {
    "NASD": {"OQ", "O", "NASD"},
    "NYSE": {"NY", "N", "NYSE"},
    "AMEX": {"AX", "AMEX"},
}
UNAMBIGUOUS_SUFFIX_VENUE = {
    "OQ": "NASD",
    "NASD": "NASD",
    "NY": "NYSE",
    "NYSE": "NYSE",
    "AX": "AMEX",
    "AMEX": "AMEX",
}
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


def suffix_venue(raw: str) -> str:
    symbol = (raw or "").upper().strip()
    base, _, suffix = symbol.rpartition(".")
    if base and suffix in UNAMBIGUOUS_SUFFIX_VENUE:
        return UNAMBIGUOUS_SUFFIX_VENUE[suffix]
    return ""


def normalize_symbol(raw: str, exchange: str = "") -> str:
    symbol = (raw or "").upper().strip()
    base, _, suffix = symbol.rpartition(".")
    code = (exchange or "").strip().upper()
    resolved = ALIASES.get(code, code)
    if base and (
        suffix == "US"
        or (not resolved and suffix in UNAMBIGUOUS_SUFFIX_VENUE)
        or suffix in SUFFIXES.get(resolved, ())
    ):
        return base
    return symbol


def venue(row: dict) -> str:
    explicit = str(row.get("ovrs_excg_cd") or row.get("excg_cd") or "").strip().upper()
    vendor = VENUES.get(str(row.get("ovrs_exch_vndr_idno") or "").strip())
    if explicit and vendor and vendor != ALIASES.get(explicit, explicit):
        raise ValueError("Conflicting Meritz venue")
    if vendor or explicit:
        return vendor or ALIASES.get(explicit, explicit)
    for field in ("raw_symbol", "ovrs_stck_symb_iscd", "pdno", "iscd", "symb"):
        inferred = suffix_venue(str(row.get(field) or ""))
        if inferred:
            return inferred
    return ""
