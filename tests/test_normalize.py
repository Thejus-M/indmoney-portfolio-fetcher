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


class HoldingTests(unittest.TestCase):
    def test_a_fund_row_maps_whole(self):
        h = normalize.holding({
            "schemeName": "Parag Parikh Flexi Cap", "assetType": "MUTUAL_FUND",
            "isin": "inf879o01019", "units": 1234.567, "nav": 89.1234,
            "investedValue": 95000, "currentValue": 110045.67, "xirr": 17.4,
            "amcName": "PPFAS", "schemeCategory": "Flexi Cap", "broker": "INDmoney",
        })
        self.assertEqual(h["id"], "MF|INF879O01019")
        self.assertEqual(h["kind"], "mf")
        self.assertEqual(h["name"], "Parag Parikh Flexi Cap")
        self.assertEqual(h["category"], "Flexi Cap")
        self.assertEqual(h["xirr"], 17.4)
        self.assertEqual(h["pnl"], round(110045.67 - 95000, 2))
        self.assertAlmostEqual(h["avg_cost"], round(95000 / 1234.567, 4))

    def test_a_stock_row_keeps_its_exchange_in_the_key(self):
        h = normalize.holding({"name": "HDFC Bank", "type": "STOCK", "symbol": "hdfcbank",
                               "exchange": "nse", "quantity": 12, "ltp": 701.67, "avgPrice": 650})
        self.assertEqual(h["id"], "EQ|NSE|HDFCBANK")
        self.assertEqual(h["kind"], "equity")
        self.assertEqual(h["value"], round(12 * 701.67, 2))
        self.assertEqual(h["invested"], 7800.0)

    def test_a_us_holding_defaults_to_dollars(self):
        h = normalize.holding({"name": "Apple", "assetClass": "US_STOCKS", "ticker": "aapl",
                               "quantity": 3, "currentPrice": 210.5})
        self.assertEqual((h["id"], h["kind"], h["currency"]), ("US|AAPL", "us_equity", "USD"))

    def test_an_unknown_asset_class_is_other_not_a_guess(self):
        h = normalize.holding({"name": "Something", "assetType": "WIDGETS", "currentValue": 10})
        self.assertEqual(h["kind"], "other")

    def test_a_row_without_a_name_is_not_a_holding(self):
        self.assertIsNone(normalize.holding({"currentValue": 100}))


class SnapshotTests(unittest.TestCase):
    def payload(self, **extra):
        return {
            "networth_holdings": {"holdings": [
                {"schemeName": "Fund A", "assetType": "MUTUAL_FUND", "isin": "INF001",
                 "units": 100, "nav": 110, "investedValue": 9000},
                {"name": "HDFC Bank", "assetType": "STOCK", "symbol": "HDFCBANK",
                 "exchange": "NSE", "quantity": 10, "ltp": 700, "avgPrice": 600},
            ]},
            "networth_snapshot": {"netWorth": "₹18,000", "totalLiabilities": 0},
            **extra,
        }

    def test_builds_a_snapshot_record_snapshot_can_take(self):
        snap = normalize.snapshot(self.payload(), as_of="2026-10-23")
        self.assertEqual(snap["as_of"], "2026-10-23")
        self.assertEqual(len(snap["holdings"]), 2)
        self.assertEqual(snap["totals"]["value"], 11000 + 7000)
        self.assertEqual(snap["totals"]["invested"], 9000 + 6000)
        self.assertEqual(snap["totals"]["net_worth"], 18000.0)
        self.assertEqual(snap["totals"]["pnl"], 3000.0)

    def test_allocation_falls_back_to_the_holdings_when_the_tool_said_nothing(self):
        snap = normalize.snapshot(self.payload(), as_of="2026-10-23")
        self.assertEqual([b["bucket"] for b in snap["allocation"]], ["Mutual funds", "Stocks"])
        self.assertEqual(sum(b["pct"] for b in snap["allocation"]), 100.0)

    def test_the_allocation_tool_wins_when_it_answers(self):
        snap = normalize.snapshot(self.payload(networth_allocation_breakdown={
            "allocation": [{"assetClass": "Equity", "value": 7000, "percentage": 38.89},
                           {"assetClass": "Mutual funds", "value": 11000, "percentage": 61.11}]}),
            as_of="2026-10-23")
        self.assertEqual(snap["allocation"][0]["bucket"], "Equity")

    def test_two_lines_of_one_folio_become_one_holding(self):
        snap = normalize.snapshot({"networth_holdings": [
            {"schemeName": "Fund A", "assetType": "MUTUAL_FUND", "isin": "INF001",
             "units": 60, "nav": 100, "investedValue": 5000},
            {"schemeName": "Fund A", "assetType": "MUTUAL_FUND", "isin": "INF001",
             "units": 40, "nav": 100, "investedValue": 3000},
        ]}, as_of="2026-10-23")
        self.assertEqual(len(snap["holdings"]), 1)
        self.assertEqual(snap["holdings"][0]["units"], 100)
        self.assertEqual(snap["holdings"][0]["invested"], 8000)
        self.assertEqual(snap["holdings"][0]["value"], 10000)

    def test_the_same_fund_at_two_brokers_stays_two_holdings(self):
        snap = normalize.snapshot({"networth_holdings": [
            {"schemeName": "Fund A", "assetType": "MUTUAL_FUND", "isin": "INF001",
             "units": 60, "nav": 100, "investedValue": 5000, "broker": "Zerodha"},
            {"schemeName": "Fund A", "assetType": "MUTUAL_FUND", "isin": "INF001",
             "units": 40, "nav": 100, "investedValue": 3000, "broker": "INDmoney"},
        ]}, as_of="2026-10-23")
        self.assertEqual(len(snap["holdings"]), 2)

    def test_an_unreadable_response_fails_rather_than_saving_nothing(self):
        with self.assertRaises(FetchError) as caught:
            normalize.snapshot({"networth_holdings": {"unexpected": "shape"}})
        self.assertIn("indmoney-probe", caught.exception.message)

    def test_rows_it_could_not_read_are_counted_not_hidden(self):
        snap = normalize.snapshot({"networth_holdings": [
            {"schemeName": "Fund A", "isin": "INF001", "units": 100, "nav": 110, "investedValue": 9000},
            {"somethingElse": True},
        ]}, as_of="2026-10-23")
        self.assertEqual(snap["skipped"], 1)


if __name__ == "__main__":
    unittest.main()
