"""Offline tests for the MCP response mapping:
  .venv/bin/python -m unittest discover -s tests

No network and no token: every payload here is synthetic. The point is
that the mapping survives the server renaming a field or nesting a list
one level deeper, because it will, and that it never quietly produces an
empty portfolio when it does.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import normalize  # noqa: E402
from src.guard import FetchError  # noqa: E402


class NumberTests(unittest.TestCase):
    def test_reads_plain_numbers_and_rupee_strings(self):
        self.assertEqual(normalize.number(1234.5), 1234.5)
        self.assertEqual(normalize.number("₹1,23,456.78"), 123456.78)
        self.assertEqual(normalize.number("- ₹3,610.00"), -3610.0)
        self.assertEqual(normalize.number("(2,000)"), -2000.0)

    def test_reads_indian_short_forms(self):
        self.assertEqual(normalize.number("1.2L"), 120000.0)
        self.assertEqual(normalize.number("2.5 Cr"), 25000000.0)

    def test_nothing_readable_is_none_not_zero(self):
        self.assertIsNone(normalize.number(None))
        self.assertIsNone(normalize.number(""))
        self.assertIsNone(normalize.number("not a number"))
        self.assertIsNone(normalize.number(True))


class PickTests(unittest.TestCase):
    def test_matches_across_naming_styles(self):
        row = {"current_value": 10, "schemeName": "X"}
        self.assertEqual(normalize.pick(row, "currentValue"), 10)
        self.assertEqual(normalize.pick(row, "scheme_name"), "X")

    def test_empty_counts_as_absent_so_the_next_candidate_wins(self):
        self.assertEqual(normalize.pick({"name": "", "title": "Real"}, "name", "title"), "Real")


class RowsTests(unittest.TestCase):
    def test_finds_the_list_however_it_is_wrapped(self):
        for payload in ([{"a": 1}],
                        {"holdings": [{"a": 1}]},
                        {"data": {"rows": [{"a": 1}]}},
                        {"results": [{"a": 1}]}):
            self.assertEqual(normalize.rows(payload), [{"a": 1}], payload)

    def test_groups_by_asset_class_are_flattened_with_their_label(self):
        out = normalize.rows({"mutualFunds": [{"name": "A"}], "stocks": [{"name": "B"}]})
        self.assertEqual({r["_group"] for r in out}, {"mutualFunds", "stocks"})


# A holdings row exactly as the live server shapes it, with the figures
# replaced. Taken from bin/indmoney-probe networth_holdings, not from the
# vendor's page, which documents none of these names.
def mf_row(**extra):
    row = {
        "investment_code": "1001",
        "investment": "DEMO Flexi Cap Fund -Direct Plan - Growth Option",
        "asset_type": "MF",
        "assetclass_l2": "equity",
        "invested_amount": 21500.25,
        "market_value": 21693.15,
        "holding_percent": 9.3,
        "total_pnl": 192.90,
        "pnl_per": 0.90,
        "total_units": 123.4567,
        "unit_price": 183.8213,
        "broker": None,
        "market_cap": None,
        "one_day_change": 38.6,
        "one_day_change_percentage": 0.18,
    }
    row.update(extra)
    return row


def stock_row(**extra):
    return mf_row(investment_code="INDS00001", investment="Acme Motors Ltd",
                  asset_type="STOCK", broker="Groww", market_cap="large",
                  total_units=12.0, unit_price=701.67, market_value=8420.04,
                  invested_amount=7800.0, **extra)


def networth(investments=None, assets=None, **extra):
    payload = {
        "total_invested": 231400.35,
        "total_current_value": 228930.15,
        "total_networth": 228930.15,
        "investments": investments if investments is not None else [
            {"asset_type": "MF", "invested_value": 21500.25, "current_value": 21693.15,
             "return": 192.90, "return_percentage": 0.90, "progress_value_percentage": 9.3},
            {"asset_type": "STOCK", "invested_value": 7800.0, "current_value": 8420.04,
             "return": 620.04, "return_percentage": 7.95, "progress_value_percentage": 3.45},
        ],
        "assets": assets if assets is not None else [
            {"assetclass_l2": "Equity", "current_value": 30113.19,
             "progress_value_percentage": 58.104},
            {"assetclass_l2": "Retirement", "current_value": 19000.0,
             "progress_value_percentage": 37.215},
        ],
        "sector": [],
        "market_cap": [{"market_cap": "Large Cap", "current_value": 8420.04}],
        "liabilities": {"total_loan_balance": 1000.0, "total_credit_card_due": 500.0,
                        "total": 1500.0, "loans": []},
    }
    payload.update(extra)
    return payload


class HoldingTests(unittest.TestCase):
    def test_a_fund_row_maps_whole(self):
        h = normalize.holding(mf_row())
        self.assertEqual(h["id"], "MF|1001")
        self.assertEqual(h["kind"], "mf")
        self.assertEqual(h["name"], "DEMO Flexi Cap Fund -Direct Plan - Growth Option")
        self.assertEqual(h["units"], 123.4567)
        self.assertEqual(h["price"], 183.8213)
        self.assertEqual(h["invested"], 21500.25)
        self.assertEqual(h["value"], 21693.15)
        self.assertEqual(h["pnl"], 192.90)
        self.assertEqual(h["day_change"], 38.6)
        self.assertEqual(h["ind_key"], "1001")
        self.assertEqual(h["broker"], "")
        self.assertIsNone(h["category"])          # fills in from get_mf_funds_details

    def test_a_stock_row_keeps_its_broker_and_cap_bucket(self):
        h = normalize.holding(stock_row())
        self.assertEqual(h["id"], "STOCK|INDS00001")
        self.assertEqual(h["kind"], "equity")
        self.assertEqual(h["broker"], "Groww")
        self.assertEqual(h["category"], "Large Cap")   # the only category a stock gets

    def test_a_us_holding_is_its_own_kind(self):
        h = normalize.holding(mf_row(asset_type="US_STOCK", investment_code="US123",
                                     investment="Spotify"))
        self.assertEqual((h["id"], h["kind"]), ("US_STOCK|US123", "us_equity"))

    def test_seven_decimal_units_are_not_rounded_on_the_way_in(self):
        h = normalize.holding(mf_row(total_units=0.0071234))
        self.assertEqual(h["units"], 0.0071234)

    def test_an_unknown_asset_type_is_other_rather_than_a_guess(self):
        h = normalize.holding(mf_row(asset_type="WIDGETS", assetclass_l2="widgets"))
        self.assertEqual(h["kind"], "other")

    def test_a_row_without_a_name_is_not_a_holding(self):
        self.assertIsNone(normalize.holding({"market_value": 100}))

    def test_a_missing_figure_is_worked_out_from_the_others(self):
        h = normalize.holding(mf_row(market_value=None, total_pnl=None, pnl_per=None))
        self.assertEqual(h["value"], round(123.4567 * 183.8213, 2))
        self.assertEqual(h["pnl"], round(h["value"] - 21500.25, 2))


class AssetTypeTests(unittest.TestCase):
    def test_only_asset_types_with_money_in_them_are_fetched(self):
        payload = networth(investments=[
            {"asset_type": "MF", "current_value": 100.0},
            {"asset_type": "CRYPTO", "current_value": 0},
            {"asset_type": "FD"},
        ])
        self.assertEqual([t for t, _ in normalize.held_asset_types(payload)], ["MF"])

    def test_the_snapshot_s_name_maps_to_the_tool_s_name(self):
        self.assertEqual(normalize.ASSET_TYPES["STOCK"][0], "IND_STOCK")
        self.assertIsNone(normalize.ASSET_TYPES["US_STOCK_WALLET"][0])

    def test_an_asset_type_with_no_holdings_call_still_stands_in(self):
        row = {"asset_type": "US_STOCK_WALLET", "current_value": 642.0, "invested_value": 640.0}
        stand_in = normalize.synthetic_holding("US_STOCK_WALLET", row)
        self.assertEqual(stand_in["name"], "US wallet")
        self.assertEqual((stand_in["kind"], stand_in["value"], stand_in["pnl"]), ("cash", 642.0, 2.0))

    def test_an_empty_stand_in_is_no_row_at_all(self):
        self.assertIsNone(normalize.synthetic_holding("SA", {"current_value": 0}))


class SnapshotTests(unittest.TestCase):
    def payload(self, **extra):
        base = {
            "networth_snapshot": networth(),
            "holdings": {
                "MF": {"holdings": [mf_row()], "asset_summary": {}},
                "IND_STOCK": {"holdings": [stock_row()], "positions": None},
            },
        }
        base.update(extra)
        return base

    def test_holdings_from_every_asset_type_are_stitched_together(self):
        snap = normalize.snapshot(self.payload(), as_of="2026-10-24")
        self.assertEqual(sorted(h["id"] for h in snap["holdings"]),
                         ["MF|1001", "STOCK|INDS00001"])
        self.assertEqual(snap["as_of"], "2026-10-24")

    def test_totals_come_from_the_server_and_the_rows_are_added_up_too(self):
        snap = normalize.snapshot(self.payload(), as_of="2026-10-24")
        self.assertEqual(snap["totals"]["net_worth"], 228930.15)
        self.assertEqual(snap["totals"]["liabilities"], 1500.0)
        self.assertEqual(snap["totals"]["value"], 228930.15)       # server's own figure wins
        self.assertEqual(snap["totals"]["day_change"], round(38.6 + 38.6, 2))

    def test_the_allocation_comes_free_with_the_snapshot(self):
        snap = normalize.snapshot(self.payload(), as_of="2026-10-24")
        self.assertEqual([b["bucket"] for b in snap["allocation"]], ["Equity", "Retirement"])
        self.assertEqual(snap["allocation"][0]["pct"], 58.104)

    def test_without_an_allocation_the_holdings_supply_one(self):
        snap = normalize.snapshot(self.payload(networth_snapshot=networth(assets=[])),
                                  as_of="2026-10-24")
        self.assertEqual([b["bucket"] for b in snap["allocation"]], ["Mutual funds", "Stocks"])
        self.assertEqual(round(sum(b["pct"] for b in snap["allocation"])), 100)

    def test_money_with_no_itemised_holdings_still_reaches_the_total(self):
        payload = self.payload(networth_snapshot=networth(investments=[
            {"asset_type": "MF", "current_value": 21693.15, "invested_value": 21500.25},
            {"asset_type": "US_STOCK_WALLET", "current_value": 642.0, "invested_value": 642.0},
        ]))
        snap = normalize.snapshot(payload, as_of="2026-10-24")
        names = {h["name"] for h in snap["holdings"]}
        self.assertIn("US wallet", names)

    def test_two_lines_of_one_folio_become_one_holding(self):
        payload = self.payload(holdings={"MF": {"holdings": [
            mf_row(total_units=60.0, invested_amount=5000.0, market_value=6000.0),
            mf_row(total_units=40.0, invested_amount=3000.0, market_value=4000.0),
        ]}})
        snap = normalize.snapshot(payload, as_of="2026-10-24")
        mf = [h for h in snap["holdings"] if h["id"] == "MF|1001"]
        self.assertEqual(len(mf), 1)
        self.assertEqual((mf[0]["units"], mf[0]["invested"], mf[0]["value"]), (100.0, 8000.0, 10000.0))

    def test_the_same_fund_at_two_brokers_stays_two_holdings(self):
        payload = self.payload(holdings={"MF": {"holdings": [
            mf_row(broker="Zerodha"), mf_row(broker="INDmoney"),
        ]}})
        snap = normalize.snapshot(payload, as_of="2026-10-24")
        # (The snapshot also lists STOCK, which this payload does not
        # itemise, so a stand-in row for it comes along too.)
        folios = [h for h in snap["holdings"] if h["id"] == "MF|1001"]
        self.assertEqual(sorted(h["broker"] for h in folios), ["INDmoney", "Zerodha"])

    def test_an_unreadable_response_fails_rather_than_saving_nothing(self):
        with self.assertRaises(FetchError) as caught:
            normalize.snapshot({"networth_snapshot": {}, "holdings": {"MF": {"nope": 1}}})
        self.assertIn("indmoney-probe", caught.exception.message)

    def test_rows_it_could_not_read_are_counted_not_hidden(self):
        payload = self.payload(holdings={"MF": {"holdings": [mf_row(), {"junk": True}]}})
        self.assertEqual(normalize.snapshot(payload, as_of="2026-10-24")["skipped"], 1)

    def test_every_response_is_kept_verbatim(self):
        snap = normalize.snapshot(self.payload(), as_of="2026-10-24")
        self.assertIn("networth_snapshot", snap["raw"])
        self.assertIn("holdings", snap["raw"])


if __name__ == "__main__":
    unittest.main()
