"""Broker-wide paper crypto exploration, with fake transports and real journal."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from io import BytesIO
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from momentum.activities import crypto_paper_pair, normalize_activity
from momentum.config import Config
from momentum.crypto_discovery import (
    AssetRules, DynamicCryptoWatchCollector, PaperCryptoUniverse, PAPER_ASSETS_URL,
    _NoRedirect, assert_paper_assets_url,
)
from momentum.crypto_execution import CryptoPaperError, CryptoPaperHostError
from momentum.crypto_observation import CryptoDataError, CryptoQuoteReader, _pairs, build_crypto_watch, sanitize_crypto_watch
from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.journal import Journal
from momentum.observation import ObservationWorker
from momentum.publisher import Publisher
from test_crypto_paper_autopilot import ready
from test_crypto_paper_execution import asset_read
from test_worker_observation import Fixture

D = Decimal
NOW = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)


def asset(pair):
    return {"symbol": pair, "class": "crypto", "status": "active", "tradable": True,
            "min_order_size": "0.001", "min_trade_increment": "0.000000001",
            "price_increment": "0.000000001"}


class Universe:
    def __init__(self, pairs):
        self.rows = {p: {"symbol": p, "min_order_size": D("0.001"),
                         "min_trade_increment": D("0.000000001"), "price_increment": D("0.000000001")} for p in pairs}

    def assets(self):
        return dict(self.rows)

    def pairs(self):
        return tuple(self.rows)

    def entry_pairs(self):
        return self.pairs()

    def asset_rules(self, pair):
        return AssetRules(self.rows[pair]) if pair in self.rows else None


class Broker:
    def __init__(self, *, pending=False):
        self.calls = []
        self.equity = D("10000")
        self.cash = D("10000")
        self.pending = pending
        self.orders = []
        self.positions = {}

    def __call__(self, method, url, headers, payload):
        assert urlsplit(url).netloc == "paper-api.alpaca.markets", url
        self.calls.append((method, url, payload))
        if url.endswith("/v2/account"):
            assert method == "GET" and payload is None
            return {"equity": str(self.equity), "buying_power": str(self.cash * 2),
                    "cash": str(self.cash), "non_marginable_buying_power": str(self.cash)}
        position = urlsplit(url).path.rsplit("/", 1)[-1]
        if method == "GET" and urlsplit(url).path.startswith("/v2/positions/") and position in self.positions:
            return asset_read(method, url, qty=self.positions[position])
        if method == "GET":
            raise HTTPError(url, 404, "not found", {}, BytesIO(b"{}"))
        self.orders.append(dict(payload))
        if self.pending:
            return {**payload, "status": "accepted", "filled_qty": "0"}
        price = D(payload.get("limit_price", "9"))
        pair = payload["symbol"].replace("/", "")
        held = self.positions.get(pair, D(0))
        quantity = D(payload["qty"])
        self.positions[pair] = (held + (quantity * D("0.9975")).quantize(
            D("0.000000001"), rounding=ROUND_DOWN) if payload["side"] == "buy" else held - quantity)
        self.cash += price * D(payload["qty"]) * (-1 if payload["side"] == "buy" else 1)
        return {**payload, "status": "filled", "filled_qty": payload["qty"], "filled_avg_price": str(price)}


def report(pairs, price="10", *, tick=0):
    stamp = (NOW - timedelta(seconds=1.5) + timedelta(milliseconds=tick * 100)).isoformat()
    raw = {"quotes": {p: {"bp": price, "ap": str(D(price) + D("0.000001")), "t": stamp} for p in pairs}}
    return build_crypto_watch(raw, tuple(pairs), received_at=NOW, collected_at=NOW, allow_unbounded=True)


class DiscoveryTests(unittest.TestCase):
    def test_one_letter_and_long_broker_symbols_survive_discovery_quote_publish_and_order(self):
        pairs = ("S/USD", "LONGSYMBOL123456/USD", "A" * 32 + "/USD")
        price, tick = "10", 0
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory, paper_exploration_enabled=True)
            universe = PaperCryptoUniverse(cfg, clock=lambda: NOW,
                                           transport=lambda *args: [asset(p) for p in pairs])
            def data_transport(method, url, headers, payload):
                self.assertEqual(method, "GET")
                self.assertEqual(urlsplit(url).netloc, "data.alpaca.markets")
                requested = parse_qs(urlsplit(url).query)["symbols"][0].split(",")
                stamp = (NOW - timedelta(seconds=1) + timedelta(milliseconds=tick * 100)).isoformat()
                return {"quotes": {p: {"bp": price, "ap": str(D(price) + D("0.000001")), "t": stamp}
                                   for p in requested}}
            reader = CryptoQuoteReader(cfg, transport=data_transport)
            broker = Broker()
            broker.equity = D("3000")
            loop = CryptoPaperLoop(cfg, journal=Journal(cfg.db_path), clock=lambda: NOW,
                                   universe=universe, transport=broker)
            collector = DynamicCryptoWatchCollector(cfg, reader=reader, universe=universe,
                                                    clock=lambda: NOW, sticky=loop.open_pairs)
            loop.cycle(collector.collect())
            price, tick = "10.01", 1
            observed = collector.collect()
            sanitized = sanitize_crypto_watch(observed, allowed_pairs=collector.current_pairs(),
                                               now=NOW, allow_unbounded=True)
            self.assertEqual(set(sanitized["requested_pairs"]), set(pairs))
            result = loop.cycle(sanitized)
            self.assertEqual(result["orders_submitted"], 3, result)
            self.assertEqual({order["symbol"] for order in broker.orders}, set(pairs))
            from momentum.publisher import build_worker_state
            state = build_worker_state("9d59c43f-1d43-494e-afd9-1f73edabb444",
                                       "8aaf2dcc-059b-4b50-88c5-4c5415fbd477", now=NOW,
                                       crypto_watch=sanitized, allowed_crypto_pairs=collector.current_pairs(),
                                       crypto_allow_unbounded=True)
            self.assertEqual(len(state["payload"]["crypto_watch"]["rows"]), 3)
            for pair in pairs:
                self.assertEqual(crypto_paper_pair(pair.replace("/", ""), asset_class="crypto"), pair)
            with self.assertRaises(ValueError):
                _pairs(("S/USD",))
            for invalid in ("/USD", "A" * 33 + "/USD", "S/USDT", "A-B/USD"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    _pairs((invalid,), allow_unbounded=True)

    def test_all_broker_usd_assets_without_coin_or_volume_or_count_filter(self):
        pairs = [f"COIN{i:02}/USD" for i in range(57)] + ["USDC/USD"]
        calls = []
        rows = [asset(p) for p in pairs]
        rows += [{**asset("EUR/USD")}, {**asset("OFF/USD"), "tradable": False},
                 {**asset("BAD/USD"), "status": "inactive"}, {**asset("STOCK/USD"), "class": "us_equity"}]
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory, paper_exploration_enabled=True)
            def transport(*args):
                calls.append(args)
                return rows
            universe = PaperCryptoUniverse(cfg, clock=lambda: NOW, transport=transport)
            self.assertEqual(set(universe.pairs()), set(pairs))
            self.assertEqual(calls[0][:2], ("GET", PAPER_ASSETS_URL))
            self.assertEqual(universe.assets()[pairs[0]]["min_order_size"], D("0.001"))
            universe.assets()
            self.assertEqual(len(calls), 1)

    def test_refresh_failure_retains_last_real_universe(self):
        now = NOW
        count = 0
        def transport(*args):
            nonlocal count
            count += 1
            if count > 1:
                raise OSError("offline")
            return [asset("DOGE/USD")]
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory, paper_exploration_enabled=True)
            universe = PaperCryptoUniverse(cfg, transport=transport, clock=lambda: now, refresh_seconds=10)
            self.assertEqual(universe.pairs(), ("DOGE/USD",))
            now += timedelta(seconds=11)
            self.assertEqual(universe.pairs(), ("DOGE/USD",))
            self.assertEqual(universe.last_error, "crypto_assets_unavailable")

    def test_live_host_redirects_and_nonpaper_mode_refused(self):
        with self.assertRaises(CryptoDataError):
            assert_paper_assets_url(PAPER_ASSETS_URL.replace("paper-api", "api"))
        with self.assertRaises(CryptoDataError):
            _NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://api.alpaca.markets")
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(ready(directory), mode="demo")
            universe = PaperCryptoUniverse(cfg, transport=lambda *a: self.fail("network called"))
            with self.assertRaises(CryptoDataError):
                universe.assets()

    def test_collector_batches_every_pair_and_keeps_held_asset(self):
        pairs = tuple(f"COIN{i:02}/USD" for i in range(57))
        universe = Universe(pairs)
        calls = []
        class Reader:
            def latest_quotes(self, requested):
                calls.append(requested)
                return {"quotes": {p: {"bp": "1", "ap": "1.01", "t": NOW.isoformat()} for p in requested}}
        cfg = Config(mode="paper", paper_exploration_enabled=True)
        collector = DynamicCryptoWatchCollector(cfg, reader=Reader(), universe=universe, clock=lambda: NOW,
                                                sticky=lambda: ("OLD/USD",))
        result = collector.collect()
        self.assertEqual(list(map(len, calls)), [50, 8])
        self.assertEqual(len(result["rows"]), 58)
        self.assertEqual(collector.current_pairs(), ("OLD/USD", *pairs))
        clean = sanitize_crypto_watch(result, allowed_pairs=collector.current_pairs(), now=NOW, allow_unbounded=True)
        self.assertEqual(len(clean["rows"]), 58)
        with self.assertRaises(ValueError):
            _pairs(pairs)

    def test_empty_universe_reports_empty_without_guessing_coins(self):
        cfg = Config(mode="paper", paper_exploration_enabled=True)
        collector = DynamicCryptoWatchCollector(cfg, universe=Universe(()), clock=lambda: NOW,
                                                reader=object())
        self.assertEqual(collector.collect()["rows"], [])


class LoopTests(unittest.TestCase):
    def loop(self, directory, pairs, broker=None, **changes):
        cfg = ready(directory, paper_exploration_enabled=True, **changes)
        broker = broker or Broker()
        loop = CryptoPaperLoop(cfg, journal=Journal(cfg.db_path), clock=lambda: NOW,
                               transport=broker, universe=Universe(pairs))
        return loop, broker

    def test_scans_twelve_pairs_enters_within_caps_and_supports_cheap_coin_qty(self):
        pairs = tuple(f"COIN{i:02}/USD" for i in range(12))
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, pairs)
            loop.cycle(report(pairs, "0.01", tick=0))
            result = loop.cycle(report(pairs, "0.0101", tick=1))
            self.assertGreater(result["orders_submitted"], 1, result)
            self.assertLessEqual(len(loop.positions), 3)
            self.assertLessEqual(loop._exposure(), D("1000"))
            self.assertGreater(D(broker.orders[0]["qty"]), 500)
            self.assertGreaterEqual(broker.cash, 0)

    def test_same_source_quote_is_not_rebought_and_additions_average_cost(self):
        pairs = ("DOGE/USD",)
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, pairs, crypto_stacked_entries_enabled=True)
            loop.cycle(report(pairs, "10", tick=0))
            first = loop.cycle(report(pairs, "10.01", tick=1))
            qty1, entry1 = loop.positions[pairs[0]]["qty"], loop.positions[pairs[0]]["entry"]
            self.assertEqual(first["orders_submitted"], 1, first)
            again = loop.cycle(report(pairs, "10.01", tick=1))
            self.assertEqual(again["orders_submitted"], 0, again)
            next_result = loop.cycle(report(pairs, "10.02", tick=2))
            self.assertEqual(next_result["orders_submitted"], 1, next_result)
            gross1, gross2 = (D(order["qty"]) for order in broker.orders)
            qty2 = (gross2 * D("0.9975")).quantize(D("0.000000001"), rounding=ROUND_DOWN)
            expected = (gross1 * entry1 + gross2 * D(broker.orders[-1]["limit_price"])) / (gross1 + gross2)
            self.assertEqual(loop.positions[pairs[0]]["qty"], qty1 + qty2)
            self.assertEqual(loop.positions[pairs[0]]["entry"], expected)
            # Replay from a real journal restores both the aggregate and used quote.
            restored = CryptoPaperLoop(loop.config, journal=loop.journal, clock=lambda: NOW,
                                      transport=broker, universe=loop.universe)
            self.assertEqual(restored.positions[pairs[0]]["qty"], qty1 + qty2)
            self.assertEqual(restored._last_entry_quote, loop._last_entry_quote)

    def test_pending_order_and_broker_404_never_allow_another_post(self):
        pairs = ("DOGE/USD", "AVAX/USD")
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, pairs, Broker(pending=True))
            loop.cycle(report(pairs, tick=0))
            out = loop.cycle(report(pairs, "10.01", tick=1))
            self.assertEqual(out["orders_submitted"], 1)
            self.assertEqual(len(loop.pending), 1)
            again = loop.cycle(report(pairs, "10.02", tick=2))
            self.assertEqual(again["orders_submitted"], 0)
            self.assertEqual(again["decisions"][0]["reason"], "crypto_order_reconciliation_required")
            self.assertEqual(len(broker.orders), 1)

    def test_successful_exit_does_not_starve_an_unrelated_rising_pair(self):
        pairs = ("DOGE/USD", "AVAX/USD")
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, pairs)
            loop.positions["DOGE/USD"] = {"qty": D("1"), "entry": D("20")}
            broker.positions["DOGEUSD"] = D("1")
            loop._remember({"pair": "AVAX/USD", "mid": D("9"), "source_at": NOW - timedelta(seconds=6)})
            out = loop.cycle(report(pairs, "10", tick=1))
            self.assertEqual([o["side"] for o in broker.orders], ["sell", "buy"], out)

    def test_known_rejected_sell_does_not_lock_unrelated_buys(self):
        class RejectSell(Broker):
            def __call__(self, method, url, headers, payload):
                if method == "POST" and payload["side"] == "sell":
                    self.orders.append(dict(payload))
                    raise HTTPError(url, 403, "rejected", {}, BytesIO(b'{"message":"forbidden"}'))
                return super().__call__(method, url, headers, payload)
        pairs = ("DOGE/USD", "AVAX/USD")
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, pairs, RejectSell())
            loop.positions["DOGE/USD"] = {"qty": D("1"), "entry": D("20")}
            broker.positions["DOGEUSD"] = D("1")
            loop._remember({"pair": "AVAX/USD", "mid": D("9"), "source_at": NOW - timedelta(seconds=6)})
            out = loop.cycle(report(pairs, "10", tick=1))
            self.assertEqual([o["side"] for o in broker.orders], ["sell", "buy"], out)
            self.assertFalse(loop.positions["DOGE/USD"].get("exit_due"))
            self.assertFalse(loop.pending)

    def test_confirmed_partial_sell_keeps_remaining_exit_ahead_of_buys(self):
        class PartialSell(Broker):
            def __call__(self, method, url, headers, payload):
                if method == "POST" and payload["side"] == "sell":
                    self.orders.append(dict(payload))
                    return {**payload, "status": "canceled", "filled_qty": "0.5", "filled_avg_price": "10"}
                return super().__call__(method, url, headers, payload)
        pairs = ("DOGE/USD", "AVAX/USD")
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, pairs, PartialSell())
            loop.positions["DOGE/USD"] = {"qty": D("1"), "entry": D("20")}
            broker.positions["DOGEUSD"] = D("1")
            loop._remember({"pair": "AVAX/USD", "mid": D("9"), "source_at": NOW - timedelta(seconds=6)})
            out = loop.cycle(report(pairs, "10", tick=1))
            self.assertEqual([o["side"] for o in broker.orders], ["sell"], out)
            self.assertEqual(loop.positions["DOGE/USD"]["qty"], D("0.5"))
            self.assertEqual(loop.positions["DOGE/USD"]["exit_due"], "stop_hit")

    def test_broker_minimum_and_cash_are_real_order_constraints(self):
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, ("DOGE/USD",))
            loop.universe.rows["DOGE/USD"]["min_order_size"] = D("1000000")
            loop.cycle(report(("DOGE/USD",), tick=0))
            out = loop.cycle(report(("DOGE/USD",), "10.01", tick=1))
            self.assertEqual(out["orders_submitted"], 0)
            self.assertEqual(out["decisions"][-1]["reason"], "below_min_order_size")
            self.assertEqual(loop._account_state()["buying_power"], broker.cash)

    def test_unlisted_pair_manual_stop_and_live_endpoint_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, ("DOGE/USD",))
            out = loop.cycle(report(("UNKNOWN/USD",), tick=0))
            self.assertEqual(out["decisions"][0]["reason"], "not_in_watchlist")
            loop.journal.set_kill_switch(True, "test")
            self.assertEqual(loop.cycle(report(("DOGE/USD",)))["skipped"], "kill_switch")
            self.assertEqual(broker.orders, [])
            with self.assertRaises(CryptoPaperHostError):
                loop.client.submit_to("https://api.alpaca.markets/v2/orders", {}, risk_state=None)

    def test_confirmed_broker_fill_evidence_and_decision_context_survive_restart(self):
        class TimestampedBroker(Broker):
            def __call__(self, method, url, headers, payload):
                response = super().__call__(method, url, headers, payload)
                if method == "POST":
                    response.update(id="paper-order-verified", filled_at=NOW.isoformat(),
                                    updated_at=NOW.isoformat())
                return response
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.loop(directory, ("DOGE/USD",), TimestampedBroker())
            context = {"decision_id": "gemini-decision-1", "features": {"net_move": "0.001"},
                       "reason": "positive_observed_movement"}
            decision = {"action": "buy", "reason": "ai_buy", "rule": "gemini", "fill_context": context,
                        "order": {"symbol": "DOGE/USD", "side": "buy", "type": "limit", "qty": "1",
                                  "limit_price": "10", "time_in_force": "gtc", "anchor": "9"}}
            quote = {"pair": "DOGE/USD", "source_at": NOW - timedelta(seconds=1), "age_ms": 1000,
                     "bid": D("9.99"), "ask": D("10"), "mid": D("9.995")}
            loop._submit(decision, quote, loop._limits(loop._risk_cfg()))
            durable = Journal(loop.config.db_path).events(event_type="crypto_paper_position")[-1]["payload"]["fill"]
            self.assertEqual(durable["broker_order_id"], "paper-order-verified")
            self.assertEqual(durable["filled_at"], NOW.isoformat())
            self.assertEqual(durable["updated_at"], NOW.isoformat())
            self.assertEqual(durable["fill_context"], context)


class AccountingTests(unittest.TestCase):
    def test_new_crypto_fills_stay_separate_from_equity_accounting(self):
        self.assertIsNone(crypto_paper_pair("DOGEUSD"))
        self.assertEqual(crypto_paper_pair("DOGEUSD", asset_class="crypto"), "DOGE/USD")
        self.assertIsNone(crypto_paper_pair("ETHUSD", asset_class="us_equity"))
        self.assertIsNone(crypto_paper_pair("ETH/USD", asset_class="us_equity"))
        self.assertIsNone(crypto_paper_pair("EUR/USD"))
        self.assertIsNone(crypto_paper_pair("PIUSD"))
        self.assertEqual(crypto_paper_pair("PIUSD", asset_class="crypto"), "PI/USD")
        observation = normalize_activity({"id": "crypto-fill-1", "activity_type": "FILL", "type": "fill",
                                          "symbol": "DOGEUSD", "asset_class": "crypto", "side": "buy"})
        self.assertEqual(observation.kind, "segregated_non_equity")
        self.assertEqual(observation.blockers, ())
        untyped = {"id": "crypto-fill-2", "activity_type": "FILL", "type": "fill",
                   "symbol": "DOGEUSD", "side": "buy", "order_id": "paper-order-2"}
        self.assertEqual(normalize_activity(untyped).kind, "unsupported")
        identified = normalize_activity({**untyped, "asset_class": None}, order_identity={
            "id": "paper-order-2", "symbol": "DOGE/USD", "asset_class": "crypto", "side": "buy"})
        self.assertEqual(identified.kind, "segregated_non_equity")


class RuntimeWiringTests(unittest.TestCase):
    def test_observer_retains_and_publishes_all_discovered_pairs(self):
        pairs = tuple(f"COIN{i:02}/USD" for i in range(14))
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(directory, history=False)
            fixture.config = replace(fixture.config, paper_exploration_enabled=True, crypto_watchlist=())
            class Reader:
                def latest_quotes(self, requested):
                    t = (fixture.venue.now - timedelta(milliseconds=1)).isoformat()
                    return {"quotes": {p: {"bp": "1", "ap": "1.01", "t": t} for p in requested}}
            with (patch("momentum.crypto_discovery.PaperCryptoUniverse", return_value=Universe(pairs)),
                  fixture.worker() as worker):
                self.assertIsInstance(worker.crypto_collector, DynamicCryptoWatchCollector)
                worker.crypto_collector.reader = Reader()
                result = worker.cycle()
                self.assertIsNone(result["error_code"], result)
                self.assertEqual(result["crypto_watch"]["requested_pairs"], list(pairs))
                self.assertEqual(len(fixture.cloud.states[-1]["crypto_watch"]["rows"]), 14)
                self.assertEqual(len(worker.state()["latest_cycle"]["crypto_watch"]["rows"]), 14)

    def test_real_publisher_accepts_full_dynamic_report_and_ignores_invalid_crypto(self):
        from test_worker_publisher import CONFIG
        cfg = replace(CONFIG, paper_exploration_enabled=True)
        publisher = Publisher(cfg, transport=lambda method, url, headers, payload: [payload], clock=lambda: NOW)
        pairs = tuple(f"COIN{i:02}/USD" for i in range(14))
        published = publisher.publish_worker_state(instance_id="8aaf2dcc-059b-4b50-88c5-4c5415fbd477",
                                                    crypto_watch=report(pairs))
        self.assertEqual(len(published["payload"]["crypto_watch"]["rows"]), 14)
        invalid = {**report(pairs), "requested_pairs": [{"bad": "unhashable"}]}
        ignored = publisher.publish_worker_state(instance_id="8aaf2dcc-059b-4b50-88c5-4c5415fbd477",
                                                  crypto_watch=invalid)
        self.assertNotIn("crypto_watch", ignored["payload"])

    def test_existing_positions_join_first_collection_and_universe_is_shared(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(directory, history=False)
            cfg = ready(directory, paper_exploration_enabled=True)
            journal = Journal(cfg.db_path)
            journal.append("crypto-paper", "crypto_paper_position",
                           {"pair": "OLD/USD", "qty": "1", "entry": "10"}, key="held-old")
            universe = Universe(("DOGE/USD",))
            class Reader:
                def latest_quotes(self, requested):
                    return {"quotes": {p: {"bp": "10", "ap": "10.01", "t": NOW.isoformat()} for p in requested}}
            collector = DynamicCryptoWatchCollector(cfg, reader=Reader(), universe=universe, clock=lambda: NOW)
            worker = ObservationWorker(cfg, provider=fixture.client, journal=journal,
                                       snapshot_builder=fixture, crypto_collector=collector, clock=lambda: NOW)
            worker.crypto_order_transport = Broker()
            collector.sticky = worker._crypto_open_pairs
            with patch("momentum.ai_paper_trader.build_ai_crypto_loop", return_value=None):
                observed = collector.collect()
            self.assertEqual(observed["requested_pairs"], ["OLD/USD", "DOGE/USD"])
            self.assertIs(worker.crypto_universe, collector.universe)
            self.assertIs(worker._crypto_paper_loop.universe, universe)
            self.assertEqual(worker._crypto_paper_loop.open_pairs(), ("OLD/USD",))

    def test_small_cap_session_receives_same_gemini_advisor(self):
        advisor = object()
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(directory, history=False)
            cfg = replace(fixture.config, paper_exploration_enabled=True,
                          day_trade_profile="small_cap_candle_patterns_iex_v1")
            with patch("momentum.session.AIAdvisor.from_env", return_value=advisor):
                worker = ObservationWorker(cfg, provider=fixture.client, snapshot_builder=fixture,
                                           stock_execution=True, clock=lambda: fixture.venue.now)
            self.assertIs(worker.session.advisor, advisor)
            self.assertIs(worker.day_trade.advisor, advisor)


if __name__ == "__main__":
    unittest.main()
