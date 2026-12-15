"""Offline edge cases for the paper AI execution-learning memory (momentum.trade_learning).

Paper only and never an entry gate: a temp-directory SQLite file, in-memory
fill/ledger dicts, no client, no sockets, no keys, no orders.
"""
from datetime import datetime, timezone
from decimal import Decimal as D
import json
import sqlite3
import tempfile
import unittest

from momentum import trade_learning as tl
from momentum.trade_learning import ExecutionLearningMemory
from test_trade_learning import fill, match


class HelperTests(unittest.TestCase):
    def test_stamp_accepts_aware_datetime_and_refuses_naive(self):
        aware = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(tl._stamp(aware), "2026-12-05T09:00:00+00:00")
        for naive in (datetime(2026, 12, 5, 9, 0), "2026-12-05T09:00:00"):
            with self.subTest(naive=naive), self.assertRaisesRegex(ValueError, "invalid_evidence_timestamp"):
                tl._stamp(naive)

    def test_market_aliases(self):
        self.assertEqual(tl._market("FX"), "forex")
        self.assertEqual(tl._market("forex"), "forex")
        self.assertEqual(tl._market("us_equity"), "stocks")
        self.assertEqual(tl._market("cryptocurrency"), "crypto")
        self.assertEqual(tl._market(None, "BTC/USD"), "crypto")
        self.assertEqual(tl._market("unknown", "AAPL"), "stocks")

    def test_symbol_normalization_and_refusals(self):
        self.assertEqual(tl._symbol(" btcusd ", "crypto"), "BTC/USD")
        self.assertEqual(tl._symbol("BTC/USD", "crypto"), "BTC/USD")
        self.assertEqual(tl._symbol("aapl", "stocks"), "AAPL")
        for bad in ("", "   ", None, 7):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "invalid_evidence_symbol"):
                tl._symbol(bad)
        for bad, market in (("A" * 33, "stocks"), ("A" * 34 + "/USD", "crypto"), ("AA PL", "stocks"),
                            ("AAPL;DROP", None)):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "invalid_evidence_symbol"):
                tl._symbol(bad, market)
        # Crypto symbols get the longer bound.
        self.assertEqual(tl._symbol("A" * 32 + "/USD", "crypto"), "A" * 32 + "/USD")

    def test_safe_projection_types_depth_and_credentials(self):
        class Opaque:
            def __str__(self):
                return "opaque-value"
        value = {"price": D("1.50"), "nan": D("NaN"), "zero": D("0"), "at": datetime(2026, 12, 5, tzinfo=timezone.utc),
                 "obj": Opaque(), "f": 1.5, "inf": float("inf"), "fnan": float("nan"), "tuple": (1, "a"),
                 "API_KEY": "x", "auth_token": "x", "Password": "x", "client_secret": "x",
                 "Authorization": "x", "ok": True, "none": None}
        safe = tl._safe(value)
        self.assertEqual(safe["price"], "1.5")
        self.assertIsNone(safe["nan"])
        self.assertEqual(safe["zero"], "0")
        self.assertEqual(safe["at"], "2026-12-05T00:00:00+00:00")
        self.assertEqual(safe["obj"], "opaque-value")
        self.assertEqual(safe["f"], 1.5)
        self.assertIsNone(safe["inf"])
        self.assertIsNone(safe["fnan"])
        self.assertEqual(safe["tuple"], [1, "a"])
        for key in ("API_KEY", "auth_token", "Password", "client_secret", "Authorization"):
            self.assertNotIn(key, safe)
        # PINNED: the credential filter is a substring match, so harmless evidence keys
        # such as "next_page_token" or "max_tokens" are dropped from stored context too.
        self.assertEqual(tl._safe({"next_page_token": "p2", "max_tokens": 5, "keep": 1}), {"keep": 1})
        nested = current = {}
        for _ in range(15):
            current["n"] = {}
            current = current["n"]
        projected, depth = tl._safe(nested), 0
        while isinstance(projected, dict):
            projected, depth = projected["n"], depth + 1
        self.assertIsNone(projected)
        self.assertEqual(depth, 11)

    def test_prompt_projection_is_bounded(self):
        nested = current = {}
        for _ in range(10):
            current["n"] = {}
            current = current["n"]
        projected, depth = tl._prompt_value(nested), 0
        while isinstance(projected, dict):
            projected, depth = projected["n"], depth + 1
        self.assertIsNone(projected)
        self.assertEqual(depth, 7)
        wide = tl._prompt_value({"k%02d" % i: "x" * 2000 for i in range(40)})
        self.assertEqual(len(wide), 32)
        self.assertEqual(len(wide["k00"]), 1200)
        self.assertEqual(len(tl._prompt_value(list(range(40)))), 32)
        self.assertEqual(tl._prompt_value(5), 5)


class MemoryEdgeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.memory = ExecutionLearningMemory(self.folder.name)

    def rows(self, sql, params=()):
        db = sqlite3.connect(str(self.memory.path))
        try:
            return db.execute(sql, params).fetchall()
        finally:
            db.close()

    def one(self, record):
        return self.memory.record_confirmed_fills([record])

    def test_db_context_rolls_back_and_reraises(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with self.memory._db() as db:
                db.execute("INSERT INTO decisions VALUES('d1',NULL,NULL,'stocks',NULL,'{}')")
                raise RuntimeError("boom")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM decisions")[0][0], 0)

    def test_record_decision_refuses_non_dict_and_live_and_accepts_datetime(self):
        for bad in (None, [], "decision"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "invalid_decision_record"):
                self.memory.record_decision(bad)
        with self.assertRaisesRegex(ValueError, "live_learning_evidence_refused"):
            self.memory.record_decision({"environment": "live", "symbol": "AAPL"})
        result = self.memory.record_decision({"symbol": "ethusd", "asset_class": "crypto",
                                              "observed_at": datetime(2026, 12, 5, 15, tzinfo=timezone.utc)})
        self.assertTrue(result["recorded"])
        self.assertEqual(self.rows("SELECT symbol, market, observed_at FROM decisions"),
                         [("ETH/USD", "crypto", "2026-12-05T15:00:00+00:00")])
        # Same payload without an id -> same digest key, not a second row.
        again = self.memory.record_decision({"symbol": "ethusd", "asset_class": "crypto",
                                             "observed_at": datetime(2026, 12, 5, 15, tzinfo=timezone.utc)})
        self.assertFalse(again["recorded"])
        self.assertEqual(again["decision_id"], result["decision_id"])

    def test_confirmed_fills_must_be_a_list(self):
        for bad in (None, {"id": "x"}, "fills"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "confirmed_fills_must_be_records"):
                self.memory.record_confirmed_fills(bad)

    def test_per_row_rejections_are_isolated(self):
        cases = {
            "invalid_fill_record": "not-a-row",
            "fill_precedes_order_creation": fill("early", "buy", "1", "1", created_at="2026-12-05T16:00:00Z"),
            "fill_follows_broker_update": fill("late", "buy", "1", "1", updated_at="2026-12-05T14:00:00Z"),
            "invalid_fill_side": fill("side", "short", "1", "1"),
            "fill_order_identity_missing": dict(fill("x", "buy", "1", "1"), id=None, client_order_id=None),
        }
        good = fill("good", "buy", "1", "1")
        result = self.memory.record_confirmed_fills([*cases.values(), good])
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["rejected"], len(cases))
        self.assertEqual(sorted(result["errors"]), sorted(cases))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM fills")[0][0], 1)

    def test_conflicting_identities_across_two_orders(self):
        self.one(fill("A", "buy", "1", "1", client_order_id="client-A"))
        self.one(fill("B", "buy", "1", "1", client_order_id="client-B"))
        result = self.one(fill("A", "buy", "2", "1", client_order_id="client-B", minute=1))
        self.assertEqual(result["errors"], ["conflicting_order_identities"])

    def test_identity_must_match_symbol_broker_and_client(self):
        self.one(fill("A", "buy", "1", "1", client_order_id="client-A"))
        cases = [
            ("conflicting_order_identity", fill("A", "buy", "2", "1", symbol="ETH/USD", minute=1,
                                                client_order_id="client-A")),
            ("conflicting_order_identity", fill("A", "sell", "2", "1", minute=1, client_order_id="client-A")),
            ("conflicting_broker_order_id", fill("Z", "buy", "2", "1", minute=1, client_order_id="client-A")),
            ("conflicting_client_order_id", fill("A", "buy", "2", "1", minute=1, client_order_id="client-Z")),
        ]
        for expected, record in cases:
            with self.subTest(expected=expected, record=record["id"]):
                self.assertEqual(self.one(record)["errors"], [expected])
        self.assertEqual(self.rows("SELECT cumulative_qty FROM orders"), [("1",)])

    def test_same_cumulative_without_snapshot_row_is_a_duplicate(self):
        # Legacy DB shape: orders row present, cumulative_fills snapshot missing.
        self.one(fill("A", "buy", "2", "5"))
        db = sqlite3.connect(str(self.memory.path))
        db.execute("DELETE FROM cumulative_fills")
        db.commit()
        db.close()
        self.assertEqual(self.one(fill("A", "buy", "2", "5"))["duplicates"], 1)
        self.assertEqual(self.one(fill("A", "buy", "2", "6"))["errors"],
                         ["cumulative_fill_correction_requires_reconciliation"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM fills")[0][0], 1)

    def test_larger_cumulative_with_older_timestamp_is_out_of_order(self):
        self.one(fill("A", "buy", "2", "5", minute=10))
        result = self.one(fill("A", "buy", "3", "5", minute=5))
        self.assertEqual(result["errors"], ["out_of_order_cumulative_fill"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM fills")[0][0], 1)

    def test_accounting_snapshot_input_shapes(self):
        class Ledger:
            def to_dict(self):
                return {"matches": [match("m1")], "environment": "paper", "source": "to_dict"}
        self.assertEqual(self.memory.record_accounting_snapshot(Ledger())["accepted"], 1)
        for bad in (None, [], {"matches": "m1"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "invalid_accounting_snapshot"):
                self.memory.record_accounting_snapshot(bad)
        with self.assertRaisesRegex(ValueError, "live_learning_evidence_refused"):
            self.memory.record_accounting_snapshot({"matches": [], "mode": "live"})
        result = self.memory.record_accounting_snapshot({"matches": ["row", {"symbol": "DOGE/USD"}, {"match_id": ""}],
                                                         "environment": "paper"})
        self.assertEqual(result["rejected"], 3)
        self.assertEqual(result["errors"], ["ledger_match_identity_missing"] * 3)

    def test_ledger_match_correction_and_fee_downgrade(self):
        snapshot = lambda rows: self.memory.record_accounting_snapshot(
            {"matches": rows, "environment": "paper", "source": "test"})
        self.assertEqual(snapshot([match("m1", fees="0.1", complete=True)])["accepted"], 1)
        # Same match id, different quantity -> refused, not silently overwritten.
        self.assertEqual(snapshot([match("m1", qty="20", fees="0.1", complete=True)])["errors"],
                         ["ledger_match_correction_requires_reconciliation"])
        # An incomplete refresh cannot erase verified fee evidence.
        self.assertEqual(snapshot([match("m1")])["duplicates"], 1)
        row = self.rows("SELECT fees, net_pnl, fee_complete FROM outcomes WHERE outcome_key='ledger:m1'")
        self.assertEqual(row, [("0.1", "1.9", 1)])
        report = self.memory.summary(market="crypto")
        self.assertEqual(report["net_pnl"], "1.9")
        self.assertTrue(report["fees_complete"])
        json.dumps(report, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
