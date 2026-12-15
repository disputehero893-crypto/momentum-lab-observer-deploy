"""Defensive branches of momentum/day_trade_session.py (PAPER ONLY). Offline only.

Reuses the in-memory paper-api ``Broker`` fake and the fixed-signal
``PatternEngine`` from test_day_trade_session: no sockets, no real keys, and
every "order" lands in that fake. Single branch decisions are patched on the
session instance only.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3
import tempfile
import unittest
from unittest import mock

from momentum import day_trade_session as dts
from momentum.alpaca import PaperClient
from momentum.config import Config
from momentum.day_trade_core import DTBar
from momentum.day_trade_session import (EVENT_PREFIX, REQUESTED, DayTradeEquitySession, DayTradeScope,
                                        day_trade_claims, latest_equity_buyer, scanner_picks_payload)
from momentum.journal import Journal
from momentum.models import NY, Decision
from momentum.ross_cameron_small_cap_v1 import ProviderSet
from momentum.small_cap_candle_patterns_iex_v1 import PROFILE_ID

import test_day_trade_session as base

NOW, SYM, LEDGER = base.NOW, base.SYM, base.LEDGER
TODAY_RUN = "day-trade-" + NOW.astimezone(NY).date().isoformat()


class RaisingJournal:
    def events(self, **kwargs):
        raise sqlite3.OperationalError("synthetic")


class RaisingStatus:
    name = "status_stub"

    def status(self):
        raise RuntimeError("synthetic status failure")

    def float_shares(self, symbol, as_of):
        return 5_000_000

    def scan(self, as_of):
        return []


class Signal:
    def __init__(self, symbol, call, status="ok", pattern="movement"):
        self.symbol, self.call, self.status, self.pattern, self.reason = symbol, call, status, pattern, "stub"

    def to_dict(self):
        return {"symbol": self.symbol, "call": self.call, "status": self.status}


class Advisor:
    """Scripted stand-in for the shared Gemini advisor. No model client."""
    enabled = True

    def __init__(self, signals=None, *, fail_reads=False, fail_notes=False, fail_records=False):
        self.signals = signals or {}
        self.fail_reads, self.fail_notes, self.fail_records = fail_reads, fail_notes, fail_records
        self.notes, self.records, self.snapshots, self.reads = [], [], [], []

    def start_reads(self, items):
        if self.fail_reads:
            raise RuntimeError("synthetic read failure")
        self.reads.append([item[0] for item in items])

    def wait(self):
        return None

    def signal(self, symbol):
        value = self.signals.get(symbol)
        if isinstance(value, Exception):
            raise value
        return value

    def note_candidate(self, *args, **kwargs):
        if self.fail_notes:
            raise RuntimeError("synthetic note failure")
        self.notes.append(kwargs.get("outcome"))

    def record_confirmed_fills(self, records):
        if self.fail_records:
            raise RuntimeError("synthetic feedback failure")
        self.records.extend(records)

    def record_accounting_snapshot(self, ledger):
        self.snapshots.append(ledger)


class Series:
    def __init__(self, bars):
        self.bars = list(bars)

    def __len__(self):
        return len(self.bars)


def minute_bar(symbol, start, price="10.05"):
    p = Decimal(price)
    return DTBar(symbol=symbol, start=start, open=p, high=p + Decimal("0.05"), low=p - Decimal("0.05"),
                 close=p, volume=5000, vwap=p, received_at=start + timedelta(seconds=62))


class HelperFunctionTests(unittest.TestCase):
    def test_whole_refuses_fractional_and_non_finite(self):
        self.assertEqual(dts._whole("12"), 12)
        for bad in ("1.5", "NaN", "Infinity"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "whole-share"):
                dts._whole(bad)

    def test_journal_read_failures_mean_no_owner_and_no_claims(self):
        self.assertIsNone(latest_equity_buyer(RaisingJournal(), SYM))
        self.assertEqual(day_trade_claims(RaisingJournal()), (frozenset(), frozenset()))

    def test_scanner_picks_payload_accepts_a_plain_string_timestamp(self):
        payload = scanner_picks_payload({SYM: {"passed": True}}, scanned_at="2026-11-24T15:00:05Z", profile="p")
        self.assertEqual((payload["scanned_at"], payload["candidates"]), ("2026-11-24T15:00:05Z", [SYM]))


class SessionFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = base.config(self.tmp.name)
        self.broker = base.Broker()
        self.client = PaperClient(self.cfg, transport=self.broker.request, clock=lambda: self.broker.now)
        self.journal = Journal(self.cfg.db_path, sample_seconds=0, min_free_bytes=0)

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, providers=base.PROVIDERS, **kwargs):
        from momentum.risk import RiskConfig
        engine = base.PatternEngine(RiskConfig(), providers, data_feed="iex")
        return DayTradeEquitySession(self.cfg, self.client, self.journal, providers=providers, engine=engine,
                                     clock=lambda: self.broker.now, **kwargs)

    def request(self, cid, symbol=SYM, side="buy", run_id=TODAY_RUN, **intent):
        """A day-trade order request as the paper client would journal it."""
        body = {"symbol": symbol, "side": side, "qty": intent.pop("qty", 10), "stop_price": "9.95",
                "entry_limit": "10.10", "pattern": "bull_flag", "setup_id": intent.pop("setup_id", "s1"), **intent}
        self.journal.append(run_id, REQUESTED, {"client_order_id": cid, "intent": body}, key="req:" + cid)

    def broker_order(self, cid, symbol=SYM, side="buy", qty="10", status="filled", filled_qty=None,
                     price="10.10"):
        self.broker.orders[cid] = {
            "id": "b-" + cid, "client_order_id": cid, "symbol": symbol, "side": side, "qty": qty,
            "limit_price": "10.10", "status": status, "filled_qty": qty if filled_qty is None else filled_qty,
            "filled_avg_price": price, "submitted_at": self.broker.now.isoformat(),
            "filled_at": self.broker.now.isoformat()}

    def captured_screen(self, session):
        """Run one armed cycle, capture the real _screen arguments, refuse the entry."""
        seen = {}

        def capture(intent, quote, evidence, ledger):
            seen.update(intent=dict(intent), quote=dict(quote), evidence=evidence, ledger=ledger)
            return False, "captured"

        original = session._screen
        session._screen = capture
        session.cycle(execute=True, session_ledger=LEDGER)
        session._screen = original
        self.assertTrue(seen, "no entry reached the screen")
        return seen


class StatusAndScanTests(SessionFixture):
    def test_scan_summary_reports_status_unavailable_without_raising(self):
        stub = RaisingStatus()
        s = self.session(providers=ProviderSet(float_provider=stub, gainers_scanner=stub))
        summary = s.scan_summary()
        self.assertEqual(summary["scanner"], {"last_skip": None, "last_error": "status_unavailable"})
        self.assertEqual(summary["float_provider"], {"last_error": "status_unavailable"})

    def test_exposure_counts_the_unfilled_part_of_open_own_buys(self):
        s = self.session()
        s.last_evidence = {"owned": {"ZERO": {"qty": 0, "entry_price": "5"}},
                           "open_own": [{"side": "buy", "qty": "10", "filled_qty": "4", "limit_price": "2.50"},
                                        {"side": "sell", "qty": "3", "filled_qty": "0", "limit_price": "9"}]}
        self.assertEqual(s.exposure(), (Decimal("15.00"), 0))

    def test_calendar_with_wrong_shape_or_open_time_is_not_a_trading_day_yet(self):
        s = self.session()
        day = NOW.astimezone(NY).date()
        cases = ([{"date": day.isoformat(), "open": "09:30", "close": "16:00"}] * 2,
                 [{"date": "2026-11-25", "open": "09:30", "close": "16:00"}],
                 [{"date": day.isoformat(), "open": "10:00", "close": "16:00"}],
                 [{"date": day.isoformat(), "open": "09:30", "close": "17:00"}])
        for rows in cases:
            with self.subTest(rows=rows):
                s._start_day(day)
                with mock.patch.object(s.provider, "calendar", return_value=rows):
                    s._check_calendar(NOW)
                self.assertIsNone(s._trading_day)
        out = s.cycle(execute=True, session_ledger=LEDGER)    # retry throttled: still unknown, no orders
        self.assertEqual(self.broker.posts, [])
        self.assertIn("day_trade_calendar_unavailable", out["errors"])
        self.assertEqual(self.broker.calendar_reads, 0)

    def test_scanner_failure_is_reported_and_places_nothing(self):
        s = self.session()
        s.engine.refresh_candidates = mock.Mock(side_effect=RuntimeError("synthetic scan failure"))
        out = s.cycle(execute=True, session_ledger=LEDGER)
        self.assertIn("day_trade_scanner_failed", out["errors"])
        self.assertEqual(self.broker.posts, [])

    def test_bar_failure_is_reported_and_places_nothing(self):
        s = self.session()
        s._bars = mock.Mock(side_effect=ValueError("Incomplete recent bars"))
        out = s.cycle(execute=True, session_ledger=LEDGER)
        self.assertIn("day_trade_bars_failed", out["errors"])
        self.assertEqual(self.broker.posts, [])

    def test_bars_empty_request_and_incomplete_recent_page(self):
        s = self.session()
        s._start_day(NOW.astimezone(NY).date())
        self.assertEqual(s._bars([], NOW), [])
        s._loaded.add(SYM)
        with mock.patch.object(s.provider, "observation_bars", return_value={"bars": {}, "next_page_token": "p2"}):
            with self.assertRaisesRegex(ValueError, "Incomplete recent bars"):
                s._bars([SYM], NOW)
        with mock.patch.object(s.provider, "observation_bars", return_value=["not", "a", "page"]):
            with self.assertRaisesRegex(ValueError, "Incomplete recent bars"):
                s._bars([SYM], NOW)

    def test_candle_decision_journal_unavailable_is_an_error_not_a_crash(self):
        for effect in ({"return_value": None}, {"side_effect": sqlite3.OperationalError("disk full")}):
            with self.subTest(effect=effect):
                s = self.session()
                with mock.patch.object(self.journal, "append_sampled", **effect):
                    out = s.cycle(execute=False, session_ledger=LEDGER)
                self.assertGreater(out["candle_decisions"], 0)
                self.assertIn("candle_decision_journal_unavailable", out["errors"])


class ReconcileTests(SessionFixture):
    def reconcile(self, s=None):
        s = s or self.session()
        return s._reconcile(NOW)["errors"]

    def test_order_identity_unknown_fill_and_price_problems(self):
        self.request("c-ident")
        self.broker_order("c-ident", symbol="OTHER")
        self.request("c-qty", symbol="QTYX")
        self.broker_order("c-qty", symbol="QTYX", filled_qty="")
        self.request("c-price", symbol="PRCX")
        self.broker_order("c-price", symbol="PRCX", price="0")
        errors = self.reconcile()
        for code in ("day_trade_order_identity_mismatch", "day_trade_filled_quantity_unknown",
                     "day_trade_filled_price_unknown"):
            self.assertIn(code, errors)

    def test_sell_fill_larger_than_the_owned_position(self):
        self.request("c-buy", qty=5)
        self.broker_order("c-buy", qty="5")
        self.request("c-sell", side="sell", qty=8)
        self.broker_order("c-sell", side="sell", qty="8")
        self.assertIn("day_trade_excess_sell_fill", self.reconcile())

    def test_positions_and_open_orders_outside_this_scope(self):
        s = self.session()
        s.scope = DayTradeScope(PROFILE_ID, "cfg", frozenset({"WLST"}), shared_symbols=frozenset({"SHRD"}))
        self.broker.positions = [
            {"symbol": "SHRD", "side": "long", "qty": "4", "avg_entry_price": "10", "asset_class": "us_equity"},
            {"symbol": "SHRT", "side": "short", "qty": "-3", "avg_entry_price": "10", "asset_class": "us_equity"},
        ]
        for cid, symbol in (("x-crypto", "BTC/USD"), ("x-watch", "WLST"), ("x-shared", "SHRD"), ("x-other", "OTHR")):
            self.broker_order(cid, symbol=symbol, status="new", filled_qty="0", price=None)
        evidence = s._reconcile(NOW)
        self.assertEqual(evidence["errors"], ["day_trade_short_or_unknown_position", "day_trade_unowned_open_order"])
        self.assertEqual(sorted(row["symbol"] for row in evidence["all_equity_open"]), ["OTHR", "SHRD", "WLST"])
        self.assertEqual(evidence["open_own"], [])


class FillTests(SessionFixture):
    def test_prior_day_fill_is_not_replayed_and_is_flattened_as_orphan(self):
        self.request("c-old", run_id="day-trade-2026-11-23")
        self.broker_order("c-old")
        self.broker.positions = [{"symbol": SYM, "side": "long", "qty": "10", "avg_entry_price": "10.10",
                                  "asset_class": "us_equity"}]
        s = self.session()
        out = s.cycle(execute=True, session_ledger=LEDGER)
        self.assertNotIn(SYM, s.engine.positions)
        self.assertIn("day_trade_position_not_from_today", out["errors"])
        sells = [p for p in self.broker.posts if p["side"] == "sell"]
        self.assertEqual([(p["symbol"], p["qty"]) for p in sells], [(SYM, "10")], out)
        self.assertEqual([p for p in self.broker.posts if p["side"] == "buy"], [])   # entries blocked

    def test_orphan_exit_without_a_quote_is_refused_with_a_code(self):
        self.request("c-old", run_id="day-trade-2026-11-23")
        self.broker_order("c-old")
        self.broker.positions = [{"symbol": SYM, "side": "long", "qty": "10", "avg_entry_price": "10.10",
                                  "asset_class": "us_equity"}]
        s = self.session()
        s._quote = lambda symbol: None
        out = s.cycle(execute=True, session_ledger=LEDGER)
        exit_action = next(a for a in out["actions"] if a["kind"] == "day_trade_exit")
        self.assertEqual((exit_action["error"], exit_action["error_code"]), ("no_quote_for_exit", "no_quote_for_exit"))
        self.assertEqual(self.broker.posts, [])

    def test_second_same_day_buy_fill_scales_into_the_engine_position(self):
        self.request("c-1", qty=10)
        self.broker_order("c-1", qty="10", price="10.00")
        self.request("c-2", qty=10, setup_id="s2")
        self.broker_order("c-2", qty="10", price="10.20")
        self.broker.positions = [{"symbol": SYM, "side": "long", "qty": "20", "avg_entry_price": "10.10",
                                  "asset_class": "us_equity"}]
        s = self.session()
        out = s.cycle(execute=False, session_ledger=LEDGER)
        self.assertEqual(out["errors"], [], out)
        pos = s.engine.positions[SYM]
        self.assertEqual((pos["qty"], pos["initial_qty"], pos["entry"]), (20, 20, Decimal("10.10")))
        s.cycle(execute=False, session_ledger=LEDGER)              # idempotent: applied once
        self.assertEqual(s.engine.positions[SYM]["qty"], 20)

    def test_terminal_unfilled_entry_frees_the_engine_slot(self):
        s = self.session()
        s._start_day(NOW.astimezone(NY).date())
        s.engine.pending[SYM] = {"stop": Decimal("9.95"), "entry": Decimal("10.10"), "qty": 10}
        s._apply_fills({"fills": [], "known": {"c": {"intent": {"symbol": SYM}}},
                        "orders": {"c": {"side": "buy", "status": "canceled"}}})
        self.assertEqual(s.engine.pending, {})

    def test_exit_fill_detail_survives_a_broken_excursion_tracker(self):
        s = self.session()

        class Broken:
            def get(self, symbol):
                raise RuntimeError("synthetic")

        s.engine.excursions = Broken()
        self.assertEqual(s._exit_fill_detail(SYM, 10, Decimal("9.90")), {"fill_price": "9.90"})

    def test_stale_working_exit_is_canceled_for_reprice(self):
        s = self.session()
        s.cycle(execute=True, session_ledger=LEDGER)
        self.broker.fill(self.broker.posts[0]["client_order_id"])
        self.broker.now += timedelta(seconds=30)
        self.broker.bid, self.broker.ask = "9.90", "9.91"           # under the stop
        s.cycle(execute=True, session_ledger=LEDGER)
        sells = [p for p in self.broker.posts if p["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.broker.now += timedelta(seconds=s.params.limit_ttl_seconds + 1)
        ledger = {**LEDGER, "as_of": self.broker.now.isoformat()}
        out = s.cycle(execute=True, session_ledger=ledger)
        action = next(a for a in out["actions"] if a["kind"] == "day_trade_exit")
        self.assertEqual(action["skipped"], "stale_exit_canceled_for_reprice", out)
        self.assertEqual(len(self.broker.deletes), 1)
        self.assertEqual(len([p for p in self.broker.posts if p["side"] == "sell"]), 1)  # re-priced next cycle

    def test_mark_quote_failure_is_absorbed(self):
        s = self.session()
        s.cycle(execute=True, session_ledger=LEDGER)
        self.broker.fill(self.broker.posts[0]["client_order_id"])
        self.broker.now += timedelta(seconds=30)
        s._quote = mock.Mock(side_effect=RuntimeError("synthetic quote failure"))
        out = s.cycle(execute=True, session_ledger={**LEDGER, "as_of": self.broker.now.isoformat()})
        self.assertIn(SYM, s.engine.positions)
        self.assertEqual(len(self.broker.posts), 1, out)


class ScreenTests(SessionFixture):
    def test_screen_branches(self):
        s = self.session()
        seen = self.captured_screen(s)
        intent, quote, evidence, ledger = seen["intent"], seen["quote"], seen["evidence"], seen["ledger"]
        self.assertEqual(s._screen(intent, quote, evidence, ledger)[0], True)

        self.request("c-prior", symbol="PRIOR", side="sell")        # seen client ids from the journal
        working = {**evidence, "all_equity_open": [
            {"side": "buy", "qty": "2", "filled_qty": "1", "limit_price": "1.00"},
            {"side": "sell", "qty": "5", "filled_qty": "0", "limit_price": "9.00"}]}
        # The unfilled part of an open equity buy counts toward the account-wide exposure cap.
        self.assertEqual(s._screen(intent, quote, working, ledger), (False, "exposure_limit"))
        sells_only = {**evidence, "all_equity_open": working["all_equity_open"][1:]}
        self.assertEqual(s._screen(intent, quote, sells_only, ledger), (True, "approved_for_paper_only"))

        self.assertEqual(s._screen({**intent, "stop_price": "NaN"}, quote, evidence, ledger),
                         (False, "paper_intent_screen_failed"))
        self.assertEqual(s._screen({**intent, "stop_price": intent["entry_limit"]}, quote, evidence, ledger),
                         (False, "paper_intent_screen_failed"))
        self.assertEqual(s._screen({**intent, "stop_price": "5.00"}, quote, evidence, ledger),
                         (False, "per_trade_risk_exceeded"))
        broken = {k: v for k, v in quote.items() if k != "timestamp"}
        self.assertEqual(s._screen(intent, broken, evidence, ledger), (False, "paper_intent_screen_failed"))


class GuardTests(SessionFixture):
    def test_execution_guard_stopping_refuses_the_entry(self):
        s = self.session(execution_guard=lambda: False)
        out = s.cycle(execute=True, session_ledger=LEDGER)
        action = out["actions"][0]
        self.assertEqual((action["error"], action["error_code"]), ("Execution service is stopping", "submission_refused"))
        self.assertEqual(self.broker.posts, [])
        self.assertEqual(s.engine.pending, {})

    def test_unapproved_configuration_at_submit_refuses_the_entry(self):
        s = self.session()
        screen = s._screen

        def then_unapproved(*args):
            result = screen(*args)
            s.config = mock.Mock(wraps=self.cfg, data_feed=self.cfg.data_feed,
                                 paper_blockers=mock.Mock(return_value=["synthetic_blocker"]))
            return result

        s._screen = then_unapproved
        out = s.cycle(execute=True, session_ledger=LEDGER)
        self.assertEqual(out["actions"][0]["error_code"], "paper_configuration_unapproved", out)
        self.assertEqual(self.broker.posts, [])

    def test_kill_switch_set_between_screen_and_submit_refuses_the_entry(self):
        s = self.session()
        screen = s._screen

        def then_halt(*args):
            result = screen(*args)
            self.journal.set_kill_switch(True, "synthetic halt", request_id="mid")
            return result

        s._screen = then_halt
        out = s.cycle(execute=True, session_ledger=LEDGER)
        self.assertEqual(out["actions"][0]["error_code"], "new_entries_halted", out)
        self.assertEqual(self.broker.posts, [])

    def test_symbol_owned_by_another_session_is_skipped(self):
        s = self.session()
        on_bar = s.engine.on_bar

        def then_rescope(bar, timeframe="1m"):
            out = on_bar(bar, timeframe)
            s.scope = DayTradeScope(PROFILE_ID, s.params.config_id, frozenset({SYM}))
            return out

        s.engine.on_bar = then_rescope
        out = s.cycle(execute=True, session_ledger=LEDGER)
        self.assertEqual(out["actions"][0]["skipped"], "symbol_belongs_to_another_session")
        self.assertEqual(self.broker.posts, [])

    def test_observe_quote_fallback_failure_is_absorbed(self):
        s = self.session()
        with mock.patch.object(dts.stock_quote_fallback, "fallback_mode", side_effect=RuntimeError("synthetic")):
            self.assertIsNone(s._observe_quote_fallback({}, {"symbol": SYM}, None, None))


class AdvisorTests(SessionFixture):
    def test_note_candidate_failure_is_absorbed(self):
        s = self.session(advisor=Advisor(fail_notes=True))
        s.exploration = True
        s._note_candidate({"symbol": SYM}, submitted=False, outcome="entry_intent")   # no raise

    def test_learning_feedback_skips_zero_fills_and_absorbs_transport_failure(self):
        advisor = Advisor()
        s = self.session(advisor=advisor)
        fills = [("c0", {"intent": {}}, {"id": "o0"}, 0, Decimal("1")),
                 ("c1", {"intent": {"setup_id": "s1"}}, {"id": "o1"}, 3, Decimal("2.5"))]
        s._learning_feedback({"errors": [], "fills": fills}, LEDGER, True)
        self.assertEqual([(r["client_order_id"], r["decision_id"], r["source"]) for r in advisor.records],
                         [("c1", "s1", "rules")])
        self.assertEqual(advisor.snapshots, [LEDGER])
        failing = Advisor(fail_records=True)
        s.advisor = failing
        s._learning_feedback({"errors": [], "fills": fills}, LEDGER, True)      # no raise
        self.assertEqual(failing.snapshots, [])

    def test_exploration_account_failure_blocks_reconciliation(self):
        s = self.session(advisor=Advisor())
        s.exploration = True
        out = s.cycle(execute=True, session_ledger=LEDGER)    # fake account has no equity / buying_power
        self.assertIn("paper_account_budget_unavailable", out["errors"])
        self.assertFalse(out["active"])
        self.assertEqual(self.broker.posts, [])

    def ai_session(self, advisor):
        s = self.session(advisor=advisor)
        s.cycle(execute=False, session_ledger=LEDGER)          # day, clock and candidates
        s.exploration = True
        start = datetime(2026, 11, 24, 9, 55, tzinfo=NY)
        bars = [minute_bar(SYM, start + timedelta(minutes=k)) for k in range(5)]
        s.engine.series = {(SYM, "1m"): Series(bars), ("NOQT", "1m"): Series(bars), ("EMPT", "1m"): Series([])}
        s.engine.candidates = {SYM: s.engine.candidates[SYM], "NOSR": None, "NOQT": None, "EMPT": None}
        quote = s._quote
        s._quote = lambda symbol: None if symbol == "NOQT" else quote(symbol)
        return s, bars

    def test_ai_decisions_skip_missing_series_quotes_and_failed_reads(self):
        s, _ = self.ai_session(Advisor(fail_reads=True))
        marker = [Decision(False, ("x",))]
        self.assertIs(s._ai_decisions(NOW, marker, []), marker)
        advisor = Advisor({SYM: None})
        s.advisor = advisor
        self.assertEqual(s._ai_decisions(NOW, [], []), [])
        self.assertEqual(advisor.reads, [[SYM]])               # NOSR/EMPT no series, NOQT no quote

    def test_ai_signal_hold_error_and_buy_confluence(self):
        s, bars = self.ai_session(Advisor({SYM: Signal(SYM, "hold")}))
        self.assertEqual(s._ai_decisions(NOW, [], []), [])
        s.advisor = Advisor({SYM: RuntimeError("synthetic signal failure")})
        self.assertEqual(s._ai_decisions(NOW, [], []), [])

        s.advisor = Advisor({SYM: Signal(SYM, "buy")})
        rule = Decision(True, ("ok",), {"symbol": SYM, "side": "buy", "qty": 10, "source": "rules"})
        other = Decision(True, ("ok",), {"symbol": "ELSE", "side": "buy"})
        observed = [(bars[-1], other), (bars[-1], rule)]
        out = s._ai_decisions(NOW, [rule], observed)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].intent["source"], "confluence")
        self.assertEqual(out[0].intent["ai_signal"]["call"], "buy")
        self.assertIs(observed[1][1], out[0])
        self.assertIs(observed[0][1], other)

    def test_ai_buy_is_ignored_while_an_entry_is_pending(self):
        s, _ = self.ai_session(Advisor({SYM: Signal(SYM, "buy")}))
        s.engine.pending[SYM] = {"stop": Decimal("9.95")}
        self.assertEqual(s._ai_decisions(NOW, [], []), [])


if __name__ == "__main__":
    unittest.main()
