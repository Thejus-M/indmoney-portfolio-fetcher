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

# The two that make a portfolio. A tool the server has renamed is a
# failed fetch with its real names printed, not a quietly empty one.
#
# networth_allocation_breakdown is deliberately not among them: it
# answers one asset type at a time, and networth_snapshot already
# carries the whole split by asset class, so calling it would be a round
# trip per class to rebuild something already in hand.
REQUIRED_TOOLS = ("networth_snapshot", "networth_holdings")
# Nice to have: a fund's real category and fund house. Stocks need
# nothing — their rows already carry the live price, the day's move and
# a large/mid/small bucket.
MF_DETAILS_TOOL = "get_mf_funds_details"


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
        overall = await mcp_client.call(client, "networth_snapshot")

        # Holdings come one asset type per call, and only for the types
        # this account actually holds: the per-user rate limit is real,
        # and asking about an empty asset class buys nothing.
        held = normalize.held_asset_types(overall)
        if not held:
            raise FetchError("INDmoney's net worth snapshot listed no investments.")

        by_type: dict[str, object] = {}
        wanted = []
        for asset_type, _row in held:
            mapped = normalize.ASSET_TYPES.get(asset_type, (asset_type, asset_type))[0]
            if mapped and mapped not in wanted:
                wanted.append(mapped)

        for index, asset_type in enumerate(wanted, 1):
            write_status("reading-holdings", f"Reading holdings {index}/{len(wanted)}…",
                         step=asset_type)
            try:
                by_type[asset_type] = await mcp_client.call(
                    client, "networth_holdings", {"asset_type": asset_type})
            except FetchError as exc:
                # One asset class failing should not cost the other five.
                # It still counts: the synthesised row from the snapshot
                # keeps that money in the total.
                print(f"  (no holdings for {asset_type}: {exc.message})", flush=True)

        snapshot = normalize.snapshot(
            {"networth_snapshot": overall, "holdings": by_type},
            as_of=date.today().isoformat(),
            fetched_at=datetime.now().isoformat(timespec="seconds"))

        if config.ENRICH and MF_DETAILS_TOOL in available:
            write_status("enriching", "Filling in fund detail…")
            await _enrich(client, snapshot)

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
        message += f"  \u00b7  {mismatch}"
    # fetch_runs counts rows added / rows saved; for a snapshot source both
    # are the holdings this run wrote.
    return message, saved, saved


async def _enrich(client, snapshot: dict) -> None:
    """A fund's category and house, ten at a time.

    Best effort by design: the portfolio is already complete without it,
    and a rate limit should cost a category, not the fetch. `fund_ids`
    is a comma-separated string, not a list — the server rejects a list
    outright — and the id it wants is the same `investment_code` the
    holdings row carried.
    """
    funds = [h for h in snapshot["holdings"] if h["kind"] == "mf" and h.get("ind_key")]
    for start in range(0, len(funds), config.ENRICH_BATCH):
        batch = funds[start:start + config.ENRICH_BATCH]
        try:
            payload = await mcp_client.call(
                client, MF_DETAILS_TOOL,
                {"fund_ids": ",".join(str(h["ind_key"]) for h in batch)})
        except FetchError as exc:
            print(f"  (skipping {MF_DETAILS_TOOL}: {exc.message})", flush=True)
            return
        _apply_fund_details(batch, payload)
        snapshot.setdefault("raw", {})[f"{MF_DETAILS_TOOL}:{start}"] = payload


def _apply_fund_details(batch: list[dict], payload) -> None:
    """Match each answer back to the fund it was asked about, on the id
    both sides carry. The response nests one level deeper than it looks:
    data[] of {fund_id, data: {fund_detail: {...}}}."""
    by_id: dict[str, dict] = {}
    for entry in normalize.rows(payload, "data", "funds"):
        fund_id = normalize.pick(entry, "fund_id", "fundId", "id")
        detail = normalize.pick(entry, "data")
        if isinstance(detail, dict):
            detail = normalize.pick(detail, "fund_detail", "fundDetail") or detail
        if fund_id and isinstance(detail, dict):
            by_id[str(fund_id).strip()] = detail

    for fund in batch:
        detail = by_id.get(str(fund["ind_key"]).strip())
        if not detail:
            continue
        category = normalize.pick(detail, "category", "schemeCategory", "sub_category")
        if category:
            fund["category"] = normalize._title(category)
        ranking = normalize.pick(detail, "ind_ranking")
        if isinstance(ranking, dict):
            # "Equity" / "flexi cap" — the house's own grouping, which is
            # what the overlap line counts.
            fund["category"] = fund["category"] or normalize._title(
                normalize.pick(ranking, "ranking_sub_category", "ranking_category") or "")
        short = normalize.pick(detail, "fund_app_short_name", "name")
        if short:
            # "DEMO Flexi Cap Fund" rather than "DEMO Flexi Cap Fund
            # -Direct Plan - Growth Option": the plan and the option are
            # the same on every row and only cost the name its width.
            fund["name"] = str(short).strip()
            fund["amc"] = fund["amc"] or str(short).strip().split()[0]
        nav = normalize.number(normalize.pick(detail, "nav"))
        if nav and fund.get("units"):
            fund["price"] = nav


def _rupees(amount) -> str:
    return "?" if amount is None else f"₹{amount:,.0f}"


def run():
    """guard.run_main wants a plain callable; the MCP client is async."""
    return asyncio.run(_fetch())


if __name__ == "__main__":
    sys.exit(run_main(run, write_status, "INDMONEY", config.OUTPUT_DIR))
