"""Offline integration of broker-wide Gemini paper decisions and confirmed-fill memory."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from momentum import ai_paper_trader as apt
from momentum.ai_advisor import AIAdvisor, AdvisorConfig, Signal, Throttle
from momentum.alpaca import PaperClient
from momentum.ai_paper_trader import AICryptoPaperLoop, ExecuteSettings, GeminiCryptoTrader, _ImmediateExecutor
from momentum.crypto_paper_strategy import quote_from_row
from momentum.journal import Journal
from momentum.trade_learning import ExecutionLearningMemory
from test_ai_advisor import bars
from test_ai_paper_trading import Mono, ready
from test_crypto_exploration import Broker, D, NOW, Universe, report


class Model:
    """Return an explicit decision for the requested pair/symbol and record facts."""
    def __init__(self, *, actions=None, confidence=0.01, size=0.5):
        self.actions = list(actions or [])
        self.confidence = confidence
        self.size = size
        self.prompts = []

    def generate(self, parts, **kwargs):
        facts = json.loads(parts[0]["text"].split("\n", 1)[1])
        self.prompts.append(facts)
        if "pair" in facts:
            action = self.actions.pop(0) if self.actions else "enter"
            return json.dumps({"pair": facts["pair"], "action": action,
                               "size_fraction": self.size, "confidence": self.confidence,
                               "reason": "paper experiment using observed market features"})
        return json.dumps({"symbol": facts["symbol"], "call": "buy", "pattern": "breakout",
                           "confidence": self.confidence, "reason": "paper candle experiment"})


class ConfirmedBroker(Broker):
    def __call__(self, method, url, headers, payload):
        response = super().__call__(method, url, headers, payload)
        if method == "POST" and response.get("status") == "filled":
            response.update(id=f"paper-order-{len(self.orders)}", filled_at=NOW.isoformat(),
                            updated_at=NOW.isoformat())
        return response


def settings(**changes):
    return replace(ExecuteSettings(), min_interval_seconds=0, max_calls_per_day=100,
                   min_confidence=0.99, max_entries_per_day=0, **changes)


def make_loop(directory, pairs, *, model=None, broker=None, cfg=None, opts=None, learning=None):
    opts = opts or settings()
    cfg = cfg or ready(directory, opts, paper_exploration_enabled=True)
    model = model or Model()
    broker = broker or ConfirmedBroker()
    mono = Mono()
    trader = GeminiCryptoTrader(opts, log_dir=str(Path(directory) / "ai"), client=model,
                                clock=lambda: NOW, monotonic=mono, executor=_ImmediateExecutor(),
                                paper_exploration_enabled=True, learning=learning)
    loop = AICryptoPaperLoop(cfg, trader=trader, journal=Journal(cfg.db_path), clock=lambda: NOW,
                            transport=broker, universe=Universe(pairs))
    return loop, trader, model, broker, mono


def fill(identity, symbol, side, qty, price, *, offset=0, asset_class="us_equity"):
    return {"id": identity, "client_order_id": identity + "-client", "symbol": symbol,
            "asset_class": asset_class, "side": side, "status": "filled",
            "filled_qty": str(qty), "filled_avg_price": str(price),
            "filled_at": (NOW - timedelta(minutes=10) + timedelta(seconds=offset)).isoformat(),
            "updated_at": (NOW - timedelta(minutes=10) + timedelta(seconds=offset)).isoformat()}


class CryptoExplorationAITests(unittest.TestCase):
    def test_all_eight_pairs_get_advice_and_orders_stay_inside_hard_risk_caps(self):
        pairs = tuple(f"COIN{i:02}/USD" for i in range(8))
        with tempfile.TemporaryDirectory() as directory:
            loop, trader, model, broker, _ = make_loop(directory, pairs)
            trader.book.entries_by_day[trader.book._ny_day()] = 100
            trader.book.outcomes = [{"win": False, "pnl": -100, "recorded_at": NOW.isoformat()}] * 12
            loop.realized = D("-100000")
            first = loop.cycle(report(pairs, "0.01", tick=0))
            self.assertEqual(first["orders_submitted"], 0)
            self.assertEqual({p["pair"] for p in model.prompts}, set(pairs))
            with patch.object(apt, "decide_crypto", side_effect=AssertionError("fabricated sizing history")):
                second = loop.cycle(report(pairs, "0.0101", tick=1))
                self.assertEqual(second["orders_submitted"], 0, second)
                self.assertTrue(any("daily_loss_limit" in item["reason"] for item in second["decisions"]))
                loop.realized = D(0)
                third = loop.cycle(report(pairs, "0.0102", tick=2))
            self.assertEqual(third["orders_submitted"], 3, third)
            self.assertEqual(len(loop.positions), 3)
            self.assertLessEqual(loop._exposure(), D("1000"))
            for order in broker.orders:
                self.assertGreater(D(order["qty"]), 500)
                # $10,000 verified equity * 5% configured allocation * 50% AI fraction.
                self.assertAlmostEqual(D(order["qty"]) * D(order["limit_price"]), D("250"), places=6)
            self.assertEqual(trader.learning_summary()["confirmed_fill_count"], 3)

    def test_discretionary_exit_uses_confirmed_fill_price_and_replay_repairs_learning_gap(self):
        pairs = ("DOGE/USD",)
        with tempfile.TemporaryDirectory() as directory:
            model = Model(actions=["enter", "exit", "hold"])
            loop, trader, _, broker, _ = make_loop(directory, pairs, model=model)
            loop.cycle(report(pairs, "10", tick=0))
            self.assertEqual(loop.cycle(report(pairs, "10.01", tick=1))["orders_submitted"], 1)
            entry_qty = loop.positions[pairs[0]]["qty"]
            entry_price = loop.positions[pairs[0]]["entry"]
            exit_result = loop.cycle(report(pairs, "10.02", tick=2))
            self.assertEqual(exit_result["orders_submitted"], 1, exit_result)
            self.assertEqual(loop.positions, {})
            observed = trader.learning_summary(pair=pairs[0])
            self.assertEqual(observed["confirmed_fill_count"], 2)
            self.assertEqual(observed["sample_count"], 1)
            self.assertEqual(D(observed["gross_pnl"]), entry_qty * (D("9") - entry_price))
            self.assertIsNone(observed["net_pnl"])
            self.assertFalse(observed["fees_complete"])
            self.assertLess(D(model.prompts[-1]["your_recent_performance"]["gross_pnl"]), 0)
            self.assertNotIn("ai_entries_left_today", model.prompts[-1]["limits"])

            repaired = ExecutionLearningMemory(Path(directory) / "repaired")
            replay_trader = GeminiCryptoTrader(settings(), log_dir=str(Path(directory) / "replay-log"),
                                               client=Model(), clock=lambda: NOW, executor=_ImmediateExecutor(),
                                               paper_exploration_enabled=True, learning=repaired)
            AICryptoPaperLoop(loop.config, trader=replay_trader, journal=loop.journal,
                              clock=lambda: NOW, transport=broker, universe=loop.universe)
            AICryptoPaperLoop(loop.config, trader=replay_trader, journal=loop.journal,
                              clock=lambda: NOW, transport=broker, universe=loop.universe)
            replayed = repaired.summary(market="crypto")
            self.assertEqual(replayed["confirmed_fill_count"], 2)
            self.assertEqual(replayed["sample_count"], 1)
            self.assertEqual(replayed["gross_pnl"], observed["gross_pnl"])
            self.assertIn("decision_id", replayed["examples"][0]["context"]["entry"])

    def test_exit_only_uses_protection_without_executing_or_consuming_ai_advice(self):
        pairs = ("DOGE/USD",)
        with tempfile.TemporaryDirectory() as directory:
            model = Model(actions=["enter", "exit"])
            loop, trader, _, broker, _ = make_loop(directory, pairs, model=model)
            loop.cycle(report(pairs, "10", tick=0))
            self.assertEqual(loop.cycle(report(pairs, "10.01", tick=1))["orders_submitted"], 1)
            result = loop.cycle(report(pairs, "10.02", tick=2), exits_only=True)
            self.assertEqual(result["orders_submitted"], 0)
            self.assertEqual(len(model.prompts), 2)
            self.assertIn(pairs[0], trader._decisions)
            actual_stop = loop.cycle(report(pairs, "9.80", tick=3), exits_only=True)
            self.assertEqual(actual_stop["orders_submitted"], 1, actual_stop)
            self.assertEqual(actual_stop["decisions"][-1]["reason"], "stop_hit")
            self.assertEqual([order["side"] for order in broker.orders], ["buy", "sell"])

    def test_acknowledgment_and_missing_execution_timestamp_do_not_become_learned_fills(self):
        pairs = ("DOGE/USD",)
        for broker in (Broker(pending=True), Broker()):
            with self.subTest(pending=broker.pending), tempfile.TemporaryDirectory() as directory:
                loop, trader, _, _, _ = make_loop(directory, pairs, broker=broker)
                loop.cycle(report(pairs, tick=0))
                loop.cycle(report(pairs, "10.01", tick=1))
                self.assertEqual(trader.learning_summary()["confirmed_fill_count"], 0)
                self.assertEqual(trader.learning_summary()["sample_count"], 0)
                if not broker.pending:
                    self.assertEqual(trader.learning_summary()["last_ingestion"]["rejected"], 1)

    def test_out_of_order_quote_does_not_consume_or_execute_a_model_decision(self):
        pairs = ("DOGE/USD",)
        with tempfile.TemporaryDirectory() as directory:
            loop, trader, _, broker, _ = make_loop(directory, pairs)
            loop.cycle(report(pairs, "10", tick=1))
            result = loop.cycle(report(pairs, "10.01", tick=0))
            self.assertEqual(result["orders_submitted"], 0)
            self.assertIn("out_of_order_quote", {row["reason"] for row in result["decisions"]})
            self.assertEqual(broker.orders, [])
            self.assertIn("DOGE/USD", trader._decisions)

    def test_api_call_budget_remains_and_does_not_become_an_order_limit(self):
        pairs = tuple(f"COIN{i:02}/USD" for i in range(6))
        opts = replace(settings(), max_calls_per_day=2)
        with tempfile.TemporaryDirectory() as directory:
            loop, trader, model, broker, mono = make_loop(directory, pairs, opts=opts)
            loop.cycle(report(pairs, tick=0))
            result = loop.cycle(report(pairs, "10.01", tick=1))
            mono.t += 86400
            loop.cycle(report(pairs, "10.02", tick=2))
            self.assertEqual(len(model.prompts), 2)
            self.assertEqual(result["orders_submitted"], 2, result)
            self.assertEqual(len(broker.orders), 2)
            self.assertEqual(trader.throttle._count, 2)

    def test_quote_refreshes_rotate_api_attention_beyond_first_three(self):
        pairs = tuple(f"COIN{i:02}/USD" for i in range(7))
        opts = replace(settings(), min_interval_seconds=4)
        with tempfile.TemporaryDirectory() as directory:
            loop, _, model, _, mono = make_loop(directory, pairs, opts=opts)
            for index in range(7):
                loop.cycle(report(pairs, str(D("10") + D(index) / 100), tick=index))
                mono.t += 4
            self.assertEqual({p["pair"] for p in model.prompts}, set(pairs))


class SharedLearningPromptTests(unittest.TestCase):
    def test_stock_order_context_is_durable_before_ack_and_separate_for_entry_and_exit(self):
        class StockEntryExitModel:
            def __init__(self):
                self.calls = 0

            def generate(self, parts, **kwargs):
                facts = json.loads(parts[0]["text"].split("\n", 1)[1])
                self.calls += 1
                entering = self.calls == 1
                return json.dumps({"symbol": facts["symbol"], "call": "buy" if entering else "sell",
                    "pattern": "breakout" if entering else "reversal", "confidence": 0.2,
                    "reason": "entry from observed acceleration" if entering else "exit after observed reversal"})

        for entry_filled_before_restart in (False, True):
            with self.subTest(entry_filled_before_restart=entry_filled_before_restart), \
                    tempfile.TemporaryDirectory() as directory:
                cfg = AdvisorConfig(enabled=True, api_key="fake-test-key", mode="paper_execute",
                                    min_interval_seconds=0, analysis_interval_seconds=0,
                                    log_dir=directory)
                advisor = AIAdvisor(cfg, client=StockEntryExitModel(), executor=_ImmediateExecutor(),
                                    paper_exploration_enabled=True, today=lambda: "2026-12-05")
                self.addCleanup(advisor.close)
                observed_at = (NOW - timedelta(minutes=11)).isoformat()
                entry = {"symbol": "SMALL", "setup_id": "shared-entry-exit-setup", "side": "buy",
                         "qty": 2, "entry_limit": "10", "limit_price": "10", "stop_price": "9",
                         "target_price": "12", "source": "ai", "observed_at": observed_at}
                exit_intent = {**entry, "side": "sell", "exit_generation": 1, "limit_price": "11",
                               "observed_at": (NOW - timedelta(minutes=10)).isoformat()}
                entry_id = PaperClient.client_order_id(entry)
                exit_id = PaperClient.client_order_id(exit_intent)
                self.assertNotEqual(entry_id, exit_id)
                entry_fill = {**fill("broker-entry", "SMALL", "buy", 2, 10),
                              "client_order_id": entry_id, "intent": entry}
                exit_fill = {**fill("broker-exit", "SMALL", "sell", 2, 11, offset=1),
                             "client_order_id": exit_id, "intent": exit_intent}

                self.assertEqual(advisor.start_reads([("SMALL", bars(),
                    {"gain_pct": 3, "decision_feature": "entry-acceleration"})]), ["SMALL"])
                entry_signal = advisor.signal("SMALL")
                advisor.note_candidate("ai", entry, entry_signal, submitted=False, outcome="entry_intent")
                self.assertEqual(advisor.learning_summary()["confirmed_fill_count"], 0)
                # Acknowledgment is still not execution evidence.
                acknowledged = {**entry_fill, "status": "accepted", "filled_qty": "0",
                                "filled_avg_price": None, "filled_at": None}
                self.assertEqual(advisor.record_confirmed_fills([acknowledged])["ignored"], 1)
                if entry_filled_before_restart:
                    self.assertEqual(advisor.record_confirmed_fills([entry_fill])["accepted"], 1)

                self.assertEqual(advisor.start_reads([("SMALL", bars(31),
                    {"gain_pct": -1, "decision_feature": "exit-reversal"})]), ["SMALL"])
                exit_signal = advisor.signal("SMALL")
                self.assertEqual(exit_signal.call, "sell")
                advisor.note_candidate("ai", exit_intent, exit_signal, submitted=False, outcome="exit_intent")

                # Both contexts must exist before a POST acknowledgment. The
                # same setup ID must not collapse the exit into the entry.
                with sqlite3.connect(str(advisor.learning.path)) as db:
                    decision_rows = db.execute("SELECT client_order_id,payload FROM decisions "
                                               "WHERE client_order_id IS NOT NULL").fetchall()
                by_client = {cid: json.loads(payload) for cid, payload in decision_rows}
                self.assertEqual(set(by_client), {entry_id, exit_id})
                self.assertEqual(by_client[entry_id]["decision_id"], "stock-order:" + entry_id)
                self.assertEqual(by_client[exit_id]["decision_id"], "stock-order:" + exit_id)
                self.assertEqual(by_client[entry_id]["reason"], "entry from observed acceleration")
                self.assertEqual(by_client[exit_id]["reason"], "exit after observed reversal")
                self.assertEqual(by_client[entry_id]["features"]["decision_feature"], "entry-acceleration")
                self.assertEqual(by_client[exit_id]["features"]["decision_feature"], "exit-reversal")
                advisor.close()

                restarted = AIAdvisor(cfg, client=Model(), executor=_ImmediateExecutor(),
                                      paper_exploration_enabled=True, today=lambda: "2026-12-05")
                self.addCleanup(restarted.close)
                self.assertEqual(restarted._order_contexts, {})
                ingested = restarted.record_confirmed_fills([entry_fill, exit_fill])
                self.assertEqual(ingested["rejected"], 0)
                self.assertEqual(ingested["duplicates"], int(entry_filled_before_restart))
                summary = restarted.learning_summary(symbol="SMALL")
                self.assertEqual(summary["confirmed_fill_count"], 2)
                self.assertEqual(summary["sample_count"], 1)
                self.assertEqual(summary["gross_pnl"], "2")
                self.assertIsNone(summary["net_pnl"])
                example = summary["examples"][0]
                buy_context = example["context"]["entry"]["decision"]
                sell_context = example["context"]["exit"]["decision"]
                self.assertEqual(buy_context["reason"], "entry from observed acceleration")
                self.assertEqual(sell_context["reason"], "exit after observed reversal")
                self.assertEqual(buy_context["features"]["decision_feature"], "entry-acceleration")
                self.assertEqual(sell_context["features"]["decision_feature"], "exit-reversal")
                self.assertIn("recent_bars", buy_context["features"])
                self.assertIn("recent_bars", sell_context["features"])

    def test_shared_memory_accepts_one_and_thirty_two_character_crypto_bases(self):
        for pair in ("X/USD", "A" * 32 + "/USD"):
            with self.subTest(pair=pair), tempfile.TemporaryDirectory() as directory:
                memory = ExecutionLearningMemory(directory)
                result = memory.record_confirmed_fills([
                    fill("buy", pair, "buy", 2, 1, asset_class="crypto"),
                    fill("sell", pair, "sell", 2, 1.5, offset=1, asset_class="crypto"),
                ])
                self.assertEqual(result["accepted"], 2, result)
                summary = memory.summary(market="crypto", symbol=pair)
                self.assertEqual(summary["sample_count"], 1)
                self.assertEqual(summary["gross_pnl"], "1")
                self.assertEqual(summary["examples"][0]["symbol"], pair)

    def test_stock_and_crypto_prompts_read_latest_actual_history_from_shared_store(self):
        with tempfile.TemporaryDirectory() as directory:
            memory = ExecutionLearningMemory(Path(directory) / "shared")
            memory.record_confirmed_fills([
                fill("stock-buy", "SMALL", "buy", 2, 10),
                fill("stock-sell", "SMALL", "sell", 2, 11, offset=1),
                fill("crypto-buy", "DOGE/USD", "buy", 3, 1, asset_class="crypto"),
                fill("crypto-sell", "DOGE/USD", "sell", 3, 0.9, offset=1, asset_class="crypto"),
            ])
            stock_model = Model()
            stock_cfg = AdvisorConfig(enabled=True, api_key="fake-test-key", mode="paper_execute",
                                      min_interval_seconds=0, analysis_interval_seconds=0,
                                      min_confidence=0.99, max_trades_per_day=0,
                                      log_dir=str(Path(directory) / "stock"))
            advisor = AIAdvisor(stock_cfg, client=stock_model, executor=_ImmediateExecutor(),
                                paper_exploration_enabled=True, learning=memory,
                                today=lambda: "2026-12-05")
            advisor._ai_trades["2026-12-05"] = 50
            self.assertEqual(advisor.start_reads([("SMALL", bars(), {"gain_pct": 3})]), ["SMALL"])
            signal = advisor.signal("SMALL")
            self.assertIsNotNone(signal)
            self.assertIsNone(advisor.wants_ai_entry(signal))
            self.assertTrue(advisor.agrees(signal))
            stock_history = stock_model.prompts[-1]["learning_history"]
            self.assertEqual(stock_history["market"], "stocks")
            self.assertEqual(stock_history["sample_count"], 1)
            self.assertEqual(stock_history["gross_pnl"], "2")
            self.assertIsNone(stock_history["net_pnl"])

            _, trader, crypto_model, _, _ = make_loop(directory, ("DOGE/USD",), learning=memory)
            quote = quote_from_row(report(("DOGE/USD",), tick=0)["rows"][0], now=NOW,
                                   paper_exploration_enabled=True)
            self.assertTrue(trader.request(quote, [D("9")], None))
            crypto_history = crypto_model.prompts[-1]["your_recent_performance"]
            self.assertEqual(crypto_history["market"], "crypto")
            self.assertEqual(crypto_history["sample_count"], 1)
            self.assertEqual(crypto_history["gross_pnl"], "-0.3")
            self.assertFalse(crypto_history["execution_gate"])

            # A separate connection writes new verified fills; next chart read sees them.
            reconnected = ExecutionLearningMemory(Path(directory) / "shared")
            reconnected.record_confirmed_fills([
                fill("stock-buy-2", "SMALL", "buy", 1, 5, offset=2),
                fill("stock-sell-2", "SMALL", "sell", 1, 4, offset=3),
            ])
            updated_bars = bars(31)
            self.assertEqual(advisor.start_reads([("SMALL", updated_bars, {"gain_pct": 1})]), ["SMALL"])
            self.assertEqual(stock_model.prompts[-1]["learning_history"]["sample_count"], 2)
            self.assertEqual(stock_model.prompts[-1]["learning_history"]["gross_pnl"], "1")
            self.assertEqual(stock_model.prompts[-1]["learning_history"]["symbol_outcomes"]["sample_count"], 2)
            advisor.close()

    def test_stock_model_api_budget_remains_active(self):
        with tempfile.TemporaryDirectory() as directory:
            model = Model()
            cfg = AdvisorConfig(enabled=True, api_key="fake", mode="cotrade", max_calls_per_day=1,
                                min_interval_seconds=0, analysis_interval_seconds=0, log_dir=directory)
            advisor = AIAdvisor(cfg, client=model, executor=_ImmediateExecutor(), paper_exploration_enabled=True,
                                today=lambda: "2026-12-05")
            queued = advisor.start_reads([("ONE", bars(), {}), ("TWO", bars(), {})])
            self.assertEqual(queued, ["ONE"])
            self.assertEqual(len(model.prompts), 1)
            advisor.close()


if __name__ == "__main__":
    unittest.main()
