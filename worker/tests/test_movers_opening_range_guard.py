"""Stocks Movers Opening-Range Guard V1 (draft af8e0f6a). PAPER ONLY, OFF by default."""
from dataclasses import replace
from decimal import Decimal
import os
import tempfile
import unittest

from momentum import day_trade_session as dts
from momentum import movers_opening_range_guard as org
from momentum import small_cap_candle_patterns_iex_v1 as cv
from momentum.alpaca import PaperClient
from momentum.candle_patterns import PatternSignal
from momentum.config import Config, ConfigError
from momentum.day_trade_session import DayTradeEquitySession
from momentum.journal import Journal
from momentum.risk import RiskConfig
from momentum.ross_cameron_small_cap_v1 import ProviderSet, ScannerRow
from day_trade_fixtures import DAY, at, bar
from test_day_trade_session import LEDGER, Broker, PatternEngine, config
from test_market_movers_universe import ListScanner, srow
from test_nov30_tuning_fixes import PROD_SHAPE

MOVERS = cv.CandleIexV1Params(watch_policy="market_movers")
GUARDED = replace(MOVERS, opening_range_guard=True)
SYM = "GAPR"


def row(prior="5.00", pmh=None, symbol=SYM):
    return ScannerRow(symbol=symbol, last=Decimal("5.25"), prior_close=Decimal(prior), pct_change=Decimal("5"),
                      rvol=Decimal("3"), premarket_high=None if pmh is None else Decimal(pmh), rank=1)


def engine(params, *, prior="5.00", pmh=None, bars=(), legacy=False):
    e = cv.SmallCapCandlePatternsIexV1(RiskConfig(), ProviderSet(gainers_scanner=ListScanner([row(prior, pmh)])),
                                       params=params)
    e.start_session(DAY)
    e.candidates[SYM] = row(prior, pmh)
    series = e._series(SYM, "1m")
    for b in bars:
        series.add(b)
    return e


def minutes(start_mm, end_mm, o=5.18, h=5.22, l=5.15, c=5.19, hh=9):
    return [bar(SYM, hh, mm, o, h, l, c) for mm in range(start_mm, end_mm)]


OR_BARS = minutes(30, 45)                          # opening range 09:30-09:44 ET: high 5.22, low 5.15


def signal(trigger="5.25", stop_low="5.20"):
    return PatternSignal("bull_flag", "1m", 0, Decimal(trigger), Decimal(stop_low), ("green_close",))


def admit(e, sig_bar, sig=None):
    e._series(SYM, "1m").add(sig_bar)
    return e.admit(sig or signal(), sig_bar)


class ConfigAndHashTests(unittest.TestCase):
    def test_default_off_and_hash_unchanged(self):
        base = Config.from_env(PROD_SHAPE)
        self.assertFalse(base.day_trade_opening_range_guard_enabled)
        for raw in ("", "false", "0"):
            explicit = Config.from_env({**PROD_SHAPE, "DAY_TRADE_OPENING_RANGE_GUARD_ENABLED": raw})
            self.assertEqual(base.review_hash(), explicit.review_hash(), raw)
        movers = {**PROD_SHAPE, "DAY_TRADE_PROFILE": cv.PROFILE_ID, "DAY_TRADE_WATCH_POLICY": "market_movers"}
        self.assertEqual(Config.from_env(movers).review_hash(),
                         Config.from_env({**movers, "DAY_TRADE_OPENING_RANGE_GUARD_ENABLED": "false"}).review_hash())
        self.assertFalse(Config.from_env(movers).public()["day_trade_opening_range_guard_enabled"])

    def test_enabled_is_hashed_and_invalid_refused(self):
        movers = {**PROD_SHAPE, "DAY_TRADE_PROFILE": cv.PROFILE_ID, "DAY_TRADE_WATCH_POLICY": "market_movers"}
        on = Config.from_env({**movers, "DAY_TRADE_OPENING_RANGE_GUARD_ENABLED": "true"})
        self.assertTrue(on.day_trade_opening_range_guard_enabled)
        self.assertNotEqual(on.review_hash(), Config.from_env(movers).review_hash())
        self.assertTrue(on.public()["day_trade_opening_range_guard_enabled"])
        self.assertFalse(on.public()["live_execution_supported"])
        with self.assertRaises(ConfigError):
            Config.from_env({**movers, "DAY_TRADE_OPENING_RANGE_GUARD_ENABLED": "maybe"})

    def test_params_config_id_unchanged_when_off(self):
        self.assertEqual(cv.CandleIexV1Params().config_id, cv.CandleIexV1Params(opening_range_guard=False).config_id)
        self.assertEqual(MOVERS.config_id, replace(MOVERS, opening_range_guard=False).config_id)
        self.assertNotEqual(MOVERS.config_id, GUARDED.config_id)
        with self.assertRaises(ValueError):
            cv.CandleIexV1Params(opening_range_guard="yes")


class EntryGuardTests(unittest.TestCase):
    def sig_bar(self, hh=9, mm=50, h=5.26, c=5.25):
        return bar(SYM, hh, mm, 5.20, h, 5.19, c)

    def test_no_entry_before_opening_range_completes(self):
        early = minutes(30, 40)
        sig_bar = bar(SYM, 9, 40, 5.20, 5.26, 5.19, 5.25)
        off = admit(engine(MOVERS, bars=early), sig_bar)
        self.assertTrue(off.accepted, off.reasons)        # today's behavior unchanged when off
        on = admit(engine(GUARDED, bars=early), sig_bar)
        self.assertEqual(on.reasons, ("opening_range_not_complete",))

    def test_stop_moves_to_opening_range_low_and_risk_caps_hold(self):
        off = admit(engine(MOVERS, bars=OR_BARS), self.sig_bar())
        self.assertEqual(Decimal(off.intent["stop_price"]), Decimal("5.19"))
        self.assertNotIn("opening_range_guard", off.intent)
        on = admit(engine(GUARDED, bars=OR_BARS), self.sig_bar())
        self.assertTrue(on.accepted, on.reasons)
        intent = on.intent
        self.assertEqual(Decimal(intent["stop_price"]), Decimal("5.14"))   # one tick under OR low 5.15
        self.assertEqual(Decimal(intent["opening_range_guard"]["opening_range_high"]), Decimal("5.22"))
        self.assertFalse(intent["opening_range_guard"]["small_cap_gapper"])
        planned = intent["qty"] * (Decimal(intent["entry_limit"]) - Decimal(intent["stop_price"]))
        self.assertLessEqual(planned, Decimal("25"))
        self.assertLessEqual(intent["qty"] * Decimal(intent["entry_limit"]), Decimal("1000"))
        self.assertLessEqual(intent["qty"], off.intent["qty"])   # wider stop never adds shares

    def test_minimum_stop_distance_one_percent(self):
        tight = minutes(30, 45, o=5.23, h=5.24, l=5.22, c=5.23)
        on = admit(engine(GUARDED, bars=tight), self.sig_bar())
        self.assertTrue(on.accepted, on.reasons)
        self.assertEqual(Decimal(on.intent["stop_price"]), Decimal("5.19"))  # 5.25 * 0.99 rounded down
        self.assertTrue(on.intent["opening_range_guard"]["min_stop_distance_applied"])

    def test_entry_below_opening_range_low_rejected(self):
        high_range = minutes(30, 45, o=5.35, h=5.40, l=5.30, c=5.35)
        on = admit(engine(GUARDED, bars=high_range), self.sig_bar())
        self.assertEqual(on.reasons, ("entry_at_or_below_opening_range_low",))

    def test_no_opening_range_bars_rejected(self):
        late = minutes(46, 50)
        on = admit(engine(GUARDED, bars=late), self.sig_bar())
        self.assertEqual(on.reasons, ("opening_range_unavailable",))

    def test_wide_range_still_hits_existing_stop_cap(self):
        wide = minutes(30, 45, o=5.0, h=5.22, l=4.80, c=5.1)
        on = admit(engine(GUARDED, bars=wide), self.sig_bar())
        self.assertEqual(on.reasons, ("stop_wider_than_max_pct",))

    def test_small_cap_gapper_half_size(self):
        full = admit(engine(GUARDED, bars=OR_BARS, prior="5.00"), self.sig_bar())
        half = admit(engine(GUARDED, bars=OR_BARS, prior="4.00"), self.sig_bar())
        self.assertTrue(full.accepted and half.accepted, (full.reasons, half.reasons))
        self.assertTrue(half.intent["opening_range_guard"]["small_cap_gapper"])
        self.assertFalse(half.intent["opening_range_guard"]["market_cap_known"])
        self.assertEqual(half.intent["qty"], full.intent["qty"] // 2)

    def test_known_large_market_cap_is_not_small_cap(self):
        result = org.evaluate(now=at(9, 51), entry=Decimal("5.25"), stop=Decimal("5.19"), one_minute_bars=OR_BARS,
                              current_bar=self.sig_bar(), row=row("4.00"), market_cap_usd=5_000_000_000)
        self.assertIsNone(result.reject)
        self.assertFalse(result.info["small_cap_gapper"])
        self.assertEqual(result.size_multiplier, 1)
        self.assertTrue(result.info["full_size_market_cap_preferred"])

    def test_small_cap_gapper_after_cutoff_needs_new_high(self):
        day = OR_BARS + minutes(45, 55) + [bar(SYM, 9, 55, 5.20, 5.30, 5.18, 5.22)] + minutes(56, 60) + \
            [bar(SYM, 10, mm, 5.20, 5.24, 5.18, 5.22) for mm in range(0, 5)]
        no_high = admit(engine(GUARDED, bars=day, prior="4.00"), self.sig_bar(10, 5, h=5.28, c=5.27),
                        signal("5.27", "5.22"))
        self.assertEqual(no_high.reasons, ("small_cap_gapper_after_cutoff_needs_new_high",))
        new_high = admit(engine(GUARDED, bars=day, prior="4.00"), self.sig_bar(10, 5, h=5.33, c=5.32),
                         signal("5.32", "5.22"))
        self.assertTrue(new_high.accepted, new_high.reasons)
        under_pmh = admit(engine(GUARDED, bars=day, prior="4.00", pmh="5.50"), self.sig_bar(10, 5, h=5.33, c=5.32),
                          signal("5.32", "5.22"))
        self.assertEqual(under_pmh.reasons, ("small_cap_gapper_after_cutoff_needs_new_high",))
        # Not a gapper: no new-high requirement after the cutoff.
        plain = admit(engine(GUARDED, bars=day, prior="5.00"), self.sig_bar(10, 5, h=5.28, c=5.27),
                      signal("5.27", "5.22"))
        self.assertTrue(plain.accepted, plain.reasons)

    def test_legacy_watch_policy_unaffected(self):
        legacy_on = replace(cv.CandleIexV1Params(), opening_range_guard=True)
        early = minutes(30, 40)
        sig_bar = bar(SYM, 9, 40, 5.20, 5.26, 5.19, 5.25)
        a = admit(engine(cv.CandleIexV1Params(), bars=early), sig_bar)
        b = admit(engine(legacy_on, bars=early), sig_bar)
        self.assertEqual((a.accepted, a.reasons), (b.accepted, b.reasons))
        self.assertNotIn("opening_range_guard", b.intent or {})


class ScanningUntouchedTests(unittest.TestCase):
    def test_refresh_candidates_identical(self):
        rows = [srow("NVDA", "180", "2.1", rank=1), srow("ANT", "113.8", "-1.6", rank=2),
                srow("MOBXW", "0.0388", "71.7", rank=3), srow("SPWR", "3.10", "25", rank=4)]
        logs = []
        for params in (MOVERS, GUARDED):
            e = cv.SmallCapCandlePatternsIexV1(RiskConfig(), ProviderSet(gainers_scanner=ListScanner(rows)),
                                               params=params)
            e.start_session(DAY)
            logs.append((e.refresh_candidates(at(9, 35)), sorted(e.candidates)))
        self.assertEqual(logs[0], logs[1])
        self.assertEqual(dts.MOVERS_MAX_EVAL, 27)


class SessionWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.broker = Broker()

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, **changes):
        cfg = config(self.tmp.name, day_trade_watch_policy="market_movers", **changes)
        client = PaperClient(cfg, transport=self.broker.request, clock=lambda: self.broker.now)
        journal = Journal(cfg.db_path, sample_seconds=0, min_free_bytes=0)
        providers = ProviderSet(gainers_scanner=ListScanner([srow("ANT", "113.8", rank=1)]))
        return DayTradeEquitySession(cfg, client, journal, providers=providers, clock=lambda: self.broker.now)

    def test_default_off_and_flag_reaches_engine(self):
        off = self.session()
        self.assertFalse(off.params.opening_range_guard)
        self.assertEqual(off.params.config_id, MOVERS.config_id)
        on = self.session(day_trade_opening_range_guard_enabled=True)
        self.assertTrue(on.params.opening_range_guard and on.engine.params.opening_range_guard)
        self.assertEqual(on.scope.config_id, GUARDED.config_id)

    def test_cycle_scans_same_movers_with_guard_on(self):
        events = []
        for enabled in (False, True):
            self.broker = Broker()
            directory = os.path.join(self.tmp.name, "on" if enabled else "off")
            os.makedirs(directory)
            cfg = config(directory, day_trade_watch_policy="market_movers",
                         day_trade_opening_range_guard_enabled=enabled)
            client = PaperClient(cfg, transport=self.broker.request, clock=lambda: self.broker.now)
            journal = Journal(cfg.db_path, sample_seconds=0, min_free_bytes=0)
            providers = ProviderSet(gainers_scanner=ListScanner([srow("ANT", "113.8", rank=1),
                                                                 srow("ABCD", "10", "30", rank=2)]))
            engine_ = PatternEngine(RiskConfig(), providers, data_feed="iex",
                                    params=GUARDED if enabled else MOVERS)
            session = DayTradeEquitySession(cfg, client, journal, providers=providers, engine=engine_,
                                            clock=lambda: self.broker.now)
            session.cycle(execute=False, session_ledger=LEDGER)
            event = session.take_scan_event()
            events.append(([p["symbol"] for p in event["picks"]], sorted(engine_.candidates)))
        self.assertEqual(events[0], events[1])


if __name__ == "__main__":
    unittest.main()
