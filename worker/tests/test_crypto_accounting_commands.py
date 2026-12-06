"""End-to-end paper recovery commands for unresolved crypto P&L."""
from datetime import timedelta
from dataclasses import replace
from decimal import Decimal
import unittest
from unittest.mock import Mock

from momentum.ai_paper_trader import AICryptoPaperLoop
from momentum.crypto_execution import CryptoPaperError
from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.crypto_pnl import POSITION_EVENT, RUN_ID, UNKNOWN_PNL_ACK_EVENT, UNKNOWN_PNL_EVENT
from momentum.journal import Journal
import test_crypto_orphan_recovery as recovery_fixture


class CryptoAccountingCommandTests(unittest.TestCase):
    def setUp(self):
        self.harness = recovery_fixture.OrphanCommandTests()
        self.addCleanup(self.harness.doCleanups)
        self.harness.setUp()

    def record(self, key, payload, event_type=POSITION_EVENT):
        return self.harness.journal.append(RUN_ID, event_type, payload, key=key,
                                           timestamp=self.harness.now.isoformat())

    def create_loop(self):
        return CryptoPaperLoop(self.harness.config, journal=self.harness.journal,
                               clock=lambda: self.harness.now, transport=self.harness.broker)

    def test_preview_and_loop_agree_on_valid_legacy_book(self):
        self.record("legacy-buy", {"pair": "ETH/USD", "qty": "0.5", "entry": "1690.20", "realized_pnl": None})
        self.record("legacy-flat", {"pair": "SOL/USD", "qty": "0", "entry": "0", "realized_pnl": None})
        self.harness.broker_positions = [{"asset_class": "crypto", "symbol": "ETH/USD", "qty": "0.5"}]
        self.harness.queue()
        report = self.harness.process()
        loop = self.create_loop()
        self.assertEqual(report["outcome"], "preview")
        self.assertEqual(report["realized_pnl_unknown_event_seqs"], [])
        self.assertEqual(report["unattributed_realized_loss_usd"], "0")
        self.assertFalse(report["realized_pnl_unknown"])
        self.assertFalse(loop.realized_pnl_unknown)
        self.assertEqual(loop.positions["ETH/USD"]["cost_basis_usd"], Decimal("845.10"))
        self.assertNotIn("SOL/USD", loop.positions)
        self.assertEqual({row["pair"]: row["status"] for row in report["positions"]},
                         {"ETH/USD": "retained", "SOL/USD": "flat"})

    def test_acknowledgement_replays_once_after_lost_cloud_ack_and_enforces_utc_day(self):
        self.harness.now = self.harness.now.replace(hour=23, minute=59, second=54)
        self.record("known-profit", {"pair": "ETH/USD", "qty": "0", "entry": "0", "realized_pnl": "100",
                                     "fill": {"side": "sell", "pnl": "100",
                                              "filled_at": self.harness.now.isoformat()}})
        malformed = self.record("bad-pnl", {"pair": "ETH/USD", "qty": "0", "entry": "0",
                                            "realized_pnl": "bad"})
        explicit = self.record("flag", {"pair": "SOL/USD"}, UNKNOWN_PNL_EVENT)
        scope = [malformed["seq"], explicit["seq"]]

        preview = self.harness.queue()
        report = self.harness.process()
        self.assertEqual(report["outcome"], "preview")
        self.assertTrue(report["realized_pnl_unknown"])
        self.assertEqual(report["realized_pnl_unknown_event_seqs"], scope)
        self.assertTrue(self.create_loop().realized_pnl_unknown)

        apply = self.harness.apply_from(preview, [], acknowledge_unknown_pnl=True,
                                        unknown_pnl_loss_debit_usd="82.50")
        self.harness.fail_patch = True
        self.assertEqual(self.harness.process(), {"outcome": "reconcile_channel_unavailable"})
        self.assertEqual(apply["status"], "queued")
        self.assertEqual(len(self.harness.journal.events(event_type=UNKNOWN_PNL_ACK_EVENT)), 1)
        self.harness.journal = Journal(self.harness.config.db_path)
        self.harness.fail_patch = False
        broker_reads = list(self.harness.broker_reads)
        report = self.harness.process()
        self.assertEqual(apply["status"], "acknowledged")
        self.assertEqual(report["outcome"], "applied")
        self.assertEqual(report["orders_placed"], 0)
        self.assertEqual(report["acknowledged_unknown_pnl_event_seqs"], scope)
        self.assertEqual(report["unknown_pnl_loss_debit_usd"], "82.50")
        self.assertFalse(report["realized_pnl_unknown"])
        self.assertEqual(report["realized_pnl_unknown_event_seqs"], [])
        self.assertEqual(self.harness.broker_reads, broker_reads)
        [acknowledgment] = self.harness.journal.events(event_type=UNKNOWN_PNL_ACK_EVENT)
        self.assertEqual(acknowledgment["payload"]["covered_event_seqs"], scope)
        self.assertTrue(self.harness.journal.kill_switch()["enabled"])

        loop = self.create_loop()
        self.assertFalse(loop.realized_pnl_unknown)
        self.assertEqual(loop._risk_pnl(), Decimal("-82.50"))
        order = {"qty": "1", "limit_price": "100", "time_in_force": "ioc"}
        quote = {"bid": Decimal("99.95"), "ask": Decimal(100)}
        with self.assertRaisesRegex(CryptoPaperError, "daily_loss_limit"):
            loop._entry_order(order, quote, loop._risk_cfg())
        self.harness.now += timedelta(seconds=10)
        loop = self.create_loop()
        self.assertFalse(loop.realized_pnl_unknown)
        self.assertEqual(loop._risk_pnl(), Decimal(0))
        self.assertGreater(Decimal(loop._entry_order(order, quote, loop._risk_cfg())["qty"]), 0)

    def test_changed_evidence_cannot_be_acknowledged_through_a_stale_preview(self):
        first = self.record("old", {"pair": "ETH/USD"}, UNKNOWN_PNL_EVENT)
        preview = self.harness.queue()
        self.assertEqual(self.harness.process()["realized_pnl_unknown_event_seqs"], [first["seq"]])
        later = self.record("later", {"pair": "SOL/USD"}, UNKNOWN_PNL_EVENT)

        apply = self.harness.apply_from(preview, [], acknowledge_unknown_pnl=True,
                                        unknown_pnl_loss_debit_usd="75.00")
        report = self.harness.process()
        self.assertEqual(apply["status"], "failed")
        self.assertEqual(report["error"], "unknown_pnl_evidence_changed_or_missing")
        self.assertEqual(report["realized_pnl_unknown_event_seqs"], [first["seq"], later["seq"]])
        self.assertEqual(self.harness.journal.events(event_type=UNKNOWN_PNL_ACK_EVENT), [])
        self.assertTrue(self.create_loop().realized_pnl_unknown)

    def test_preview_discloses_residual_separately_from_utc_day_acknowledgment_debit(self):
        self.harness.now = self.harness.now.replace(hour=23, minute=59, second=54)
        self.record("historical-net", {"pair": "ETH/USD", "qty": "0", "entry": "0", "realized_pnl": "80.00",
                                       "fill": {"side": "sell", "pnl": "85.00",
                                                "filled_at": self.harness.now.isoformat()}})
        self.record("unknown", {"pair": "SOL/USD"}, UNKNOWN_PNL_EVENT)
        preview = self.harness.queue()
        report = self.harness.process()
        self.assertEqual(report["outcome"], "preview")
        self.assertEqual(report["unattributed_realized_loss_usd"], "-5.00")

        self.harness.apply_from(preview, [], acknowledge_unknown_pnl=True, unknown_pnl_loss_debit_usd="80.00")
        report = self.harness.process()
        self.assertEqual(report["outcome"], "applied")
        self.assertEqual(report["unattributed_realized_loss_usd"], "-5.00")
        self.assertEqual(report["unknown_pnl_loss_debit_usd"], "80.00")
        self.assertEqual(self.create_loop()._risk_pnl(), Decimal("-85.00"))

        self.harness.now += timedelta(seconds=10)
        self.harness.queue()
        report = self.harness.process()
        self.assertEqual(report["outcome"], "preview")
        self.assertEqual(report["unattributed_realized_loss_usd"], "-5.00")
        self.assertEqual(self.create_loop()._risk_pnl(), Decimal("-5.00"))

    def test_acknowledged_malformed_legacy_record_does_not_prevent_ai_book_startup(self):
        invalid = self.record("legacy-shape", ["unexpected legacy payload"])
        preview = self.harness.queue()
        self.assertEqual(self.harness.process()["realized_pnl_unknown_event_seqs"], [invalid["seq"]])
        self.harness.apply_from(preview, [], acknowledge_unknown_pnl=True, unknown_pnl_loss_debit_usd="75.00")
        self.assertEqual(self.harness.process()["outcome"], "applied")
        trader = Mock()
        cfg = replace(self.harness.config, paper_exploration_enabled=True)
        loop = AICryptoPaperLoop(cfg, trader=trader, journal=self.harness.journal,
                                 clock=lambda: self.harness.now, transport=self.harness.broker)
        self.assertFalse(loop.realized_pnl_unknown)
        self.assertEqual(loop._risk_pnl(), Decimal("-75.00"))
        trader.record_confirmed_fills.assert_not_called()
