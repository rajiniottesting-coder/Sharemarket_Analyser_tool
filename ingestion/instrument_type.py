"""
ingestion/instrument_type.py — v17.24 · company share or fund unit?

The third character of an Indian ISIN is the issuer type (NSDL numbering):
E / 9 = company, F = mutual fund. Every ETF, index fund and liquid fund unit is
therefore INF…, whatever its ticker or name says, and a company share never is.
Both exchanges' price files carry the ISIN, so the answer is known at Stage 1,
where company names are not.
"""
COMPANY, FUND, UNKNOWN = "COMPANY", "FUND", ""


def instrument_type(isin) -> str:
    s = str(isin or "").strip().upper()
    if len(s) != 12 or not s.isalnum():
        return UNKNOWN
    if s.startswith("INF"):
        return FUND
    if s.startswith(("INE", "IN9")):
        return COMPANY
    return UNKNOWN
