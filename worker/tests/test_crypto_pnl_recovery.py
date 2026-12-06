"""Paper journal recovery for legacy and unverified crypto P&L."""
from datetime import date
from decimal import Decimal
from tempfile import TemporaryDirectory
import unittest

from momentum.crypto_pnl import (
    POSITION_EVENT, RUN_ID, UNKNOWN_PNL_ACK_EVENT, UNKNOWN_PNL_EVENT,
    realized_risk_pnl, replay_crypto_pnl, unknown_pnl_acknowledgment,
)
from momentum.journal import Journal


UTC_DAY = date(2026, 12, 8)
NEXT_UTC_DAY = date(2026, 12, 9)
STAKE = "2026-12-07T20:50:00-05:00"
DEBIT_STAMP = "2026-12-07T21:00:00-05:00"
COMMAND = "c1f079c9-0ae0-453c-96c1-5dce58ab3579"


class CryptoPnlRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.journal = Journal(temporary.name + "/book.sqlite")

    def record(self, key, payload, event_type=POSITION_EVENT, timestamp=STAKE, run_id=RUN_ID):
        return self.journal.append(run_id, event_type, payload, key=key, timestamp=timestamp)

    def acknowledge(self, key, events, amount="80.00", timestamp=DEBIT_STAMP):
        payload = unknown_pnl_acknowledgment([row["seq"] for row in events], amount, COMMAND)
        return self.record(key, payload, event_type=UNKNOWN_PNL_ACK_EVENT, timestamp=timestamp)

    def test_legacy_null_realized_missing_basis_and_valid_flat(self):
        self.record("old-buy", {"pair": "ETH/USD", "qty": "0.591645959", "entry": "1690.20",
                                "realized_pnl": "-1.25"})
        self.record("old-flat", {"pair": "ETH/USD", "qty": "0", "entry": "0",
                                 "realized_pnl": None})
        replay = replay_crypto_pnl(self.journal)
        lot, flat = replay.positions
        self.assertEqual(lot.basis, Decimal("999.9999999018"))
        self.assertEqual((flat.qty, flat.entry, flat.basis), (Decimal(0), Decimal(0), Decimal(0)))
        self.assertEqual(replay.realized, Decimal("-1.25"))
        self.assertEqual(replay.unknown_event_seqs, ())

    def test_invalid_accounting_and_explicit_markers_share_a_durable_scope(self):
        bad = self.record("bad-realized", {"pair": "ETH/USD", "qty": "2", "entry": "20",
                                           "realized_pnl": "not_a_number"})
        explicit = self.record("explicit", {"pair": "ETH/USD"}, event_type=UNKNOWN_PNL_EVENT)
        replay = replay_crypto_pnl(self.journal)
        self.assertEqual(replay.unknown_event_seqs, (bad["seq"], explicit["seq"]))
        self.assertEqual(replay.positions[0].basis, Decimal(40))

        self.acknowledge("first-ack", [bad, explicit])
        self.acknowledge("repeated-ack", [bad, explicit])
        new = self.record("new-pnl-unknown", {"pair": "SOL/USD", "qty": "0", "entry": "0",
                                              "realized_pnl_unknown": True})
        replay = replay_crypto_pnl(Journal(self.journal.path))
        self.assertEqual(replay.unknown_event_seqs, (new["seq"],))
        self.assertEqual(replay.loss_debits_by_day, {UTC_DAY: Decimal(80)})

    def test_bad_amount_unauthorized_run_or_naive_ack_cannot_clear_a_blocker(self):
        invalid = ("0", "74.99", "NaN", "Infinity", "75.001", "10000000000000000000")
        for amount in invalid:
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                unknown_pnl_acknowledgment([1], amount, COMMAND)
        unknown = self.record("unknown", {"pair": "ETH/USD"}, event_type=UNKNOWN_PNL_EVENT)
        payload = unknown_pnl_acknowledgment([unknown["seq"]], "80.00", COMMAND)
        self.record("other-run-ack", payload, event_type=UNKNOWN_PNL_ACK_EVENT, run_id="control")
        self.record("bad-date-ack", payload, event_type=UNKNOWN_PNL_ACK_EVENT, timestamp="2026-12-08T02:00:00")
        self.record("bad-scope-ack", {**payload, "covered_event_seqs": [unknown["seq"], 999]},
                    event_type=UNKNOWN_PNL_ACK_EVENT)
        replay = replay_crypto_pnl(self.journal)
        self.assertEqual(replay.unknown_event_seqs, (unknown["seq"],))
        self.assertEqual(replay.loss_debits_by_day, {})

    def test_verified_gains_do_not_offset_acknowledged_loss_debit_on_utc_day(self):
        self.record("confirmed-exit", {"pair": "SOL/USD", "qty": 0, "entry": "0", "realized_pnl": "80",
                                       "fill": {"side": "sell", "pnl": "85", "filled_at": STAKE}})
        unknown = self.record("unknown", {"pair": "ETH/USD"}, event_type=UNKNOWN_PNL_EVENT)
        self.acknowledge("apply", [unknown])
        replay = replay_crypto_pnl(self.journal)
        self.assertEqual(replay.unknown_event_seqs, ())
        self.assertEqual(replay.realized, Decimal(80))
        self.assertEqual(replay.realized_by_day, {UTC_DAY: Decimal(85)})
        amounts = (replay.realized, replay.itemized_pnl, replay.realized_by_day, replay.loss_debits_by_day)
        self.assertEqual(realized_risk_pnl(*amounts, UTC_DAY), Decimal(-85))
        self.assertEqual(realized_risk_pnl(*amounts, NEXT_UTC_DAY), Decimal(-5))

    def test_invalid_positive_qty_zero_entry_cannot_be_interpreted_as_unowned(self):
        self.record("prior", {"pair": "ETH/USD", "qty": "1", "entry": "20"})
        invalid = self.record("impossible", {"pair": "ETH/USD", "qty": "1", "entry": "0",
                                              "cost_basis_usd": "20"})
        replay = replay_crypto_pnl(self.journal)
        self.assertEqual(replay.unknown_event_seqs, (invalid["seq"],))
        self.assertEqual([position.qty for position in replay.positions], [Decimal(1)])
