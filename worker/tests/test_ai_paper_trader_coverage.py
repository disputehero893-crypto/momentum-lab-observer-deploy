"""Offline edge-case coverage for momentum/ai_paper_trader.py (paper only).

Every model is a stub or a scripted FakeTrader, every transport is the
existing in-memory fake, and `_submit`/`_protect` are patched where a test
only needs a branch decision. Nothing opens a socket, reads a real key or
reaches a broker. See COVERAGE.md "AI crypto paper trader edge cases".
"""
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from momentum import ai_paper_trader as apt
from momentum.ai_advisor import AdvisorConfigError, SignalError
from momentum.ai_paper_trader import (
    AICryptoPaperLoop, ExecuteSettings, GeminiCryptoTrader, LearningBook, _ImmediateExecutor,
    parse_decision, settings_from_reviewed,
)
from momentum.crypto_execution import CryptoPaperError
from test_ai_paper_trading import Mono, StubModel, make_loop, reply
from test_crypto_paper_autopilot import NOW, PAIR, watch
import test_ai_exploration_learning as explore
from test_crypto_exploration import NOW as XNOW, report

D = Decimal


class FakeTrader:
    """Scripted stand-in for GeminiCryptoTrader inside AICryptoPaperLoop.cycle."""

    def __init__(self, decisions=None, *, settings=None, fail_request=False):
        self.settings = settings or ExecuteSettings()
        self.decisions = dict(decisions or {})
        self.requested = []
        self.fail_request = fail_request
        self._last_request = {}
        self.book = SimpleNamespace(entries_today=lambda: 0, paused_reason=lambda: None,
                                    size_multiplier=lambda: D("1"))

    def take(self, pair, quote):
        return self.decisions.pop(pair, (None, "no_ai_decision"))

    def failure_detail(self, pair):
        return "api_http_400"

    def request(self, quote, history, position):
        if self.fail_request:
            raise RuntimeError("queue down")
        self.requested.append(quote["pair"])
        return True

    def learning_summary(self, **kwargs):
        return {"available": False, "reason": "fake"}


def decision(action, *, confidence=0.9, size=1.0, mid="100.01"):
    return {"status": "ok", "pair": PAIR, "action": action, "confidence": confidence,
            "size_fraction": size, "decision_id": "d1", "reason": "r", "features": {"mid": float(mid)},
            "model": "stub"}


def held(qty="0.01", entry="100"):
    return {"qty": D(qty), "entry": D(entry), "cost": D(qty) * D(entry)}


# ------------------------------------------------------------ settings/parser

class SettingsAndParserTests(unittest.TestCase):
    def test_model_id_must_be_plain(self):
        with self.assertRaises(AdvisorConfigError):
            ExecuteSettings(model="gemini flash; rm -rf")

    def test_settings_from_reviewed_refuses_bad_types(self):
        self.assertIsNone(settings_from_reviewed("paper_execute"))
        self.assertIsNone(settings_from_reviewed({"mode": "advise"}))
        self.assertIsNone(settings_from_reviewed({"mode": "paper_execute", "model": 5}))          # TypeError
        self.assertIsNone(settings_from_reviewed({"mode": "paper_execute", "model": "bad model"}))  # ValueError
        ok = settings_from_reviewed({**ExecuteSettings(min_confidence=0.8).reviewed(), "unknown": 1})
        self.assertEqual(ok.min_confidence, 0.8)

    def test_fenced_json_is_accepted(self):
        for fence in ("```json\n" + reply("hold") + "\n```", "```" + reply("exit") + "```"):
            out = parse_decision(fence, PAIR)
            self.assertIn(out["action"], {"hold", "exit"})
        with self.assertRaises(SignalError):
            parse_decision("```\n[1]\n```", PAIR)


# ------------------------------------------------------------- learning book

class LearningBookEdgeTests(unittest.TestCase):
    def test_restore_skips_bad_lines_and_unknown_pairs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ai_paper_decisions.jsonl"
            lines = ["not json", "[1, 2]", "7",
                     json.dumps({"type": "entry", "pair": "DOGE/USD", "ny_day": "2026-11-21"}),
                     json.dumps({"type": "entry", "pair": PAIR, "ny_day": "2026-11-21", "qty": "1", "entry": "100"}),
                     json.dumps({"type": "decision", "pair": PAIR})]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            book = LearningBook(directory, ExecuteSettings(), clock=lambda: NOW)
            self.assertEqual(list(book.open), [PAIR])
            self.assertEqual(book.entries_by_day, {"2026-11-21": 1})
            self.assertEqual(book.outcomes, [])

    def test_record_exit_without_entry_or_with_bad_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            book = LearningBook(directory, ExecuteSettings(), clock=lambda: NOW)
            self.assertIsNone(book.record_exit(PAIR, exit_price=D("100"), exit_reason="ai_exit"))
            book.open[PAIR] = {"qty": "garbage", "entry": "100"}
            self.assertIsNone(book.record_exit(PAIR, exit_price=D("100"), exit_reason="ai_exit"))
            self.assertNotIn(PAIR, book.open)   # popped even though unusable
            book.open[PAIR] = {"entry": "100"}  # KeyError
            self.assertIsNone(book.record_exit(PAIR, exit_price=D("100"), exit_reason="ai_exit"))
            self.assertEqual(book.outcomes, [])

    def test_unparseable_open_time_leaves_hold_seconds_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            book = LearningBook(directory, ExecuteSettings(), clock=lambda: NOW)
            for opened in ("yesterday", None):
                book.open[PAIR] = {"qty": "1", "entry": "100", "recorded_at": opened}
                out = book.record_exit(PAIR, exit_price=D("101"), exit_reason="ai_exit")
                self.assertIsNone(out["hold_seconds"])
                self.assertTrue(out["win"])
                self.assertEqual(out["basis"], "quote_at_exit_before_fill")

    def test_confirmed_net_and_zero_basis(self):
        with tempfile.TemporaryDirectory() as directory:
            book = LearningBook(directory, ExecuteSettings(), clock=lambda: NOW)
            book.open[PAIR] = {"qty": "1", "entry": "100", "recorded_at": NOW.isoformat()}
            out = book.record_exit(PAIR, exit_price=D("99"), exit_reason="stop_hit",
                                   confirmed_net=(D("-1.5"), D("0")))
            self.assertIsNone(out["r_multiple"])
            self.assertEqual(out["basis"], "confirmed_fills_estimated_fees")
            self.assertEqual(out["hold_seconds"], 0)

    def test_pause_without_a_readable_last_time_stays_paused(self):
        with tempfile.TemporaryDirectory() as directory:
            book = LearningBook(directory, ExecuteSettings(), clock=lambda: NOW + timedelta(days=30))
            book.outcomes = [{"win": False}, {"win": False}, {"win": False, "recorded_at": "not a time"}]
            self.assertEqual(book.paused_reason(), "ai_paused_after_loss_streak")
            book.outcomes[-1] = {"win": False}   # KeyError
            self.assertEqual(book.paused_reason(), "ai_paused_after_loss_streak")
            book.outcomes[-1] = {"win": False, "recorded_at": NOW.isoformat()}
            self.assertIsNone(book.paused_reason())  # 30 days > 12 h pause


# ---------------------------------------------------------------- the trader

class TraderEdgeTests(unittest.TestCase):
    def _trader(self, directory, **kwargs):
        kwargs.setdefault("client", StubModel())
        return GeminiCryptoTrader(ExecuteSettings(), log_dir=directory, clock=lambda: NOW,
                                  monotonic=Mono(), executor=kwargs.pop("executor", _ImmediateExecutor()), **kwargs)

    def test_learning_memory_failure_is_recorded_not_raised(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch("momentum.trade_learning.ExecutionLearningMemory", side_effect=OSError("disk")), \
                    self.assertLogs("momentum.ai_paper_trader", "ERROR") as logs:
                trader = self._trader(directory, paper_exploration_enabled=True)
            self.assertIsNone(trader.learning)
            self.assertEqual(trader.learning_error, "OSError")
            self.assertIn("Crypto learning memory unavailable: OSError", logs.output[0])
            self.assertEqual(trader.learning_summary(), {"available": False, "reason": "OSError"})
            self.assertIsNone(trader.record_confirmed_fills([{"id": "x"}]))

    def test_learning_summary_without_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            trader = self._trader(directory)
            self.assertEqual(trader.learning_summary(), {"available": False, "reason": "learning_not_enabled"})
            self.assertIsNone(trader._learning_write("record_decision", {}))

    def test_learning_write_and_summary_errors_are_absorbed(self):
        class Broken:
            def record_confirmed_fills(self, records):
                raise RuntimeError("secret detail never logged")

            def summary(self, **kwargs):
                raise KeyError("boom")
        with tempfile.TemporaryDirectory() as directory:
            trader = self._trader(directory, paper_exploration_enabled=True, learning=Broken())
            with self.assertLogs("momentum.ai_paper_trader", "ERROR") as logs:
                self.assertIsNone(trader.record_confirmed_fills([{"id": "x"}]))
            self.assertEqual(trader.learning_error, "RuntimeError")
            self.assertNotIn("secret detail", "".join(logs.output))
            self.assertEqual(trader.learning_summary(pair=PAIR), {"available": False, "reason": "KeyError"})

    def test_learning_write_rejection_flags_and_clears(self):
        class Memory:
            def __init__(self):
                self.results = [{"accepted": 0, "rejected": 2}, {"accepted": 1, "rejected": 0}, ["not", "dict"]]

            def record_confirmed_fills(self, records):
                return self.results.pop(0)
        with tempfile.TemporaryDirectory() as directory:
            trader = self._trader(directory, paper_exploration_enabled=True, learning=Memory())
            with self.assertLogs("momentum.ai_paper_trader", "WARNING"):
                trader.record_confirmed_fills([])
            self.assertEqual(trader.learning_error, "learning_evidence_rejected")
            self.assertEqual(trader.learning_last_ingestion, {"accepted": 0, "rejected": 2})
            trader.record_confirmed_fills([])
            self.assertIsNone(trader.learning_error)
            self.assertEqual(trader.learning_last_ingestion, {"accepted": 1, "rejected": 0})
            self.assertEqual(trader.record_confirmed_fills([]), ["not", "dict"])
            self.assertIsNone(trader.learning_error)

    def test_default_pool_is_one_local_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            trader = GeminiCryptoTrader(ExecuteSettings(), log_dir=directory, client=StubModel())
            pool = trader._pool()
            try:
                self.assertIsInstance(pool, ThreadPoolExecutor)
                self.assertIs(trader._pool(), pool)
                self.assertEqual(pool._max_workers, 1)
            finally:
                pool.shutdown(wait=True)

    def test_exploration_does_not_reask_on_the_same_quote(self):
        quote = {"pair": PAIR, "bid": D("100"), "ask": D("100.02"), "mid": D("100.01"), "age_ms": 100,
                 "source_at": NOW}
        with tempfile.TemporaryDirectory() as directory:
            model = StubModel(reply("hold"), reply("hold"))
            learning = mock.Mock()
            learning.summary.return_value = {"sample_count": 0}
            learning.record_decision.return_value = None
            trader = self._trader(directory, client=model, paper_exploration_enabled=True, learning=learning)
            trader.throttle = mock.Mock(check=mock.Mock(return_value="ok"))
            self.assertTrue(trader.request(quote, [], None))
            self.assertFalse(trader.request(quote, [], None))            # same source_at
            self.assertEqual(len(model.prompts), 1)
            self.assertTrue(trader.request({**quote, "source_at": NOW + timedelta(seconds=1)}, [], None))
            self.assertEqual(len(model.prompts), 2)
            self.assertEqual(learning.record_decision.call_count, 2)

    def test_throttle_refusal_queues_nothing(self):
        quote = {"pair": PAIR, "bid": D("100"), "ask": D("100.02"), "mid": D("100.01"), "age_ms": 100,
                 "source_at": NOW}
        with tempfile.TemporaryDirectory() as directory:
            model = StubModel()
            trader = self._trader(directory, client=model)
            trader.throttle = mock.Mock(check=mock.Mock(return_value="daily_cap"))
            self.assertFalse(trader.request(quote, [], None))
            self.assertEqual(model.prompts, [])

    def test_finish_with_a_failed_future_records_an_internal_error(self):
        with tempfile.TemporaryDirectory() as directory:
            trader = self._trader(directory)
            future = Future()
            future.set_exception(ZeroDivisionError("x"))
            trader._inflight[PAIR] = future
            trader._finish(PAIR, future)
            self.assertNotIn(PAIR, trader._inflight)
            self.assertEqual(trader.take(PAIR, {"mid": D("100")}), (None, "ai_error"))
            self.assertEqual(trader.failure_detail(PAIR), "internal_ZeroDivisionError")
            text = (Path(directory) / "ai_paper_decisions.jsonl").read_text()
            self.assertIn("internal_ZeroDivisionError", text)

    def test_rate_limit_reply_starts_a_backoff(self):
        with tempfile.TemporaryDirectory() as directory:
            trader = self._trader(directory)
            future = Future()
            future.set_result({"pair": PAIR, "status": "error", "reason": "api_rate_limited_429", "asked_mono": 0})
            trader._finish(PAIR, future)
            self.assertEqual(trader._backoff_until, trader._monotonic() + 300.0)

    def test_unusable_decision_features(self):
        with tempfile.TemporaryDirectory() as directory:
            trader = self._trader(directory)
            base = {"status": "ok", "asked_mono": trader._monotonic()}
            for features in ({}, {"mid": "abc"}, None, {"mid": 0}):
                with self.subTest(features=features):
                    trader._decisions[PAIR] = {**base, "features": features}
                    self.assertEqual(trader.take(PAIR, {"mid": D("100")}), (None, "ai_decision_unusable"))

    def test_exploration_ignores_age_and_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            trader = self._trader(directory, paper_exploration_enabled=True, learning=mock.Mock())
            trader._decisions[PAIR] = {"status": "ok", "asked_mono": -10_000, "features": {"mid": 50.0}}
            got, why = trader.take(PAIR, {"mid": D("100")})
            self.assertEqual(why, "ok")
            self.assertEqual(got["features"]["mid"], 50.0)


# ------------------------------------------------------------ _ai_buy guards

class AIBuyGuardTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.loop, _ = make_loop(self.dir.name, StubModel())
        self.risk = self.loop._risk_cfg()
        self.quote = {"pair": PAIR, "bid": D("100"), "ask": D("100.02"), "mid": D("100.01"),
                      "age_ms": 100, "source_at": NOW, "advanced": True}

    def _flag(self, name, value=True):
        patcher = mock.patch.object(AICryptoPaperLoop, name, new_callable=mock.PropertyMock, return_value=value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_accounting_inventory_and_entry_pair_guards(self):
        self.loop.realized_pnl_unknown = True
        self.assertEqual(self.loop._ai_buy(self.quote, decision("enter"), self.risk),
                         (None, "crypto_accounting_review_required"))
        self.loop.realized_pnl_unknown = False
        self.loop.inventory_restrictions = {PAIR: {"reason": "orphan"}}
        self.assertEqual(self.loop._ai_buy(self.quote, decision("enter"), self.risk),
                         (None, "crypto_inventory_review_required"))
        self.loop.inventory_restrictions = {}
        self.assertEqual(self.loop._ai_buy({**self.quote, "pair": "ETH/USD"}, decision("enter"), self.risk),
                         (None, "crypto_pair_not_entry_eligible"))

    def test_ranked_needs_an_advanced_quote(self):
        self._flag("ranked")
        self.assertEqual(self.loop._ai_buy({**self.quote, "advanced": False}, decision("enter"), self.risk),
                         (None, "crypto_quote_already_used"))

    def test_ranked_exploration_account_failure(self):
        self._flag("ranked")
        self._flag("exploration")
        self.loop._account_state = mock.Mock(side_effect=CryptoPaperError("paper_account_read_failed"))
        self.assertEqual(self.loop._ai_buy(self.quote, decision("enter"), self.risk),
                         (None, "paper_account_unavailable"))

    def test_ranked_ceiling_refusal_and_ranked_arguments(self):
        self._flag("ranked")
        self._flag("exploration")
        self.loop._account_state = mock.Mock(return_value={"equity": D("10000"), "buying_power": D("20000")})
        with mock.patch.object(apt, "decide_crypto", return_value={"action": "hold", "reason": "spread_too_wide"}) as dc:
            self.assertEqual(self.loop._ai_buy(self.quote, decision("enter"), self.risk), (None, "spread_too_wide"))
        kwargs = dc.call_args.kwargs
        self.assertTrue(kwargs["ranked"])
        self.assertEqual((kwargs["account_equity"], kwargs["buying_power"]), (D("10000"), D("20000")))

    def test_ranked_without_exploration_falls_through_to_rule_sizing(self):
        self._flag("ranked")
        calls = []

        def fake(quote, history, position, **kwargs):
            calls.append(kwargs)
            if kwargs.get("ranked"):
                self.assertNotIn("account_equity", kwargs)
                return {"action": "buy", "reason": "ok"}
            return {"action": "buy", "order": {"symbol": PAIR, "side": "buy", "qty": "0.5", "type": "limit"}}
        with mock.patch.object(apt, "decide_crypto", side_effect=fake):
            built, multiplier = self.loop._ai_buy(self.quote, decision("enter", size=0.5), self.risk)
        self.assertEqual(len(calls), 2)
        self.assertEqual(built["order"]["qty"], "0.250000000")
        self.assertEqual(built["order"]["anchor"], "ai:d1")
        self.assertEqual(multiplier, D("1"))

    def test_exploration_bad_account_and_zero_size(self):
        self._flag("exploration")
        self.loop._account_state = mock.Mock(return_value={})   # KeyError
        self.assertEqual(self.loop._ai_buy(self.quote, decision("enter"), self.risk),
                         (None, "paper_account_unavailable"))
        self.loop._account_state = mock.Mock(side_effect=CryptoPaperError("x"))
        self.assertEqual(self.loop._ai_buy(self.quote, decision("enter"), self.risk),
                         (None, "paper_account_unavailable"))
        self.loop._account_state = mock.Mock(return_value={"equity": D("10000"), "buying_power": D("20000")})
        self.assertEqual(self.loop._ai_buy(self.quote, decision("enter", size=0.0), self.risk),
                         (None, "ai_size_zero"))
        built, multiplier = self.loop._ai_buy(self.quote, decision("enter", size=0.5), self.risk)
        self.assertEqual(built["order"]["time_in_force"], "gtc")
        self.assertEqual(built["order"]["limit_price"], "100.02")
        self.assertEqual(built["fill_context"]["size_multiplier"], "1")
        self.assertEqual(multiplier, D("1"))


# ------------------------------------------------- rule-list (watchlist) cycle

class WatchlistCycleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.loop, _ = make_loop(self.dir.name, StubModel())
        self.submitted = []

    def _submit(self, built, quote, limits):
        self.submitted.append(built)
        return {"pair": quote["pair"], "action": built["action"], "reason": built.get("reason")}

    def test_unusable_and_off_watchlist_rows(self):
        trader = FakeTrader()
        self.loop.trader = trader
        rows = {"rows": ["junk", {"pair": "BTC/USD", "status": "missing"},
                         *watch(NOW, "3000", "3000.5", pair="ETH/USD")["rows"]]}
        out = self.loop.cycle(rows)
        self.assertEqual(out["orders_submitted"], 0)
        self.assertEqual([d["reason"] for d in out["decisions"]],
                         ["quote_unusable", "quote_unusable", "not_in_watchlist"])
        self.assertEqual(out["decisions"][0]["pair"], None)
        self.assertEqual(trader.requested, [])
        self.assertEqual(self.loop.cycle({"rows": "nope"})["decisions"], [])

    def test_exits_only_stops_before_ai(self):
        trader = FakeTrader({PAIR: (decision("enter"), "ok")})
        self.loop.trader = trader
        out = self.loop.cycle(watch(NOW, "100", "100.02"), exits_only=True)
        self.assertEqual(out["orders_submitted"], 0)
        self.assertEqual(out["decisions"], [])
        self.assertIn(PAIR, trader.decisions)   # never consumed
        self.assertEqual(trader.requested, [])

    def test_retry_wait_skips_the_pair(self):
        trader = FakeTrader({PAIR: (decision("enter"), "ok")})
        self.loop.trader = trader
        self.loop.retry_after[PAIR] = NOW + timedelta(minutes=1)
        out = self.loop.cycle(watch(NOW, "100", "100.02"))
        self.assertEqual(out["decisions"], [])
        self.assertIn(PAIR, trader.decisions)
        self.assertEqual(trader.requested, [PAIR])   # still asks for the next decision

    def test_exit_refused_for_restricted_inventory_or_low_confidence(self):
        self.loop.positions[PAIR] = held()
        self.loop._protect = mock.Mock(return_value=None)
        self.loop._submit = self._submit
        self.loop.inventory_restrictions = {PAIR: {"reason": "orphan"}}
        self.loop.trader = FakeTrader({PAIR: (decision("exit"), "ok")})
        out = self.loop.cycle(watch(NOW, "100", "100.02"))
        self.assertEqual(out["decisions"][-1]["reason"], "crypto_inventory_review_required")
        self.loop.inventory_restrictions = {}
        self.loop.trader = FakeTrader({PAIR: (decision("exit", confidence=0.4), "ok")})
        out = self.loop.cycle(watch(NOW, "100", "100.02"))
        self.assertEqual(out["decisions"][-1]["reason"], "ai_exit_confidence_low")
        self.assertEqual(self.submitted, [])

    def test_hold_and_exit_without_position_are_holds(self):
        self.loop.trader = FakeTrader({PAIR: (decision("exit"), "ok")})
        out = self.loop.cycle(watch(NOW, "100", "100.02"))
        self.assertEqual(out["decisions"][-1]["reason"], "ai_exit")
        self.assertEqual(out["decisions"][-1]["action"], "hold")
        self.loop.trader = FakeTrader({PAIR: (decision("hold"), "ok")})
        self.assertEqual(self.loop.cycle(watch(NOW, "100", "100.02"))["decisions"][-1]["reason"], "ai_hold")

    def test_invalid_without_detail_has_no_detail_key(self):
        trader = FakeTrader({PAIR: (None, "ai_invalid")})
        trader.failure_detail = lambda pair: None
        self.loop.trader = trader
        row = self.loop.cycle(watch(NOW, "100", "100.02"))["decisions"][-1]
        self.assertEqual(row, {"pair": PAIR, "action": "hold", "reason": "ai_invalid"})

    def test_entry_submit_error_is_reported(self):
        self.loop.trader = FakeTrader({PAIR: (decision("enter"), "ok")})
        self.loop._ai_buy = mock.Mock(return_value=({"action": "buy", "order": {}}, D("1")))
        self.loop._submit = mock.Mock(side_effect=CryptoPaperError("paper_order_rejected", detail="http_422"))
        out = self.loop.cycle(watch(NOW, "100", "100.02"))
        self.assertEqual(out["orders_submitted"], 0)
        self.assertEqual(out["decisions"][-1], {"pair": PAIR, "action": "hold", "intent": "buy",
                                                "reason": "paper_order_rejected", "broker_error": "http_422"})

    def test_request_failure_is_logged_not_raised(self):
        self.loop.trader = FakeTrader(fail_request=True)
        with self.assertLogs("momentum.ai_paper_trader", "WARNING") as logs:
            out = self.loop.cycle(watch(NOW, "100", "100.02"))
        self.assertEqual(out["decisions"][-1]["reason"], "no_ai_decision")
        self.assertIn("AI paper decision not queued: RuntimeError", logs.output[0])

    def test_sell_refuses_stale_quote_and_reports_submit_errors(self):
        limits = self.loop._limits(self.loop._risk_cfg())
        rule = {"action": "sell", "order": {"symbol": PAIR, "side": "sell"}}
        decisions = []
        out = self.loop._sell({"pair": PAIR, "age_ms": 10 ** 9}, rule, limits, "stop_hit", decisions)
        self.assertEqual((out["orders_submitted"], decisions[-1]["reason"]), (0, "stale_quote"))
        self.loop._submit = mock.Mock(side_effect=CryptoPaperError("paper_order_rejected"))
        out = self.loop._sell({"pair": PAIR, "age_ms": 10}, rule, limits, "stop_hit", decisions)
        self.assertEqual(out["orders_submitted"], 0)
        self.assertEqual(decisions[-1], {"pair": PAIR, "action": "hold", "intent": "sell",
                                         "reason": "paper_order_rejected"})
        self.loop._submit = mock.Mock(return_value={"pair": PAIR, "action": "sell", "reason": "stop_hit"})
        out = self.loop._sell({"pair": PAIR, "age_ms": 10}, rule, limits, "stop_hit", decisions)
        self.assertEqual(out["orders_submitted"], 1)
        self.assertEqual(self.loop._submit.call_args.args[0]["reason"], "stop_hit")


# ------------------------------------------------------------ catalog cycle

class ExplorationCycleTests(unittest.TestCase):
    PAIRS = ("DOGE/USD", "PEPE/USD")

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.loop, *_ = explore.make_loop(self.dir.name, self.PAIRS)
        self.assertTrue(self.loop.catalog_entries)
        self.submitted = []

    def _submit(self, built, quote, limits):
        self.submitted.append(built)
        return {"pair": quote["pair"], "action": built["action"], "reason": built.get("reason")}

    def _decision(self, pair, action, **kw):
        return {**decision(action, mid="10", **kw), "pair": pair}

    def test_unusable_and_unavailable_rows(self):
        self.loop.trader = FakeTrader()
        rows = report(("DOGE/USD", "SHIB/USD"), "10")["rows"]
        out = self.loop.cycle({"rows": [42, *rows]})
        reasons = [d["reason"] for d in out["decisions"]]
        self.assertEqual(reasons[0], "quote_unusable")
        self.assertIn("broker_asset_unavailable", reasons)
        self.assertEqual(self.loop.trader.requested, ["DOGE/USD"])

    def test_protective_exit_error_skips_ai_for_that_pair(self):
        pair = "DOGE/USD"
        self.loop.positions[pair] = held("10", "10")
        self.loop._protect = mock.Mock(side_effect=lambda quote, *a, **k: (
            {"action": "sell", "reason": "stop_hit", "order": {}} if quote["pair"] == pair else None))
        self.loop._submit = mock.Mock(side_effect=CryptoPaperError("paper_order_rejected"))
        self.loop.trader = FakeTrader({pair: (self._decision(pair, "exit"), "ok")})
        out = self.loop.cycle(report(self.PAIRS, "10"))
        self.assertEqual(out["orders_submitted"], 0)
        self.assertEqual(out["decisions"][0], {"pair": pair, "action": "hold", "intent": "sell",
                                               "reason": "paper_order_rejected"})
        self.assertIn(pair, self.loop.trader.decisions)  # AI not consulted after the exit attempt

    def test_protective_exit_that_leaves_an_order_pending_returns_early(self):
        pair = "DOGE/USD"
        self.loop.positions[pair] = held("10", "10")
        self.loop._protect = mock.Mock(side_effect=lambda quote, *a, **k: (
            {"action": "sell", "reason": "stop_hit", "order": {}} if quote["pair"] == pair else None))

        def pending(built, quote, limits):
            self.loop.pending["c1"] = {"symbol": pair, "side": "sell", "check_after": XNOW + timedelta(hours=1)}
            return {"pair": pair, "action": "sell", "reason": "crypto_order_pending"}
        self.loop._submit = pending
        self.loop.trader = FakeTrader()
        out = self.loop.cycle(report(self.PAIRS, "10"))
        self.assertEqual(out["orders_submitted"], 1)
        self.assertEqual(self.loop.trader.requested, [])

    def test_exits_only_skips_ai(self):
        self.loop.trader = FakeTrader({"DOGE/USD": (self._decision("DOGE/USD", "enter"), "ok")})
        out = self.loop.cycle(report(self.PAIRS, "10"), exits_only=True)
        self.assertEqual((out["orders_submitted"], self.loop.trader.requested), (0, []))

    def test_ai_error_detail_restricted_exit_refused_entry_and_hold(self):
        self.loop.positions["DOGE/USD"] = held("10", "10")
        self.loop._protect = mock.Mock(return_value=None)
        self.loop._submit = self._submit
        self.loop.inventory_restrictions = {"DOGE/USD": {"reason": "orphan"}}
        self.loop.trader = FakeTrader({"DOGE/USD": (self._decision("DOGE/USD", "exit"), "ok"),
                                       "PEPE/USD": (None, "ai_error")})
        out = self.loop.cycle(report(self.PAIRS, "10"))
        rows = {d["pair"]: d for d in out["decisions"]}
        self.assertEqual(rows["DOGE/USD"]["reason"], "crypto_inventory_review_required")
        self.assertEqual(rows["PEPE/USD"], {"pair": "PEPE/USD", "action": "hold", "reason": "ai_error",
                                            "detail": "api_http_400"})
        self.loop.inventory_restrictions = {}
        self.loop.positions = {}
        self.loop._ai_buy = mock.Mock(return_value=(None, "ai_size_zero"))
        self.loop.trader = FakeTrader({"DOGE/USD": (self._decision("DOGE/USD", "enter"), "ok"),
                                       "PEPE/USD": (self._decision("PEPE/USD", "hold"), "ok")})
        out = self.loop.cycle(report(self.PAIRS, "10.01", tick=1))
        rows = {d["pair"]: d["reason"] for d in out["decisions"]}
        self.assertEqual(rows, {"DOGE/USD": "ai_size_zero", "PEPE/USD": "ai_hold"})
        self.assertEqual(self.submitted, [])

    def test_ai_exit_and_entry_submit_errors(self):
        self.loop.positions["DOGE/USD"] = held("10", "10")
        self.loop._protect = mock.Mock(return_value=None)
        self.loop._submit = mock.Mock(side_effect=CryptoPaperError("paper_order_rejected"))
        self.loop.trader = FakeTrader({"DOGE/USD": (self._decision("DOGE/USD", "exit"), "ok")})
        out = self.loop.cycle(report(self.PAIRS, "10"))
        self.assertEqual(out["decisions"][0]["intent"], "sell")
        built = self.loop._submit.call_args.args[0]
        self.assertEqual((built["reason"], built["order"]["time_in_force"], built["order"]["qty"]),
                         ("ai_exit", "ioc", "10"))

    def test_entry_waits_while_an_exit_is_due(self):
        self.loop.positions["DOGE/USD"] = {**held("10", "10"), "exit_due": "stop_hit"}
        self.loop._protect = mock.Mock(return_value=None)
        self.loop.trader = FakeTrader({"PEPE/USD": (self._decision("PEPE/USD", "enter"), "ok")})
        out = self.loop.cycle(report(self.PAIRS, "10"))
        self.assertEqual({d["pair"]: d["reason"] for d in out["decisions"]}["PEPE/USD"], "ai_enter")

    def test_request_failure_is_logged_not_raised(self):
        self.loop.trader = FakeTrader(fail_request=True)
        with self.assertLogs("momentum.ai_paper_trader", "WARNING") as logs:
            self.loop.cycle(report(self.PAIRS, "10"))
        self.assertEqual(len(logs.output), 2)


# --------------------------------------------------- confirmed learning net

class FakeJournal:
    def __init__(self, payloads):
        self.payloads = payloads

    def events(self, *, event_type=None):
        return [{"payload": payload} for payload in self.payloads]


class ClosedLearningNetTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.loop, _ = make_loop(self.dir.name, StubModel())
        self.last = {"client_order_id": "sell-2", "side": "sell", "pnl": "1", "qty": "1", "entry_price": "100"}

    def net(self, payloads, last=None):
        self.loop.journal = FakeJournal(payloads)
        return self.loop._closed_learning_net(PAIR, last or self.last)

    def test_partial_sells_since_the_buy_are_summed(self):
        payloads = [
            {"pair": PAIR, "qty": "2", "fill": {"client_order_id": "buy-1", "side": "buy"}},
            {"pair": PAIR, "qty": "1", "fill": {"client_order_id": "sell-1", "side": "sell", "pnl": "0.5",
                                                "allocated_cost_basis_usd": "100"}},
            "not a dict payload",
            {"pair": "ETH/USD", "qty": "0", "fill": {"side": "sell"}},
            {"pair": PAIR, "qty": "0", "fill": {"client_order_id": "sell-2", "side": "sell"}},
        ]
        self.assertEqual(self.net(payloads), (D("1.5"), D("200")))

    def test_previous_close_stops_the_walk(self):
        payloads = [{"pair": PAIR, "qty": "0", "fill": {"client_order_id": "old", "side": "sell", "pnl": "-9",
                                                         "qty": "1", "entry_price": "1"}}]
        self.assertEqual(self.net(payloads), (D("1"), D("100")))

    def test_unknown_side_rows_are_skipped(self):
        payloads = [{"pair": PAIR, "qty": "1", "fill": {"client_order_id": "x", "side": "adjust"}}]
        self.assertEqual(self.net(payloads), (D("1"), D("100")))

    def test_malformed_history_means_no_learning(self):
        self.assertIsNone(self.net([{"pair": PAIR, "qty": "1", "fill": "text"}]))
        self.assertIsNone(self.net([{"pair": PAIR, "qty": "abc", "fill": {"client_order_id": "x", "side": "sell"}}]))
        self.assertIsNone(self.net([{"pair": PAIR, "fill": {"client_order_id": "x", "side": "sell"}}]))
        self.assertIsNone(self.net([], last={"client_order_id": "s", "pnl": "1"}))           # no basis fields
        self.assertIsNone(self.net([], last={**self.last, "pnl": "NaN"}))                     # not finite
        self.assertIsNone(self.net([], last={**self.last, "qty": "0"}))                       # zero basis
        self.loop.journal = None
        self.assertEqual(self.loop._closed_learning_net(PAIR, self.last), (D("1"), D("100")))


if __name__ == "__main__":
    unittest.main()
