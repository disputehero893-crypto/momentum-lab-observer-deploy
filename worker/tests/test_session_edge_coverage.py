"""Offline coverage for the remaining momentum/session.py branches (tests only).

Paper only: every broker response comes from the in-memory FakeVenue, the
clock is the fake venue clock, and the AI advisor is a scripted in-memory
stand-in (no Gemini client, no keys, no network). Each test checks that the
session fails closed or only records telemetry; nothing extra is submitted.
"""
from dataclasses import replace
from datetime import timedelta
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from momentum import session as session_module
from momentum.journal import Journal
from momentum.session import PaperSession
from momentum.strategy import evaluate_setup
from test_stock_momentum_v2 import NOW, at_now, momentum_config, venue_snapshot
from worker_fakes import FakeVenue, armed_config


class FakeAdvisor:
    """Scripted advisor. It never sizes orders; the session's risk manager does."""

    def __init__(self, mode="advise", source="rules", limit=None, outcome_error=False):
        self.enabled = True
        self.mode = mode
        self.source = source
        self.limit = limit
        self.outcome_error = outcome_error
        self.items, self.fills, self.candidates, self.outcomes = [], [], [], []

    def start_reads(self, items):
        self.items.extend(items)

    def wait(self):
        return None

    def signal(self, symbol):
        return None

    def classify(self, accepted, signal):
        return self.source

    def note_candidate(self, source, intent, signal, *, submitted, outcome):
        self.candidates.append((source, submitted, outcome))

    def record_confirmed_fills(self, rows):
        self.fills.append(list(rows))

    def record_accounting_snapshot(self, ledger):
        return None

    def record_outcome(self, position, intent):
        self.outcomes.append(intent.get("reason"))
        if self.outcome_error:
            raise RuntimeError("FAKE advisor outcome failure")

    def wants_ai_entry(self, signal):
        return self.limit

    def close(self):
        return None


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = armed_config(self.tmp.name)
        self.venue = FakeVenue(self.cfg)
        self.journal = Journal(self.cfg.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, **kwargs):
        return PaperSession(self.cfg, self.venue.client, journal=self.journal, clock=lambda: self.venue.now, **kwargs)

    def cycle(self, session, snapshots=None, execute=True, **kw):
        return session.cycle(snapshots=snapshots or [self.venue.snapshot(**kw)],
                             session_ledger=self.venue.ledger(), execute=execute)

    def posts(self):
        return sum(call["method"] == "POST" for call in self.venue.calls)


class AdvisorFaultTests(_Base):
    def test_advisor_construction_failure_leaves_the_rules_alone(self):
        with patch.object(session_module.AIAdvisor, "from_env", side_effect=RuntimeError("FAKE env")):
            session = self.session()
        self.assertIsNone(session.advisor)
        self.assertIsNone(session._active_advisor())

    def test_advisor_whose_enabled_flag_raises_is_treated_as_off(self):
        class Broken(FakeAdvisor):
            @property
            def enabled(self):
                raise RuntimeError("FAKE")

            @enabled.setter
            def enabled(self, value):
                pass

        self.assertIsNone(self.session(advisor=Broken())._active_advisor())

    def test_chart_read_failure_falls_back_to_snapshot_bars(self):
        def chart_bars(symbol):
            raise RuntimeError("FAKE chart read")

        ai = FakeAdvisor()
        snapshot = self.venue.snapshot()
        session = self.session(advisor=ai, snapshot_builder=SimpleNamespace(chart_bars=chart_bars))
        session._ai_start_reads(ai, {"DEMO-A": snapshot})
        self.assertEqual(len(ai.items), 1)
        symbol, bars, quote = ai.items[0]
        self.assertEqual(symbol, "DEMO-A")
        self.assertEqual(bars, snapshot["bars"])
        self.assertEqual((quote["bid"], quote["ask"]), ("9.81", "9.82"))

    def test_unfilled_orders_are_not_sent_to_the_advisor_as_fills(self):
        ai = FakeAdvisor()
        with self.session(advisor=ai) as session:
            first = self.cycle(session)
            self.assertTrue(first["actions"][0]["submitted"], first)
            self.venue.advance()
            second = self.cycle(session)
        self.assertTrue(second["reconciled"], second)
        # Cycle 1 had no orders; cycle 2 sees the accepted but unfilled entry and skips it.
        self.assertEqual(ai.fills, [[], []])
        self.assertEqual(self.venue.orders[next(iter(self.venue.orders))]["filled_qty"], "0")
        self.assertEqual(self.posts(), 1)

    def test_advisor_outcome_failure_does_not_block_the_protective_exit(self):
        ai = FakeAdvisor(outcome_error=True)
        with self.session(advisor=ai) as session:
            self.cycle(session)
            self.venue.advance()
            cid = next(iter(self.venue.orders))
            self.venue.fill(cid, int(self.venue.orders[cid]["qty"]), "9.82")
            result = self.cycle(session, bid="9.70", ask="9.72")
        exits = [a for a in result["actions"] if a["kind"] == "paper_exit_intent"]
        self.assertEqual(len(exits), 1, result)
        self.assertTrue(exits[0]["submitted"])
        self.assertEqual(len(ai.outcomes), 1)
        self.assertEqual(self.posts(), 2)

    def test_cotrade_ai_candidate_without_an_intent_is_recorded_not_traded(self):
        ai = FakeAdvisor(mode="cotrade", source="ai")
        with patch.object(session_module, "build_ai_intent", return_value=(None, "FAKE_no_ai_intent")):
            with self.session(advisor=ai) as session:
                result = self.cycle(session)
        self.assertEqual(result["decisions"][0]["ai_candidate_rejected"], "FAKE_no_ai_intent")
        self.assertEqual(self.posts(), 0)

    def test_cotrade_ai_candidate_over_the_ai_limits_is_not_submitted(self):
        ai = FakeAdvisor(mode="cotrade", source="ai", limit="ai_daily_entry_limit_reached")

        def ai_intent(snapshot, strategy, signal, watchlist, *, min_reward_r):
            return evaluate_setup(snapshot, strategy).intent, None

        with patch.object(session_module, "build_ai_intent", side_effect=ai_intent):
            with self.session(advisor=ai) as session:
                result = self.cycle(session)
        rejected = [a for a in result["actions"] if a["kind"] == "entry_candidate_rejected_by_ai_limits"]
        self.assertEqual(len(rejected), 1, result["actions"])
        self.assertEqual((rejected[0]["source"], rejected[0]["reasons"]), ("ai", ["ai_daily_entry_limit_reached"]))
        self.assertEqual(self.posts(), 0)


class ReconcileAndGuardTests(_Base):
    def test_blank_or_missing_fill_quantity_is_unknown(self):
        with self.session() as session:
            first = self.cycle(session)
            self.assertTrue(first["actions"][0]["submitted"], first)
            self.venue.advance()
            cid = next(iter(self.venue.orders))
            original = dict(self.venue.orders[cid])
            for order in ({**original, "filled_qty": ""},
                          {k: v for k, v in original.items() if k != "filled_qty"}):
                self.venue.orders[cid] = order
                errors = session._reconcile("paper-2026-10-16", self.venue.now)["errors"]
                self.assertIn("filled_quantity_unknown", errors)
        self.assertEqual(self.posts(), 1)

    def test_daily_loss_cutoff_pauses_new_entries(self):
        with patch.object(session_module, "stock_daily_loss_cutoff_hit", return_value=True):
            with self.session() as session:
                result = self.cycle(session)
        self.assertFalse(result["entries_enabled"])
        self.assertFalse(any(a.get("submitted") for a in result["actions"]))
        self.assertEqual(self.posts(), 0)


class TrailHighTests(_Base):
    def test_trail_high_initialises_skips_bad_quotes_and_survives_a_journal_error(self):
        session = self.session()  # not entered: no _trail_highs attribute yet
        self.assertFalse(hasattr(session, "_trail_highs"))
        position = {"setup_id": "setup-fake", "symbol": "DEMO-A", "qty": 5}
        self.assertEqual(session._with_trail_high(position, {"quote": {}, "now": "bad"}, "paper-2026-10-16"),
                         position)
        self.assertEqual(session._trail_highs, {})
        with patch.object(self.journal, "append", side_effect=RuntimeError("FAKE journal")):
            out = session._with_trail_high(position, self.venue.snapshot(), "paper-2026-10-16")
        self.assertEqual(out["trail_high"], "9.81")
        self.assertEqual(self.journal.events(event_type="paper_trail_high"), [])


class EquityScreenTests(_Base):
    def intent(self):
        with self.session() as session:
            dry = self.cycle(session, execute=False)
        return next(a["intent"] for a in dry["actions"] if a["kind"] == "paper_entry_intent")

    def test_screen_counts_held_positions_open_entries_and_seen_orders(self):
        intent = self.intent()
        self.journal.append("paper-2026-10-16", "paper_order_requested", {"client_order_id": "seen-fake"},
                            key="fake-request:seen-fake")
        evidence = {"positions": [{"qty": "5", "entry_price": "9.80"}, {"qty": "0", "entry_price": "1"}],
                    "opening": [{"qty": "10", "filled_qty": "4", "limit_price": "9.82"},
                                {"qty": "3", "filled_qty": "3", "limit_price": "9.82"}]}
        account = {"realized_pnl": "0", "unrealized_pnl": "0", "fees": "0"}
        captured = []

        def check(paper_intent, state, limits):
            captured.append(state)
            return True, None

        session = self.session()
        with patch("momentum.paper_risk.check_paper_intent", side_effect=check):
            self.assertEqual(session._screen_equity_entry(intent, self.venue.snapshot(), evidence, account),
                             (True, None))
        state = captured[0]
        self.assertEqual(state.open_positions, 1)
        self.assertEqual(str(state.exposure), "107.92")
        self.assertIn("seen-fake", state.seen_order_ids)

    def test_screen_fails_closed_on_unreadable_account(self):
        intent = self.intent()
        result = self.session()._screen_equity_entry(intent, self.venue.snapshot(), {}, {})
        self.assertEqual(result, (False, "paper_intent_screen_failed"))


class MomentumCapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = momentum_config(self.tmp.name)
        self.venue = at_now(FakeVenue(self.cfg))
        self.journal = Journal(self.cfg.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unconfirmed_requests_count_until_marked_not_sent(self):
        session = PaperSession(self.cfg, self.venue.client, journal=self.journal, clock=lambda: self.venue.now)
        self.journal.append("paper-2026-10-16", "paper_order_requested",
                            {"client_order_id": "cid-fake", "intent": {"side": "buy", "symbol": "AAPL",
                                                                       "observed_at": NOW}},
                            key="fake-request:cid-fake")
        self.assertEqual(session._momentum_entry_block("AAPL", "2026-10-16", {"orders": {}}),
                         "max_entries_per_symbol_per_day_reached")
        self.journal.append("paper-2026-10-16", "paper_order_not_sent", {"client_order_id": "cid-fake"},
                            key="not-sent:cid-fake")
        self.assertIsNone(session._momentum_entry_block("AAPL", "2026-10-16", {}))

    def test_daily_cap_turns_an_accepted_entry_into_a_limits_rejection(self):
        with PaperSession(self.cfg, self.venue.client, journal=self.journal, clock=lambda: self.venue.now) as session:
            with patch.object(session, "_momentum_entry_block", return_value="max_entries_per_day_reached"):
                result = session.cycle(snapshots=[venue_snapshot(self.venue)], session_ledger=self.venue.ledger(),
                                       execute=True)
        rejected = [a for a in result["actions"] if a["kind"] == "entry_candidate_rejected_by_limits"]
        self.assertEqual(len(rejected), 1, result["actions"])
        self.assertEqual(rejected[0]["reasons"], ["max_entries_per_day_reached"])
        self.assertFalse(rejected[0]["submitted"])
        self.assertFalse([c for c in self.venue.calls if c["method"] == "POST"])


if __name__ == "__main__":
    unittest.main()
