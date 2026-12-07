"""OBSERVE-ONLY stock quote fallback (paper only; never an order path).

The free IEX feed often returns a zero, missing or stale latest quote for
liquid names, so the stock strategy rejects every setup with `stale_quote` or
`number_must_be_positive` and nothing is ever evaluated or logged. With
STOCK_QUOTE_FALLBACK_MODE=observe this module rebuilds a *synthetic* quote
from the IEX last trade and a spread proxy taken from recent completed 1-minute
bars (median high-low range), re-runs the unchanged strategy on a copy of the
snapshot and returns a small tagged record for logging.

Safety contract, enforced by tests:
- The result carries no order intent, price or quantity to trade. Only the
  decision flag, reasons and the proxy inputs are returned.
- The caller keeps using the real quote for risk and orders, so a fallback
  setup can never be submitted.
- Default is "off"; the only other value is "observe".
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from statistics import median

from .models import InputError, decimal_value, timestamp
from .strategy import evaluate_setup

MODE_OFF = "off"
MODE_OBSERVE = "observe"
MODES = frozenset({MODE_OFF, MODE_OBSERVE})
PROXY_SOURCE = "1m_bar_high_low_median"
PROXY_BARS = 5
MIN_PROXY = Decimal("0.01")


def fallback_mode(config):
    mode = getattr(config, "stock_quote_fallback_mode", MODE_OFF)
    return mode if mode in MODES else MODE_OFF


def quote_problem(snapshot, max_age_seconds):
    """Why the real quote is unusable ('quote_missing', 'quote_zero', 'quote_stale'), else None."""
    quote = snapshot.get("quote")
    if not isinstance(quote, dict) or not quote:
        return "quote_missing"
    try:
        bid, ask = decimal_value(quote.get("bid"), "bid"), decimal_value(quote.get("ask"), "ask")
    except (InputError, ValueError, TypeError, ArithmeticError):
        return "quote_zero"
    if bid <= 0 or ask <= 0:
        return "quote_zero"
    try:
        now = timestamp(snapshot.get("now"), "now")
        stamp = timestamp(quote.get("timestamp"), "quote.timestamp")
    except (InputError, ValueError, TypeError, ArithmeticError):
        return "quote_stale"
    if (now - stamp).total_seconds() > float(max_age_seconds):
        return "quote_stale"
    return None


def _spread_proxy(snapshot):
    bars = snapshot.get("bars")
    if not isinstance(bars, (list, tuple)):
        raise InputError("fallback_bars_missing")
    ranges = []
    for row in list(bars)[-PROXY_BARS:]:
        ranges.append(decimal_value(row.get("high"), "bar.high") - decimal_value(row.get("low"), "bar.low"))
    if not ranges or any(value < 0 for value in ranges):
        raise InputError("fallback_bars_missing")
    return max(Decimal(median(ranges)), MIN_PROXY)


def observe(config, snapshot, strategy, *, max_trade_age_seconds=None):
    """Return a tagged observation record, or None when the real quote is usable or the mode is off.

    Never raises and never returns an intent, order, price to trade or quantity."""
    if fallback_mode(config) != MODE_OBSERVE or not isinstance(snapshot, dict):
        return None
    try:
        problem = quote_problem(snapshot, strategy.max_quote_age_seconds)
    except Exception:
        problem = "quote_stale"
    if problem is None:
        return None
    record = {"mode": MODE_OBSERVE, "observe_only": True, "trigger": problem, "proxy_source": PROXY_SOURCE,
              "accepted": False, "would_accept": False, "reasons": [], "order_path": "none"}
    try:
        trade = snapshot.get("last_trade")
        if not isinstance(trade, dict):
            raise InputError("fallback_last_trade_missing")
        price = decimal_value(trade.get("price"), "last_trade.price")
        if price <= 0:
            raise InputError("fallback_last_trade_missing")
        proxy = _spread_proxy(snapshot)
        half = proxy / 2
        copy = deepcopy(snapshot)
        copy["quote"] = {"symbol": snapshot.get("symbol"), "bid": str(price - half), "ask": str(price + half),
                         "timestamp": trade.get("timestamp"),
                         "received_at": trade.get("received_at") or trade.get("timestamp"),
                         "feed": snapshot.get("feed")}
        decision = evaluate_setup(copy, strategy, max_trade_age_seconds=max_trade_age_seconds)
        record.update(reasons=list(decision.reasons), would_accept=bool(decision.accepted),
                      last_trade_price=str(price), spread_proxy=str(proxy),
                      spread_proxy_bars=min(PROXY_BARS, len(snapshot.get("bars") or ())))
    except (InputError, ValueError, TypeError, ArithmeticError, KeyError, AttributeError) as error:
        record["reasons"] = [getattr(error, "code", None) or type(error).__name__]
    # Observation only. The accepted flag stays False even for a would-accept setup.
    return record
