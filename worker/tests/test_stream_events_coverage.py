"""Offline tests for momentum/stream_events.py (fail-closed Alpaca stream frame decoder).

Tests only. No sockets, no network, no keys, no orders: decode_message is a
pure function over a JSON string/bytes, so every frame here is a literal.
Odd behavior is pinned, not fixed (see worker/COVERAGE.md "Stream event decoder").
"""
import dataclasses
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from momentum.stream_events import MarketEvent, _number, decode_message

TS = "2026-10-20T14:00:00Z"
UTC_TS = datetime(2026, 10, 20, 14, 0, 0, tzinfo=timezone.utc)


def trade(**overrides):
    item = {"T": "t", "S": "AAPL", "p": 123.45, "t": TS}
    item.update(overrides)
    return item


def quote(**overrides):
    item = {"T": "q", "S": "AAPL", "bp": 100, "ap": 100.02, "t": TS}
    item.update(overrides)
    return item


def frame(*items):
    return json.dumps(list(items))


class NumberTests(unittest.TestCase):
    def test_none_passes_through(self):
        self.assertIsNone(_number(None))

    def test_valid_numbers_become_decimals_via_str(self):
        self.assertEqual(_number(1), Decimal("1"))
        self.assertEqual(_number(0.1), Decimal("0.1"))  # str(float), not the binary expansion
        self.assertEqual(_number("1.50"), Decimal("1.50"))  # numeric strings accepted (pinned)
        self.assertEqual(_number(Decimal("2.5")), Decimal("2.5"))

    def test_refused_values(self):
        for value in (True, False, "abc", "", [1], {}, "NaN", float("nan"), float("inf"),
                      "-Infinity", 0, 0.0, "-0", -1, "-0.01"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "^invalid price$"):
                    _number(value)

    def test_refusal_has_no_chained_cause(self):
        with self.assertRaises(ValueError) as ctx:
            _number("abc")
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)


class FrameShapeTests(unittest.TestCase):
    def test_market_must_be_stocks_or_crypto(self):
        for market in ("forex", "STOCKS", "", None, "options"):
            with self.subTest(market=market):
                with self.assertRaisesRegex(ValueError, "^unsupported market$"):
                    decode_message(frame(trade()), market)

    def test_market_checked_before_parsing(self):
        with self.assertRaisesRegex(ValueError, "unsupported market"):
            decode_message("not json", "forex")

    def test_bad_json_raises_json_decode_error(self):
        # JSONDecodeError is a ValueError subclass, so callers' ValueError handling covers it.
        with self.assertRaises(json.JSONDecodeError):
            decode_message("not json", "stocks")
        with self.assertRaises(ValueError):
            decode_message(b"\xff\xfe\x00", "stocks")

    def test_bytes_frame_accepted(self):
        events = decode_message(frame(trade()).encode("utf-8"), "stocks")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].price, Decimal("123.45"))

    def test_non_list_payload_refused(self):
        for raw in ('{"T":"t"}', '"x"', "1", "null", "true"):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, "^invalid frame$"):
                    decode_message(raw, "stocks")

    def test_frame_size_limit_is_1000_items(self):
        ok = json.dumps([{"T": "success"}] * 1000)
        self.assertEqual(decode_message(ok, "stocks"), [])
        too_big = json.dumps([{"T": "success"}] * 1001)
        with self.assertRaisesRegex(ValueError, "^invalid frame$"):
            decode_message(too_big, "stocks")

    def test_empty_list_is_no_events(self):
        self.assertEqual(decode_message("[]", "crypto"), [])

    def test_non_dict_item_refused(self):
        for item in ([1], ["t"], [None], [[trade()]]):
            with self.subTest(item=item):
                with self.assertRaisesRegex(ValueError, "^invalid message$"):
                    decode_message(json.dumps(item), "stocks")

    def test_control_and_other_kinds_ignored_without_validation(self):
        items = [
            {"T": "success", "msg": "connected"},
            {"T": "subscription", "trades": ["AAPL"]},
            {"T": "error", "code": 402, "msg": "auth failed"},
            {"T": "b", "S": "AAPL", "o": 1},  # bars are skipped, not decoded
            {"T": "T", "S": "AAPL", "p": 1, "t": TS},  # kind is case-sensitive
            {"S": "", "p": "garbage"},  # no T -> skipped silently (pinned)
            {"T": None},
        ]
        self.assertEqual(decode_message(json.dumps(items), "stocks"), [])

    def test_one_bad_item_fails_whole_frame(self):
        raw = frame(trade(), quote(), trade(p=-1))
        with self.assertRaisesRegex(ValueError, "^invalid price$"):
            decode_message(raw, "stocks")

    def test_duplicate_json_keys_last_wins(self):
        # json.loads keeps the last duplicate; pinned, not refused.
        raw = '[{"T":"t","S":"AAPL","p":1,"p":2,"t":"%s"}]' % TS
        self.assertEqual(decode_message(raw, "stocks")[0].price, Decimal("2"))

    def test_json_nan_price_refused(self):
        raw = '[{"T":"t","S":"AAPL","p":NaN,"t":"%s"}]' % TS
        with self.assertRaisesRegex(ValueError, "invalid price"):
            decode_message(raw, "stocks")


class SymbolAndTimeTests(unittest.TestCase):
    def test_symbol_bounds(self):
        self.assertEqual(decode_message(frame(trade(S="A")), "stocks")[0].symbol, "A")
        self.assertEqual(decode_message(frame(trade(S="X" * 32)), "stocks")[0].symbol, "X" * 32)
        for symbol in ("", "X" * 33, None, 1, ["AAPL"]):
            with self.subTest(symbol=symbol):
                with self.assertRaisesRegex(ValueError, "^invalid symbol$"):
                    decode_message(frame(trade(S=symbol)), "stocks")
        with self.assertRaisesRegex(ValueError, "^invalid symbol$"):
            decode_message(json.dumps([{"T": "q", "bp": 1, "ap": 2, "t": TS}]), "stocks")

    def test_symbol_not_normalized(self):
        # Pinned: no upper-casing or stripping; callers must match symbols themselves.
        self.assertEqual(decode_message(frame(trade(S=" aapl ")), "stocks")[0].symbol, " aapl ")

    def test_symbol_checked_before_time(self):
        with self.assertRaisesRegex(ValueError, "invalid symbol"):
            decode_message(json.dumps([{"T": "t", "p": 1}]), "stocks")

    def test_source_time_required_string(self):
        for ts in (None, 1700000000, 1.5, ["x"]):
            with self.subTest(ts=ts):
                with self.assertRaisesRegex(ValueError, "^missing source time$"):
                    decode_message(frame(trade(t=ts)), "stocks")

    def test_unparseable_time_refused_without_cause(self):
        for ts in ("", "yesterday", "2026-13-01T00:00:00Z", "2026-10-20T25:00:00Z"):
            with self.subTest(ts=ts):
                with self.assertRaisesRegex(ValueError, "^invalid source time$") as ctx:
                    decode_message(frame(trade(t=ts)), "stocks")
                self.assertIsNone(ctx.exception.__cause__)

    def test_naive_time_refused(self):
        for ts in ("2026-10-20T14:00:00", "2026-10-20"):
            with self.subTest(ts=ts):
                with self.assertRaisesRegex(ValueError, "^timezone required$"):
                    decode_message(frame(trade(t=ts)), "stocks")

    def test_time_normalized_to_utc(self):
        cases = {
            TS: UTC_TS,
            "2026-10-20T14:00:00+00:00": UTC_TS,
            "2026-10-20T09:00:00-05:00": UTC_TS,
            "2026-10-20T23:00:00+09:00": UTC_TS,
        }
        for ts, expected in cases.items():
            with self.subTest(ts=ts):
                source = decode_message(frame(trade(t=ts)), "stocks")[0].source_at
                self.assertEqual(source, expected)
                self.assertEqual(source.utcoffset().total_seconds(), 0)
                self.assertIs(source.tzinfo, timezone.utc)

    def test_alpaca_nanosecond_timestamp_truncated_to_microseconds(self):
        # Alpaca sends RFC 3339 with nanoseconds; Python 3.11+ fromisoformat truncates to us.
        source = decode_message(frame(trade(t="2026-10-20T14:00:00.123456789Z")), "stocks")[0].source_at
        self.assertEqual(source, datetime(2026, 10, 20, 14, 0, 0, 123456, tzinfo=timezone.utc))


class TradeQuoteTests(unittest.TestCase):
    def test_trade_event_fields(self):
        event = decode_message(frame(trade(bp=1, ap=2)), "stocks")[0]
        self.assertEqual(
            event,
            MarketEvent("stocks", "AAPL", "t", UTC_TS, Decimal("123.45"), None, None),
        )  # bid/ask on a trade frame are ignored

    def test_trade_price_missing(self):
        item = trade()
        del item["p"]
        with self.assertRaisesRegex(ValueError, "^trade price missing$"):
            decode_message(frame(item), "stocks")
        with self.assertRaisesRegex(ValueError, "^trade price missing$"):
            decode_message(frame(trade(p=None)), "stocks")

    def test_trade_price_invalid(self):
        for price in (0, -5, True, "x"):
            with self.subTest(price=price):
                with self.assertRaisesRegex(ValueError, "^invalid price$"):
                    decode_message(frame(trade(p=price)), "stocks")

    def test_quote_event_fields(self):
        event = decode_message(frame(quote(p=999)), "crypto")[0]
        self.assertEqual(
            event,
            MarketEvent("crypto", "AAPL", "q", UTC_TS, None, Decimal("100"), Decimal("100.02")),
        )  # a price on a quote frame is ignored; market comes from the caller

    def test_locked_quote_accepted(self):
        event = decode_message(frame(quote(bp=50, ap=50)), "stocks")[0]
        self.assertEqual((event.bid, event.ask), (Decimal("50"), Decimal("50")))

    def test_quote_missing_or_crossed_refused(self):
        missing_bid = quote()
        del missing_bid["bp"]
        missing_ask = quote()
        del missing_ask["ap"]
        for item in (missing_bid, missing_ask, quote(bp=None), quote(ap=None),
                     quote(bp=100.03, ap=100.02)):
            with self.subTest(item=item):
                with self.assertRaisesRegex(ValueError, "^invalid quote$"):
                    decode_message(frame(item), "stocks")

    def test_quote_bad_side_is_invalid_price(self):
        for item in (quote(bp=0), quote(ap=-1), quote(bp=False)):
            with self.subTest(item=item):
                with self.assertRaisesRegex(ValueError, "^invalid price$"):
                    decode_message(frame(item), "stocks")

    def test_mixed_frame_keeps_order_and_skips_control(self):
        raw = frame(
            {"T": "success", "msg": "authenticated"},
            quote(S="BTC/USD", bp="62000", ap="62001"),
            trade(S="BTC/USD", p="62000.5"),
        )
        events = decode_message(raw, "crypto")
        self.assertEqual([(e.kind, e.symbol) for e in events], [("q", "BTC/USD"), ("t", "BTC/USD")])
        self.assertEqual(events[1].price, Decimal("62000.5"))
        self.assertTrue(all(e.market == "crypto" for e in events))

    def test_market_event_is_frozen_and_has_no_order_fields(self):
        event = decode_message(frame(trade()), "stocks")[0]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            event.price = Decimal("1")
        names = {f.name for f in dataclasses.fields(MarketEvent)}
        self.assertEqual(names, {"market", "symbol", "kind", "source_at", "price", "bid", "ask"})


if __name__ == "__main__":
    unittest.main()
