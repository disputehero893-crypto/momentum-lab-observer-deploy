"""Learning memory consumes broker executions and authoritative accounting only."""
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from momentum.trade_learning import ExecutionLearningMemory


def fill(order_id, side, quantity, price, *, symbol="DOGE/USD", market="crypto", minute=0, **extra):
    return {"id": order_id, "client_order_id": "client-" + order_id, "symbol": symbol,
            "side": side, "filled_qty": str(quantity), "filled_avg_price": str(price),
            "filled_at": f"2026-12-05T15:{minute:02d}:00Z", "asset_class": market, **extra}


def match(match_id, *, symbol="DOGE/USD", qty="10", entry="1", exit_price="1.2",
          fees=None, complete=False, minute=1, **extra):
    gross = D(qty) * (D(exit_price) - D(entry))
    return {"match_id": match_id, "symbol": symbol, "quantity": qty,
            "entry_price": entry, "exit_price": exit_price, "gross_pnl": str(gross),
            "fees": fees, "net_pnl": str(gross - D(fees)) if complete else None,
            "fee_allocation_complete": complete, "closed_at": f"2026-12-05T15:{minute:02d}:00Z", **extra}


class ExecutionLearningTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.memory = ExecutionLearningMemory(self.folder.name)

    def snapshot(self, matches, **extra):
        return self.memory.record_accounting_snapshot({"matches": matches, "environment": "paper",
            "source": "durable_fifo:test", "cost_basis": "provider_activity_evidence", **extra})

    def test_unfilled_requests_are_not_training_executions_or_wins(self):
        result = self.memory.record_confirmed_fills([
            {"id": "requested", "side": "buy", "qty": "1000", "filled_qty": "0", "status": "accepted"}])
        self.assertEqual(result["ignored"], 1)
        report = self.memory.summary()
        self.assertEqual(report["confirmed_fill_count"], 0)
        self.assertEqual(report["sample_count"], 0)
        self.assertIsNone(report["net_pnl"])

    def test_partial_cumulative_fills_are_incremental_idempotent_and_durable(self):
        first = fill("buy", "buy", "2", "10")
        self.assertEqual(self.memory.record_confirmed_fills([first])["accepted"], 1)
        # Cumulative 5 @11 means the second execution is 3 @11.6666..., not
        # another five units at 11, and a restart must retain the first 2.
        second = fill("buy", "buy", "5", "11", minute=1)
        self.assertEqual(self.memory.record_confirmed_fills([second])["accepted"], 1)
        self.memory = ExecutionLearningMemory(self.folder.name)
        self.assertEqual(self.memory.record_confirmed_fills([second])["duplicates"], 1)
        sold = fill("sell", "sell", "5", "12", minute=2)
        self.assertEqual(self.memory.record_confirmed_fills([sold])["accepted"], 1)
        self.assertEqual(self.memory.record_confirmed_fills([sold])["duplicates"], 1)
        report = self.memory.summary(market="crypto")
        self.assertEqual(report["confirmed_fill_count"], 3)
        self.assertAlmostEqual(D(report["gross_pnl"]), D("5"), places=20)
        self.assertIsNone(report["net_pnl"])
        self.assertIsNone(report["wins"])
        self.assertEqual(report["gross_wins"], 2)
        self.assertEqual(report["unmatched_sell_quantity"], "0")
        json.dumps(report, allow_nan=False)

    def test_corrected_or_inconsistent_cumulative_average_does_not_fake_pnl(self):
        original = fill("buy", "buy", "10", "100")
        self.memory.record_confirmed_fills([original])
        invalid = [fill("buy", "buy", "9", "100", minute=1),
                   fill("buy", "buy", "10", "110", minute=1),
                   fill("buy", "buy", "11", "80", minute=1)]
        result = self.memory.record_confirmed_fills(invalid)
        self.assertEqual(result["rejected"], 3)
        self.assertEqual(self.memory.summary()["confirmed_fill_count"], 1)
        self.assertEqual(self.memory.summary()["sample_count"], 0)

    def test_replay_of_prior_cumulative_snapshot_is_idempotent_after_later_fills(self):
        first = fill("partial", "buy", "2", "10")
        second = fill("partial", "buy", "5", "11", minute=1)
        self.memory.record_confirmed_fills([first, second])
        self.memory = ExecutionLearningMemory(self.folder.name)
        result = self.memory.record_confirmed_fills([first, second])
        self.assertEqual(result["duplicates"], 2)
        self.assertEqual(result["rejected"], 0)
        self.assertEqual(self.memory.summary()["confirmed_fill_count"], 2)

    def test_broker_identity_can_be_attached_to_an_earlier_client_id_fill(self):
        initial = fill("buy", "buy", "2", "10")
        initial.pop("id")
        self.memory.record_confirmed_fills([initial])
        with_broker = fill("buy", "buy", "2", "10")
        self.assertEqual(self.memory.record_confirmed_fills([with_broker])["duplicates"], 1)
        broker_only = dict(with_broker)
        broker_only.pop("client_order_id")
        self.assertEqual(self.memory.record_confirmed_fills([broker_only])["duplicates"], 1)
        self.assertEqual(self.memory.summary()["confirmed_fill_count"], 1)

    def test_unowned_sell_has_no_fabricated_cost_basis(self):
        self.memory.record_confirmed_fills([fill("external-sell", "sell", "10", "10")])
        report = self.memory.summary()
        self.assertEqual(report["sample_count"], 0)
        self.assertEqual(report["gross_pnl"], "0")
        self.assertEqual(report["unmatched_sell_quantity"], "10")
        self.memory.record_confirmed_fills([fill("later-buy", "buy", "10", "5", minute=2)])
        self.assertEqual(self.memory.summary()["sample_count"], 0)

    def test_batch_is_sorted_and_partial_sale_matches_only_owned_quantity(self):
        result = self.memory.record_confirmed_fills([
            fill("sell", "sell", "12", "2", minute=2),
            fill("buy", "buy", "10", "1", minute=1)])
        self.assertEqual(result["accepted"], 2)
        report = self.memory.summary()
        self.assertEqual(report["gross_pnl"], "10")
        self.assertEqual(report["unmatched_sell_quantity"], "2")

    def test_unknown_fees_remain_unknown_until_verified_and_do_not_double_count(self):
        self.memory.record_confirmed_fills([fill("buy", "buy", "10", "1"),
                                           fill("sell", "sell", "10", "1.2", minute=1)])
        initial = match("ledger-1")
        self.assertEqual(self.snapshot([initial])["accepted"], 1)
        report = self.memory.summary()
        self.assertEqual(report["sample_count"], 1)
        self.assertEqual(report["gross_pnl"], "2")
        self.assertIsNone(report["fees"])
        self.assertIsNone(report["net_pnl"])
        self.assertIsNone(report["wins"])
        with_fees = match("ledger-1", fees="0.5", complete=True)
        self.assertEqual(self.snapshot([with_fees])["accepted"], 1)
        self.assertEqual(self.snapshot([with_fees])["duplicates"], 1)
        report = self.memory.summary()
        self.assertEqual(report["gross_pnl"], "2")
        self.assertEqual(report["net_pnl"], "1.5")
        self.assertEqual(report["fees"], "0.5")
        self.assertEqual(report["wins"], 1)
        self.assertEqual(report["losses"], 0)
        self.assertEqual(report["fill_derived_gross_outcomes"]["sample_count"], 1)
        self.assertEqual(report["ledger_outcomes"]["sample_count"], 1)
        # Older incomplete projections cannot erase verified fees.
        self.snapshot([initial])
        self.assertEqual(self.memory.summary()["net_pnl"], "1.5")

    def test_ledger_lag_keeps_newer_fill_outcomes_and_only_marks_known_net(self):
        self.memory.record_confirmed_fills([fill("buy-1", "buy", "10", "1"),
                                           fill("sell-1", "sell", "10", "1.2", minute=1),
                                           fill("buy-2", "buy", "10", "2", minute=2),
                                           fill("sell-2", "sell", "10", "1.5", minute=3)])
        self.snapshot([match("ledger-1", fees="0.5", complete=True)])
        report = self.memory.summary()
        self.assertEqual(report["sample_count"], 2)
        self.assertEqual(report["gross_pnl"], "-3")  # +2 old and -5 new
        self.assertEqual(report["known_net_pnl"], "1.5")
        self.assertIsNone(report["net_pnl"])
        self.assertEqual(report["newer_fill_derived_outcomes"]["sample_count"], 1)
        self.snapshot([match("ledger-2", entry="2", exit_price="1.5", fees="0.5", complete=True, minute=3)])
        report = self.memory.summary()
        self.assertEqual(report["sample_count"], 2)
        self.assertEqual(report["gross_pnl"], "-3")
        self.assertEqual(report["net_pnl"], "-4")
        self.assertEqual(report["wins"], 1)
        self.assertEqual(report["losses"], 1)
        self.assertEqual(report["newer_fill_derived_outcomes"]["sample_count"], 0)

    def test_invalid_fee_claim_or_inconsistent_match_is_rejected(self):
        unknown = match("missing-fee")
        unknown["fee_allocation_complete"] = True
        wrong_net = match("wrong-net", fees="0.5", complete=True)
        wrong_net["net_pnl"] = "100"
        wrong_gross = match("wrong-gross")
        wrong_gross["gross_pnl"] = "100"
        result = self.snapshot([unknown, wrong_net, wrong_gross])
        self.assertEqual(result["rejected"], 3)
        self.assertEqual(self.memory.summary()["sample_count"], 0)

    def test_gross_win_after_fees_can_be_a_net_loss(self):
        self.snapshot([match("loss-after-fees", fees="3", complete=True)])
        report = self.memory.summary()
        self.assertEqual(report["gross_wins"], 1)
        self.assertEqual(report["wins"], 0)
        self.assertEqual(report["losses"], 1)
        self.assertEqual(report["net_pnl"], "-1")

    def test_simulated_zero_fees_are_labeled_and_never_implied_actual(self):
        self.snapshot([match("sim", fees="0", complete=True)],
                      cost_basis="explicit_paper_zero_fee_simulation")
        report = self.memory.summary()
        self.assertTrue(report["includes_simulated_fees"])
        self.assertIn("explicit_paper_zero_fee_simulation", report["cost_bases"])

    def test_both_markets_and_relevant_examples_persist_without_trade_gates(self):
        rows = [match(f"stock-{i}", symbol="AAPL", minute=i, fees="0.1", complete=True)
                for i in range(25)]
        rows += [match("crypto", symbol="DOGE/USD", minute=25, fees="0.1", complete=True)]
        self.snapshot(rows)
        self.memory = ExecutionLearningMemory(self.folder.name)
        report = self.memory.summary(symbol="DOGE/USD", features={"momentum": "1"})
        self.assertEqual(report["sample_count"], 26)
        self.assertEqual(len(report["examples"]), 20)
        self.assertEqual(report["examples"][0]["symbol"], "DOGE/USD")
        self.assertEqual(self.memory.summary(market="stocks")["sample_count"], 25)
        self.assertEqual(self.memory.summary(market="crypto")["sample_count"], 1)
        self.assertFalse(report["execution_gate"])

    def test_decision_context_links_to_executions_and_credentials_are_excluded(self):
        result = self.memory.record_decision({"decision_id": "decision-1", "symbol": "DOGE/USD",
            "client_order_id": "client-buy", "mode": "paper", "action": "buy", "reason": "observed momentum",
            "features": {"momentum": "0.7"}, "api_key": "never-retain-this"})
        self.assertTrue(result["recorded"])
        self.memory.record_confirmed_fills([fill("buy", "buy", "10", "1"),
                                           fill("sell", "sell", "10", "1.2", minute=1)])
        report = self.memory.summary(symbol="DOGE/USD")
        self.assertEqual(report["decision_count"], 1)
        context = report["examples"][0]["context"]["entry"]["decision"]
        self.assertEqual(context["features"]["momentum"], "0.7")
        self.assertNotIn("never-retain-this", json.dumps(report))
        self.snapshot([match("ledger-linked", fees="0.1", complete=True)])
        ledger_report = self.memory.summary(symbol="DOGE/USD")
        linked = ledger_report["examples"][0]["context"]["entry"]["decision"]
        self.assertEqual(linked["features"]["momentum"], "0.7")

    def test_batch_chronology_uses_absolute_times_and_future_records_are_rejected(self):
        buy = fill("buy", "buy", "10", "1")
        sell = fill("sell", "sell", "10", "2", minute=1)
        buy["filled_at"] = "2026-12-05T09:00:00-06:00"
        sell["filled_at"] = "2026-12-05T15:01:00Z"
        result = self.memory.record_confirmed_fills([sell, buy])
        self.assertEqual(result["accepted"], 2)
        self.assertEqual(self.memory.summary()["gross_pnl"], "10")
        future = fill("future", "buy", "1", "1")
        future["filled_at"] = "2100-01-01T00:00:00Z"
        self.assertEqual(self.memory.record_confirmed_fills([future])["rejected"], 1)

    def test_positive_fill_on_rejected_order_is_not_evidence(self):
        rejected = fill("rejected", "buy", "10", "1", status="rejected")
        self.assertEqual(self.memory.record_confirmed_fills([rejected])["rejected"], 1)
        self.assertEqual(self.memory.summary()["confirmed_fill_count"], 0)

    def test_future_or_reversed_ledger_chronology_is_rejected(self):
        future = match("future")
        future["closed_at"] = "2100-01-01T00:00:00Z"
        reversed_time = match("reversed")
        reversed_time["opened_at"] = "2026-12-05T15:02:00Z"
        self.assertEqual(self.snapshot([future, reversed_time])["rejected"], 2)
        self.assertEqual(self.memory.summary()["sample_count"], 0)

    def test_learning_memory_rejects_live_or_invalid_fill_evidence(self):
        rows = [fill("live", "buy", "1", "1", mode="live"),
                fill("invalid", "buy", "NaN", "1"),
                fill("negative", "buy", "1", "-1")]
        self.assertEqual(self.memory.record_confirmed_fills(rows)["rejected"], 3)
        with self.assertRaises(ValueError):
            self.memory.record_accounting_snapshot({"environment": "live", "matches": []})
        with self.assertRaises(ValueError):
            self.memory.record_decision({"mode": "live", "action": "buy"})
        self.assertEqual(self.memory.summary()["confirmed_fill_count"], 0)


if __name__ == "__main__":
    unittest.main()
