from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from momentum.activities import normalize_activity, SEGREGATED_KIND
from momentum.config import Config
from momentum.crypto_discovery import (AssetRules, DynamicCryptoWatchCollector,
                                       PaperCryptoUniverse, rank_pairs)
from momentum.crypto_observation import CryptoDataError, CryptoQuoteReader
from momentum.paper_risk import (CRYPTO_PAPER_FEED, PaperIntent, RiskLimits, RiskState,
                                check_paper_intent)
from test_activity_completeness import cfee, crypto_fill, fill
from test_crypto_paper_autopilot import NOW


def asset(pair):
    return {"class": "crypto", "status": "active", "tradable": True, "symbol": pair,
            "min_order_size": "10", "min_trade_increment": "0.1", "price_increment": "0.00001"}


def snapshot(now, *, ask="0.10001", opening="0.09", volume="1000000"):
    return {"latestQuote": {"bp": "0.10", "ap": ask, "t": now.isoformat()},
            "minuteBar": {"o": opening, "t": (now - timedelta(minutes=1)).isoformat()},
            "prevDailyBar": {"o": "0.095", "h": "0.105", "l": "0.085", "c": "0.095",
                            "vw": "0.095", "v": volume, "t": (now - timedelta(days=1)).isoformat()}}


def config(*, ranked=True):
    return SimpleNamespace(mode="paper", api_key="synthetic", api_secret="synthetic",
                           crypto_ranked=ranked, crypto_uses_catalog=True, crypto_watchlist=())


class DynamicUniverseTests(unittest.TestCase):
    def universe(self, rows, *, clock=lambda: NOW, ranked=True):
        def transport(method, url, _headers, payload):
            parts = urlsplit(url)
            self.assertEqual((method, parts.netloc, parts.path, payload),
                             ("GET", "paper-api.alpaca.markets", "/v2/assets", None))
            self.assertEqual(parse_qs(parts.query), {"asset_class": ["crypto"], "status": ["active"]})
            return rows

        return PaperCryptoUniverse(config(ranked=ranked), clock=clock, transport=transport)

    def test_one_catalog_tracks_unusable_instruments_and_ranks_every_valid_pair(self):
        inputs = [asset("OP/USD"), asset("DOGE/USD"), asset("SHIB/USD"),
                  {**asset("BAT/USD"), "min_trade_increment": None},
                  {**asset("BTC/USD"), "tradable": False}, asset("LTC/EUR")]
        universe = self.universe(inputs)
        catalog = {pair: universe.asset_rules(pair) for pair in universe.pairs()}
        ranks, reasons = rank_pairs(catalog, {"OP/USD": snapshot(NOW, opening="0.099"),
                      "DOGE/USD": snapshot(NOW), "SHIB/USD": snapshot(NOW, volume="20"),
                      "BAT/USD": snapshot(NOW)}, NOW)
        self.assertEqual([pair for pair, _ in ranks], ["DOGE/USD", "OP/USD"])
        self.assertEqual(reasons, {"instrument_rules_unavailable": 1, "volume_too_thin": 1})
        self.assertEqual(set(universe.pairs()), {"OP/USD", "DOGE/USD", "SHIB/USD", "BAT/USD"})

    def test_snapshots_batch_at_fifty_on_free_us_get_only(self):
        requests = []

        def transport(method, url, _headers, payload):
            parts = urlsplit(url)
            self.assertEqual((method, parts.netloc, parts.path, payload),
                             ("GET", "data.alpaca.markets", "/v1beta3/crypto/us/snapshots", None))
            pairs = parse_qs(parts.query)["symbols"][0].split(",")
            requests.append(len(pairs))
            return {"snapshots": {pair: snapshot(NOW) for pair in pairs}}

        reader = CryptoQuoteReader(config(), transport=transport)
        self.assertEqual(len(reader.snapshots(tuple(f"X{i}/USD" for i in range(101)))), 101)
        self.assertEqual(requests, [50, 50, 1])

    def test_failed_rank_preserves_previous_within_ttl_and_never_drops_quote_coverage(self):
        now = NOW
        quote_calls = []

        class Reader:
            def snapshots(self, _pairs):
                if now != NOW:
                    raise CryptoDataError(status=429)
                return {"DOGE/USD": snapshot(now)}

            def latest_quotes(self, pairs):
                quote_calls.append(pairs)
                return {"quotes": {}}

        universe = self.universe([asset("DOGE/USD"), asset("SHIB/USD")], clock=lambda: now)
        collector = DynamicCryptoWatchCollector(config(), reader=Reader(), universe=universe,
                                                sticky=lambda: ("OP/USD",), clock=lambda: now)
        self.assertEqual(collector.collect()["requested_pairs"], ["OP/USD", "DOGE/USD", "SHIB/USD"])
        self.assertEqual(universe.entry_pairs(), ("DOGE/USD",))
        now += timedelta(seconds=61)
        collector.collect()
        self.assertFalse(universe.rank_status["ok"])
        self.assertEqual(universe.rank_status["http_status"], 429)
        self.assertTrue(universe.rank_status["retaining_previous"])
        self.assertEqual(universe.entry_pairs(), ("DOGE/USD",))
        now += timedelta(seconds=59)
        self.assertEqual(universe.entry_pairs(), ())
        self.assertFalse(universe.rank_status["retaining_previous"])
        self.assertEqual(quote_calls[-1], ("OP/USD", "DOGE/USD", "SHIB/USD"))

    def test_slow_success_validity_starts_at_completion_not_network_start(self):
        now = NOW
        requests = []

        class Reader:
            def snapshots(self, _pairs):
                nonlocal now
                requests.append(now)
                now += timedelta(seconds=71)
                return {"DOGE/USD": snapshot(now)}

        universe = self.universe([asset("DOGE/USD")], clock=lambda: now)
        universe.refresh_ranking(Reader())
        self.assertEqual(universe.rank_status["ranked_at"], now.isoformat())
        universe.refresh_ranking(Reader())
        self.assertEqual(requests, [NOW])
        now += timedelta(seconds=119)
        self.assertEqual(universe.entry_pairs(), ("DOGE/USD",))
        now += timedelta(seconds=1)
        self.assertEqual(universe.entry_pairs(), ())

    def test_empty_snapshot_response_preserves_rank_but_valid_ineligible_data_replaces_it(self):
        now, rows = NOW, {"DOGE/USD": snapshot(NOW)}

        class Reader:
            def snapshots(self, _pairs):
                return rows

        universe = self.universe([asset("DOGE/USD")], clock=lambda: now)
        universe.refresh_ranking(Reader())
        self.assertEqual(universe.entry_pairs(), ("DOGE/USD",))
        now += timedelta(seconds=60)
        rows = {}
        universe.refresh_ranking(Reader())
        self.assertEqual(universe.rank_status["reason"], "crypto_scan_snapshots_empty")
        self.assertEqual(universe.entry_pairs(), ("DOGE/USD",))
        now += timedelta(seconds=60)
        rows = {"DOGE/USD": snapshot(now, volume="20")}
        universe.refresh_ranking(Reader())
        self.assertTrue(universe.rank_status["ok"])
        self.assertEqual(universe.rank_status["rejects"], {"volume_too_thin": 1})
        self.assertEqual(universe.entry_pairs(), ())

    def test_ranked_entry_top_three_and_unranked_admission_share_catalog(self):
        class Reader:
            def snapshots(self, pairs):
                return {pair: snapshot(NOW) for pair in pairs}

        all_assets = [asset(pair) for pair in ("X/USD", "XX/USD", "XXX/USD", "XXXX/USD")]
        ranked = self.universe(all_assets)
        ranked.refresh_ranking(Reader())
        unranked = self.universe(all_assets, ranked=False)
        self.assertEqual(ranked.entry_pairs(), ("X/USD", "XX/USD", "XXX/USD"))
        self.assertEqual(unranked.entry_pairs(), tuple(a["symbol"] for a in all_assets))
        self.assertEqual(ranked.pairs(), unranked.pairs())

    def test_catalog_rules_round_exit_down_and_marketable_limit_up(self):
        rules = AssetRules(asset("DOGE/USD"))
        self.assertEqual(rules.min_size, Decimal("10"))
        self.assertEqual(rules.floor_qty(Decimal("22.299")), Decimal("22.2"))
        self.assertEqual(rules.marketable_limit(Decimal("0.100019")), Decimal("0.10002"))
        self.assertTrue(rules.valid_buy(Decimal("22.2"), Decimal("0.10002")))
        self.assertFalse(rules.valid_buy(Decimal("22.21"), Decimal("0.10002")))

    def test_cost_behavior_is_reviewed_in_static_and_ranked_modes(self):
        static = Config(mode="paper", crypto_watchlist=("ETH/USD",), crypto_paper_execution_enabled=True)
        ranked = replace(static, crypto_universe_mode="dynamic")
        broad = replace(static, paper_exploration_enabled=True)
        self.assertEqual(static.crypto_universe_policy, "configured_watchlist")
        self.assertEqual(ranked.crypto_universe_policy, "ranked_broker_tradable_usd_spot")
        self.assertEqual(broad.crypto_universe_policy, "all_broker_tradable_usd_spot")
        self.assertEqual(replace(broad, crypto_universe_mode="dynamic").crypto_universe_policy,
                         "ranked_broker_tradable_usd_spot")
        hashes = {cfg.review_hash() for cfg in (static, ranked, broad)}
        self.assertEqual(len(hashes), 3)
        with patch("momentum.crypto_costs.reviewed_cost_policy", return_value={"changed": True}):
            self.assertTrue(all(cfg.review_hash() not in hashes for cfg in (static, ranked, broad)))

    def test_ranked_or_eligible_exploration_does_not_waive_hard_caps(self):
        limits = RiskLimits(feed=CRYPTO_PAPER_FEED, paper_exploration_enabled=True,
                            ranked_crypto_pair="DOGE/USD", max_order_notional=Decimal("2000"),
                            max_total_exposure=Decimal("2000"), max_daily_loss=Decimal("150"))
        small = PaperIntent("DOGE/USD", Decimal("100"), Decimal("1"), "paper-test-small")
        state = RiskState(Decimal(0), Decimal(0), 0, 0, False, frozenset())
        self.assertTrue(check_paper_intent(small, state, limits)[0])
        self.assertEqual(check_paper_intent(small, replace(state, exposure=Decimal(950)), limits)[1], "exposure_limit")
        self.assertEqual(check_paper_intent(small, replace(state, realized_daily_pnl=Decimal(-75)), limits)[1], "daily_loss_limit")
        self.assertFalse(check_paper_intent(small, state, replace(limits, ranked_crypto_pair=None))[0])

    def test_new_crypto_activity_segregation_requires_typed_or_confirmed_identity(self):
        for row in (crypto_fill(1, symbol="OPUSD"), cfee(1, symbol="OPUSD")):
            self.assertEqual(normalize_activity(row).kind, SEGREGATED_KIND)
        unknown = fill(2, symbol="OPUSD")
        unknown.pop("asset_class", None)
        self.assertEqual(normalize_activity(unknown).blockers, ("ambiguous_slashless_fill_requires_order_identity",))
        order = {"id": unknown["order_id"], "side": unknown["side"], "symbol": "OP/USD", "asset_class": "crypto"}
        self.assertEqual(normalize_activity(unknown, order_identity=order).kind, SEGREGATED_KIND)
        self.assertEqual(normalize_activity({**unknown, "asset_class": "us_equity"}).kind, "fill")
