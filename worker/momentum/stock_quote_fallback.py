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


# ---- market-movers / day-trade path -------------------------------------------------
# The day-trade session (DAY_TRADE_WATCH_POLICY=market_movers or small_cap_gates)
# decides on completed 1-minute bars; the IEX quote is only read for an accepted
# entry, where a missing quote aborts the entry (no_quote_for_entry) and a stale one
# fails the paper screen (stale_or_invalid_feed). This observer re-runs that same
# quote-freshness gate on a synthetic quote. It reuses the snapshot response the
# session already fetched (latestTrade) and the bars the engine already holds, so it
# makes no extra API calls. Bounded to MOVERS_MAX_OBSERVATIONS per cycle.
MOVERS_PATH = "day_trade"
MOVERS_MAX_OBSERVATIONS = 5


def _bar_value(row, key):
    value = row.get(key) if isinstance(row, dict) else getattr(row, key, None)
    return decimal_value(value, "bar." + key)


def _movers_spread_proxy(bars):
    rows = list(bars or ())[-PROXY_BARS:]
    ranges = [_bar_value(row, "high") - _bar_value(row, "low") for row in rows]
    if not ranges or any(value < 0 for value in ranges):
        raise InputError("fallback_bars_missing")
    return max(Decimal(median(ranges)), MIN_PROXY), len(ranges)


def observe_movers_entry(config, *, symbol, quote, raw_snapshot, bars, now, max_quote_age_seconds,
                         entry_limit=None, watch_policy=None):
    """Observation record for one accepted day-trade entry whose real IEX quote is unusable.

    Returns None when the mode is off or the real quote is usable. Never raises and
    never returns an order, intent, price to trade or quantity. The session keeps
    using the real quote (or lack of one) for the screen and for submission."""
    try:
        if fallback_mode(config) != MODE_OBSERVE:
            return None
        if quote is None:
            problem = "quote_missing"
        else:
            try:
                problem = quote_problem({"quote": quote, "now": now.isoformat()}, max_quote_age_seconds)
            except Exception:
                problem = "quote_stale"
        if problem is None:
            return None
        record = {"mode": MODE_OBSERVE, "observe_only": True, "trigger": problem, "proxy_source": PROXY_SOURCE,
                  "accepted": False, "would_accept": False, "reasons": [], "order_path": "none",
                  "path": MOVERS_PATH, "symbol": str(symbol), "watch_policy": watch_policy,
                  "strategy_accepted": True, "risk_caps_evaluated": False}
        try:
            trade = (raw_snapshot or {}).get("latestTrade") if isinstance(raw_snapshot, dict) else None
            if not isinstance(trade, dict):
                raise InputError("fallback_last_trade_missing")
            try:
                price = decimal_value(trade.get("p"), "last_trade.price")
            except (InputError, ValueError, TypeError, ArithmeticError):
                raise InputError("fallback_last_trade_missing")
            if price <= 0:
                raise InputError("fallback_last_trade_missing")
            proxy, used = _movers_spread_proxy(bars)
            half = proxy / 2
            bid, ask = price - half, price + half
            record.update(last_trade_price=str(price), spread_proxy=str(proxy), spread_proxy_bars=used,
                          synthetic_bid=str(bid), synthetic_ask=str(ask),
                          spread_proxy_bps=str((proxy / price * 10000).quantize(Decimal("0.01"))))
            reasons = []
            if bid <= 0:
                reasons.append("number_must_be_positive")
            try:
                age = (now - timestamp(trade.get("t"), "last_trade.timestamp")).total_seconds()
            except (InputError, ValueError, TypeError, ArithmeticError):
                age = None
            record["last_trade_age_seconds"] = None if age is None else round(age, 3)
            # Same freshness rule the paper screen applies to the real quote.
            if age is None or age < 0 or age > float(max_quote_age_seconds):
                reasons.append("stale_or_invalid_feed")
            if entry_limit is not None:
                try:
                    record["synthetic_ask_above_entry_limit"] = bool(ask > decimal_value(entry_limit, "entry_limit"))
                except (InputError, ValueError, TypeError, ArithmeticError):
                    pass
            record.update(reasons=reasons, would_accept=not reasons)
        except (InputError, ValueError, TypeError, ArithmeticError, KeyError, AttributeError) as error:
            record["reasons"] = [getattr(error, "code", None) or str(error) or type(error).__name__]
        # Observation only. The accepted flag stays False even for a would-accept setup.
        record["accepted"] = False
        return record
    except Exception:
        return None
