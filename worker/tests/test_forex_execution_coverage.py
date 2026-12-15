"""Offline coverage tests for momentum/forex_execution.py (OANDA practice trader).

PAPER / PRACTICE ONLY. No OandaPracticeClient, no transport, no token, no
sockets, no orders: ForexPracticeTrader is always given an in-memory FakeClient
that records calls and returns invented practice-shaped dicts; the clock is
fixed. build_forex_watch is patched only to force the otherwise unreachable
non-positive-mid branch.

Surprising behaviors are pinned (not fixed) and listed in worker/COVERAGE.md.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from momentum import forex_execution
from momentum.forex_execution import (
    ForexPracticeTrader, LivePracticeQuote, _dec, _quantize_price,
)
from momentum.forex_risk import ForexRiskConfig
from momentum.oanda import OandaPracticeDisabled, OandaPracticeError
from momentum.paper_risk import FOREX_PRACTICE_FEED

NOW = datetime(2026, 11, 24, 18, 0, 0, tzinfo=timezone.utc)


def stamp(dt):
    return dt.isoformat().replace("+00:00", "Z")


def price_entry(instrument="EUR_USD", bid="1.08320", ask="1.08330", age_ms=100,
                tradeable=True):
    return {"instrument": instrument, "tradeable": tradeable,
            "time": stamp(NOW - timedelta(milliseconds=age_ms)),
            "bids": [{"price": bid}], "asks": [{"price": ask}]}


def account(**changes):
    acct = {"currency": "USD", "NAV": "5000", "balance": "4990",
            "marginUsed": "10", "marginAvailable": "4990",
            "unrealizedPL": "10", "pl": "-5"}
    acct.update(changes)
    return {"account": acct}


class FakeClient:
    """Records every call; never touches a network or a real broker."""

    def __init__(self, *, prices=None, summary=None, open_trades=None, closed=None,
                 ready_error=None):
        self.calls = []
        self.prices = prices if prices is not None else {"prices": [price_entry()]}
        self._summary = summary if summary is not None else account()
        self._open = open_trades if open_trades is not None else {"trades": []}
        self._closed = closed if closed is not None else {"trades": []}
        self.ready_error = ready_error
        self.submitted = []

    def _execution_ready(self):
        self.calls.append("ready")
        if self.ready_error is not None:
            raise self.ready_error

    def pricing(self, pairs):
        self.calls.append(("pricing", tuple(pairs)))
        return self.prices

    def summary(self):
        self.calls.append("summary")
        return self._summary

    def open_trades(self):
        self.calls.append("open_trades")
        return self._open

    def trades(self, *, state, count):
        self.calls.append(("trades", state, count))
        return self._closed

    def submit_order(self, intent, **kwargs):
        self.calls.append("submit_order")
        self.submitted.append((intent, kwargs))
        return {"fake": "practice-ack", "client_order_id": intent["client_order_id"]}


def trader(client=None, *, watchlist=("EUR/USD", "USD/JPY", "EUR/GBP"), risk=None, **cfg):
    config = SimpleNamespace(forex_watchlist=watchlist, **cfg)
    return ForexPracticeTrader(config, client=client or FakeClient(),
                               risk_config=risk, clock=lambda: NOW)


class DecimalHelperTests(unittest.TestCase):
    def test_missing_values(self):
        for value in (None, ""):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    _dec(value)
                self.assertEqual(str(ctx.exception), "Missing decimal value")
                self.assertEqual(_dec(value, default=Decimal("7")), Decimal("7"))

    def test_conversion_and_passthrough(self):
        d = Decimal("1.5")
        self.assertIs(_dec(d), d)
        self.assertEqual(_dec(2), Decimal("2"))
        self.assertEqual(_dec("0.1"), Decimal("0.1"))
        self.assertEqual(_dec(0.1), Decimal("0.1"))  # via str(), not binary float
        self.assertEqual(_dec(0, default=Decimal("9")), Decimal("0"))

    def test_non_finite_refused(self):
        for value in ("NaN", "Infinity", "-Infinity", Decimal("NaN"), float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    _dec(value)
                self.assertEqual(str(ctx.exception), "Non-finite decimal value")

    def test_garbage_raises_invalid_operation(self):
        # Pinned: garbage strings raise decimal.InvalidOperation (an
        # ArithmeticError, not ValueError and not OandaPracticeError).
        with self.assertRaises(InvalidOperation):
            _dec("abc")
        self.assertFalse(issubclass(InvalidOperation, ValueError))

    def test_quantize_price(self):
        self.assertEqual(_quantize_price(Decimal("150.12345"), "USD/JPY"), Decimal("150.123"))
        self.assertEqual(_quantize_price(Decimal("150.1235"), "USD/JPY"), Decimal("150.124"))
        self.assertEqual(_quantize_price(Decimal("1.083305"), "EUR/USD"), Decimal("1.08331"))
        self.assertEqual(_quantize_price(Decimal("1.083304"), "EUR/USD"), Decimal("1.08330"))


class ConstructionTests(unittest.TestCase):
    def test_defaults_from_config_overrides(self):
        t = trader(forex_risk_overrides={"max_open_positions": 2})
        self.assertEqual(t.risk_config.max_open_positions, 2)
        self.assertEqual(t.paper_limits.max_open_positions, 2)
        self.assertEqual(t.paper_limits.feed, FOREX_PRACTICE_FEED)
        self.assertEqual(t.paper_limits.max_order_notional,
                         t.risk_config.max_order_notional_usd)
        self.assertEqual(t.paper_limits.max_feed_age_ms, t.risk_config.max_feed_age_ms)

    def test_explicit_risk_config_wins_and_default_clock(self):
        risk = ForexRiskConfig(max_feed_age_ms=1500)
        t = ForexPracticeTrader(SimpleNamespace(forex_risk_overrides={"max_feed_age_ms": 9}),
                                client=FakeClient(), risk_config=risk)
        self.assertIs(t.risk_config, risk)
        self.assertEqual(t.clock().tzinfo, timezone.utc)

    def test_quote_dataclass_is_frozen(self):
        q = LivePracticeQuote("EUR/USD", "EUR_USD", Decimal(1), Decimal(1), Decimal(1),
                              Decimal(0), "s", "r", 0)
        with self.assertRaises(Exception):
            q.bid = Decimal(2)


class FetchLiveQuoteTests(unittest.TestCase):
    def test_happy_path(self):
        client = FakeClient()
        q = trader(client).fetch_live_quote("eur_usd")
        self.assertEqual(client.calls, [("pricing", ("EUR/USD",))])
        self.assertEqual((q.pair, q.instrument), ("EUR/USD", "EUR_USD"))
        self.assertEqual((q.bid, q.ask), (Decimal("1.0832"), Decimal("1.0833")))
        self.assertEqual(q.mid, Decimal("1.08325"))
        self.assertEqual(q.age_ms, 100)
        self.assertAlmostEqual(float(q.spread_bps), 0.9231, places=4)
        self.assertEqual(q.received_at, stamp(NOW))

    def test_pair_not_approved_before_any_read(self):
        client = FakeClient()
        with self.assertRaises(OandaPracticeError) as ctx:
            trader(client).fetch_live_quote("EUR/CHF")
        self.assertEqual(str(ctx.exception), "forex_pair_not_approved")
        self.assertEqual(client.calls, [])

    def test_pair_not_in_watchlist_before_any_read(self):
        client = FakeClient()
        with self.assertRaises(OandaPracticeError) as ctx:
            trader(client).fetch_live_quote("GBP/USD")
        self.assertEqual(str(ctx.exception), "forex_pair_not_in_watchlist")
        self.assertEqual(client.calls, [])

    def test_empty_watchlist_means_any_approved_pair(self):
        for watchlist in ((), None):
            with self.subTest(watchlist=watchlist):
                client = FakeClient(prices={"prices": [price_entry("GBP_USD")]})
                q = trader(client, watchlist=watchlist).fetch_live_quote("GBP/USD")
                self.assertEqual(q.pair, "GBP/USD")

    def test_missing_watchlist_attribute_means_any_approved_pair(self):
        client = FakeClient(prices={"prices": [price_entry("GBP_USD")]})
        t = ForexPracticeTrader(SimpleNamespace(), client=client, clock=lambda: NOW)
        self.assertEqual(t.fetch_live_quote("GBP/USD").pair, "GBP/USD")

    def test_unusable_rows(self):
        cases = (
            ({"prices": []}, "forex_live_quote_unusable:"),
            ({"prices": [price_entry(tradeable=False)]}, "forex_live_quote_unusable:"),
            ({"prices": [price_entry(age_ms=60_000)]}, "forex_live_quote_unusable:"),
            ("garbage", "forex_live_quote_unusable:"),
        )
        for prices, prefix in cases:
            with self.subTest(prices=prices):
                with self.assertRaises(OandaPracticeError) as ctx:
                    trader(FakeClient(prices=prices)).fetch_live_quote("EUR/USD")
                self.assertTrue(str(ctx.exception).startswith(prefix), str(ctx.exception))

    def test_unusable_row_without_error_code(self):
        row = {"pair": "EUR/USD", "status": "fresh", "bid": None, "ask": "1.1",
               "source_at": stamp(NOW), "received_at": stamp(NOW), "error_code": None}
        with patch.object(forex_execution, "build_forex_watch", return_value={"rows": [row]}):
            with self.assertRaises(OandaPracticeError) as ctx:
                trader().fetch_live_quote("EUR/USD")
        self.assertEqual(str(ctx.exception), "forex_live_quote_unusable:quote_unavailable")

    def test_fresh_by_seconds_but_stale_by_ms(self):
        # max_feed_age_ms=1500 -> watch freshness bound rounds up to 2 s, so a
        # 1800 ms quote is "fresh" in the watch but refused by the ms check.
        risk = ForexRiskConfig(max_feed_age_ms=1500)
        client = FakeClient(prices={"prices": [price_entry(age_ms=1800)]})
        with self.assertRaises(OandaPracticeError) as ctx:
            trader(client, risk=risk).fetch_live_quote("EUR/USD")
        self.assertEqual(str(ctx.exception), "forex_live_quote_unusable:quote_stale")
        ok = FakeClient(prices={"prices": [price_entry(age_ms=1500)]})
        self.assertEqual(trader(ok, risk=risk).fetch_live_quote("EUR/USD").age_ms, 1500)

    def test_future_source_time_clamped_to_zero_age(self):
        client = FakeClient(prices={"prices": [price_entry(age_ms=-500)]})
        with patch.object(forex_execution, "build_forex_watch",
                          side_effect=lambda raw, pairs, **kw: {"rows": [{
                              "pair": "EUR/USD", "status": "fresh", "bid": "1.1",
                              "ask": "1.2", "source_at": stamp(NOW + timedelta(seconds=1)),
                              "received_at": stamp(NOW), "error_code": None}]}):
            q = trader(client).fetch_live_quote("EUR/USD")
        self.assertEqual(q.age_ms, 0)

    def test_non_positive_mid_refused(self):
        # Unreachable through build_forex_watch (prices must be > 0); forced.
        row = {"pair": "EUR/USD", "status": "fresh", "bid": "-1", "ask": "1",
               "source_at": stamp(NOW), "received_at": stamp(NOW), "error_code": None}
        with patch.object(forex_execution, "build_forex_watch", return_value={"rows": [row]}):
            with self.assertRaises(OandaPracticeError) as ctx:
                trader().fetch_live_quote("EUR/USD")
        self.assertEqual(str(ctx.exception), "forex_live_quote_unusable:quote_invalid")


class AccountSnapshotTests(unittest.TestCase):
    def snap(self, **client_kwargs):
        return trader(FakeClient(**client_kwargs))._account_snapshot()

    def assert_error(self, message, **client_kwargs):
        with self.assertRaises(OandaPracticeError) as ctx:
            self.snap(**client_kwargs)
        self.assertEqual(str(ctx.exception), message)

    def test_summary_shape_refused(self):
        for summary in ("x", {"account": None}, {"account": []}, {}):
            with self.subTest(summary=summary):
                self.assert_error("forex_account_summary_invalid", summary=summary)

    def test_currency_must_be_usd(self):
        for currency in ("EUR", "", None):
            with self.subTest(currency=currency):
                self.assert_error("forex_account_currency_must_be_usd",
                                  summary=account(currency=currency))
        self.assertEqual(self.snap(summary=account(currency="usd"))["nav"], Decimal("5000"))

    def test_nav_and_balance_required_others_default(self):
        with self.assertRaises(ValueError):
            self.snap(summary=account(NAV=None))
        with self.assertRaises(ValueError):
            self.snap(summary=account(balance=""))
        snap = self.snap(summary={"account": {"currency": "USD", "NAV": "1", "balance": "1"}})
        for key in ("margin_used", "margin_available", "unrealized_pl", "realized_pl"):
            self.assertEqual(snap[key], Decimal("0"), key)

    def test_open_trades_shape_refused(self):
        for resp in ("x", {}, {"trades": {}}, {"trades": ["x"]}, {"trades": [{}, 1]}):
            with self.subTest(resp=resp):
                with self.assertRaises((OandaPracticeError, ValueError)) as ctx:
                    self.snap(open_trades=resp)
                if resp != {"trades": [{}, 1]}:
                    self.assertEqual(str(ctx.exception), "forex_open_trades_invalid")

    def test_exposure_by_pair_type(self):
        trades = [
            {"instrument": "EUR_USD", "currentUnits": "-1000", "price": "1.1"},   # quote USD
            {"instrument": "USD_JPY", "currentUnits": "500", "price": "150"},     # base USD
            {"instrument": "EUR_GBP", "currentUnits": "100", "price": "0.85",
             "marginUsed": "4"},                                                 # cross, margin
            # Pinned: cross pair without marginUsed uses units * price, which is
            # in the quote currency (GBP), not USD.
            {"instrument": "EUR_GBP", "initialUnits": "200", "price": "0.85"},
            {"instrument": "EUR_USD", "initialUnits": "10", "price": "1.2"},
        ]
        snap = self.snap(open_trades={"trades": trades})
        self.assertEqual(snap["pair_exposures_usd"], {
            "EUR/USD": Decimal("1100.0") + Decimal("12.0"),
            "USD/JPY": Decimal("500"),
            "EUR/GBP": Decimal("200") + Decimal("170.00"),
        })
        self.assertEqual(snap["total_exposure_usd"], Decimal("1982.00"))
        self.assertEqual(snap["open_trade_count"], 5)
        self.assertEqual(snap["effective_leverage"], Decimal("1982.00") / Decimal("5000"))

    def test_non_positive_nav_gives_zero_leverage(self):
        trades = {"trades": [{"instrument": "USD_JPY", "currentUnits": "1", "price": "150"}]}
        for nav in ("0", "-5"):
            with self.subTest(nav=nav):
                snap = self.snap(summary=account(NAV=nav), open_trades=trades)
                self.assertEqual(snap["effective_leverage"], Decimal("0"))

    def test_bad_trade_fields(self):
        with self.assertRaises(ValueError):  # empty instrument
            self.snap(open_trades={"trades": [{"currentUnits": "1", "price": "1"}]})
        with self.assertRaises(ValueError):  # no units at all
            self.snap(open_trades={"trades": [{"instrument": "EUR_USD", "price": "1"}]})
        with self.assertRaises(ValueError):  # no price
            self.snap(open_trades={"trades": [{"instrument": "EUR_USD", "currentUnits": "1"}]})


class PlaceOrderTests(unittest.TestCase):
    def place(self, client=None, **kwargs):
        args = dict(side="buy", units="1000", client_order_id="fx-test-1",
                    stop_loss_price="1.0780")
        args.update(kwargs)
        return trader(client).place_order_from_live_price("EUR/USD", **args)

    def assert_refused(self, message, client=None, **kwargs):
        client = client or FakeClient()
        with self.assertRaises(OandaPracticeError) as ctx:
            self.place(client, **kwargs)
        self.assertEqual(str(ctx.exception), message)
        self.assertNotIn("submit_order", client.calls)
        return client

    def test_execution_gate_first(self):
        client = FakeClient(ready_error=OandaPracticeDisabled("orders off"))
        with self.assertRaises(OandaPracticeDisabled):
            self.place(client, side="sideways")
        self.assertEqual(client.calls, ["ready"])

    def test_side_refused_before_reads(self):
        for side in ("hold", "", None, "long"):
            with self.subTest(side=side):
                client = self.assert_refused("Order side must be 'buy' or 'sell'", side=side)
                self.assertEqual(client.calls, ["ready"])

    def test_units_must_be_positive(self):
        for units in ("0", 0, "-5", Decimal("-0.1")):
            with self.subTest(units=units):
                client = self.assert_refused("Order units must be positive", units=units)
                self.assertEqual(client.calls, ["ready"])

    def test_stop_loss_required_after_pricing_read(self):
        client = self.assert_refused("forex_leverage_rejected:stop_loss_required",
                                     stop_loss_price=None)
        # Pinned: the pricing GET happens before the stop-loss refusal.
        self.assertEqual(client.calls, ["ready", ("pricing", ("EUR/USD",))])

    def test_slippage_bounds_after_account_reads(self):
        for slip in (Decimal("0"), Decimal("-1"), Decimal("50.01"), "60"):
            with self.subTest(slip=slip):
                client = self.assert_refused("max_slippage_bps must be in (0, 50]",
                                             max_slippage_bps=slip)
                self.assertEqual(client.calls[-2:], ["summary", "open_trades"])

    def test_slippage_none_defaults_to_ten(self):
        client = FakeClient()
        self.place(client, max_slippage_bps=None)
        intent, _ = client.submitted[0]
        self.assertEqual(intent["price_bound"], format(
            _quantize_price(Decimal("1.0833") * Decimal("1.001"), "EUR/USD"), "f"))

    def test_buy_market_intent_and_result(self):
        client = FakeClient()
        out = self.place(client, side=" BUY ", max_slippage_bps=Decimal("50"),
                         take_profit_price="1.0900", realized_daily_pnl_usd=None,
                         seen_order_ids=frozenset({"old"}), kill_switch=False)
        intent, kwargs = client.submitted[0]
        self.assertEqual(intent, {
            "instrument": "EUR_USD", "units": "1000", "type": "MARKET",
            "price": "1.0833", "stop_loss_price": "1.0780",
            "client_order_id": "fx-test-1", "price_bound": "1.08872",
            "take_profit_price": "1.0900", "base_to_usd_rate": None,
            "quote_to_usd_rate": None, "pair_margin_rate": None,
        })
        self.assertEqual(kwargs["forex_state"].realized_daily_pnl_usd, Decimal("0"))
        self.assertEqual(kwargs["risk_state"].seen_order_ids, frozenset({"old"}))
        self.assertEqual(kwargs["forex_state"].feed_age_ms, 100)
        self.assertEqual(kwargs["forex_state"].pair_exposures_usd, {})
        self.assertIsInstance(kwargs["forex_config"], ForexRiskConfig)
        self.assertEqual(kwargs["limits"].feed, FOREX_PRACTICE_FEED)
        self.assertEqual(out["side"], "buy")
        self.assertEqual(out["units"], "1000")
        self.assertEqual(out["quoted_entry_price"], "1.0833")
        self.assertEqual(out["notional_usd"], "1083.3000")
        self.assertEqual(out["max_stop_risk_usd"], "5.3000")
        self.assertEqual(out["broker_response"]["fake"], "practice-ack")
        self.assertEqual(out["host"], "api-fxpractice.oanda.com")
        self.assertNotIn("token", repr(out).lower())

    def test_sell_with_stop_distance_and_limit_type(self):
        client = FakeClient()
        out = self.place(client, side="sell", units=Decimal("250"), stop_loss_price=None,
                         stop_loss_distance="0.000123", order_type="LIMIT")
        intent, _ = client.submitted[0]
        self.assertEqual(intent["units"], "-250")
        self.assertEqual(intent["price"], "1.0832")
        # 1.0832 + 0.000123 = 1.083323 -> quantized to 5 dp
        self.assertEqual(intent["stop_loss_price"], "1.08332")
        self.assertIsNone(intent["price_bound"])
        self.assertIsNone(intent["take_profit_price"])
        self.assertEqual(out["units"], "-250")

    def test_buy_stop_distance_and_sell_bound(self):
        client = FakeClient()
        self.place(client, stop_loss_price=None, stop_loss_distance="0.005")
        self.assertEqual(client.submitted[0][0]["stop_loss_price"], "1.07830")
        client = FakeClient()
        self.place(client, side="sell", stop_loss_price="1.09")
        self.assertEqual(client.submitted[0][0]["price_bound"], "1.08212")

    def test_stop_price_wins_over_distance(self):
        client = FakeClient()
        self.place(client, stop_loss_price="1.0700", stop_loss_distance="0.0001")
        self.assertEqual(client.submitted[0][0]["stop_loss_price"], "1.0700")

    def test_client_refusal_propagates(self):
        class Refusing(FakeClient):
            def submit_order(self, intent, **kwargs):
                raise OandaPracticeError("forex_leverage_rejected:kill_switch")

        with self.assertRaises(OandaPracticeError):
            self.place(Refusing(), kill_switch=True)

    def test_lower_case_market_type_gets_bound(self):
        client = FakeClient()
        self.place(client, order_type="market")
        intent, _ = client.submitted[0]
        self.assertEqual(intent["type"], "market")  # Pinned: passed through un-normalized.
        self.assertIsNotNone(intent["price_bound"])


class PerformanceReportTests(unittest.TestCase):
    def test_summary_and_counts(self):
        closed = {"trades": [
            {"realizedPL": "12.5"}, {"realizedPL": "-2"}, {"realizedPL": "0"},
            {}, "junk", 7,
        ]}
        client = FakeClient(closed=closed, open_trades={"trades": [
            {"instrument": "USD_JPY", "currentUnits": "100", "price": "150"}]})
        report = trader(client).performance_report(closed_count=7)
        self.assertIn(("trades", "CLOSED", 7), client.calls)
        self.assertEqual(report["recent_closed_realized_pl"], "10.5")
        self.assertEqual((report["closed_wins"], report["closed_losses"]), (1, 1))
        # Pinned: non-dict entries are skipped but still counted as sampled.
        self.assertEqual(report["closed_trades_sampled"], 6)
        self.assertEqual(report["open_trade_count"], 1)
        self.assertEqual(report["total_open_exposure_usd"], "100")
        self.assertEqual(report["effective_leverage"], "0.02")
        self.assertEqual(report["account_realized_pl"], "-5")
        self.assertEqual(report["environment"], "practice")
        self.assertNotIn("submit_order", client.calls)

    def test_bad_closed_shapes_become_empty(self):
        for closed in ("x", {"trades": "nope"}, {}):
            with self.subTest(closed=closed):
                report = trader(FakeClient(closed=closed)).performance_report()
                self.assertEqual(report["closed_trades_sampled"], 0)
                self.assertEqual(report["recent_closed_realized_pl"], "0")

    def test_default_closed_count(self):
        client = FakeClient()
        trader(client).performance_report()
        self.assertIn(("trades", "CLOSED", 50), client.calls)


if __name__ == "__main__":
    unittest.main()
