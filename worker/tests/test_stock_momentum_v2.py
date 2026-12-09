"""Stocks Liquid Momentum V2 (strategy draft e02f53de): paper-only sleeve tests."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import tempfile
import unittest

from momentum.config import Config, ConfigError
from momentum.day_trade_session import DayTradeScope, foreign_filter, latest_equity_buyer
from momentum.journal import Journal
from momentum.models import Quote
from momentum.risk import RiskConfig, RiskManager
from momentum.session import PaperSession
from momentum.stock_momentum_v2 import (entry_limit_reason, five_minute_bars, momentum_exit_reason,
                                        session_vwap)
from momentum.strategy import evaluate_exit, evaluate_setup, load_strategy
from worker_fakes import FakeVenue, armed_config

NOW = "2026-10-16T14:30:05+00:00"          # Friday 10:30:05 ET (09:30 CT)
SIGNAL_START = datetime.fromisoformat("2026-10-16T14:25:00+00:00")
MOMENTUM = {"preset": "liquid_momentum_iex_v2"}


def bars_5m(*, last=("101.19", "101.36", "101.15", "101.34"), last_volume=2000, n=60, step=D("0.02")):
    rows = []
    for i in range(n):
        c = D(100) + step * i
        rows.append({"start": (SIGNAL_START - timedelta(minutes=5 * (n - i))).isoformat(), "open": str(c - D("0.01")),
                     "high": str(c + D("0.05")), "low": str(c - D("0.10")), "close": str(c), "volume": "1000"})
    o, h, l, c = last
    rows.append({"start": SIGNAL_START.isoformat(), "open": o, "high": h, "low": l, "close": c,
                 "volume": str(last_volume)})
    return rows


def venue_snapshot(venue, symbol="AAPL", bid="101.34", ask="101.36", **bar_kwargs):
    snap = venue.snapshot(symbol, bid=bid, ask=ask)
    snap["bars_5m"] = bars_5m(**bar_kwargs)
    snap["session_vwap"] = "100.50"
    return snap


def momentum_config(directory, watchlist=("AAPL", "NVDA")):
    cfg = replace(armed_config(directory), watchlist=watchlist, strategy_overrides=dict(MOMENTUM))
    return replace(cfg, paper_reviewed_config_hash=cfg.review_hash())


def at_now(venue):
    venue.now = datetime.fromisoformat(NOW)
    return venue


class BarBuildingTests(unittest.TestCase):
    def test_five_minute_bars_keep_regular_session_and_only_closed_buckets(self):
        minute = lambda t, o, h, l, c, v: {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
        rows = [minute("2026-10-16T13:29:00Z", 1, 1, 1, 1, 999),           # 09:29 ET premarket: dropped
                minute("2026-10-16T13:30:00Z", 10, 11, 9, 10.5, 100),
                minute("2026-10-16T13:31:00Z", 10.5, 12, 10, 11, 200),
                minute("2026-10-16T13:34:00Z", 11, 11.5, 10.8, 11.2, 50),
                minute("2026-10-16T13:35:00Z", 11.2, 11.3, 11.1, 11.25, 70)]  # bucket 09:35 still open
        out = five_minute_bars(rows, datetime(2026, 10, 16, 13, 39, tzinfo=timezone.utc))
        self.assertEqual(len(out), 1)
        bar = out[0]
        self.assertEqual((bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]),
                         ("10", "12", "9", "11.2", "350"))
        self.assertEqual(len(five_minute_bars(rows, datetime(2026, 10, 16, 13, 40, tzinfo=timezone.utc))), 2)

    def test_session_vwap_uses_today_regular_session_only(self):
        rows = [{"t": "2026-10-15T19:59:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 10 ** 6},
                {"t": "2026-10-16T13:30:00Z", "o": 10, "h": 12, "l": 9, "c": 9, "v": 100},
                {"t": "2026-10-16T13:31:00Z", "o": 10, "h": 21, "l": 18, "c": 18, "v": 100}]
        vwap = D(session_vwap(rows, datetime(2026, 10, 16).date(), datetime(2026, 10, 16, 14, tzinfo=timezone.utc)))
        self.assertEqual(vwap, D("14.5"))


class SignalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = momentum_config(self.tmp.name)
        self.strategy = load_strategy(self.cfg.strategy_overrides)
        self.venue = at_now(FakeVenue(self.cfg))

    def tearDown(self):
        self.tmp.cleanup()

    def evaluate(self, snap):
        return evaluate_setup(snap, self.strategy)

    def test_accepted_breakout_builds_ioc_marketable_limit_with_draft_exits(self):
        decision = self.evaluate(venue_snapshot(self.venue))
        self.assertTrue(decision.accepted, decision.to_dict())
        intent = decision.intent
        self.assertEqual(intent["time_in_force"], "ioc")
        self.assertEqual(intent["profile"], "liquid_momentum_iex_v2")
        self.assertEqual(D(intent["entry_limit"]), D("101.41"))     # floor(101.36 x 1.0005)
        self.assertLessEqual(D(intent["entry_limit"]), D("101.36") * D("1.0005"))
        self.assertEqual(D(intent["stop_price"]), D("100.59"))      # -0.8%
        self.assertEqual(D(intent["target_price"]), D("103.44"))    # +2%

    def test_each_failed_condition_has_its_own_reason(self):
        cases = {
            "below_session_vwap": lambda s: s.update(session_vwap="102"),
            "no_breakout_close": lambda s: s.update(bars_5m=bars_5m(last=("101.19", "101.25", "101.15", "101.24"))),
            "breakout_volume_too_low": lambda s: s.update(bars_5m=bars_5m(last_volume=1400)),
            "breakout_bar_too_large": lambda s: s.update(bars_5m=bars_5m(last=("101.0", "101.36", "100.95", "101.34"))),
            "weak_close_in_range": lambda s: s.update(bars_5m=bars_5m(last=("101.19", "101.36", "101.14", "101.29"))),
            "ema20_not_above_ema50": lambda s: s.update(bars_5m=bars_5m(step=D("-0.02"), last=("98.9", "101.36", "98.85", "101.34"))),
            "insufficient_5m_history": lambda s: s.update(bars_5m=bars_5m(n=20)),
            "spread_too_wide": lambda s: s["quote"].update(bid="101.20", ask="101.36"),
        }
        for reason, mutate in cases.items():
            snap = venue_snapshot(self.venue)
            mutate(snap)
            decision = self.evaluate(snap)
            self.assertFalse(decision.accepted, reason)
            self.assertEqual(decision.reasons[0], reason, decision.to_dict())

    def test_entry_window_is_9_to_11_ct(self):
        for stamp, ok in (("2026-10-16T13:59:30+00:00", False), ("2026-10-16T14:00:00+00:00", True),
                          ("2026-10-16T15:59:59+00:00", True), ("2026-10-16T16:00:00+00:00", False)):
            self.venue.now = datetime.fromisoformat(stamp)
            snap = venue_snapshot(self.venue)
            decision = self.evaluate(snap)
            self.assertEqual(decision.reasons[0] != "outside_entry_window", ok, (stamp, decision.reasons))

    def test_stale_signal_bar_and_stale_quote_are_rejected(self):
        self.venue.now = datetime.fromisoformat(NOW) + timedelta(minutes=5)
        self.assertEqual(self.evaluate(venue_snapshot(self.venue)).reasons[0], "stale_completed_bars")
        self.venue.now = datetime.fromisoformat(NOW)
        snap = venue_snapshot(self.venue)
        snap["quote"]["timestamp"] = (self.venue.now - timedelta(seconds=3)).isoformat()
        self.assertFalse(self.evaluate(snap).accepted)

    def test_low_rvol_and_leveraged_etf_are_rejected(self):
        snap = venue_snapshot(self.venue)
        snap["rvol"]["current_volume"] = "1"
        self.assertEqual(self.evaluate(snap).reasons[0], "rvol_below_threshold")
        from momentum.stock_momentum_v2 import evaluate_momentum_setup
        quote = Quote.from_dict(snap["quote"], "iex")
        decision = evaluate_momentum_setup(snap, self.strategy, self.venue.now, "TQQQ", "iex", quote,
                                           rvol_fn=lambda: D(5))
        self.assertEqual(decision.reasons[0], "leveraged_or_inverse_etf_excluded")

    def test_symbol_outside_the_six_is_rejected(self):
        snap = venue_snapshot(self.venue, symbol="AMD")
        self.assertEqual(self.evaluate(snap).reasons[0], "symbol_not_in_preset_universe")


class ExitTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_strategy(MOMENTUM)
        self.opened = datetime.fromisoformat("2026-10-16T14:30:10+00:00")

    def reason(self, bid, *, high=None, minutes=5, at=None):
        now = at or self.opened + timedelta(minutes=minutes)
        quote = Quote.from_dict({"bid": bid, "ask": str(D(bid) + D("0.02")), "timestamp": now.isoformat(),
                                 "received_at": now.isoformat(), "feed": "iex"}, "iex")
        position = {"trail_high": high} if high is not None else {}
        return momentum_exit_reason(position, self.cfg, now, quote, D("100"), D("99.20"), D("102"), self.opened)

    def test_stop_target_and_hold(self):
        self.assertEqual(self.reason("99.20"), "stop_reached")
        self.assertEqual(self.reason("102.00"), "target_reached")
        self.assertIsNone(self.reason("100.50"))
        self.assertEqual(self.reason("100.50", minutes=90), "maximum_holding_time")
        self.assertIsNone(self.reason("100.50", minutes=89))

    def test_trailing_stop_arms_at_1_3_pct_and_trails_0_7_pct(self):
        self.assertIsNone(self.reason("100.60", high="101.29"))            # never armed (+1.29%)
        self.assertIsNone(self.reason("100.60", high=None))
        self.assertIsNone(self.reason("101.00", high="101.50"))            # armed; 101.50 x 0.993 = 100.7895
        self.assertEqual(self.reason("100.78", high="101.50"), "trailing_stop")

    def test_flat_by_14_45_ct(self):
        at = datetime.fromisoformat("2026-10-16T19:45:00+00:00")             # 15:45 ET
        self.assertEqual(self.reason("100.50", at=at), "session_end")
        self.assertIsNone(self.reason("100.50", at=datetime.fromisoformat("2026-10-16T15:30:00+00:00")))

    def test_evaluate_exit_uses_momentum_rules(self):
        cfg = self.cfg
        now = self.opened + timedelta(minutes=10)
        snap = {"symbol": "AAPL", "feed": "iex", "now": now.isoformat(), "mode": "paper",
                "quote": {"bid": "100.78", "ask": "100.80", "timestamp": now.isoformat(), "received_at": now.isoformat(),
                          "feed": "iex"}}
        position = {"symbol": "AAPL", "qty": 9, "entry_price": "100", "stop_price": "99.20", "target_price": "102",
                    "opened_at": self.opened.isoformat(), "trail_high": "101.50"}
        decision = evaluate_exit(position, snap, cfg)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.reasons[0], "trailing_stop")


class ConfigAndRiskTests(unittest.TestCase):
    def test_existing_presets_keep_their_fingerprints(self):
        self.assertEqual(load_strategy({}).config_id,
                         "7cbf6fec45842d9f2c0eed097058ab544ce8e0f181f728e5895275e7ad9e54ce")
        self.assertEqual(load_strategy({"preset": "liquid_large_cap_iex_v1"}).config_id,
                         "85e2b3ddb722be0d507d2a4892dbec53e15e2f216fef889ee16274545aa06687")
        self.assertEqual(RiskConfig.for_stock_strategy(load_strategy({}), {}).config_id,
                         "a78b21d3558f9436a5765ddebd82f8518478a446cbb1bdd251b4d6ecff58b3d6")

    def test_momentum_settings_are_validated(self):
        with self.assertRaises(ValueError):
            load_strategy({"stop_pct": "0.01"})                       # not the momentum preset
        with self.assertRaises(ValueError):
            load_strategy({**MOMENTUM, "max_position_notional_usd": "5000"})
        with self.assertRaises(ValueError):
            load_strategy({**MOMENTUM, "target_pct": "0.01"})          # under 2R
        with self.assertRaises(ValueError):
            load_strategy({**MOMENTUM, "entry_end_et": "16:30"})

    def test_risk_sizes_whole_shares_under_8_dollars_and_1000_notional(self):
        strategy = load_strategy(MOMENTUM)
        risk = RiskConfig.for_stock_strategy(strategy, {})
        self.assertEqual((risk.per_trade_risk, risk.max_notional, risk.max_spread_bps), (D(8), D(1000), D(8)))
        with tempfile.TemporaryDirectory() as directory:
            cfg = momentum_config(directory)
            venue = at_now(FakeVenue(cfg))
            decision = evaluate_setup(venue_snapshot(venue), strategy)
            account = {"mode": "paper", "session_date": "2026-10-16", "as_of": venue.now.isoformat(),
                       "equity": "10000", "buying_power": "10000", "realized_pnl": "0", "fees": "0",
                       "unrealized_pnl": "0", "position_qty": 0, "open_order_qty": 0}
            checked = RiskManager(risk).assess(decision.intent, account, venue_snapshot(venue)["quote"], venue.now,
                                               connected=True, reconciled=True)
            self.assertTrue(checked.accepted, checked.to_dict())
            qty = checked.intent["qty"]
            self.assertEqual(qty, 9)
            self.assertLessEqual(D(checked.intent["notional"]), D(1000))
            self.assertLessEqual(D(checked.intent["planned_risk"]), D(8))

    def test_review_hash_and_day_trade_exclusions(self):
        base = Config.from_env({"WATCHLIST": "AAPL,MSFT,SPY"})
        self.assertEqual(base.shared_stock_symbols, frozenset())
        self.assertEqual(base.day_trade_scope_excluded, frozenset({"AAPL", "MSFT", "SPY"}))
        env = {"WATCHLIST": "SPY,QQQ,AAPL,MSFT,NVDA,TSLA", "STRATEGY_CONFIG_JSON": '{"preset":"liquid_momentum_iex_v2"}',
               "DAY_TRADE_EXCLUDED_SYMBOLS": "AAPL,MSFT,SPY", "DAY_TRADE_PROFILE": "small_cap_candle_patterns_iex_v1"}
        cfg = Config.from_env(env)
        self.assertEqual(cfg.shared_stock_symbols, frozenset({"QQQ", "NVDA", "TSLA"}))
        self.assertNotEqual(cfg.review_hash(), Config.from_env({**env, "DAY_TRADE_EXCLUDED_SYMBOLS": ""}).review_hash())
        with self.assertRaises(ConfigError):
            Config.from_env({**env, "DAY_TRADE_EXCLUDED_SYMBOLS": "BTC/USD"})


class OwnershipTests(unittest.TestCase):
    def test_shared_symbols_belong_to_the_newest_equity_buyer(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(directory + "/j.sqlite3")
            self.assertIsNone(latest_equity_buyer(journal, "TSLA"))
            journal.append("r", "day_trade_order_requested", {"client_order_id": "mlab_a",
                           "intent": {"symbol": "TSLA", "side": "buy"}}, key="a")
            self.assertEqual(latest_equity_buyer(journal, "TSLA"), "day_trade")
            journal.append("r", "paper_order_requested", {"client_order_id": "mlab_b",
                           "intent": {"symbol": "TSLA", "side": "buy"}}, key="b")
            journal.append("r", "day_trade_order_requested", {"client_order_id": "mlab_c",
                           "intent": {"symbol": "TSLA", "side": "sell"}}, key="c")
            self.assertEqual(latest_equity_buyer(journal, "TSLA"), "paper")
            owner = lambda symbol: latest_equity_buyer(journal, symbol)
            position, order = foreign_filter(("AAPL", "TSLA"), (frozenset({"mlab_a", "mlab_c"}), frozenset({"TSLA"})),
                                             frozenset({"TSLA"}), owner)
            self.assertFalse(position({"symbol": "TSLA"}))              # the sleeve bought last
            self.assertTrue(order({"symbol": "TSLA", "client_order_id": "mlab_c"}))
            self.assertFalse(order({"symbol": "TSLA", "client_order_id": "mlab_b"}))
            journal.append("r", "day_trade_order_requested", {"client_order_id": "mlab_d",
                           "intent": {"symbol": "TSLA", "side": "buy"}}, key="d")
            self.assertTrue(position({"symbol": "TSLA"}))
            # Unshared watchlist symbols keep the old symbol rule.
            self.assertFalse(position({"symbol": "AAPL"}))

    def test_default_scope_is_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            from momentum.day_trade_session import DayTradeEquitySession
            session = DayTradeEquitySession(cfg, None, Journal(cfg.db_path), providers=_NoProviders())
            self.assertEqual(session.scope.excluded_symbols, frozenset(cfg.watchlist))
            self.assertEqual(session.scope.shared_symbols, frozenset())
            shared = replace(cfg, watchlist=("AAPL", "TSLA"), day_trade_excluded_symbols=("AAPL",))
            session = DayTradeEquitySession(shared, None, Journal(cfg.db_path), providers=_NoProviders())
            self.assertTrue(session.scope.allows("TSLA"))
            self.assertFalse(session.scope.allows("AAPL"))
            self.assertEqual(session.scope.shared_symbols, frozenset({"TSLA"}))


class _NoProviders:
    gainers_scanner = float_provider = news_provider = None


class SessionTests(unittest.TestCase):
    def cycle(self, cfg, venue, journal, snaps):
        with PaperSession(cfg, venue.client, journal=journal, clock=lambda: venue.now) as session:
            return session.cycle(snapshots=snaps, session_ledger=venue.ledger(), execute=True)

    def test_session_submits_one_ioc_entry_then_daily_caps_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = momentum_config(directory)
            venue = at_now(FakeVenue(cfg))
            journal = Journal(cfg.db_path)
            result = self.cycle(cfg, venue, journal, [venue_snapshot(venue), venue_snapshot(venue, symbol="NVDA")])
            posts = [c for c in venue.calls if c["method"] == "POST"]
            self.assertEqual(len(posts), 1, result.get("actions"))
            payload = posts[0]["payload"]
            self.assertEqual((payload["time_in_force"], payload["extended_hours"], payload["side"]), ("ioc", False, "buy"))
            self.assertEqual(payload["qty"], "9")
            self.assertEqual(payload["limit_price"], "101.41")
            # The IOC fills; the same symbol cannot be re-entered today.
            client_id = payload["client_order_id"]
            venue.fill(client_id, 9, "101.36")
            requests = [e["payload"] for e in journal.events(event_type="paper_order_requested")]
            strategy = load_strategy(MOMENTUM)
            self.assertEqual(entry_limit_reason(strategy, "AAPL", "2026-10-16", requests),
                             "max_entries_per_symbol_per_day_reached")
            self.assertIsNone(entry_limit_reason(strategy, "NVDA", "2026-10-16", requests))
            three = requests * 3
            self.assertEqual(entry_limit_reason(strategy, "NVDA", "2026-10-16", three), "max_entries_per_day_reached")

    def test_unfilled_ioc_does_not_use_the_symbol_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = momentum_config(directory)
            venue = at_now(FakeVenue(cfg))
            journal = Journal(cfg.db_path)
            self.cycle(cfg, venue, journal, [venue_snapshot(venue)])
            order, = venue.orders.values()
            order["status"] = "canceled"                             # IOC expired unfilled
            with PaperSession(cfg, venue.client, journal=journal, clock=lambda: venue.now) as session:
                evidence = session._reconcile("paper-2026-10-16", venue.now)
                self.assertIsNone(session._momentum_entry_block("AAPL", "2026-10-16", evidence))

    def test_trail_high_is_persisted_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = momentum_config(directory)
            venue = at_now(FakeVenue(cfg))
            journal = Journal(cfg.db_path)
            self.cycle(cfg, venue, journal, [venue_snapshot(venue)])
            order, = venue.orders.values()
            venue.fill(order["client_order_id"], 9, "101.41")
            venue.advance(60)
            snap = venue_snapshot(venue, bid="102.90", ask="102.92")     # +1.47%: trail armed, high 102.90
            self.cycle(cfg, venue, journal, [snap])
            highs = journal.events(event_type="paper_trail_high")
            self.assertEqual(highs[-1]["payload"]["high"], "102.90")
            self.assertFalse([c for c in venue.calls if c["method"] == "POST" and c["payload"]["side"] == "sell"])
            venue.advance(60)
            snap = venue_snapshot(venue, bid="102.17", ask="102.19")     # 102.90 x 0.993 = 102.1797
            result = self.cycle(cfg, venue, journal, [snap])             # fresh session: high reloaded
            sells = [c for c in venue.calls if c["method"] == "POST" and c["payload"]["side"] == "sell"]
            self.assertEqual(len(sells), 1, result.get("actions"))
            exits = [a for a in result["actions"] if a.get("kind") == "paper_exit_intent"]
            self.assertEqual(exits[0]["intent"]["reason"], "trailing_stop")


if __name__ == "__main__":
    unittest.main()
