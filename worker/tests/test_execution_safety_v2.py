"""Execution & Safety Foundation V2 (paper only, offline).

Covers the new switches (break-even exit off, legacy 15-minute exit off, daily
loss cutoffs), fill/fee/MFE/MAE logging, and the 20 order-lifecycle cases the
V2 draft requires: partial fills, rejects, stale quotes, disconnects and
failed cancels (4 each). Pass criteria from the draft: no duplicate
positions, no unprotected positions, no unexplained P&L.
"""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
import tempfile
import unittest

from momentum.alpaca import AmbiguousSubmission, BrokerError
from momentum.config import Config, ConfigError
from momentum.crypto_paper_loop import CryptoPaperError, CryptoPaperLoop
from momentum.crypto_paper_strategy import exit_policy_from_config, protection_decision
from momentum.execution_safety import (CRYPTO_DAILY_LOSS_CUTOFF, STOCK_DAILY_LOSS_CUTOFF, ExcursionTracker,
                                       crypto_daily_loss_cutoff_hit, stock_daily_loss_cutoff_hit)
from momentum.journal import Journal
from momentum import paper_run_hooks
from test_crypto_paper_autopilot import NOW, PAIR, ready, rising_watches, watch
from test_paper_practice_mode import AccountTransport, buys
from test_crypto_entry_exit_policy import held, policy_config, quote
import test_day_trade_session as _dt

D = Decimal
BASE_ENV = {"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "k",
            "ALPACA_SECRET_KEY": "s", "CRYPTO_WATCHLIST": "BTC/USD", "CRYPTO_PAPER_EXECUTION_ENABLED": "true"}
V2_ENV = {"CRYPTO_BREAK_EVEN_EXIT_ENABLED": "false", "CRYPTO_LEGACY_HARD_EXIT_ENABLED": "false",
          "CRYPTO_DAILY_LOSS_CUTOFF_USD": "30", "STOCK_DAILY_LOSS_CUTOFF_USD": "24"}


def http_error(code, message="synthetic"):
    import json
    return HTTPError("https://paper-api.alpaca.markets/v2/orders", code, "err", {},
                     BytesIO(json.dumps({"message": message}).encode()))


class ScriptedTransport(AccountTransport):
    """Paper-only fake. `script` holds one behavior per POST: an exception to
    raise, or a dict of order-field overrides (e.g. a partial fill)."""

    def __init__(self):
        super().__init__()
        self.script = []
        self.orders = {}
        self.lookup_error = None

    def __call__(self, method, url, headers, payload):
        parts = urlsplit(url)
        if method == "GET" and parts.path.endswith(":by_client_order_id"):
            if self.lookup_error is not None:
                raise self.lookup_error
            cid = parse_qs(parts.query)["client_order_id"][0]
            if cid not in self.orders:
                raise http_error(404, "order not found")
            return dict(self.orders[cid])
        if method == "POST" and self.script:
            behavior = self.script.pop(0)
            self.calls.append({"method": method, "url": url, "payload": dict(payload)})
            if isinstance(behavior, BaseException):
                raise behavior
            order = {"id": "paper-%d" % len(self.calls), "status": "filled", "symbol": payload["symbol"],
                     "qty": payload["qty"], "side": payload["side"], "type": payload["type"],
                     "filled_qty": payload["qty"],
                     "filled_avg_price": payload.get("limit_price") or self.market_price,
                     "time_in_force": payload["time_in_force"], "client_order_id": payload["client_order_id"]}
            order.update(behavior(payload) if callable(behavior) else behavior)
            if payload["side"] == "buy" and D(order["filled_qty"]) > 0:
                self.held_qty = (D(order["filled_qty"]) * D("0.9975")).quantize(D("0.000000001"))
            self.orders[payload["client_order_id"]] = order
            return dict(order)
        out = super().__call__(method, url, headers, payload)
        if method == "POST" and isinstance(out, dict):
            self.orders[payload["client_order_id"]] = dict(out)
        return out


def sells(transport):
    return [c for c in transport.calls if c["method"] == "POST" and c["payload"]["side"] == "sell"]


def crypto_loop(directory, transport=None, *, practice=True, **changes):
    cfg = policy_config(directory, **changes) if practice else ready(
        directory, crypto_stop_pct=D("0.02"), crypto_target_pct=D("0.04"), crypto_max_hold_minutes=240, **changes)
    transport = transport or ScriptedTransport()
    journal = Journal(cfg.db_path)
    loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
    return loop, transport, journal, cfg


def run_rising(loop):
    out = None
    for item in rising_watches():
        out = loop.cycle(item)
    return out


def at(loop, moment):
    loop.clock = lambda moment=moment: moment
    if hasattr(loop.client, "clock"):
        loop.client.clock = loop.clock
    return moment


def protected(loop, pair=PAIR):
    """Every held position carries a stop price the loop enforces."""
    held_ = loop.positions.get(pair)
    return held_ is None or (held_.get("stop_price") not in (None, "", "0"))


# ---------------------------------------------------------------- config / switches
class ConfigTests(unittest.TestCase):
    def test_defaults_keep_legacy_behavior_and_the_reviewed_hash(self):
        cfg = Config.from_env(BASE_ENV)
        self.assertIs(cfg.crypto_break_even_exit_enabled, True)
        self.assertIs(cfg.crypto_legacy_hard_exit_enabled, True)
        self.assertEqual((cfg.crypto_daily_loss_cutoff_usd, cfg.stock_daily_loss_cutoff_usd), (D(0), D(0)))
        self.assertIsNone(cfg.execution_safety_policy())
        blank = Config.from_env({**BASE_ENV, **{k: "" for k in V2_ENV}})
        self.assertEqual(cfg.review_hash(), blank.review_hash())
        self.assertNotIn("break_even_exit", exit_policy_from_config(cfg))

    def test_each_v2_key_parses_and_changes_the_hash(self):
        full = Config.from_env({**BASE_ENV, **V2_ENV})
        self.assertEqual(full.execution_safety_policy(), {
            "crypto_break_even_exit_enabled": False, "crypto_legacy_hard_exit_enabled": False,
            "crypto_daily_loss_cutoff_usd": "30", "stock_daily_loss_cutoff_usd": "24"})
        self.assertEqual(full.public()["execution_safety_policy"], full.execution_safety_policy())
        base = Config.from_env(BASE_ENV).review_hash()
        for key, value in V2_ENV.items():
            with self.subTest(key=key):
                self.assertNotEqual(Config.from_env({**BASE_ENV, key: value}).review_hash(), base)
        policy = exit_policy_from_config(full)
        self.assertEqual((policy["break_even_exit"], policy["legacy_hard_exit"]), (False, False))

    def test_invalid_values_are_refused(self):
        for key, value in (("CRYPTO_BREAK_EVEN_EXIT_ENABLED", "maybe"), ("CRYPTO_LEGACY_HARD_EXIT_ENABLED", "off"),
                           ("CRYPTO_DAILY_LOSS_CUTOFF_USD", "-5"), ("STOCK_DAILY_LOSS_CUTOFF_USD", "abc"),
                           ("CRYPTO_DAILY_LOSS_CUTOFF_USD", "501")):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                Config.from_env({**BASE_ENV, key: value})


class ExitSwitchTests(unittest.TestCase):
    def test_break_even_exit_off_holds_a_small_winner_in_ranked_mode(self):
        position = held(opened=NOW - timedelta(seconds=301))
        on = protection_decision(quote("100.9"), position, now=NOW, time_and_profit=True,
                                 stop_pct=D("0.02"), target_pct=D("0.04"), max_hold_seconds=240 * 60)
        self.assertEqual(on["reason"], "time_exit_net_nonnegative")
        off = protection_decision(quote("100.9"), position, now=NOW, time_and_profit=True,
                                  stop_pct=D("0.02"), target_pct=D("0.04"), max_hold_seconds=240 * 60,
                                  break_even_exit=False)
        self.assertIsNone(off)
        # Stops and targets still fire with the break-even exit off.
        self.assertEqual(protection_decision(quote("97.9"), position, now=NOW, time_and_profit=True,
                                             stop_pct=D("0.02"), break_even_exit=False)["reason"], "stop_hit")

    def test_legacy_fifteen_minute_exit_off_only_without_a_max_hold(self):
        position = held(opened=NOW - timedelta(seconds=901))
        self.assertEqual(protection_decision(quote("99.9"), position, now=NOW, time_and_profit=True)["reason"],
                         "maximum_hold_exit")
        self.assertIsNone(protection_decision(quote("99.9"), position, now=NOW, time_and_profit=True,
                                              legacy_hard_exit=False, break_even_exit=False))
        # A configured max hold still applies.
        long_held = held(opened=NOW - timedelta(minutes=241))
        self.assertEqual(protection_decision(quote("99.9"), long_held, now=NOW, time_and_profit=True,
                                             max_hold_seconds=240 * 60, legacy_hard_exit=False,
                                             break_even_exit=False)["reason"], "maximum_hold_exit")


class DailyCutoffTests(unittest.TestCase):
    def test_crypto_cutoff_blocks_new_entries_only(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = crypto_loop(d, crypto_daily_loss_cutoff_usd=D("30"))
            loop.realized_by_day[NOW.date()] = D("-30")
            loop.itemized_pnl = D("-30")
            loop.realized = D("-30")
            self.assertEqual(loop._entry_block(PAIR, NOW), CRYPTO_DAILY_LOSS_CUTOFF)
            run_rising(loop)
            self.assertEqual(buys(transport), [])
            # An existing position is still stopped out.
            loop.positions[PAIR] = {**held(), "stop_price": "98"}
            moment = at(loop, NOW + timedelta(minutes=1))
            loop.cycle(watch(moment, "97", "97.02", age_ms=100))
            self.assertEqual(len(sells(transport)), 1)

    def test_crypto_cutoff_respects_the_threshold_and_off_switch(self):
        cfg = type("C", (), {"crypto_daily_loss_cutoff_usd": D("30")})()
        self.assertFalse(crypto_daily_loss_cutoff_hit(cfg, D("-29.99")))
        self.assertTrue(crypto_daily_loss_cutoff_hit(cfg, D("-30")))
        self.assertFalse(crypto_daily_loss_cutoff_hit(type("C", (), {"crypto_daily_loss_cutoff_usd": D(0)})(), -999))

    def test_stock_cutoff_uses_net_session_pnl(self):
        cfg = type("C", (), {"stock_daily_loss_cutoff_usd": D("24")})()
        self.assertFalse(stock_daily_loss_cutoff_hit(cfg, {"realized_pnl": "-23", "fees": "0.99"}))
        self.assertTrue(stock_daily_loss_cutoff_hit(cfg, {"realized_pnl": "-23", "fees": "1"}))
        self.assertFalse(stock_daily_loss_cutoff_hit(cfg, None))


class StockCutoffSessionTests(unittest.TestCase):
    setUp = _dt.DayTradeSessionTests.setUp
    tearDown = _dt.DayTradeSessionTests.tearDown
    session = _dt.DayTradeSessionTests.session

    def test_day_trade_entry_skipped_at_cutoff_and_allowed_above_it(self):
        self.cfg = replace(self.cfg, stock_daily_loss_cutoff_usd=D("24"))
        self.cfg = replace(self.cfg, paper_reviewed_config_hash=self.cfg.review_hash())
        self.client.config = self.cfg
        out = self.session().cycle(execute=True, session_ledger={**_dt.LEDGER, "realized_pnl": "-22.76", "fees": "1.24"})
        self.assertEqual(out["actions"][0]["skipped"], STOCK_DAILY_LOSS_CUTOFF)
        self.assertEqual(self.broker.posts, [])
        out = self.session().cycle(execute=True, session_ledger={**_dt.LEDGER, "realized_pnl": "-22.76", "fees": "0"})
        self.assertEqual(out["orders_submitted"], 1, out)


# ---------------------------------------------------------------- logging
class FillLoggingTests(unittest.TestCase):
    def test_excursion_tracker_reports_mfe_and_mae(self):
        tracker = ExcursionTracker()
        tracker.start(PAIR, "100", "t0")
        for bid in ("101.5", "99.2", "100.4"):
            tracker.observe(PAIR, bid, None)
        out = tracker.summary(PAIR, "100", "2", exit_price="100.4")
        self.assertEqual((out["mfe_pct"], out["mae_pct"], out["mfe_usd"], out["mae_usd"]), ("1.5", "-0.8", "3", "-1.6"))
        self.assertEqual(out["excursion_tracked_since"], "t0")

    def test_crypto_exit_fill_logs_fill_price_fees_and_mfe_mae(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = crypto_loop(d)
            run_rising(loop)
            entry = loop.positions[PAIR]["entry"]
            buy_fill = loop.last_fill
            self.assertIn("fee_usd", buy_fill)
            self.assertEqual(D(buy_fill["buy_fee_usd"]), D(buy_fill["buy_fee_qty"]) * D(buy_fill["price"]))
            high = entry * D("1.03")
            moment = at(loop, NOW + timedelta(minutes=1))
            loop.cycle(watch(moment, str(high), str(high + D("0.02")), age_ms=100))
            low = entry * D("0.97")
            transport.market_price = str(low)
            moment = at(loop, NOW + timedelta(minutes=2))
            loop.cycle(watch(moment, str(low), str(low + D("0.02")), age_ms=100))
            fill = loop.last_fill
            self.assertEqual(fill["reason"], "stop_hit")
            self.assertEqual(D(fill["sell_fee_usd"]), D(fill["fee_usd"]))
            self.assertGreater(D(fill["mfe_pct"]), D("2.9"))
            self.assertLess(D(fill["mae_pct"]), D("-2.9"))
            # The feed writer carries every new key into the exit event payload.
            events = []

            class Logger:
                run_key = "run"

                def log_trade_event(self, kind, *, payload, event_key, occurred_at=None):
                    events.append((kind, payload))

                def log_paper_order(self, **kwargs):
                    pass

            paper_run_hooks._record_crypto_fill(Logger(), fill["client_order_id"], {**fill, "action": "sell"}, None)
            exit_payload = next(p for k, p in events if k == "exit")
            for key in ("fill_price", "fee_usd", "sell_fee_usd", "mfe_pct", "mae_pct", "mfe_usd", "mae_usd", "entry_price"):
                self.assertIn(key, exit_payload)

    def test_stock_exit_fill_carries_fill_price_and_excursion(self):
        case = _dt.DayTradeSessionTests("test_fill_then_protective_exit_at_bid_even_when_halted")
        case.setUp()
        try:
            s = case.session()
            s.cycle(execute=True, session_ledger=_dt.LEDGER)
            cid = case.broker.posts[0]["client_order_id"]
            case.broker.fill(cid)
            case.broker.now += timedelta(seconds=30)
            case.broker.bid, case.broker.ask = "9.90", "9.91"
            s.cycle(execute=True, session_ledger=_dt.LEDGER)
            sell = [p for p in case.broker.posts if p["side"] == "sell"][0]
            case.broker.fill(sell["client_order_id"], price="9.90")
            out = s.cycle(execute=False, session_ledger=_dt.LEDGER)
            fill = out["exit_fills"][0]
            self.assertEqual(fill["fill_price"], "9.90")
            self.assertEqual(fill["entry_price"], "10.10")
            self.assertIn("mae_pct", fill)
            self.assertLessEqual(D(fill["mae_pct"]), D("-1.98"))
        finally:
            case.tearDown()


# ---------------------------------------------------------------- 20 order-lifecycle cases
class OrderLifecycleTests(unittest.TestCase):
    """The 20 V2 scenarios. Each asserts no duplicate and no unprotected position."""

    # -- partial fills (1-4)
    def test_01_partial_crypto_entry_records_only_the_filled_qty_with_a_stop(self):
        with tempfile.TemporaryDirectory() as d:
            transport = ScriptedTransport()
            transport.script = [lambda p: {"status": "canceled", "filled_qty": format(D(p["qty"]) / 2, "f")}]
            loop, transport, _, _ = crypto_loop(d, transport)
            run_rising(loop)
            order = buys(transport)[0]["payload"]
            self.assertEqual(loop.last_fill["qty"], format(D(order["qty"]) / 2, "f").rstrip("0").rstrip("."))
            self.assertLess(loop.positions[PAIR]["qty"], D(order["qty"]) / 2 + D("0.000000001"))
            self.assertTrue(protected(loop))
            self.assertEqual(len(buys(transport)), 1)

    def test_02_partial_crypto_exit_keeps_the_rest_protected_and_retries(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = crypto_loop(d)
            run_rising(loop)
            qty = loop.positions[PAIR]["qty"]
            half = lambda p: {"status": "canceled", "filled_qty": format(
                (D(p["qty"]) / 2).quantize(D("0.000000001")), "f")}
            transport.script = [half]
            transport.market_price = "97"
            moment = at(loop, NOW + timedelta(minutes=1))
            loop.cycle(watch(moment, "97", "97.02", age_ms=100))
            remaining = loop.positions[PAIR]
            self.assertEqual(remaining["qty"], qty - (qty / 2).quantize(D("0.000000001")))
            self.assertEqual(remaining["exit_due"], "stop_hit")
            self.assertTrue(protected(loop))
            moment = at(loop, NOW + timedelta(minutes=3))
            loop.cycle(watch(moment, "97", "97.02", age_ms=100))
            self.assertNotIn(PAIR, loop.positions)
            self.assertEqual(len(sells(transport)), 2)
            self.assertEqual(sum(D(s["payload"]["qty"]) for s in sells(transport)),
                             qty + remaining["qty"])

    def _dt_case(self):
        case = _dt.DayTradeSessionTests("test_restart_rebuilds_the_position_from_journal_and_broker")
        case.setUp()
        self.addCleanup(case.tearDown)
        return case

    def test_03_partial_stock_entry_is_managed_at_the_filled_qty(self):
        case = self._dt_case()
        s = case.session()
        s.cycle(execute=True, session_ledger=_dt.LEDGER)
        buy = case.broker.posts[0]
        case.broker.fill(buy["client_order_id"], qty=1)
        case.broker.orders[buy["client_order_id"]]["status"] = "canceled"
        case.broker.now += timedelta(seconds=30)
        case.broker.bid, case.broker.ask = "9.90", "9.91"
        s.cycle(execute=True, session_ledger=_dt.LEDGER)
        self.assertEqual(s.engine.positions[_dt.SYM]["qty"], 1)
        sells_ = [p for p in case.broker.posts if p["side"] == "sell"]
        self.assertEqual([p["qty"] for p in sells_], ["1"])

    def test_04_partial_stock_exit_logs_only_the_filled_shares(self):
        case = self._dt_case()
        s = case.session()
        s.cycle(execute=True, session_ledger=_dt.LEDGER)
        buy = case.broker.posts[0]
        case.broker.fill(buy["client_order_id"])
        case.broker.now += timedelta(seconds=30)
        case.broker.bid, case.broker.ask = "9.90", "9.91"
        s.cycle(execute=True, session_ledger=_dt.LEDGER)
        sell = [p for p in case.broker.posts if p["side"] == "sell"][0]
        case.broker.fill(sell["client_order_id"], qty=1, price="9.90")
        case.broker.orders[sell["client_order_id"]]["status"] = "canceled"
        out = s.cycle(execute=False, session_ledger=_dt.LEDGER)
        self.assertEqual([f["qty"] for f in out["exit_fills"]], [1])
        self.assertEqual(s.engine.positions[_dt.SYM]["qty"], int(buy["qty"]) - 1)

    # -- rejects (5-8)
    def test_05_rejected_crypto_buy_leaves_no_position_and_no_phantom_block(self):
        with tempfile.TemporaryDirectory() as d:
            transport = ScriptedTransport()
            transport.script = [http_error(403, "insufficient buying power")]
            loop, transport, _, _ = crypto_loop(d, transport)
            out = run_rising(loop)
            self.assertNotIn(PAIR, loop.positions)
            self.assertEqual(loop.pending, {})
            self.assertIn(PAIR, loop.retry_after)
            self.assertTrue(any(row.get("reason") == "crypto_order_submission_failed" for row in out["decisions"]))

    def test_06_unprocessable_crypto_buy_is_rejected_once_not_resent(self):
        with tempfile.TemporaryDirectory() as d:
            transport = ScriptedTransport()
            transport.script = [http_error(422, "insufficient balance")]
            loop, transport, journal, _ = crypto_loop(d, transport)
            run_rising(loop)
            self.assertEqual(len(buys(transport)), 1)
            self.assertEqual(len(journal.events(event_type="crypto_paper_order_rejected")), 1)
            self.assertNotIn(PAIR, loop.positions)

    def test_07_rejected_protective_sell_keeps_the_position_protected(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = crypto_loop(d)
            run_rising(loop)
            transport.script = [http_error(403, "insufficient qty available")]
            moment = at(loop, NOW + timedelta(minutes=1))
            loop.cycle(watch(moment, "97", "97.02", age_ms=100))
            self.assertIn(PAIR, loop.positions)
            self.assertTrue(protected(loop))
            transport.market_price = "97"
            moment = at(loop, NOW + timedelta(minutes=3))
            loop.cycle(watch(moment, "97", "97.02", age_ms=100))
            self.assertNotIn(PAIR, loop.positions)
            self.assertEqual(len(sells(transport)), 2)

    def test_08_rejected_stock_entry_frees_the_engine_slot(self):
        case = self._dt_case()
        original = case.broker.request

        def reject(method, url, headers, payload):
            if method == "POST":
                raise BrokerError("Alpaca HTTP 403", 403)
            return original(method, url, headers, payload)

        case.client = _dt.PaperClient(case.cfg, transport=reject, clock=lambda: case.broker.now)
        s = case.session()
        out = s.cycle(execute=True, session_ledger=_dt.LEDGER)
        self.assertEqual(case.broker.posts, [])
        self.assertEqual(out["actions"][0].get("error_code"), "submission_failed")
        self.assertEqual(s.engine.positions, {})

    # -- stale quotes (9-12)
    def test_09_stale_crypto_quote_holds_without_an_order(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, cfg = crypto_loop(d, practice=False)
            stale = [watch(NOW, b, a, age_ms=40000) for b, a in (("100", "100.02"), ("100.30", "100.32"),
                                                                  ("100.60", "100.62"), ("100.80", "100.82"))]
            for item in stale:
                out = loop.cycle(item)
            self.assertEqual(buys(transport), [])
            self.assertEqual(loop.positions, {})

    def test_10_submit_refuses_a_quote_that_aged_past_the_limit(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = crypto_loop(d, practice=False)
            decision = {"reason": "momentum_rise", "rule": "r", "action": "buy", "order": {
                "symbol": PAIR, "side": "buy", "type": "limit", "time_in_force": "gtc", "qty": "1",
                "limit_price": "100.82", "stop_price": "98", "protective": False, "anchor": "1"}}
            old = {"pair": PAIR, "bid": D("100.8"), "ask": D("100.82"), "mid": D("100.81"),
                   "source_at": NOW - timedelta(seconds=30), "age_ms": 30000}
            with self.assertRaises(CryptoPaperError) as ctx:
                loop._submit(decision, old, loop._limits(loop._risk_cfg()))
            self.assertEqual(str(ctx.exception), "stale_quote")
            self.assertEqual(buys(transport), [])

    def test_11_stale_quote_defers_a_crypto_exit_without_dropping_protection(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = crypto_loop(d, practice=False)
            run_rising(loop)
            self.assertIn(PAIR, loop.positions)
            moment = at(loop, NOW + timedelta(minutes=1))
            loop.cycle(watch(moment, "97", "97.02", age_ms=40000))
            self.assertEqual(sells(transport), [])
            self.assertTrue(protected(loop))
            transport.market_price = "97"
            moment = at(loop, NOW + timedelta(minutes=2))
            loop.cycle(watch(moment, "97", "97.02", age_ms=100))
            self.assertEqual(len(sells(transport)), 1)
            self.assertNotIn(PAIR, loop.positions)

    def test_12_stale_stock_quote_blocks_the_entry(self):
        case = self._dt_case()
        original = case.broker.request

        def stale(method, url, headers, payload):
            out = original(method, url, headers, payload)
            if urlsplit(url).path == "/v2/stocks/snapshots":
                old = (case.broker.now - timedelta(seconds=60)).isoformat()
                for row in out.values():
                    row["latestQuote"]["t"] = old
            return out

        case.client = _dt.PaperClient(case.cfg, transport=stale, clock=lambda: case.broker.now)
        s = case.session()
        out = s.cycle(execute=True, session_ledger=_dt.LEDGER)
        self.assertEqual(out["actions"][0]["paper_intent_reason"], "stale_or_invalid_feed")
        self.assertEqual(case.broker.posts, [])

    # -- disconnects (13-16)
    def test_13_crypto_buy_disconnect_is_uncertain_and_never_resent_blindly(self):
        with tempfile.TemporaryDirectory() as d:
            transport = ScriptedTransport()
            transport.script = [URLError("connection reset")]
            loop, transport, _, _ = crypto_loop(d, transport)
            run_rising(loop)
            self.assertEqual(len(buys(transport)), 1)
            self.assertEqual(len(loop.pending), 1)
            moment = at(loop, NOW + timedelta(seconds=5))
            loop.cycle(watch(moment, "101", "101.02", age_ms=100))
            self.assertEqual(len(buys(transport)), 1)
            self.assertEqual(loop._entry_block(PAIR, moment), "crypto_position_open")

    def test_14_after_a_disconnect_the_fill_is_adopted_once_by_client_id(self):
        with tempfile.TemporaryDirectory() as d:
            transport = ScriptedTransport()
            transport.script = [TimeoutError("read timed out")]
            loop, transport, _, _ = crypto_loop(d, transport)
            run_rising(loop)
            payload = buys(transport)[0]["payload"]
            cid = payload["client_order_id"]
            transport.orders[cid] = {"id": "paper-x", "status": "filled", "symbol": PAIR, "qty": payload["qty"],
                                     "side": "buy", "type": "limit", "filled_qty": payload["qty"],
                                     "filled_avg_price": payload["limit_price"], "time_in_force": "gtc",
                                     "client_order_id": cid}
            transport.held_qty = (D(payload["qty"]) * D("0.9975")).quantize(D("0.000000001"))
            moment = at(loop, NOW + timedelta(seconds=20))
            loop.cycle(watch(moment, "101", "101.02", age_ms=100))
            self.assertIn(PAIR, loop.positions)
            self.assertTrue(protected(loop))
            self.assertEqual(loop.pending, {})
            self.assertEqual(len(buys(transport)), 1)

    def test_15_order_lookup_outage_keeps_the_pending_order_and_places_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            transport = ScriptedTransport()
            transport.script = [URLError("dns failure")]
            loop, transport, _, _ = crypto_loop(d, transport)
            run_rising(loop)
            transport.lookup_error = URLError("still down")
            moment = at(loop, NOW + timedelta(seconds=20))
            out = loop.cycle(watch(moment, "101", "101.02", age_ms=100))
            self.assertEqual(len(loop.pending), 1)
            self.assertEqual(len(buys(transport)), 1)
            self.assertTrue(any(row.get("reason") == "crypto_order_lookup_failed" for row in out["decisions"]), out)

    def test_16_stock_submit_disconnect_blocks_automatic_resubmission(self):
        case = self._dt_case()
        original = case.broker.request
        state = {"down": True}

        def flaky(method, url, headers, payload):
            if method == "POST" and state["down"]:
                raise BrokerError("connection reset", None)
            return original(method, url, headers, payload)

        case.client = _dt.PaperClient(case.cfg, transport=flaky, clock=lambda: case.broker.now)
        s = case.session()
        out = s.cycle(execute=True, session_ledger=_dt.LEDGER)
        self.assertEqual(case.broker.posts, [])
        state["down"] = False
        case.broker.now += timedelta(seconds=5)
        out = s.cycle(execute=True, session_ledger=_dt.LEDGER)
        self.assertIn("day_trade_unresolved_order_submission", out["errors"])
        self.assertEqual(case.broker.posts, [])   # same client id: never blindly re-POSTed
        self.assertEqual(s.engine.positions, {})

    # -- failed cancels (17-20)
    def _working_order(self, case):
        s = case.session()
        s.cycle(execute=True, session_ledger=_dt.LEDGER)
        return s, case.broker.orders[case.broker.posts[0]["client_order_id"]]

    def _failing_deletes(self, case, failures):
        original = case.broker.request
        state = {"left": failures}

        def failing(method, url, headers, payload):
            if method == "DELETE" and state["left"]:
                state["left"] -= 1
                case.broker.deletes.append(urlsplit(url).path)
                raise BrokerError("Alpaca HTTP 500", 500)
            return original(method, url, headers, payload)

        case.client = _dt.PaperClient(case.cfg, transport=failing, clock=lambda: case.broker.now)
        return state

    def test_17_failed_cancel_is_journaled_unconfirmed_and_raises(self):
        case = self._dt_case()
        _, order = self._working_order(case)
        self._failing_deletes(case, 1)
        with self.assertRaises(BrokerError):
            case.client.cancel(order, case.journal, "paper-2026-11-24")
        self.assertEqual(len(case.journal.events(event_type="paper_cancel_unconfirmed")), 1)
        self.assertEqual(case.broker.orders[order["client_order_id"]]["status"], "new")

    def test_18_failed_cancel_is_retried_after_reconciliation(self):
        case = self._dt_case()
        _, order = self._working_order(case)
        self._failing_deletes(case, 1)
        with self.assertRaises(BrokerError):
            case.client.cancel(order, case.journal, "paper-2026-11-24")
        case.broker.now += timedelta(seconds=3)
        out = case.client.cancel(order, case.journal, "paper-2026-11-24")
        self.assertTrue(out["cancel_request_accepted"])
        attempts = [e["payload"]["attempt"] for e in case.journal.events(event_type="paper_cancel_requested")]
        self.assertEqual(attempts, [1, 2])

    def test_19_three_failed_cancels_stop_for_operator_review(self):
        case = self._dt_case()
        _, order = self._working_order(case)
        self._failing_deletes(case, 3)
        for _ in range(3):
            with self.assertRaises(BrokerError):
                case.client.cancel(order, case.journal, "paper-2026-11-24")
            case.broker.now += timedelta(seconds=3)
        with self.assertRaises(BrokerError) as ctx:
            case.client.cancel(order, case.journal, "paper-2026-11-24")
        self.assertIn("operator reconciliation", str(ctx.exception))
        self.assertEqual(len(case.broker.deletes), 3)

    def test_20_cancel_that_races_a_fill_resolves_to_the_fill_and_stays_protected(self):
        case = self._dt_case()
        s, order = self._working_order(case)
        case.broker.fill(order["client_order_id"])
        out = case.client.cancel(order, case.journal, "paper-2026-11-24")
        self.assertEqual(out["status"], "filled")
        self.assertEqual(case.broker.deletes, [])
        case.broker.now += timedelta(seconds=30)
        case.broker.bid, case.broker.ask = "9.90", "9.91"
        s.cycle(execute=True, session_ledger=_dt.LEDGER)
        self.assertIn(_dt.SYM, s.engine.positions)
        self.assertEqual(len([p for p in case.broker.posts if p["side"] == "sell"]), 1)


if __name__ == "__main__":
    unittest.main()
