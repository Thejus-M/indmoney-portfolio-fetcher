"""Entry point: bin/indmoney-fetch (or .venv/bin/python -m src.main)

Reads the INDmoney portfolio over its official MCP server and saves it
into the shared transactions database the Transactions widget reads. No
browser, no scraping and no model in the loop: the server is read-only
and speaks plain JSON-RPC over HTTPS, and this is an ordinary client of
it. Sign in once with bin/indmoney-login; after that each run renews its
own token.

What it saves, and what it does not:

  * Holdings, dated. Every fetch writes one `holding_history` row per
    instrument, plus the current `holdings` row, the net-worth totals and
    the allocation.
  * Activity, worked out. The server exposes no transaction history, so
    buys, sells and SIP instalments are derived by diffing consecutive
    snapshots (txdb/portfolio.py) and every such row is flagged
    `inferred`. The first fetch therefore shows holdings but almost no
    activity -- there is nothing yet to diff against.
  * No bank rows. Investments live in their own tables; `accounts` and
    `transactions` are untouched.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import date, datetime

from . import config, mcp_client, normalize, store
from .guard import FetchError, atomic_write_json, run_main

# store.py puts TXDB_HOME on sys.path; it re-exports db/ingest/queries but
# not portfolio, and it is a byte-identical copy of the four banks' file,
# so the investments module is imported here rather than added to it.
from txdb import portfolio  # noqa: E402

STATUS_PATH = config.OUTPUT_DIR / "indmoney-fetch-status.json"

# The three that make a portfolio. A tool the server has renamed is a
# failed fetch with its real names printed, not a quietly empty one.
REQUIRED_TOOLS = ("networth_snapshot", "networth_allocation_breakdown", "networth_holdings")
# Nice to have: they fill a fund's category and a stock's live price.
ENRICH_TOOLS = {"mf": "get_mf_funds_details", "equity": "get_indian_stocks_details",
                "us_equity": "get_us_stocks_details"}


def write_status(stage: str, message: str = "", qr: str = "", card: str = "", step: str = "") -> None:
    """The progress file the widget's reload button watches, written
    atomically so it never reads a half-written one. Same keys as the
    four banks' status files, so the widget needs no INDmoney special
    case. `qr` and `card` stay empty here -- there is no QR to scan and
    no card to name -- and are kept so the shape does not fork."""
    config.ensure_output_dir()
    atomic_write_json(STATUS_PATH, {
        "stage": stage, "message": message, "qr": qr, "card": card, "step": step,
        "updated": datetime.now().isoformat(timespec="milliseconds"),
    }, mode=0o644)
    print(f"  [{stage}] {message}", flush=True)


async def _fetch() -> tuple[str, int, int]:
    write_status("connecting", "Connecting to INDmoney…")
    async with mcp_client.connect() as client:
        available = set(await mcp_client.tool_names(client))
        missing = [t for t in REQUIRED_TOOLS if t not in available]
        if missing:
            raise FetchError(f"INDmoney no longer offers {', '.join(missing)}. "
                             f"It offers: {', '.join(sorted(available))}.")

        write_status("reading-networth", "Reading net worth…")
        responses = {
            "networth_snapshot": await mcp_client.call(client, "networth_snapshot"),
            "networth_allocation_breakdown": await mcp_client.call(client, "networth_allocation_breakdown"),
        }
        write_status("reading-holdings", "Reading holdings…")
        responses["networth_holdings"] = await mcp_client.call(client, "networth_holdings")

        snapshot = normalize.snapshot(responses, as_of=date.today().isoformat(),
                                      fetched_at=datetime.now().isoformat(timespec="seconds"))

        if config.ENRICH:
            write_status("enriching", "Filling in fund and stock detail…")
            await _enrich(client, available, snapshot)

    conn = store.conn()
    saved = portfolio.record_snapshot(conn, snapshot)
    derived = portfolio.derive_activity(conn)

    totals = snapshot["totals"]
    message = (f"INDmoney: {saved} holdings, "
               f"{_rupees(totals.get('value'))} of {_rupees(totals.get('invested'))} invested")
    if totals.get("net_worth"):
        message += f", net worth {_rupees(totals['net_worth'])}"
    message += f", {derived} activity rows worked out"
    if snapshot["skipped"]:
        message += f" ({snapshot['skipped']} rows unreadable)"
    mismatch = portfolio.reconcile_summary(conn)
    if mismatch:
        message += f"  ·  {mismatch}"
    # fetch_runs counts rows added / rows saved; for a snapshot source both
    # are the holdings this run wrote.
    return message, saved, saved


async def _enrich(client, available: set[str], snapshot: dict) -> None:
    """Category, fund house and a live price, in batches of ten.

    Best effort by design: the portfolio is already complete without it,
    and a rate limit or a renamed argument should cost a category, not
    the fetch. The argument name is read off the tool's own schema rather
    than guessed, so a rename there is survivable too.
    """
    for kind, tool in ENRICH_TOOLS.items():
        if tool not in available:
            continue
        targets = [h for h in snapshot["holdings"] if h["kind"] == kind]
        if not targets:
            continue
        try:
            field, wants = await _enrich_argument(client, tool)
        except FetchError:
            continue
        if not field:
            continue

        for start in range(0, len(targets), config.ENRICH_BATCH):
            batch = targets[start:start + config.ENRICH_BATCH]
            keys = [_enrich_key(h) for h in batch]
            if not all(keys):
                continue
            try:
                payload = await mcp_client.call(
                    client, tool, {field: keys if wants == "array" else keys[0]})
            except FetchError as exc:
                print(f"  (skipping {tool}: {exc})", flush=True)
                break
            _apply_enrichment(batch, payload)
            snapshot.setdefault("raw", {})[f"{tool}:{start}"] = payload


async def _enrich_argument(client, tool: str) -> tuple[str | None, str]:
    """Which argument the tool wants the instrument keys in."""
    for descriptor in (await client.list_tools()).tools:
        if descriptor.name != tool:
            continue
        schema = descriptor.inputSchema or {}
        properties = schema.get("properties") or {}
        required = schema.get("required") or list(properties)
        for name in required:
            spec = properties.get(name) or {}
            if spec.get("type") == "array":
                return name, "array"
        return (required[0] if required else None), "scalar"
    return None, "scalar"


def _enrich_key(holding: dict) -> str | None:
    return holding.get("ind_key") or holding.get("isin") or holding.get("symbol")


def _apply_enrichment(batch: list[dict], payload) -> None:
    """Match the answers back to the holdings they were asked about, on
    whichever identifier both sides carry."""
    by_key: dict[str, dict] = {}
    for row in normalize.rows(payload, "funds", "stocks", "details", "instruments"):
        for field in ("isin", "symbol", "ticker", "indKey", "ind_key", "id", "schemeCode"):
            value = normalize.pick(row, field)
            if value:
                by_key[str(value).strip().upper()] = row

    for holding in batch:
        row = next((by_key[k.strip().upper()] for k in
                    (holding.get("ind_key"), holding.get("isin"), holding.get("symbol"))
                    if k and k.strip().upper() in by_key), None)
        if not row:
            continue
        holding["category"] = holding["category"] or normalize.pick(
            row, "category", "schemeCategory", "subCategory", "fundCategory", "sector")
        holding["amc"] = holding["amc"] or normalize.pick(row, "amc", "amcName", "fundHouse", "issuer")
        price = normalize.number(normalize.pick(row, "nav", "ltp", "lastTradedPrice", "currentPrice", "price"))
        if price:
            holding["price"] = price
            if holding.get("units"):
                holding["value"] = round(holding["units"] * price, 2)
                if holding.get("invested") is not None:
                    holding["pnl"] = round(holding["value"] - holding["invested"], 2)
        day_change = normalize.number(normalize.pick(row, "dayChange", "change", "oneDayChange"))
        if day_change is not None and holding.get("day_change") is None and holding.get("units"):
            holding["day_change"] = round(holding["units"] * day_change, 2)


def _rupees(amount) -> str:
    return "?" if amount is None else f"₹{amount:,.0f}"


def run():
    """guard.run_main wants a plain callable; the MCP client is async."""
    return asyncio.run(_fetch())


if __name__ == "__main__":
    sys.exit(run_main(run, write_status, "INDMONEY", config.OUTPUT_DIR))
