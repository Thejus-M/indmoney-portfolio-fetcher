"""Turning INDmoney's MCP responses into the row dicts txdb.portfolio takes.

The server's own field names are not published anywhere this project can
cite, and they will drift. So nothing here indexes a key directly: every
value goes through `pick`, which tries the names that have been seen or
are plausible, and the shape of a response goes through `rows`, which
copes with a bare list, a wrapper object, or buckets grouped by asset
class. Run `bin/indmoney-probe networth_holdings` to see what the server
actually sent — the dump it writes is what the candidate lists below
should be tightened against.

The one thing this module refuses to do is shrug. A response it cannot
read raises, rather than saving an empty portfolio: a net worth that
silently drops to zero is worse than a fetch that says it failed.
"""
from __future__ import annotations

import re
from datetime import date

from .guard import FetchError

# Our own vocabulary, which the schema's `kind` column is checked against
# in spirit if not by constraint. Anything unrecognised lands in "other"
# rather than inventing a bucket.
KINDS = {
    "mf": "mf", "mutualfund": "mf", "mutualfunds": "mf", "mutual_fund": "mf", "sip": "mf",
    "equity": "equity", "stock": "equity", "stocks": "equity", "indianstocks": "equity",
    "indian_equity": "equity", "nse": "equity", "bse": "equity",
    "usstocks": "us_equity", "us_equity": "us_equity", "usequity": "us_equity", "us": "us_equity",
    "etf": "etf", "bond": "bond", "bonds": "bond", "debt": "bond",
    "epf": "epf", "pf": "epf", "nps": "nps", "fd": "fd", "fixeddeposit": "fd", "deposits": "fd",
    "gold": "gold", "digitalgold": "gold", "crypto": "crypto", "reit": "reit", "invit": "reit",
    "pms": "pms", "aif": "aif",
    "cash": "cash", "savings": "cash", "liquid": "cash", "bank": "cash",
}

_NUMBER = re.compile(r"-?[\d,]+(?:\.\d+)?")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def pick(obj, *names, default=None):
    """First of `names` present in `obj`, matched ignoring case, spaces
    and underscores, so camelCase and snake_case both land."""
    if not isinstance(obj, dict):
        return default
    flat = {_norm(k): v for k, v in obj.items()}
    for name in names:
        value = flat.get(_norm(name))
        if value is not None and value != "":
            return value
    return default


def number(value):
    """A figure, whether it arrives as a number or as "₹1,23,456.78",
    "-2.4%", or "1.2L". None when there is nothing to read."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    multiplier = 1.0
    lowered = text.lower()
    if lowered.endswith(("cr", "crore")):
        multiplier = 1e7
    elif lowered.endswith(("l", "lakh", "lac")):
        multiplier = 1e5
    elif lowered.endswith("k"):
        multiplier = 1e3
    match = _NUMBER.search(text.replace("₹", ""))
    if not match:
        return None
    amount = float(match.group().replace(",", "")) * multiplier
    # "- ₹3,610.00" and "(₹3,610.00)" both mean money the other way.
    if text.lstrip().startswith("-") or (text.startswith("(") and text.endswith(")")):
        amount = -abs(amount)
    return amount


def rows(payload, *keys):
    """The list inside a response, wherever the server put it."""
    if payload is None:
        return []
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if not isinstance(payload, dict):
        return []
    for key in (*keys, "holdings", "data", "rows", "items", "results", "positions", "breakdown"):
        found = pick(payload, key)
        if isinstance(found, list):
            return [r for r in found if isinstance(r, dict)]
        if isinstance(found, dict):
            nested = rows(found, *keys)
            if nested:
                return nested
    # Grouped by asset class: {"mutualFunds": [...], "stocks": [...]}.
    collected = []
    for group, value in payload.items():
        if isinstance(value, list):
            for row in value:
                if isinstance(row, dict):
                    collected.append({"_group": group, **row})
    return collected


def kind_of(row, fallback="other") -> str:
    raw = pick(row, "kind", "assetType", "asset_class", "assetClass", "category", "type",
               "productType", "segment", "_group")
    return KINDS.get(_norm(raw), fallback) if raw else fallback


def instrument_id(kind: str, isin, symbol, name, exchange=None) -> str:
    """A key that survives a rename. ISIN first because it is the one
    identifier a fund keeps when its name changes, which they do."""
    if isin:
        return f"{'MF' if kind == 'mf' else 'EQ'}|{str(isin).strip().upper()}"
    if symbol:
        prefix = "US" if kind == "us_equity" else "EQ"
        venue = f"{str(exchange).strip().upper()}|" if exchange and kind not in ("us_equity", "mf") else ""
        return f"{prefix}|{venue}{str(symbol).strip().upper()}"
    return f"{kind.upper()}|{_norm(name) or 'unknown'}"


def holding(row: dict) -> dict | None:
    """One row of networth_holdings, in the shape record_snapshot takes."""
    name = pick(row, "name", "instrumentName", "schemeName", "securityName", "displayName",
                "companyName", "title", "scheme")
    if not name:
        return None
    kind = kind_of(row)
    isin = pick(row, "isin", "isinCode")
    symbol = pick(row, "symbol", "ticker", "tradingSymbol", "scripCode", "securityId")
    exchange = pick(row, "exchange", "venue")

    units = number(pick(row, "units", "quantity", "qty", "totalQty", "shares", "holdingUnits", "balanceUnits"))
    price = number(pick(row, "nav", "currentNav", "ltp", "lastTradedPrice", "currentPrice",
                        "marketPrice", "price"))
    invested = number(pick(row, "invested", "investedValue", "investedAmount", "totalInvested",
                           "costValue", "buyValue", "purchaseValue"))
    value = number(pick(row, "currentValue", "marketValue", "value", "presentValue", "currentAmount"))
    avg_cost = number(pick(row, "avgPrice", "averagePrice", "avgCost", "averageCost", "buyAvg", "avgNav"))
    pnl = number(pick(row, "pnl", "profitLoss", "unrealizedPnl", "gain", "totalGain", "absoluteGain",
                      "returns", "totalReturns"))
    pnl_pct = number(pick(row, "pnlPercent", "returnPercent", "absoluteReturnPercent", "gainPercent",
                          "totalReturnsPercentage"))
    xirr = number(pick(row, "xirr", "xirrPercent", "annualisedReturn", "annualizedReturn", "cagr"))
    day_change = number(pick(row, "dayChange", "dayPnl", "todayChange", "dayGain", "oneDayChange"))

    # Fill in what follows from the rest rather than leaving a hole the
    # widget would have to render as a dash.
    if value is None and units is not None and price is not None:
        value = round(units * price, 2)
    if invested is None and units is not None and avg_cost is not None:
        invested = round(units * avg_cost, 2)
    if avg_cost is None and units and invested is not None:
        avg_cost = round(invested / units, 4)
    if price is None and units and value is not None:
        price = round(value / units, 4)
    if pnl is None and value is not None and invested is not None:
        pnl = round(value - invested, 2)
    if pnl_pct is None and pnl is not None and invested:
        pnl_pct = round(pnl / invested * 100, 2)

    return {
        "id": instrument_id(kind, isin, symbol, name, exchange),
        "kind": kind,
        "name": str(name).strip(),
        "isin": str(isin).strip().upper() if isin else None,
        "symbol": str(symbol).strip().upper() if symbol else None,
        "category": pick(row, "subCategory", "fundCategory", "schemeCategory", "sector", "planCategory"),
        "amc": pick(row, "amc", "amcName", "fundHouse", "issuer") or (
            str(exchange).strip().upper() if exchange else None),
        "currency": pick(row, "currency", default="USD" if kind == "us_equity" else "INR"),
        "ind_key": pick(row, "indKey", "ind_key", "id", "instrumentId", "securityId"),
        "broker": str(pick(row, "broker", "brokerName", "platform", "source", "accountName",
                           default="") or "").strip(),
        "units": units, "avg_cost": avg_cost, "invested": invested, "price": price,
        "value": value, "pnl": pnl, "pnl_pct": pnl_pct, "xirr": xirr, "day_change": day_change,
    }


def totals(payload) -> dict:
    """networth_snapshot, flattened. The server nests the figures under
    one of a few wrappers depending on the tool, so look inside first."""
    body = payload if isinstance(payload, dict) else {}
    for wrapper in ("netWorth", "networth", "summary", "data", "total", "overview"):
        inner = pick(body, wrapper)
        if isinstance(inner, dict):
            body = {**inner, **{k: v for k, v in body.items() if not isinstance(v, (dict, list))}}
            break
    return {
        "net_worth": number(pick(body, "netWorth", "totalNetWorth", "netWorthValue", "total")),
        "assets": number(pick(body, "assets", "totalAssets", "assetValue")),
        "liabilities": number(pick(body, "liabilities", "totalLiabilities", "debt", "totalDebt")),
        "invested": number(pick(body, "invested", "totalInvested", "investedValue", "investedAmount")),
        "value": number(pick(body, "currentValue", "totalCurrentValue", "marketValue", "portfolioValue")),
        "pnl": number(pick(body, "pnl", "totalGain", "totalReturns", "unrealizedPnl", "absoluteGain")),
        "day_change": number(pick(body, "dayChange", "todayChange", "dayPnl", "oneDayChange")),
        "xirr": number(pick(body, "xirr", "annualisedReturn", "annualizedReturn", "cagr")),
    }


def allocation(payload) -> list[dict]:
    buckets = []
    for row in rows(payload, "allocation", "allocations", "assetAllocation", "breakdown"):
        label = pick(row, "bucket", "assetClass", "asset_class", "category", "name", "type", "label", "_group")
        value = number(pick(row, "value", "currentValue", "amount", "marketValue", "total"))
        if not label or value is None:
            continue
        buckets.append({
            "bucket": str(label).strip(),
            "value": value,
            "pct": number(pick(row, "percent", "percentage", "pct", "share", "weight", "allocationPercent")),
        })
    total = sum(b["value"] for b in buckets if b["value"])
    for bucket in buckets:
        if bucket["pct"] is None and total:
            bucket["pct"] = round(bucket["value"] / total * 100, 2)
    return buckets


def snapshot(responses: dict, as_of: str | None = None, fetched_at: str | None = None) -> dict:
    """`responses` is {tool name: whatever that tool returned}."""
    holdings, skipped = [], 0
    for row in rows(responses.get("networth_holdings"), "holdings"):
        parsed = holding(row)
        if parsed and parsed["value"] is not None:
            holdings.append(parsed)
        else:
            skipped += 1

    if not holdings:
        raise FetchError(
            "INDmoney returned no holdings this fetch could read. Run bin/indmoney-probe "
            "networth_holdings and tighten src/normalize.py against the dump it writes.")

    holdings = _merge_duplicates(holdings)
    computed = {
        "invested": round(sum(h["invested"] or 0 for h in holdings), 2),
        "value": round(sum(h["value"] or 0 for h in holdings), 2),
    }
    figures = {**computed, **{k: v for k, v in totals(responses.get("networth_snapshot")).items()
                              if v is not None}}
    figures.setdefault("pnl", round(figures["value"] - figures["invested"], 2))

    return {
        "as_of": as_of or date.today().isoformat(),
        "fetched_at": fetched_at,
        "totals": figures,
        "allocation": (allocation(responses.get("networth_allocation_breakdown"))
                       or _allocation_from(holdings)),
        "holdings": holdings,
        "raw": {name: payload for name, payload in responses.items() if payload is not None},
        "skipped": skipped,
    }


def _merge_duplicates(holdings: list[dict]) -> list[dict]:
    """The same fund at the same broker twice is the server listing a
    folio per line. Two brokers is two holdings and stays two rows."""
    merged: dict[tuple[str, str], dict] = {}
    for h in holdings:
        key = (h["id"], h["broker"])
        if key not in merged:
            merged[key] = h
            continue
        into = merged[key]
        for field in ("units", "invested", "value", "pnl", "day_change"):
            if h[field] is not None:
                into[field] = round((into[field] or 0) + h[field], 4)
        if into["units"]:
            if into["invested"] is not None:
                into["avg_cost"] = round(into["invested"] / into["units"], 4)
            if into["value"] is not None:
                into["price"] = round(into["value"] / into["units"], 4)
        if into["invested"] and into["pnl"] is not None:
            into["pnl_pct"] = round(into["pnl"] / into["invested"] * 100, 2)
    return list(merged.values())


def _allocation_from(holdings: list[dict]) -> list[dict]:
    """A fallback worth having: the breakdown tool is one more call that
    can fail, and the holdings already say what each one is."""
    by_kind: dict[str, float] = {}
    for h in holdings:
        by_kind[h["kind"]] = by_kind.get(h["kind"], 0.0) + (h["value"] or 0.0)
    total = sum(by_kind.values())
    labels = {"mf": "Mutual funds", "equity": "Stocks", "us_equity": "US stocks", "etf": "ETFs",
              "bond": "Bonds", "epf": "EPF", "nps": "NPS", "fd": "Fixed deposits", "gold": "Gold",
              "crypto": "Crypto", "reit": "REITs", "pms": "PMS", "aif": "AIF", "cash": "Cash",
              "other": "Other"}
    return [{"bucket": labels.get(kind, kind.title()), "value": round(value, 2),
             "pct": round(value / total * 100, 2) if total else 0.0}
            for kind, value in sorted(by_kind.items(), key=lambda kv: -kv[1])]
