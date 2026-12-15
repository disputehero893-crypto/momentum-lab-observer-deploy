"""Offline coverage for momentum/forex_observation.py (GET-only OANDA practice quotes).

Tests only. Every pricing response is an invented dict; providers are local
stubs and the clock is a fixed lambda. No OANDA client is constructed, no
token is read, no socket is opened, and the module has no order route.
"""
from datetime import datetime, timezone
from decimal import Decimal
import json
import unittest

from momentum.forex_observation import (
    ForexWatchCollector, _price, build_forex_watch, forex_watch_summary, sanitize_forex_watch,
)
from momentum.oanda import OandaPracticeDisabled, OandaPracticeError

PAIR = ("EUR/USD",)
SOURCE = "2026-10-19T13:30:04Z"
RECEIVED = "2026-10-19T13:30:05Z"
COLLECTED = "2026-10-19T13:30:06Z"
NOW = "2026-10-19T13:30:07Z"


def entry(bid="1.1000", ask="1.1002", *, at=SOURCE, instrument="EUR_USD", tradeable=True, **extra):
    value = {"instrument": instrument, "tradeable": tradeable, "time": at,
             "bids": [{"price": bid}], "asks": [{"price": ask}]}
    value.update(extra)
    return value


def build(*entries, pairs=PAIR, received=RECEIVED, collected=COLLECTED, max_age=60):
    return build_forex_watch({"prices": list(entries)}, pairs, received_at=received,
                             collected_at=collected, max_age_seconds=max_age)


def row(report, index=0):
    return report["rows"][index]


class PriceTests(unittest.TestCase):
    def test_canonical_forms(self):
        self.assertEqual(_price("1.10000"), "1.1")
        self.assertEqual(_price("150"), "150")
        self.assertEqual(_price(Decimal("0.5")), "0.5")
        self.assertEqual(_price("1" + "0" * 18), "1" + "0" * 18)  # exactly 1e18 allowed

    def test_refusals(self):
        for value in (1.1, 1, None, True, b"1.1"):
            with self.assertRaisesRegex(ValueError, "Expected exact decimal price"):
                _price(value)
        for value in ("", "-1", "1e5", " 1", "1.", ".5", "NaN", "Infinity", "1" * 20,
                      "1." + "1" * 19, "1" * 19 + "." + "1" * 19):
            with self.assertRaisesRegex(ValueError, "Invalid forex quote"):
                _price(value)

    def test_zero_and_above_cap_collapse_to_invalid_quote(self):
        # Inner ValueError("Invalid quote") is re-raised as the fixed message.
        for value in ("0", "0.000", "1000000000000000001", "9" * 19):
            with self.assertRaisesRegex(ValueError, "^Invalid forex quote$"):
                _price(value)


class BuildTests(unittest.TestCase):
    def test_fresh_row_and_ladder_best_prices(self):
        e = entry(bids=[{"price": "1.0999"}, {"price": "1.1000"}],
                  asks=[{"price": "1.1003"}, {"price": "1.1002"}])
        r = build(e)
        self.assertEqual(row(r)["status"], "fresh")
        self.assertEqual((row(r)["bid"], row(r)["ask"]), ("1.1", "1.1002"))  # canonical, trailing zeros dropped
        self.assertFalse(r["execution_enabled"])
        self.assertTrue(r["observation_only"])

    def test_freshness_bound_validation(self):
        for bad in (0, 121, True, 60.0, "60"):
            with self.assertRaisesRegex(ValueError, "freshness bound"):
                build(entry(), max_age=bad)
        self.assertEqual(build(entry(), max_age=1)["max_age_seconds"], 1)
        self.assertEqual(build(entry(), max_age=120)["max_age_seconds"], 120)

    def test_pairs_validation(self):
        for pairs in ((), "EUR/USD", ("EUR/USD",) * 2, ("AAPL",), tuple(["EUR/USD"] * 11)):
            with self.assertRaises(ValueError):
                build(entry(), pairs=pairs)

    def test_receipt_after_collection_refused(self):
        with self.assertRaisesRegex(ValueError, "Receipt is after collection"):
            build(entry(), received=COLLECTED, collected=RECEIVED)

    def test_malformed_entries_are_skipped_then_pair_missing(self):
        r = build("junk", None, {"instrument": 5}, {"no": "instrument"})
        self.assertEqual((row(r)["status"], row(r)["error_code"]), ("missing", "pair_missing"))

    def test_non_dict_ladder_level(self):
        r = build(entry(bids=["1.1"]))
        self.assertEqual((row(r)["status"], row(r)["error_code"]), ("error", "quote_invalid"))
        for ladder in ([], "x", [{"price": "1.1"}] * 101, [{"price": 1.1}]):
            r = build(entry(asks=ladder))
            self.assertEqual(row(r)["error_code"], "quote_invalid", ladder)

    def test_bad_or_future_source_time(self):
        for at in (None, "2026-10-19", "2026-10-19T13:30:04", "not a time", "2026-10-19T13:30:06Z"):
            r = build(entry(at=at))
            self.assertEqual((row(r)["status"], row(r)["error_code"]),
                             ("error", "quote_timestamp_invalid"), at)
            self.assertIsNone(row(r)["bid"])

    def test_stale_boundary(self):
        # collected - source = 2s; stale only when strictly greater than max_age.
        self.assertEqual(row(build(entry(), max_age=2))["status"], "fresh")
        stale = row(build(entry(), max_age=1))
        self.assertEqual((stale["status"], stale["error_code"]), ("stale", "quote_stale"))
        self.assertEqual(stale["bid"], "1.1")

    def test_duplicate_nontradeable_and_crossed(self):
        r = build(entry(), entry())
        self.assertEqual((row(r)["status"], row(r)["error_code"]), ("error", "quote_invalid"))
        for tradeable in (False, None, "true", 1):
            r = build(entry(tradeable=tradeable))
            self.assertEqual((row(r)["status"], row(r)["error_code"]), ("missing", "quote_missing"))
        r = build(entry(bid="1.2", ask="1.1"))
        self.assertEqual((row(r)["status"], row(r)["error_code"]), ("error", "quote_invalid"))
        r = build(entry(bid="1.1", ask="1.1"))  # locked (bid == ask) is accepted
        self.assertEqual(row(r)["status"], "fresh")

    def test_non_dict_raw_and_oversized_list(self):
        for raw in (None, [], {"prices": [entry()] * 51}):
            r = build_forex_watch(raw, PAIR, received_at=RECEIVED, collected_at=COLLECTED)
            self.assertEqual(row(r)["error_code"], "market_data_unavailable")


def published(**overrides):
    report = build(entry())
    report.update(overrides)
    return report


class SanitizeTests(unittest.TestCase):
    def clean(self, report, now=NOW, max_age=60, pairs=PAIR):
        return sanitize_forex_watch(report, allowed_pairs=pairs, now=now, max_age_seconds=max_age)

    def test_round_trip_and_late_staleness(self):
        out = self.clean(published())
        self.assertEqual(row(out)["status"], "fresh")
        late = self.clean(published(), now="2026-10-19T13:31:05Z")
        self.assertEqual((row(late)["status"], row(late)["error_code"]), ("stale", "quote_stale"))

    def test_configured_freshness_validation(self):
        for bad in (0, 121, True):
            with self.assertRaisesRegex(ValueError, "configured forex freshness"):
                self.clean(published(), max_age=bad)

    def test_envelope_identity(self):
        for override in ({"schema_version": "2"}, {"asset_class": "equity"}, {"source": "oanda_live"},
                         {"observation_only": False}, {"execution_enabled": True},
                         {"max_age_seconds": 30}, {"requested_pairs": ["GBP/USD"]},
                         {"rows": "x"}, {"rows": []}):
            with self.assertRaisesRegex(ValueError, "envelope"):
                self.clean(published(**override))
        with self.assertRaisesRegex(ValueError, "envelope"):
            self.clean(["not a report"])

    def test_future_collection(self):
        with self.assertRaisesRegex(ValueError, "Future forex collection"):
            self.clean(published(), now=RECEIVED)

    def test_row_identity_and_codes(self):
        for change in ({"pair": "GBP/USD"}, {"status": "live"}, {"error_code": "secret"}):
            report = published()
            row(report).update(change)
            with self.assertRaisesRegex(ValueError, "identity or status"):
                self.clean(report)
        report = published()
        report["rows"] = ["junk"]
        with self.assertRaisesRegex(ValueError, "identity or status"):
            self.clean(report)

    def test_receipt_after_collection(self):
        report = published()
        row(report)["received_at"] = NOW
        with self.assertRaisesRegex(ValueError, "receipt order"):
            self.clean(report, now="2026-10-19T13:30:08Z")

    def test_fresh_and_stale_error_codes(self):
        report = published()
        row(report)["error_code"] = "quote_stale"
        with self.assertRaisesRegex(ValueError, "freshness error code"):
            self.clean(report)
        report = published()
        row(report)["status"] = "stale"
        with self.assertRaisesRegex(ValueError, "freshness error code"):
            self.clean(report)

    def test_crossed_and_bad_prices(self):
        report = published()
        row(report)["bid"] = "1.2"
        with self.assertRaisesRegex(ValueError, "Crossed forex quote"):
            self.clean(report)
        report = published()
        row(report)["ask"] = 1.2
        with self.assertRaises(ValueError):
            self.clean(report)

    def test_source_receipt_order(self):
        report = published()
        row(report)["received_at"] = None
        with self.assertRaisesRegex(ValueError, "source/receipt order"):
            self.clean(report)
        report = published()
        row(report)["source_at"] = "2026-10-19T13:30:05.5Z"
        row(report)["received_at"] = "2026-10-19T13:30:05Z"
        with self.assertRaisesRegex(ValueError, "source/receipt order"):
            self.clean(report)

    def error_row(self, status, code, **extra):
        report = published()
        row(report).update({"status": status, "error_code": code, "bid": None, "ask": None,
                            "source_at": None, **extra})
        return report

    def test_missing_and_error_rows(self):
        for status, code in (("missing", "pair_missing"), ("missing", "pair_invalid"),
                             ("missing", "quote_missing"), ("error", "quote_invalid"),
                             ("error", "quote_timestamp_invalid"), ("error", "market_data_unavailable")):
            out = self.clean(self.error_row(status, code))
            self.assertEqual((row(out)["status"], row(out)["error_code"]), (status, code))
            self.assertIsNone(row(out)["bid"])
        out = self.clean(self.error_row("error", "market_data_unavailable", received_at=None))
        self.assertIsNone(row(out)["received_at"])
        for code in (None, "quote_invalid", "quote_stale"):
            with self.assertRaisesRegex(ValueError, "missing code"):
                self.clean(self.error_row("missing", code))
        for code in (None, "pair_missing", "quote_stale"):
            with self.assertRaisesRegex(ValueError, "forex error code"):
                self.clean(self.error_row("error", code))
        for field in ("bid", "ask", "source_at"):
            with self.assertRaisesRegex(ValueError, "cannot carry prices"):
                self.clean(self.error_row("error", "quote_invalid", **{field: "1.1"}))


class SummaryTests(unittest.TestCase):
    def test_summary_has_no_prices(self):
        summary = forex_watch_summary(build(entry()))
        self.assertEqual(summary["statuses"], ["fresh"])
        self.assertNotIn("1.1002", json.dumps(summary))
        self.assertNotIn("bid", json.dumps(summary))
        self.assertIsNone(forex_watch_summary("x"))
        odd = forex_watch_summary({"rows": ["junk", {"status": "stale"}], "requested_pairs": None})
        self.assertEqual(odd["statuses"], ["error", "stale"])
        self.assertEqual(odd["requested_pairs"], [])
        self.assertEqual(forex_watch_summary({"rows": "x"})["statuses"], [])


class CollectorTests(unittest.TestCase):
    T = datetime(2026, 10, 19, 13, 30, 5, tzinfo=timezone.utc)

    def test_max_age_validation(self):
        for bad in (0, 121, True, 1.5):
            with self.assertRaisesRegex(ValueError, "Invalid max age"):
                ForexWatchCollector(object(), pairs=PAIR, max_age_seconds=bad)

    def test_latest_prices_fallback_and_disabled_provider(self):
        class Legacy:
            def latest_prices(self, pairs):
                return {"prices": [entry()]}
        r = ForexWatchCollector(Legacy(), pairs=PAIR, clock=lambda: self.T).collect()
        self.assertEqual(row(r)["status"], "fresh")

        class Disabled:
            def pricing(self, pairs):
                raise OandaPracticeDisabled("off")
        r = ForexWatchCollector(Disabled(), pairs=PAIR, clock=lambda: self.T).collect()
        self.assertEqual(row(r)["error_code"], "market_data_unavailable")

    def test_default_clock_is_utc_now(self):
        collector = ForexWatchCollector(object(), pairs=PAIR)
        self.assertIsNotNone(collector.clock().tzinfo)

    def test_unexpected_provider_error_propagates(self):
        # Pinned, not fixed: only OandaPracticeError/Disabled are absorbed. Any
        # other provider exception escapes collect() even though the class
        # docstring says equity cycles continue if this fails (callers must catch).
        class Broken:
            def pricing(self, pairs):
                raise OSError("boom")
        with self.assertRaises(OSError):
            ForexWatchCollector(Broken(), pairs=PAIR, clock=lambda: self.T).collect()

    def test_clock_stepping_backwards_raises(self):
        # Pinned, not fixed: received and collected are two separate clock reads;
        # a clock that steps backwards between them raises ValueError from collect().
        ticks = iter([self.T, datetime(2026, 10, 19, 13, 30, 4, tzinfo=timezone.utc)])

        class Ok:
            def pricing(self, pairs):
                return {"prices": [entry()]}
        with self.assertRaisesRegex(ValueError, "Receipt is after collection"):
            ForexWatchCollector(Ok(), pairs=PAIR, clock=lambda: next(ticks)).collect()


if __name__ == "__main__":
    unittest.main()
