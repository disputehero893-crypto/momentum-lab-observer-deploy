"""Reviewed, point-in-time float facts for the IEX paper scanner."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import unittest

from momentum import day_trade_data as data
from momentum.config import Config, ConfigError
from momentum.risk import RiskConfig
from momentum.small_cap_candle_patterns_iex_v1 import PROFILE_ID, SmallCapCandlePatternsIexV1
import test_day_trade_data as fixtures


NOW = datetime(2026, 11, 23, 15, tzinfo=timezone.utc)
FACT = {"symbol": "ABCD", "float_shares": 8_000_000, "as_of": NOW.isoformat(),
        "source": "https://company.example/float-disclosure"}
ENV = {data.ENABLE_FLAG: "true", "ALPACA_API_KEY": "fake", "ALPACA_SECRET_KEY": "fake",
       "DAY_TRADE_PROFILE": PROFILE_ID}


class VerifiedFloatTests(unittest.TestCase):
    def config(self, *facts):
        return Config.from_env({**ENV, "DAY_TRADE_FLOAT_FACTS_JSON": json.dumps(facts)})

    def test_no_paid_provider_needed_and_unknown_still_refused(self):
        cfg = self.config(FACT)
        scanner_fixture = fixtures.ScannerTests()
        scanner_fixture.make()
        scanner_fake = scanner_fixture.fake
        providers = data.build_provider_set(ENV, float_facts=cfg.day_trade_float_facts, transport=scanner_fake)
        # News is optional. Avoid requiring any external data beyond this scanner fixture.
        providers = replace(providers, catalyst_provider=None)
        engine = SmallCapCandlePatternsIexV1(RiskConfig(), providers)
        engine.start_session(NOW.date())
        picks = engine.refresh_candidates(NOW)
        self.assertTrue(picks["ABCD"]["passed"], picks)
        self.assertEqual(picks["ABCD"]["float_shares"], FACT["float_shares"])
        missing = [row for symbol, row in picks.items() if symbol != "ABCD"]
        self.assertTrue(missing)
        self.assertTrue(all("float_unknown" in row["reasons"] for row in missing))
        self.assertEqual(scanner_fake.count("/stable/shares-float"), 0)

    def test_expired_or_future_data_are_unknown_and_fallback_is_optional(self):
        facts = self.config(FACT).day_trade_float_facts
        manual = data.build_provider_set(ENV, float_facts=facts).float_provider
        self.assertIsNone(manual.float_shares("ABCD", NOW - timedelta(seconds=1)))
        self.assertEqual(manual.status()["last_skip"], "verified_float_fact_not_yet_available")
        self.assertEqual(manual.float_shares("ABCD", NOW + timedelta(days=7)), FACT["float_shares"])
        self.assertIsNone(manual.float_shares("ABCD", NOW + timedelta(days=7, seconds=1)))
        self.assertEqual(manual.status()["last_skip"], "verified_float_fact_expired")
        transport = fixtures.Fake({"/stable/shares-float": fixtures.fmp_ok(9_000_000)})
        fmp = data.build_provider_set({**ENV, "FMP_API_KEY": "fake-fmp"}, float_facts=facts,
                                      transport=transport).float_provider
        self.assertEqual(fmp.float_shares("ABCD", NOW), FACT["float_shares"])
        self.assertEqual(transport.count("/stable/shares-float"), 0)
        self.assertEqual(fmp.float_shares("ABCD", NOW + timedelta(days=8)), 9_000_000)
        self.assertEqual(transport.count("/stable/shares-float"), 1)

    def test_fact_changes_require_review_but_unset_hash_is_unchanged(self):
        established = Config.from_env(ENV).review_hash()
        self.assertEqual(self.config().review_hash(), established)
        a = self.config(FACT, {**FACT, "symbol": "EFGH"})
        b = self.config({**FACT, "symbol": "EFGH", "as_of": "2026-11-23T10:00:00-05:00"}, FACT)
        self.assertEqual(a.review_hash(), b.review_hash())
        self.assertNotEqual(self.config(FACT).review_hash(), established)
        self.assertNotEqual(self.config({**FACT, "float_shares": 9_000_000}).review_hash(), self.config(FACT).review_hash())
        self.assertEqual(a.public()["day_trade_verified_float_fact_count"], 2)
        self.assertNotIn(FACT["source"], str(a.public()))

    def test_invalid_units_timestamp_urls_and_duplicates_fail_config(self):
        for patch in ({"symbol": "BTC/USD"}, {"float_shares": True}, {"float_shares": -1},
                      {"float_shares": 12.1}, {"as_of": "2026-11-23"}, {"as_of": "0001-01-01T00:00:00+01:00"},
                      {"source": "https://company.example/disclosure?api_key=secret"},
                      {"source": "https://user:password@company.example/disclosure"},
                      {"source": "http://company.example/disclosure"}):
            with self.subTest(patch=patch), self.assertRaisesRegex(ConfigError, "DAY_TRADE_FLOAT_FACTS_JSON"):
                self.config({**FACT, **patch})
        with self.assertRaisesRegex(ConfigError, "DAY_TRADE_FLOAT_FACTS_JSON"):
            self.config(FACT, FACT)
        with self.assertRaisesRegex(ConfigError, "DAY_TRADE_FLOAT_FACTS_JSON"):
            Config.from_env({**ENV, "DAY_TRADE_FLOAT_FACTS_JSON": '[{"symbol":"ONE","symbol":"TWO"}]'})
