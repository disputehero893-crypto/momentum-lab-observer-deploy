"""Crypto Confirmed Breakout V2 (strategy draft dcdd64e3). Paper only, offline."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit

from momentum.config import Config, ConfigError
from momentum.crypto_breakout_v2 import (PARAMS, CryptoBarSource, breakout_signal, completed, in_entry_window,
                                         normalize_bars, parse_windows)
from momentum.crypto_execution import CryptoPaperError
from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.crypto_paper_strategy import exit_policy_from_config, protection_decision
from momentum.journal import Journal
from test_crypto_paper_autopilot import ready, watch
from test_execution_safety_v2 import ScriptedTransport, http_error, sells
from test_paper_practice_mode import buys

D = Decimal
TUE = datetime(2026, 11, 24, 16, 0, 30, tzinfo=timezone.utc)   # Tue 10:00:30 AM CT
BTC, ETH = "BTC/USD", "ETH/USD"
BASE_ENV = {"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "k",
            "ALPACA_SECRET_KEY": "s", "CRYPTO_WATCHLIST": "BTC/USD,ETH/USD", "CRYPTO_PAPER_EXECUTION_ENABLED": "true"}
V2_ENV = {"CRYPTO_STRATEGY": "confirmed_breakout_v2", "CRYPTO_ENTRY_WINDOWS_CT": "09:15-11:30,14:00-17:00",
          "CRYPTO_MAX_OPEN_POSITIONS": "1", "CRYPTO_TRAIL_ACTIVATE_PCT": "0.02", "CRYPTO_TRAIL_PCT": "0.01",
          "CRYPTO_EXIT_LIMIT_BAND_PCT": "0.003"}


def make_bars(end, *, last=None, volume_last=20, n=60, scale=D(1), half_range=D("0.5")):
    """Uptrend closes 95 -> ~99.7 with 1-point ranges (ATR ~1%), then a breakout bar."""
    rows = []
    start = end - timedelta(minutes=5 * n)
    for i in range(n - 1):
        c = (D(95) + D("0.08") * i) * scale
        rows.append({"t": (start + timedelta(minutes=5 * i)).isoformat(), "o": str(c), "h": str(c + half_range * scale),
                     "l": str(c - half_range * scale), "c": str(c), "v": "10"})
    o, h, l, c = last or ("100.2", "101.1", "100.1", "101.0")
    rows.append({"t": (start + timedelta(minutes=5 * (n - 1))).isoformat(), "o": str(D(o) * scale),
                 "h": str(D(h) * scale), "l": str(D(l) * scale), "c": str(D(c) * scale), "v": str(volume_last)})
    return normalize_bars(rows)


class FakeBars:
    def __init__(self, by_pair):
        self.by_pair = by_pair
        self.calls = 0

    def bars(self, pair, now=None):
        self.calls += 1
        return self.by_pair.get(pair)


class CancelTransport(ScriptedTransport):
    """Adds paper DELETE /v2/orders/<id> and resting (unfilled) GTC bids."""

    def __init__(self, *, rest=True):
        super().__init__()
        self.deletes = []
        self.rest = rest
        self.cancel_fill = None

    def __call__(self, method, url, headers, payload):
        parts = urlsplit(url)
        if method == "DELETE":
            assert parts.hostname == "paper-api.alpaca.markets", url
            order_id = parts.path.rsplit("/", 1)[-1]
            self.deletes.append(order_id)
            for order in self.orders.values():
                if order["id"] == order_id and order["status"] not in {"filled", "canceled"}:
                    order["status"] = "canceled"
                    if self.cancel_fill is not None:
                        order["filled_qty"] = self.cancel_fill
                        order["filled_avg_price"] = order.get("limit_price") or "101"
                        self.held_qty = (D(self.cancel_fill) * D("0.9975")).quantize(D("0.000000001"))
            return None
        if method == "POST" and self.rest and payload.get("side") == "buy" and not self.script:
            self.script.append({"status": "new", "filled_qty": "0", "filled_avg_price": None})
        return super().__call__(method, url, headers, payload)


def v2_config(directory, **changes):
    base = dict(paper_practice_mode="continuous", crypto_watchlist=(BTC, ETH), crypto_stop_pct=D("0.012"),
                crypto_target_pct=D("0.03"), crypto_risk_per_trade_usd=D("12.5"), crypto_max_hold_minutes=180,
                crypto_max_symbol_notional_usd=D("500"), crypto_stop_cooldown_minutes=30,
                crypto_min_entry_spacing_minutes=15, crypto_strategy="confirmed_breakout_v2",
                crypto_entry_windows_ct="09:15-11:30,14:00-17:00", crypto_max_open_positions=1,
                crypto_trail_activate_pct=D("0.02"), crypto_trail_pct=D("0.01"),
                crypto_exit_limit_band_pct=D("0.003"), crypto_break_even_exit_enabled=False,
                crypto_legacy_hard_exit_enabled=False, crypto_daily_loss_cutoff_usd=D("30"),
                crypto_max_quote_age_seconds=15.0, crypto_entry_max_spread_bps=D("12"))
    base.update(changes)
    from worker_fakes import armed_config
    cfg = replace(armed_config(directory), crypto_paper_execution_enabled=True, **base)
    return replace(cfg, paper_reviewed_config_hash=cfg.review_hash())


def v2_loop(directory, transport=None, bars=None, now=TUE, **changes):
    cfg = v2_config(directory, **changes)
    transport = transport or CancelTransport()
    journal = Journal(cfg.db_path)
    moment = {"now": now}
    loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: moment["now"], transport=transport)
    loop.client.clock = loop.clock
    loop.bar_source = FakeBars(bars if bars is not None else {BTC: make_bars(now - timedelta(seconds=30))})
    return loop, transport, journal, cfg, moment


def tick(loop, moment, now, bid="101.00", ask="101.02", pair=BTC):
    moment["now"] = now
    return loop.cycle(watch(now, bid, ask, age_ms=100, pair=pair))


class ConfigTests(unittest.TestCase):
    def test_defaults_are_legacy_and_keep_the_hash(self):
        cfg = Config.from_env(BASE_ENV)
        self.assertEqual(cfg.crypto_strategy, "momentum_v1")
        self.assertIsNone(cfg.crypto_breakout_policy())
        blank = Config.from_env({**BASE_ENV, **{k: "" for k in V2_ENV}})
        self.assertEqual(cfg.review_hash(), blank.review_hash())
        self.assertNotIn("trail_activate_pct", exit_policy_from_config(cfg))

    def test_v2_keys_parse_and_each_changes_the_hash(self):
        full = Config.from_env({**BASE_ENV, **V2_ENV})
        policy = full.crypto_breakout_policy()
        self.assertEqual((policy["strategy"], policy["max_open_positions"], policy["trail_activate_pct"],
                          policy["trail_pct"], policy["exit_limit_band_pct"]),
                         ("confirmed_breakout_v2", 1, "0.02", "0.01", "0.003"))
        self.assertEqual(policy["params"]["atr_min_pct"], "0.6")
        base = Config.from_env(BASE_ENV).review_hash()
        for key, value in V2_ENV.items():
            if key in {"CRYPTO_TRAIL_ACTIVATE_PCT", "CRYPTO_TRAIL_PCT"}:
                continue
            with self.subTest(key=key):
                self.assertNotEqual(Config.from_env({**BASE_ENV, key: value}).review_hash(), base)
        trail = Config.from_env({**BASE_ENV, "CRYPTO_TRAIL_ACTIVATE_PCT": "0.02", "CRYPTO_TRAIL_PCT": "0.01"})
        self.assertNotEqual(trail.review_hash(), base)

    def test_invalid_values_are_refused(self):
        for extra in ({"CRYPTO_STRATEGY": "yolo"}, {"CRYPTO_ENTRY_WINDOWS_CT": "9-5"},
                      {"CRYPTO_ENTRY_WINDOWS_CT": "11:30-09:15"}, {"CRYPTO_MAX_OPEN_POSITIONS": "11"},
                      {"CRYPTO_TRAIL_ACTIVATE_PCT": "0.02"}, {"CRYPTO_EXIT_LIMIT_BAND_PCT": "0.5"},
                      {"CRYPTO_STRATEGY": "confirmed_breakout_v2", "CRYPTO_UNIVERSE_MODE": "dynamic"}):
            with self.subTest(extra=extra), self.assertRaises(ConfigError):
                Config.from_env({**BASE_ENV, **extra})


class SignalTests(unittest.TestCase):
    def test_breakout_bar_passes_every_check(self):
        out = breakout_signal(make_bars(TUE))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["reason"], "confirmed_breakout")

    def test_each_failed_condition_has_its_own_reason(self):
        cases = {
            "crypto_breakout_no_close_above_prior_high": dict(last=("99.8", "100.2", "99.7", "100.1")),
            "crypto_breakout_volume_low": dict(volume_last=14),
            "crypto_breakout_weak_close": dict(last=("100.2", "101.6", "100.1", "100.9")),
            "crypto_breakout_atr_out_of_range": dict(last=("100.2", "100.3", "100.15", "100.29"),
                                                     half_range=D("0.05")),
        }
        for reason, kwargs in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(breakout_signal(make_bars(TUE, **kwargs))["reason"], reason)
        falling = list(reversed(make_bars(TUE)))
        for i, bar in enumerate(falling):
            bar["t"] = TUE - timedelta(minutes=5 * (len(falling) - i))
        self.assertFalse(breakout_signal(falling)["ok"])

    def test_trend_filter_needs_ema20_above_ema50(self):
        bars = make_bars(TUE)
        for i, bar in enumerate(bars[:-1]):
            c = D(105) - D("0.08") * i
            bar.update(o=c, h=c + D("0.5"), l=c - D("0.5"), c=c)
        last = bars[-1]
        last.update(h=D("106"), l=D("100.6"), c=D("105.9"), o=D("101"))
        self.assertIn(breakout_signal(bars)["reason"],
                      {"crypto_breakout_trend_down", "crypto_breakout_atr_out_of_range"})

    def test_only_completed_bars_count_and_short_history_holds(self):
        bars = make_bars(TUE)
        self.assertEqual(len(completed(bars, bars[-1]["t"] + timedelta(seconds=299))), len(bars) - 1)
        self.assertEqual(len(completed(bars, bars[-1]["t"] + timedelta(seconds=300))), len(bars))
        self.assertEqual(breakout_signal(bars[-30:])["reason"], "crypto_breakout_bars_insufficient")

    def test_entry_windows_are_weekday_central_time(self):
        windows = parse_windows("09:15-11:30,14:00-17:00")
        ct = lambda h, m, day=24: datetime(2026, 11, day, h + 6, m, tzinfo=timezone.utc)
        for (h, m), inside in (((9, 14), False), ((9, 15), True), ((11, 29), True), ((11, 30), False),
                               ((13, 59), False), ((14, 0), True), ((16, 59), True), ((17, 0), False),
                               ((8, 30), False)):
            with self.subTest(at=(h, m)):
                self.assertIs(in_entry_window(ct(h, m), windows), inside)
        self.assertFalse(in_entry_window(ct(10, 0, day=28), windows))   # Saturday
        self.assertTrue(in_entry_window(ct(3, 0, day=28), ()))


class BarSourceTests(unittest.TestCase):
    def test_reads_completed_bars_from_the_data_host_with_header_credentials(self):
        calls = []
        rows = [{"t": b["t"].isoformat(), "o": str(b["o"]), "h": str(b["h"]), "l": str(b["l"]),
                 "c": str(b["c"]), "v": str(b["v"])} for b in make_bars(TUE - timedelta(seconds=30))]

        def transport(method, url, headers, payload):
            calls.append((method, url, headers))
            return {"bars": {BTC: rows}}

        with tempfile.TemporaryDirectory() as d:
            source = CryptoBarSource(v2_config(d), transport=transport)
            bars = source.bars(BTC, TUE)
            self.assertEqual(len(bars), 60)
            self.assertEqual(source.bars(BTC, TUE + timedelta(seconds=5)), bars)   # cached in the bucket
            method, url, headers = calls[0]
            parts = urlsplit(url)
            self.assertEqual((method, parts.netloc, parts.path), ("GET", "data.alpaca.markets",
                                                                  "/v1beta3/crypto/us/bars"))
            self.assertEqual(parse_qs(parts.query)["timeframe"], ["5Min"])
            self.assertNotIn("k", parts.query.split("&"))
            self.assertIn("APCA-API-KEY-ID", headers)
            self.assertEqual(len(calls), 1)

    def test_errors_hold_and_a_missing_closed_bar_is_re_read(self):
        state = {"fail": True}
        rows = [{"t": b["t"].isoformat(), "o": str(b["o"]), "h": str(b["h"]), "l": str(b["l"]),
                 "c": str(b["c"]), "v": str(b["v"])} for b in make_bars(TUE - timedelta(minutes=5, seconds=30))]

        def transport(method, url, headers, payload):
            if state["fail"]:
                raise OSError("down")
            return {"bars": {BTC: rows}}

        with tempfile.TemporaryDirectory() as d:
            source = CryptoBarSource(v2_config(d), transport=transport)
            self.assertIsNone(source.bars(BTC, TUE))
            state["fail"] = False
            first = source.bars(BTC, TUE)
            rows.append({"t": (TUE - timedelta(seconds=330)).isoformat(), "o": "100", "h": "100.5", "l": "99.5",
                         "c": "100", "v": "10"})
            self.assertEqual(source.bars(BTC, TUE + timedelta(seconds=5)), first)
            self.assertEqual(len(source.bars(BTC, TUE + timedelta(seconds=20))), len(first) + 1)


class EntryTests(unittest.TestCase):
    def test_breakout_places_a_resting_bid_sized_to_500_with_a_1_2_percent_stop(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _, moment = v2_loop(d)
            out = tick(loop, moment, TUE)
            order = buys(transport)
            self.assertEqual(len(order), 1, out["decisions"])
            payload = order[0]["payload"]
            self.assertEqual((payload["type"], payload["time_in_force"], payload["limit_price"]),
                             ("limit", "gtc", "101"))
            notional = D(payload["qty"]) * D(payload["limit_price"])
            self.assertTrue(D("495") < notional <= D("500"), notional)
            pending = next(iter(loop.pending.values()))
            self.assertTrue(pending["passive_entry"])
            self.assertEqual(D(pending["stop_price"]), (D("101") * D("0.988")).quantize(D("0.000000001")))

    def test_no_entry_outside_windows_or_on_weekends(self):
        for now in (TUE.replace(hour=14, minute=0), TUE.replace(hour=17, minute=45),
                    datetime(2026, 11, 28, 16, 0, 30, tzinfo=timezone.utc)):
            with self.subTest(now=now), tempfile.TemporaryDirectory() as d:
                loop, transport, _, _, moment = v2_loop(d, now=now, bars={BTC: make_bars(now - timedelta(seconds=30))})
                out = tick(loop, moment, now)
                self.assertEqual(buys(transport), [])
                self.assertIn("crypto_outside_entry_window", [r.get("reason") for r in out["decisions"]])

    def test_stale_quote_wide_spread_and_missing_bars_hold(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _, moment = v2_loop(d)
            moment["now"] = TUE
            out = loop.cycle(watch(TUE, "101", "101.02", age_ms=20000))
            self.assertEqual(buys(transport), [])
            self.assertIn("stale_quote", [r.get("reason") for r in out["decisions"]])
            out = tick(loop, moment, TUE + timedelta(seconds=1), bid="101", ask="101.2")
            self.assertIn("spread_too_wide", [r.get("reason") for r in out["decisions"]])
            loop.bar_source = FakeBars({})
            out = tick(loop, moment, TUE + timedelta(seconds=2))
            self.assertIn("crypto_bars_unavailable", [r.get("reason") for r in out["decisions"]])
            self.assertEqual(buys(transport), [])

    def test_unfilled_bid_is_canceled_after_20s_repriced_once_then_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, journal, _, moment = v2_loop(d)
            tick(loop, moment, TUE)
            tick(loop, moment, TUE + timedelta(seconds=10))
            self.assertEqual(transport.deletes, [])
            # 20 s: cancel, settle the cancel, reprice once at the new best bid.
            tick(loop, moment, TUE + timedelta(seconds=21), bid="101.10", ask="101.12")
            self.assertEqual(len(transport.deletes), 1)
            self.assertEqual(len(journal.events(event_type="crypto_paper_entry_cancel_requested")), 1)
            self.assertEqual([b["payload"]["limit_price"] for b in buys(transport)], ["101", "101.1"])
            # The reprice also rests unfilled: canceled after 20 s, then the setup is skipped.
            out = tick(loop, moment, TUE + timedelta(seconds=42), bid="101.20", ask="101.22")
            self.assertEqual(len(transport.deletes), 2)
            self.assertEqual(len(buys(transport)), 2)
            self.assertIn("crypto_breakout_entry_attempts_exhausted", [r.get("reason") for r in out["decisions"]])
            self.assertEqual(loop.pending, {})
            self.assertEqual(loop.positions, {})

    def test_partial_fill_at_cancel_becomes_a_protected_position(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _, moment = v2_loop(d)
            tick(loop, moment, TUE)
            qty = D(buys(transport)[0]["payload"]["qty"])
            transport.cancel_fill = format((qty / 2).quantize(D("0.000000001")), "f")
            tick(loop, moment, TUE + timedelta(seconds=21))
            self.assertIn(BTC, loop.positions)
            self.assertTrue(loop.positions[BTC]["stop_price"])
            self.assertEqual(loop.pending, {})

    def test_one_position_at_a_time_across_btc_and_eth(self):
        with tempfile.TemporaryDirectory() as d:
            bars = {BTC: make_bars(TUE - timedelta(seconds=30)),
                    ETH: make_bars(TUE - timedelta(seconds=30), scale=D(1))}
            loop, transport, _, _, moment = v2_loop(d, transport=CancelTransport(rest=False), bars=bars)
            tick(loop, moment, TUE)
            self.assertIn(BTC, loop.positions)
            out = tick(loop, moment, TUE + timedelta(seconds=1), pair=ETH)
            self.assertEqual(len(buys(transport)), 1)
            self.assertIn("crypto_max_open_positions", [r.get("reason") for r in out["decisions"]])

    def test_restart_keeps_the_passive_entry_and_still_cancels_it(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, journal, cfg, moment = v2_loop(d)
            tick(loop, moment, TUE)
            restarted = CryptoPaperLoop(cfg, journal=journal, clock=lambda: moment["now"], transport=transport)
            restarted.client.clock = restarted.clock
            restarted.bar_source = loop.bar_source
            self.assertEqual(len(restarted.pending), 1)
            self.assertTrue(next(iter(restarted.pending.values())).get("passive_entry"))
            tick(restarted, moment, TUE + timedelta(seconds=25))
            self.assertEqual(len(transport.deletes), 1)
            self.assertEqual(buys(transport)[0]["payload"]["client_order_id"] not in restarted.pending, True)


class ExitTests(unittest.TestCase):
    policy = {"stop_pct": D("0.012"), "target_pct": D("0.03"), "max_hold_seconds": 180 * 60,
              "trail_activate_pct": D("0.02"), "trail_pct": D("0.01")}

    def held(self, opened=TUE):
        return {"qty": D(5), "entry": D(100), "cost_basis_usd": D(500), "opened_at": opened.isoformat()}

    def decide(self, bid, high=None, opened=TUE, **extra):
        quote = {"pair": BTC, "bid": D(bid), "ask": D(bid) + D("0.02"), "mid": D(bid) + D("0.01")}
        return protection_decision(quote, self.held(opened), now=TUE, **{**self.policy, "trail_high": high, **extra})

    def test_stop_target_and_max_hold(self):
        self.assertEqual(self.decide("98.8")["reason"], "stop_hit")
        self.assertIsNone(self.decide("98.81"))
        self.assertEqual(self.decide("103")["reason"], "take_profit")
        self.assertEqual(self.decide("100", opened=TUE - timedelta(minutes=180))["reason"], "maximum_hold_exit")
        self.assertIsNone(self.decide("100", opened=TUE - timedelta(minutes=179)))

    def test_trailing_stop_activates_at_plus_two_and_trails_one_percent(self):
        self.assertIsNone(self.decide("100.9", high="101.9"))            # never reached +2%
        self.assertIsNone(self.decide("101.5", high="102.5"))            # active, stop 101.475
        self.assertEqual(self.decide("101.47", high="102.5")["reason"], "trailing_stop")
        self.assertEqual(self.decide("101.47", high="102.5")["trail_stop"], "101.475")

    def test_band_exit_is_a_marketable_limit_ioc_under_the_bid(self):
        out = self.decide("98", exit_band_pct=D("0.003"))
        self.assertEqual((out["order"]["type"], out["order"]["time_in_force"]), ("limit", "ioc"))
        self.assertEqual(D(out["order"]["limit_price"]), D("98") * D("0.997"))

    def test_loop_trails_persists_the_high_and_never_lowers_it_after_restart(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, journal, cfg, moment = v2_loop(d, transport=CancelTransport(rest=False))
            tick(loop, moment, TUE)
            entry = loop.positions[BTC]["entry"]
            high = (entry * D("1.025")).quantize(D("0.01"))
            tick(loop, moment, TUE + timedelta(minutes=1), bid=str(high), ask=str(high + D("0.02")))
            self.assertEqual(sells(transport), [])
            self.assertTrue(journal.events(event_type="crypto_paper_trail_high"))
            restarted = CryptoPaperLoop(cfg, journal=journal, clock=lambda: moment["now"], transport=transport)
            restarted.client.clock = restarted.clock
            restarted.bar_source = loop.bar_source
            drop = (high * D("0.989")).quantize(D("0.01"))
            transport.market_price = str(drop)
            tick(restarted, moment, TUE + timedelta(minutes=2), bid=str(drop), ask=str(drop + D("0.02")))
            self.assertEqual(len(sells(transport)), 1)
            self.assertEqual(restarted.last_fill["reason"], "trailing_stop")
            self.assertEqual(sells(transport)[0]["payload"]["type"], "limit")

    def test_band_exit_remainder_is_retried_at_market(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _, moment = v2_loop(d, transport=CancelTransport(rest=False))
            tick(loop, moment, TUE)
            entry = loop.positions[BTC]["entry"]
            low = (entry * D("0.985")).quantize(D("0.01"))
            transport.script = [lambda p: {"status": "canceled", "filled_qty": format(
                (D(p["qty"]) / 2).quantize(D("0.000000001")), "f"), "filled_avg_price": p["limit_price"]}]
            tick(loop, moment, TUE + timedelta(minutes=1), bid=str(low), ask=str(low + D("0.02")))
            self.assertEqual(loop.positions[BTC]["exit_due"], "stop_hit")
            transport.market_price = str(low)
            tick(loop, moment, TUE + timedelta(minutes=3), bid=str(low), ask=str(low + D("0.02")))
            self.assertEqual([s["payload"]["type"] for s in sells(transport)], ["limit", "market"])
            self.assertNotIn(BTC, loop.positions)


class CancelClientTests(unittest.TestCase):
    def test_cancel_is_paper_host_only_and_tolerates_not_cancelable(self):
        with tempfile.TemporaryDirectory() as d:
            transport = CancelTransport()
            loop, transport, _, _, _ = v2_loop(d, transport=transport)
            self.assertEqual(loop.client.cancel_order("abc-123"), "requested")
            self.assertEqual(transport.deletes, ["abc-123"])
            with self.assertRaises(CryptoPaperError):
                loop.client.cancel_order("../v2/account")

            def refuse(method, url, headers, payload):
                raise http_error(422, "order is not cancelable")

            loop.client._transport = refuse
            self.assertEqual(loop.client.cancel_order("abc-123"), "not_cancelable")

    def test_raw_http_refuses_a_delete_off_the_order_path(self):
        from momentum.crypto_execution import CryptoPaperClient, CryptoPaperHostError
        with tempfile.TemporaryDirectory() as d:
            client = CryptoPaperClient(v2_config(d))
            for url in ("https://api.alpaca.markets/v2/orders/abc", "https://paper-api.alpaca.markets/v2/positions/BTCUSD",
                        "https://paper-api.alpaca.markets/v2/orders"):
                with self.subTest(url=url), self.assertRaises(CryptoPaperHostError):
                    client._http("DELETE", url, {}, None)


if __name__ == "__main__":
    unittest.main()
