"""Logging-only: day-trade stock entry rows in paper_events and rvol telemetry on
large-cap signal_evaluated rows. Paper only; no order behaviour changes."""
import json
import unittest
from decimal import Decimal
from types import SimpleNamespace

from momentum import paper_run_hooks
from momentum.session import _rvol_log_metrics
from momentum.strategy import StrategyConfig
import test_day_trade_session as _dt

LEDGER = _dt.LEDGER
from test_strategy import valid_snapshot


class CaptureLogger:
    enabled = True
    run_id = "run-1"
    run_key = "paper-2026-12-08:test"

    def __init__(self):
        self.trade, self.orders = [], []

    def log_trade_event(self, kind, *, payload, event_key, occurred_at=None):
        self.trade.append((kind, dict(payload), event_key, occurred_at))
        return True

    def log_paper_order(self, *, client_order_id, side, symbol, qty, status="recorded", event_key=None,
                        occurred_at=None):
        self.orders.append((client_order_id, side, symbol, qty, status, event_key))
        return True

    def __getattr__(self, name):
        return lambda *a, **k: True


class DayTradeEntryLoggingTests(unittest.TestCase):
    setUp = _dt.DayTradeSessionTests.setUp
    tearDown = _dt.DayTradeSessionTests.tearDown
    session = _dt.DayTradeSessionTests.session

    def test_submitted_entry_action_carries_client_order_id_and_qty(self):
        out = self.session().cycle(execute=True, session_ledger=LEDGER)
        entries = [a for a in out["actions"] if a["kind"] == "day_trade_entry" and a["submitted"]]
        self.assertEqual(len(entries), 1, out["actions"])
        post = self.broker.posts[0]
        self.assertEqual(entries[0]["client_order_id"], post["client_order_id"])
        self.assertEqual(str(entries[0]["qty"]), str(post["qty"]))

    def test_entry_and_paper_order_rows_logged_once_with_idempotent_keys(self):
        out = self.session().cycle(execute=True, session_ledger=LEDGER)
        client_id = self.broker.posts[0]["client_order_id"]
        logger = CaptureLogger()
        worker = SimpleNamespace(_paper_feed_state=None)
        result = {"day_trade": out, "completed_at": "2026-12-08T15:45:08Z"}
        paper_run_hooks.record_day_trade_entries(worker, logger, result)
        paper_run_hooks.record_day_trade_entries(worker, logger, result)  # next cycle: no duplicate
        self.assertEqual(len(logger.trade), 1)
        kind, payload, key, at = logger.trade[0]
        self.assertEqual(kind, "entry")
        self.assertEqual(key, "entry:day-trade:" + client_id)
        self.assertEqual((payload["symbol"], payload["side"], payload["asset_class"]), ("ABCD", "buy", "stock"))
        self.assertEqual(str(payload["qty"]), str(self.broker.posts[0]["qty"]))
        self.assertEqual(at, "2026-12-08T15:45:08Z")
        self.assertEqual(len(logger.orders), 1)
        self.assertEqual(logger.orders[0][5], "paper-order:day-trade:" + client_id)
        self.assertEqual(logger.orders[0][1], "buy")

    def test_entry_row_carries_setup_stop_target_timeframe_and_times(self):
        out = self.session().cycle(execute=True, session_ledger=LEDGER)
        entry = [a for a in out["actions"] if a["kind"] == "day_trade_entry" and a["submitted"]][0]
        details = entry["entry_details"]
        self.assertEqual(details["pattern"], "bull_flag")
        self.assertEqual(details["timeframe"], "1m")
        self.assertIsNotNone(details["stop_price"])
        self.assertIsNotNone(details["target_price"])
        self.assertLess(Decimal(str(details["stop_price"])), Decimal(str(entry["limit_price"])))
        self.assertGreater(Decimal(str(details["target_price"])), Decimal(str(entry["limit_price"])))
        logger = CaptureLogger()
        paper_run_hooks.record_day_trade_entries(SimpleNamespace(_paper_feed_state=None), logger,
                                                 {"day_trade": out, "completed_at": "t"})
        payload = logger.trade[0][1]
        for key in ("symbol", "side", "qty", "limit_price", "stop_price", "target_price", "pattern",
                    "strategy", "timeframe", "signal_at", "submitted_at", "fill_price", "setup_id"):
            self.assertIn(key, payload)
        self.assertEqual(payload["pattern"], "bull_flag")
        self.assertEqual(payload["strategy"], "small_cap_candle_patterns_iex_v1")
        self.assertEqual(payload["limit_price"], str(entry["limit_price"]))
        self.assertIsInstance(payload["signal_at"], str)
        json.dumps(payload)  # JSON-serialisable for paper_events

    def test_unsubmitted_or_exit_actions_are_not_logged_as_entries(self):
        logger = CaptureLogger()
        worker = SimpleNamespace(_paper_feed_state=None)
        result = {"day_trade": {"actions": [
            {"kind": "day_trade_entry", "symbol": "AAA", "submitted": False, "client_order_id": "mlab_a"},
            {"kind": "day_trade_exit", "symbol": "BBB", "submitted": True, "client_order_id": "mlab_b"},
            {"kind": "day_trade_entry", "symbol": "CCC", "submitted": True},  # no client id
        ]}}
        paper_run_hooks.record_day_trade_entries(worker, logger, result)
        self.assertEqual((logger.trade, logger.orders), ([], []))

    def test_record_cycle_logs_day_trade_entries(self):
        out = self.session().cycle(execute=True, session_ledger=LEDGER)
        logger = CaptureLogger()
        worker = SimpleNamespace(paper_run_logger=logger, _paper_feed_state=None)
        paper_run_hooks.record_cycle(worker, {"cycle_id": "c1", "day_trade": out, "session": {}, "blockers": []})
        self.assertEqual([t[0] for t in logger.trade], ["entry"])
        self.assertEqual(len(logger.orders), 1)


class RvolTelemetryTests(unittest.TestCase):
    def test_rvol_and_min_rvol_reported(self):
        snapshot = valid_snapshot()
        out = _rvol_log_metrics(snapshot, StrategyConfig())
        self.assertEqual(Decimal(out["rvol"]), Decimal(5))
        self.assertEqual(Decimal(out["min_rvol"]), StrategyConfig().min_rvol)
        self.assertNotIn("rvol_unavailable", out)

    def test_unavailable_rvol_reports_reason_without_raising(self):
        snapshot = valid_snapshot()
        snapshot["rvol"] = {}
        out = _rvol_log_metrics(snapshot, StrategyConfig())
        self.assertIsNone(out["rvol"])
        self.assertTrue(out["rvol_unavailable"])
        self.assertIn("min_rvol", out)

    def test_signal_metrics_merge(self):
        base = paper_run_hooks._signal_metrics({"risk": {"accepted": False}})
        self.assertEqual(base, {"risk_accepted": False})
        merged = paper_run_hooks._signal_metrics(
            {"risk": {"accepted": True}, "rvol_log": {"rvol": "0.51", "min_rvol": "1.2"}})
        self.assertEqual(merged, {"risk_accepted": True, "rvol": "0.51", "min_rvol": "1.2"})


if __name__ == "__main__":
    unittest.main()
