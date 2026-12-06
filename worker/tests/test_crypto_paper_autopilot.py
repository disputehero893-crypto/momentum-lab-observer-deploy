"""Offline automatic paper-crypto loop. Fake quotes and a fake order transport."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import urlsplit
import tempfile
import unittest

from momentum.crypto_observation import build_crypto_watch
from momentum.crypto_paper_loop import CryptoPaperLoop, RUN_ID, _client_id
from momentum.journal import Journal
from momentum.crypto_execution import PAPER_HOST, PAPER_ORIGIN
import momentum.crypto_execution as crypto_execution
from test_worker_observation import Fixture
from test_crypto_paper_execution import asset_read
from worker_fakes import armed_config


NOW = datetime(2026, 11, 21, 18, 0, tzinfo=timezone.utc)  # Saturday
PAIR = "BTC/USD"


def stamp(moment):
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def watch(now, bid, ask, *, age_ms=200, pair=PAIR):
    source = now - timedelta(milliseconds=age_ms)
    received = now - timedelta(milliseconds=max(age_ms - 50, 0))
    collected = now - timedelta(milliseconds=max(age_ms - 80, 0))
    if collected < received:
        collected = received
    raw = {"quotes": {pair: {"bp": str(bid), "ap": str(ask), "t": stamp(source)}}}
    return build_crypto_watch(
        raw, (pair,), received_at=stamp(received), collected_at=stamp(collected), max_age_seconds=60)


def rising_watches(now=NOW):
    steps = (("100", "100.02", 1500), ("100.30", "100.32", 1100),
             ("100.60", "100.62", 700), ("100.80", "100.82", 200))
    return [watch(now, bid, ask, age_ms=age) for bid, ask, age in steps]


class Transport:
    def __init__(self):
        self.calls = []
        self.market_price = "99"

    def __call__(self, method, url, headers, payload):
        host = urlsplit(url).hostname
        if host != PAPER_HOST:
            raise AssertionError("order host " + str(host))
        response = asset_read(method, url, qty=self.held_qty if hasattr(self, "held_qty") else "1")
        if response is not None:
            return response
        self.calls.append({"method": method, "url": url, "payload": dict(payload)})
        if payload["side"] == "buy":
            self.held_qty = (Decimal(payload["qty"]) * Decimal("0.9975")).quantize(
                Decimal("0.000000001"), rounding=ROUND_DOWN)
        return {"id": "paper-1", "status": "filled", "symbol": payload["symbol"],
                "qty": payload["qty"], "side": payload["side"], "type": payload["type"],
                "filled_qty": payload["qty"],
                "filled_avg_price": payload.get("limit_price") or self.market_price,
                "time_in_force": payload["time_in_force"], "client_order_id": payload["client_order_id"]}


def ready(directory, **changes):
    cfg = armed_config(directory)
    cfg = replace(cfg, crypto_watchlist=(PAIR,), crypto_paper_execution_enabled=True, **changes)
    return replace(cfg, paper_reviewed_config_hash=cfg.review_hash())


class AutopilotTests(unittest.TestCase):
    def test_timeout_can_recover_fill_after_restart_without_reposting(self):
        calls = []
        order = {}

        def transport(method, url, headers, payload):
            response = asset_read(method, url)
            if response is not None:
                return response
            calls.append(method)
            self.assertEqual(urlsplit(url).hostname, PAPER_HOST)
            if method == "POST":
                order.update(payload)
                raise TimeoutError("may contain a URL or credential")
            self.assertTrue(url.endswith(order["client_order_id"]))
            return {**order, "status": "filled", "filled_qty": order["qty"], "filled_avg_price": "98"}

        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory)
            journal = Journal(cfg.db_path)
            journal.append(RUN_ID, "crypto_paper_position",
                           {"pair": PAIR, "qty": "1", "entry": "100"}, key="legacy-position")
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
            first = loop.cycle(watch(NOW, "98", "98.02"))
            self.assertEqual(first["decisions"][-1]["broker_error"], {"error_class": "TimeoutError"})
            self.assertNotIn("credential", str(journal.events(event_type="crypto_paper_order_uncertain")))
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
            settled = loop.cycle({})
            self.assertEqual(settled["orders_submitted"], 0)
            self.assertEqual(settled["decisions"][-1]["action"], "sell")
            self.assertEqual(loop.positions, {})
            self.assertEqual(calls, ["POST", "GET"])

    def test_operator_confirmed_not_sent_rotates_legacy_id(self):
        legacy_id = _client_id(PAIR, "sell", "100")
        prior = {"client_order_id": legacy_id, "symbol": PAIR, "side": "sell", "qty": "1"}
        transport = Transport()
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory)
            journal = Journal(cfg.db_path)
            journal.append(RUN_ID, "crypto_paper_position",
                           {"pair": PAIR, "qty": "1", "entry": "100"}, key="legacy-position")
            journal.append(RUN_ID, "crypto_paper_order_requested", {"request": prior},
                           key="crypto-paper-request:" + legacy_id)
            journal.append(RUN_ID, "crypto_paper_order_not_sent",
                           {"client_order_id": legacy_id, "reason": "operator_broker_confirmed_not_routed"},
                           key="crypto-paper-not-sent:" + legacy_id)
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
            out = loop.cycle(watch(NOW, "98", "98.02"))
            self.assertEqual(out["orders_submitted"], 1)
            self.assertEqual(transport.calls[0]["method"], "POST")
            self.assertNotEqual(transport.calls[0]["payload"]["client_order_id"], legacy_id)

    def test_confirmed_rejection_preserves_position_and_retries_new_id_after_restart(self):
        now = NOW
        pair = "ETH/USD"
        sent = []

        def transport(method, url, headers, payload):
            response = asset_read(method, url, qty="0.25")
            if response is not None:
                return response
            self.assertEqual(method, "POST")
            self.assertEqual(urlsplit(url).hostname, PAPER_HOST)
            sent.append(payload)
            if len(sent) == 1:
                raise HTTPError(url, 429, "rate limited", {}, BytesIO(
                    b'{"code":42910000,"message":"rate limit from https://example.invalid/?token=private"}'))
            return {**payload, "status": "filled", "filled_qty": payload["qty"], "filled_avg_price": "96"}

        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory)
            cfg = replace(cfg, crypto_watchlist=(pair,))
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            journal = Journal(cfg.db_path)
            journal.append(RUN_ID, "crypto_paper_position",
                           {"pair": pair, "qty": "0.25", "entry": "100"}, key="legacy-eth-position")
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: now, transport=transport)
            failed = loop.cycle(watch(now, "98", "98.02", pair=pair))
            self.assertEqual(failed["orders_submitted"], 0)
            self.assertEqual(failed["decisions"][-1]["action"], "hold")
            self.assertEqual(failed["decisions"][-1]["broker_error"], {
                "http_status": 429, "message": "rate limit exceeded", "broker_code": 42910000,
            })
            self.assertNotIn("private", str(journal.events(event_type="crypto_paper_order_rejected")))
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: now, transport=transport)
            self.assertEqual(loop.positions[pair]["qty"], Decimal("0.25"))
            loop.cycle(watch(now, "98", "98.02", pair=pair))
            self.assertEqual(len(sent), 1)
            now += timedelta(seconds=60)
            done = loop.cycle(watch(now, "98", "98.02", pair=pair))
            self.assertEqual(done["decisions"][-1]["action"], "sell")
            self.assertEqual(done["decisions"][-1]["price"], "96")
            self.assertEqual(loop.realized, Decimal("-1.06"))
            self.assertNotEqual(sent[0]["client_order_id"], sent[1]["client_order_id"])
            self.assertEqual(loop.positions, {})

    def test_ambiguous_legacy_sell_reconciles_partial_then_sells_only_remaining(self):
        now = NOW
        sent = []
        legacy_id = _client_id(PAIR, "sell", "100")
        prior = {"client_order_id": legacy_id, "symbol": PAIR, "side": "sell", "qty": "1"}
        lookups = [
            None,
            {**prior, "status": "partially_filled", "filled_qty": "0.4", "filled_avg_price": "98"},
            {**prior, "status": "rejected", "filled_qty": "0.4", "filled_avg_price": "98"},
            {**prior, "status": "canceled", "filled_qty": "0.4", "filled_avg_price": "98"},
        ]

        def transport(method, url, headers, payload):
            self.assertEqual(urlsplit(url).hostname, PAPER_HOST)
            response = asset_read(method, url, qty="0.6")
            if response is not None:
                return response
            if method == "GET":
                self.assertEqual(url, PAPER_ORIGIN + "/v2/orders:by_client_order_id?client_order_id=" + legacy_id)
                result = lookups.pop(0)
                if result is None:
                    raise HTTPError(url, 404, "not found", {}, BytesIO(b"{}"))
                return result
            sent.append(payload)
            return {**payload, "status": "filled", "filled_qty": payload["qty"], "filled_avg_price": "97"}

        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory)
            journal = Journal(cfg.db_path)
            journal.append(RUN_ID, "crypto_paper_position",
                           {"pair": PAIR, "qty": "1", "entry": "100"}, key="legacy-position")
            journal.append(RUN_ID, "crypto_paper_order_requested", {"request": prior},
                           key="crypto-paper-request:" + legacy_id)
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: now, transport=transport)
            first = loop.cycle(watch(now, "98", "98.02"))
            self.assertEqual(first["decisions"][-1]["reason"], "crypto_order_reconciliation_required")
            self.assertEqual(sent, [])
            loop.cycle(watch(now, "98", "98.02"))
            self.assertEqual(len(lookups), 3)
            now += timedelta(seconds=15)
            pending = loop.cycle(watch(now, "98", "98.02"))
            self.assertEqual(pending["decisions"][-1]["action"], "hold")
            self.assertEqual(loop.positions[PAIR]["qty"], Decimal("1"))
            now += timedelta(seconds=15)
            invalid = loop.cycle(watch(now, "98", "98.02"))
            self.assertEqual(invalid["decisions"][-1]["reason"], "crypto_order_fill_unverified")
            self.assertEqual(loop.positions[PAIR]["qty"], Decimal("1"))
            self.assertEqual(sent, [])
            now += timedelta(seconds=15)
            partial = loop.cycle(watch(now, "98", "98.02"))
            self.assertEqual(partial["decisions"][-1]["action"], "sell")
            self.assertEqual(partial["decisions"][-1]["qty"], "0.4")
            self.assertEqual(partial["decisions"][-1]["order_status"], "canceled")
            self.assertEqual(partial["orders_submitted"], 0)
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: now, transport=transport)
            self.assertEqual(loop.positions[PAIR]["qty"], Decimal("0.6"))
            loop.cycle(watch(now, "98", "98.02", age_ms=10_000))
            self.assertEqual(sent, [])
            loop.cycle(watch(now, "98", "98.02"))
            self.assertEqual(sent[0]["qty"], "0.6")
            self.assertNotEqual(sent[0]["client_order_id"], legacy_id)
            self.assertEqual(loop.positions, {})
            self.assertEqual(loop.realized, Decimal("-2.8435"))

    def test_flag_off_places_no_orders(self):
        transport = Transport()
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            self.assertFalse(cfg.crypto_paper_execution_enabled)
            loop = CryptoPaperLoop(cfg, journal=Journal(cfg.db_path), clock=lambda: NOW, transport=transport)
            for item in rising_watches():
                summary = loop.cycle(item)
            self.assertFalse(summary["enabled"])
            self.assertEqual(summary["orders_submitted"], 0)
            self.assertEqual(summary["skipped"], "crypto_paper_execution_disabled")
        self.assertEqual(transport.calls, [])

    def test_paper_lock_and_kill_switch_place_no_orders(self):
        cases = ("paper_off", "hash_mismatch", "kill_switch")
        for name in cases:
            with self.subTest(name=name):
                transport = Transport()
                with tempfile.TemporaryDirectory() as directory:
                    cfg = ready(directory)
                    journal = Journal(cfg.db_path)
                    if name == "paper_off":
                        cfg = replace(cfg, paper_enabled=False)
                    elif name == "hash_mismatch":
                        cfg = replace(cfg, paper_reviewed_config_hash="0" * 64)
                    else:
                        journal.set_kill_switch(True, "operator_halt", request_id="halt-auto")
                    loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
                    summary = loop.cycle(rising_watches()[-1])
                    self.assertEqual(summary["orders_submitted"], 0)
                    self.assertIn(summary["skipped"], {"paper_lock", "kill_switch"})
                self.assertEqual(transport.calls, [])

    def test_limits_block_a_rising_market(self):
        transport = Transport()
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory)
            loop = CryptoPaperLoop(cfg, journal=Journal(cfg.db_path), clock=lambda: NOW, transport=transport)
            loop.realized = Decimal("-75")
            summary = None
            for item in rising_watches():
                summary = loop.cycle(item)
            self.assertEqual(summary["orders_submitted"], 0)
            self.assertEqual(summary["decisions"][-1]["reason"], "daily_loss_limit")
            loop.realized = Decimal("0")
            loop.positions = {
                "ETH/USD": {"qty": Decimal("1"), "entry": Decimal("1")},
                "SOL/USD": {"qty": Decimal("1"), "entry": Decimal("1")},
                "DOGE/USD": {"qty": Decimal("1"), "entry": Decimal("1")},
            }
            summary = loop.cycle(watch(NOW, "102", "102.02", age_ms=100))
            self.assertEqual(summary["orders_submitted"], 0)
            self.assertEqual(summary["decisions"][-1]["reason"], "position_limit")
        self.assertEqual(transport.calls, [])

    def test_stale_quote_and_live_host_place_no_orders(self):
        transport = Transport()
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory)
            journal = Journal(cfg.db_path)
            stale = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
            summary = stale.cycle(watch(NOW, "100", "100.02", age_ms=10_000))
            self.assertEqual(summary["orders_submitted"], 0)
            self.assertEqual(summary["decisions"][-1]["reason"], "stale_quote")
            live = CryptoPaperLoop(cfg, journal=Journal(cfg.db_path + ".live"), clock=lambda: NOW, transport=transport)
            # A separate book so the refusal is the first order, not a later exit.
            for item in rising_watches()[:3]:
                self.assertEqual(live.cycle(item)["orders_submitted"], 0)
            original = crypto_execution.PAPER_API_HOST
            crypto_execution.PAPER_API_HOST = "https://api.alpaca.markets"
            try:
                summary = live.cycle(rising_watches()[-1])
            finally:
                crypto_execution.PAPER_API_HOST = original
            self.assertEqual(summary["orders_submitted"], 0)
            self.assertEqual(summary["decisions"][-1]["reason"], "live_trading_host_refused")
        self.assertEqual(transport.calls, [])

    def test_rising_saturday_quote_buys_on_the_paper_host_and_stop_sells(self):
        self.assertEqual(NOW.weekday(), 5)
        transport = Transport()
        waits = []
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory)
            journal = Journal(cfg.db_path)
            loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
            queued = rising_watches()
            loop.run(lambda: queued.pop(0), max_cycles=4, wait=waits.append)
            self.assertEqual(len(transport.calls), 1)
            call = transport.calls[0]
            self.assertEqual(call["method"], "POST")
            self.assertEqual(call["url"], PAPER_ORIGIN + "/v2/orders")
            self.assertEqual(urlsplit(call["url"]).hostname, PAPER_HOST)
            payload = call["payload"]
            self.assertEqual(payload["symbol"], "BTC/USD")
            self.assertEqual(payload["side"], "buy")
            self.assertEqual(payload["type"], "limit")
            self.assertEqual(payload["time_in_force"], "gtc")
            self.assertEqual(payload["limit_price"], "100.82")
            qty = Decimal(payload["qty"])
            self.assertGreater(qty, 0)
            self.assertNotEqual(qty, qty.to_integral_value())
            self.assertLessEqual(qty * Decimal(payload["limit_price"]), Decimal("1000"))
            self.assertNotIn("extended_hours", payload)
            self.assertTrue(payload["client_order_id"].startswith("mlab_"))
            self.assertEqual(waits, [5.0, 5.0, 5.0])
            # The same rise must not open a second position.
            again = loop.cycle(watch(NOW, "101.20", "101.22", age_ms=150))
            self.assertEqual(again["orders_submitted"], 0)
            self.assertEqual(transport.calls[0]["payload"]["side"], "buy")
            # Both estimated fees are counted when the executable bid reaches the stop.
            stopped = loop.cycle(watch(NOW, "99.00", "99.02", age_ms=150))
            self.assertEqual(stopped["orders_submitted"], 1)
            self.assertEqual(stopped["decisions"][-1]["reason"], "stop_hit")
            sell = transport.calls[1]["payload"]
            self.assertEqual(sell["side"], "sell")
            self.assertEqual(sell["type"], "market")
            self.assertEqual(sell["time_in_force"], "ioc")
            self.assertEqual(sell["symbol"], "BTC/USD")
            self.assertEqual(Decimal(sell["qty"]), transport.held_qty)
            self.assertLess(Decimal(sell["qty"]), qty)
            self.assertEqual(urlsplit(transport.calls[1]["url"]).hostname, PAPER_HOST)
            restarted = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
            self.assertEqual(restarted.positions, {})

    def test_observer_flag_off_does_not_add_a_crypto_order_step(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(directory)
            with fixture.worker() as worker:
                result = worker.cycle()
            self.assertIsNone(result["error_code"], result)
            self.assertNotIn("crypto_paper", result)
            self.assertEqual(result["orders_submitted"], 0)
            self.assertFalse(result["execution_enabled"])
            self.assertTrue(all(row["method"] == "GET" for row in fixture.venue.calls))

    def test_observer_hook_places_one_paper_order_when_armed(self):
        transport = Transport()
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(directory, armed=True)
            cfg = replace(fixture.config, crypto_watchlist=(PAIR,), crypto_paper_execution_enabled=True)
            fixture.config = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            queued = rising_watches(fixture.venue.now)

            class Scripted:
                def collect(self):
                    return queued.pop(0)

            with fixture.worker(crypto_collector=Scripted()) as worker:
                worker.crypto_order_transport = transport
                summaries = []
                for _ in range(4):
                    result = worker.cycle()
                    self.assertIsNone(result["error_code"], result)
                    summaries.append(result["crypto_paper"])
            self.assertEqual(sum(item["orders_submitted"] for item in summaries), 1)
            self.assertEqual(transport.calls[0]["payload"]["side"], "buy")
            self.assertEqual(urlsplit(transport.calls[0]["url"]).hostname, PAPER_HOST)
            self.assertEqual(result["orders_submitted"], 0)
            self.assertFalse(result["execution_enabled"])
            self.assertTrue(all(row["method"] == "GET" for row in fixture.venue.calls))


if __name__ == "__main__":
    unittest.main()
