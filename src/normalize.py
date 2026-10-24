"""Turning INDmoney's MCP responses into the row dicts txdb.portfolio takes.

The field names here were read off the live server, not off the vendor's
page, which documents none of them:

  networth_snapshot  total_invested, total_current_value, total_networth,
                     investments[] per asset_type, assets[] by
                     assetclass_l2, market_cap[], liabilities{}
  networth_holdings  one asset type per call. holdings[] of
                     investment_code, investment, asset_type,
                     assetclass_l2, invested_amount, market_value,
                     holding_percent, total_pnl, pnl_per, total_units,
                     unit_price, broker, market_cap, one_day_change

They will still drift, so nothing is indexed directly: every value goes
through `pick`, which tries the name seen plus the plausible
alternatives, ignoring case and underscores, and `rows` copes with a
bare list, a wrapper object, or buckets grouped by asset class. Run
`bin/indmoney-probe networth_holdings '{"asset_type":"MF"}'` to see what
arrived today.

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
    "equity": "equity", "stock": "equity", "stocks": "equity", "indstock": "equity",
    "indianstocks": "equity", "indian_equity": "equity", "nse": "equity", "bse": "equity",
    "usstock": "us_equity", "usstocks": "us_equity", "us_equity": "us_equity",
    "usequity": "us_equity", "us": "us_equity",
    "etf": "etf", "bond": "bond", "bonds": "bond", "debt": "bond",
    "epf": "epf", "pf": "epf", "nps": "nps", "ppf": "ppf",
    "fd": "fd", "rd": "fd", "fixeddeposit": "fd", "deposits": "fd",
    "gold": "gold", "digitalgold": "gold", "crypto": "crypto", "reit": "reit", "invit": "reit",
    "pms": "pms", "aif": "aif", "insurance": "insurance", "vehicle": "vehicle", "re": "real_estate",
    "cash": "cash", "sa": "cash", "savings": "cash", "liquid": "cash", "bank": "cash",
    "usstockwallet": "cash",
}

# The snapshot names an asset type one way and the holdings tool takes
# another (the snapshot says STOCK, the tool wants IND_STOCK), and some
# have no holdings call at all. Each entry is
# (asset_type for networth_holdings or None, label for a synthesised row).
ASSET_TYPES = {
    "MF": ("MF", "Mutual funds"),
    "STOCK": ("IND_STOCK", "Indian stocks"),
    "IND_STOCK": ("IND_STOCK", "Indian stocks"),
    "US_STOCK": ("US_STOCK", "US stocks"),
    "US_STOCK_WALLET": (None, "US wallet"),
    "EPF": ("EPF", "EPF"),
    "NPS": ("NPS", "NPS"),
    "PPF": ("PPF", "PPF"),
    "CRYPTO": ("CRYPTO", "Crypto"),
    "BOND": ("BOND", "Bonds"),
    "FD": ("FD", "Fixed deposits"),
    "RD": ("RD", "Recurring deposits"),
    "SA": ("SA", "Savings"),
    "AIF": ("AIF", "AIF"),
    "PMS": ("PMS", "PMS"),
    "INSURANCE": ("INSURANCE", "Insurance"),
    "VEHICLE": ("VEHICLE", "Vehicles"),
    "RE": ("RE", "Real estate"),
}


def held_asset_types(snapshot_payload) -> list[tuple[str, dict]]:
    """(asset type as the snapshot names it, that row) for everything
    with money in it. Nothing is fetched for an asset type the account
    does not hold -- the per-user rate limit is real and an empty call
    buys nothing."""
    out = []
    for row in rows(snapshot_payload, "investments"):
        name = pick(row, "asset_type", "assetType", "type")
        value = number(pick(row, "current_value", "currentValue", "market_value"))
        if name and value:
            out.append((str(name).strip().upper(), row))
    return out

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


def instrument_id(asset_type, code, name, kind: str) -> str:
    """A key that survives a rename.

    INDmoney sends no ISIN and no ticker, but it does send
    `investment_code` -- "1001" for a fund, "INDS00001" for a stock --
    which is its own stable handle and is what `get_mf_funds_details`
    takes back. Scoped by asset type, since the two numbering schemes
    are unrelated. Falling back to the name is a last resort: a renamed
    fund then reads as a new position and an exit of the old one.
    """
    scope = str(asset_type or kind or "OTHER").strip().upper()
    if code:
        return f"{scope}|{str(code).strip()}"
    return f"{scope}|{_norm(name) or 'unknown'}"


def holding(row: dict, asset_type: str | None = None) -> dict | None:
    """One row of networth_holdings, in the shape record_snapshot takes."""
    name = pick(row, "investment", "name", "instrumentName", "schemeName", "securityName",
                "displayName", "companyName", "title")
    if not name:
        return None
    raw_type = str(pick(row, "asset_type", "assetType", default=asset_type or "") or "").strip().upper()
    kind = KINDS.get(_norm(raw_type)) or kind_of(row)
    code = pick(row, "investment_code", "investmentCode", "scheme_code", "id", "securityId")

    units = number(pick(row, "total_units", "units", "quantity", "qty", "shares"))
    price = number(pick(row, "unit_price", "nav", "ltp", "currentPrice", "marketPrice", "price"))
    invested = number(pick(row, "invested_amount", "invested", "investedValue", "investedAmount",
                           "costValue", "buyValue"))
    value = number(pick(row, "market_value", "currentValue", "marketValue", "value", "presentValue"))
    pnl = number(pick(row, "total_pnl", "pnl", "profitLoss", "unrealizedPnl", "gain", "totalGain"))
    pnl_pct = number(pick(row, "pnl_per", "pnlPercent", "returnPercent", "gainPercent"))
    day_change = number(pick(row, "one_day_change", "dayChange", "dayPnl", "todayChange"))
    avg_cost = number(pick(row, "avg_price", "avgPrice", "averagePrice", "avgCost", "buyAvg"))
    xirr = number(pick(row, "xirr", "xirrPercent", "annualisedReturn", "cagr"))
    # Large / mid / small for a directly held stock. The nearest thing to
    # a category the holdings call gives, and the only one for stocks --
    # a fund's real category arrives later, from get_mf_funds_details.
    cap = pick(row, "market_cap", "marketCap")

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
        "id": instrument_id(raw_type or asset_type, code, name, kind),
        "kind": kind,
        "name": str(name).strip(),
        "isin": None,
        "symbol": None,
        "category": _title(cap) if cap else None,
        "amc": None,
        "currency": pick(row, "currency", default="USD" if kind == "us_equity" else "INR"),
        "ind_key": str(code).strip() if code else None,
        "broker": str(pick(row, "broker", "brokerName", "platform", "source", default="") or "").strip(),
        "units": units, "avg_cost": avg_cost, "invested": invested, "price": price,
        "value": value, "pnl": pnl, "pnl_pct": pnl_pct, "xirr": xirr, "day_change": day_change,
    }


def _title(text) -> str:
    """"large" -> "Large cap", "flexi cap" -> "Flexi Cap"."""
    words = str(text).strip().replace("_", " ").split()
    if len(words) == 1 and words[0].lower() in ("large", "mid", "small", "micro"):
        words.append("cap")
    return " ".join(w.capitalize() for w in words)


def synthetic_holding(asset_type: str, row: dict) -> dict | None:
    """An asset type the holdings call cannot itemise -- the US wallet's
    cash, say -- still holds money, and leaving it out would make the
    holdings disagree with the net worth they are supposed to add up to.
    One row stands in for it, from the snapshot's own figures.
    """
    value = number(pick(row, "current_value", "currentValue"))
    if not value:
        return None
    invested = number(pick(row, "invested_value", "investedValue"))
    label = ASSET_TYPES.get(asset_type, (None, asset_type.replace("_", " ").title()))[1]
    pnl = number(pick(row, "return"))
    if pnl is None and invested is not None:
        pnl = round(value - invested, 2)
    return {
        "id": f"{asset_type}|total",
        "kind": KINDS.get(_norm(asset_type), "other"),
        "name": label,
        "isin": None, "symbol": None, "category": None, "amc": None, "currency": "INR",
        "ind_key": None, "broker": "",
        "units": None, "avg_cost": None, "invested": invested, "price": None,
        "value": value, "pnl": pnl,
        "pnl_pct": number(pick(row, "return_percentage", "returnPercentage")),
        "xirr": None, "day_change": None,
    }


def totals(payload) -> dict:
    """networth_snapshot, flattened."""
    body = payload if isinstance(payload, dict) else {}
    liabilities = pick(body, "liabilities")
    if isinstance(liabilities, dict):
        owed = number(pick(liabilities, "total", "total_loan_balance"))
    else:
        owed = number(liabilities)
    return {
        "net_worth": number(pick(body, "total_networth", "netWorth", "totalNetWorth", "total")),
        "assets": number(pick(body, "total_current_value", "assets", "totalAssets")),
        "liabilities": owed,
        "invested": number(pick(body, "total_invested", "invested", "totalInvested")),
        "value": number(pick(body, "total_current_value", "currentValue", "marketValue")),
        "pnl": number(pick(body, "total_return", "pnl", "totalGain", "totalReturns")),
        "day_change": number(pick(body, "one_day_change", "dayChange", "todayChange")),
        "xirr": number(pick(body, "xirr", "annualisedReturn", "cagr")),
    }


def allocation(payload) -> list[dict]:
    """The split by asset class. It comes free inside networth_snapshot
    (`assets`), so networth_allocation_breakdown is never called: that
    tool answers one asset type at a time and would be one round trip per
    class to rebuild what is already here."""
    buckets = []
    for row in rows(payload, "assets", "allocation", "allocations", "assetAllocation", "breakdown"):
        label = pick(row, "assetclass_l2", "bucket", "assetClass", "asset_class", "category",
                     "name", "type", "label", "_group")
        value = number(pick(row, "current_value", "value", "currentValue", "amount", "marketValue"))
        if not label or value is None:
            continue
        buckets.append({
            "bucket": str(label).strip(),
            "value": value,
            "pct": number(pick(row, "progress_value_percentage", "percent", "percentage", "pct",
                               "share", "weight", "allocationPercent")),
        })
    total = sum(b["value"] for b in buckets if b["value"])
    for bucket in buckets:
        if bucket["pct"] is None and total:
            bucket["pct"] = round(bucket["value"] / total * 100, 2)
    return buckets


def snapshot(responses: dict, as_of: str | None = None, fetched_at: str | None = None) -> dict:
    """`responses` is {"networth_snapshot": ..., "holdings": {ASSET_TYPE: ...}}.

    Holdings come one asset type per call, so they are stitched back
    together here; an asset type the tool cannot itemise contributes one
    synthesised row instead, so the parts still add up to the whole.
    """
    overall = responses.get("networth_snapshot")
    by_type = responses.get("holdings") or {}

    holdings, skipped = [], 0
    itemised = set()
    for asset_type, payload in by_type.items():
        found = False
        for row in rows(payload, "holdings"):
            parsed = holding(row, asset_type)
            if parsed and parsed["value"] is not None:
                holdings.append(parsed)
                found = True
            else:
                skipped += 1
        if found:
            itemised.add(asset_type)

    # Anything with money in it that produced no rows of its own.
    for asset_type, row in held_asset_types(overall):
        mapped = ASSET_TYPES.get(asset_type, (asset_type, asset_type))[0]
        if mapped in itemised or asset_type in itemised:
            continue
        stand_in = synthetic_holding(asset_type, row)
        if stand_in:
            holdings.append(stand_in)

    if not holdings:
        raise FetchError(
            "INDmoney returned no holdings this fetch could read. Run bin/indmoney-probe "
            "networth_holdings '{\"asset_type\":\"MF\"}' and tighten src/normalize.py "
            "against the dump it writes.")

    holdings = _merge_duplicates(holdings)
    computed = {
        "invested": round(sum(h["invested"] or 0 for h in holdings), 2),
        "value": round(sum(h["value"] or 0 for h in holdings), 2),
    }
    figures = {**computed, **{k: v for k, v in totals(overall).items() if v is not None}}
    figures.setdefault("pnl", round(figures["value"] - figures["invested"], 2))
    if figures.get("day_change") is None:
        moved = [h["day_change"] for h in holdings if h.get("day_change") is not None]
        if moved:
            figures["day_change"] = round(sum(moved), 2)

    return {
        "as_of": as_of or date.today().isoformat(),
        "fetched_at": fetched_at,
        "totals": figures,
        "allocation": allocation(overall) or _allocation_from(holdings),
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
              "bond": "Bonds", "epf": "EPF", "nps": "NPS", "ppf": "PPF", "fd": "Fixed deposits",
              "gold": "Gold", "crypto": "Crypto", "reit": "REITs", "pms": "PMS", "aif": "AIF",
              "insurance": "Insurance", "vehicle": "Vehicles", "real_estate": "Real estate",
              "cash": "Cash", "other": "Other"}
    return [{"bucket": labels.get(kind, kind.title()), "value": round(value, 2),
             "pct": round(value / total * 100, 2) if total else 0.0}
            for kind, value in sorted(by_kind.items(), key=lambda kv: -kv[1])]
