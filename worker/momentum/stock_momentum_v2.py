"""Stocks Liquid Momentum V2 (strategy draft e02f53de): PAPER ONLY.

A parallel stock sleeve that runs inside the large-cap watchlist session
(``PaperSession``) when ``STRATEGY_CONFIG_JSON`` selects the
``liquid_momentum_iex_v2`` preset. The market_movers day-trade session keeps
its own scanner, symbols and rules; see ``day_trade_session.DayTradeScope``
for how symbols both sessions may trade are owned.

Signal (completed 5-minute bars built from IEX 1-minute bars, regular session):
* close above today's session VWAP; EMA20 > EMA50;
* close > prior 6-bar high x (1 + 0.05%);
* bar volume >= 1.5 x the prior 20-bar average;
* time-of-day RVOL >= 1.5 (cumulative volume vs. the 30-session same-clock mean);
* spread <= 0.08% of mid; quote age <= 2 s;
* bar range <= 1.5 x ATR14; close in the top 25% of the bar's range;
* long only; no leveraged or inverse ETFs.
Entry: marketable limit IOC at most 0.05% above the ask.
Exits: 0.8% stop, 2% target, trailing stop (arms at +1.3%, trails 0.7% under the
highest bid seen), 90-minute max hold, flat by 15:45 ET.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from hashlib import sha256
from typing import Any, Iterable, Mapping

from .models import NY, Decision, InputError, plain, positive_decimal, session_date, timestamp

RULE = "liquid_momentum_breakout_v2"
BAR_MINUTES = 5
EMA_FAST, EMA_SLOW, ATR_PERIOD = 20, 50, 14
REGULAR_OPEN, REGULAR_CLOSE = time(9, 30), time(16, 0)
MAX_5M_BARS = 120
CENT = Decimal("0.01")
# Never traded by this sleeve even if someone adds them to WATCHLIST.
LEVERAGED_OR_INVERSE = frozenset({
    "TQQQ", "SQQQ", "QLD", "QID", "PSQ", "SPXL", "SPXS", "SPXU", "UPRO", "SSO", "SDS", "SH", "SPDN",
    "SOXL", "SOXS", "TNA", "TZA", "UVXY", "SVXY", "VXX", "UVIX", "SVIX", "LABU", "LABD", "FAS", "FAZ",
    "NVDL", "NVDD", "NVDU", "NVDQ", "TSLL", "TSLQ", "TSLS", "TSLZ", "AAPU", "AAPD", "MSFU", "MSFD",
    "TECL", "TECS", "FNGU", "FNGD", "BITX", "SDOW", "UDOW", "DDM", "DXD", "TMF", "TMV", "YINN", "YANG",
})


def _d(value) -> Decimal:
    return Decimal(str(value))


def cents_down(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_FLOOR)


def cents_up(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_CEILING)


# ---- bar building (used by data.SnapshotBuilder) ------------------------------------
def five_minute_bars(minute_bars: Iterable[Mapping[str, Any]], completed_until: datetime,
                     limit: int = MAX_5M_BARS) -> list[dict]:
    """Regular-session 5-minute bars from Alpaca 1-minute rows ({t,o,h,l,c,v}).

    Only buckets that have fully closed by ``completed_until`` are returned,
    oldest first, at most ``limit``. Buckets never span sessions.
    """
    buckets: dict[datetime, dict] = {}
    for row in minute_bars:
        start = timestamp(row["t"], "bar.t")
        local = start.astimezone(NY)
        if not REGULAR_OPEN <= local.time() < REGULAR_CLOSE:
            continue
        floor = local.replace(minute=local.minute - local.minute % BAR_MINUTES, second=0, microsecond=0)
        if floor + timedelta(minutes=BAR_MINUTES) > completed_until:
            continue
        o, h, l, c, v = _d(row["o"]), _d(row["h"]), _d(row["l"]), _d(row["c"]), _d(row["v"])
        bucket = buckets.get(floor)
        if bucket is None:
            buckets[floor] = {"_first": start, "_last": start, "open": o, "high": h, "low": l, "close": c,
                              "volume": v}
            continue
        if start < bucket["_first"]:
            bucket["_first"], bucket["open"] = start, o
        if start >= bucket["_last"]:
            bucket["_last"], bucket["close"] = start, c
        bucket["high"] = max(bucket["high"], h)
        bucket["low"] = min(bucket["low"], l)
        bucket["volume"] += v
    rows = []
    for floor in sorted(buckets)[-int(limit):]:
        b = buckets[floor]
        rows.append({"start": floor.isoformat(), "open": str(b["open"]), "high": str(b["high"]),
                     "low": str(b["low"]), "close": str(b["close"]), "volume": str(b["volume"])})
    return rows


def session_vwap(minute_bars: Iterable[Mapping[str, Any]], day, completed_until: datetime) -> str | None:
    """Today's regular-session VWAP from completed 1-minute bars (typical price x volume)."""
    pv, volume = Decimal(0), Decimal(0)
    for row in minute_bars:
        start = timestamp(row["t"], "bar.t")
        local = start.astimezone(NY)
        if local.date() != day or not REGULAR_OPEN <= local.time() < REGULAR_CLOSE:
            continue
        if start + timedelta(minutes=1) > completed_until:
            continue
        v = _d(row["v"])
        pv += (_d(row["h"]) + _d(row["l"]) + _d(row["c"])) / 3 * v
        volume += v
    return str(pv / volume) if volume > 0 else None


# ---- indicators -------------------------------------------------------------------
def ema(values: list[Decimal], period: int) -> Decimal | None:
    if len(values) < period:
        return None
    k = Decimal(2) / Decimal(period + 1)
    value = sum(values[:period]) / period
    for x in values[period:]:
        value = x * k + value * (1 - k)
    return value


def atr(bars: list[dict], period: int = ATR_PERIOD) -> Decimal | None:
    """Simple mean true range over the last ``period`` bars (needs period + 1 bars)."""
    if len(bars) < period + 1:
        return None
    trs = []
    for prev, bar in zip(bars[-period - 1:-1], bars[-period:]):
        trs.append(max(bar["high"] - bar["low"], abs(bar["high"] - prev["close"]), abs(bar["low"] - prev["close"])))
    return sum(trs) / period


def _parse_bars(rows) -> list[dict]:
    if not isinstance(rows, (list, tuple)):
        raise InputError("invalid_5m_bars")
    out = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise InputError("invalid_5m_bars")
        bar = {"start": timestamp(row.get("start"), "bars_5m.start"),
               "open": positive_decimal(row.get("open"), "bars_5m.open"),
               "high": positive_decimal(row.get("high"), "bars_5m.high"),
               "low": positive_decimal(row.get("low"), "bars_5m.low"),
               "close": positive_decimal(row.get("close"), "bars_5m.close"),
               "volume": Decimal(str(row.get("volume")))}
        if bar["volume"] < 0 or not bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]:
            raise InputError("invalid_5m_bars")
        if out and bar["start"] <= out[-1]["start"]:
            raise InputError("invalid_5m_bars")
        out.append(bar)
    return out


# ---- entry ----------------------------------------------------------------------
def evaluate_momentum_setup(snapshot: Mapping[str, Any], cfg, now, symbol, feed, quote, *, rvol_fn) -> Decision:
    """The draft's long-only breakout on the last completed 5-minute bar."""
    local = now.astimezone(NY)
    if symbol in LEVERAGED_OR_INVERSE:
        return Decision.reject("leveraged_or_inverse_etf_excluded")
    if not time.fromisoformat(cfg.trade_start_et) <= local.time() < time.fromisoformat(cfg.entry_end):
        return Decision.reject("outside_entry_window")
    if snapshot.get("mode", "paper") != "paper":
        return Decision.reject("live_mode_forbidden")
    session = snapshot.get("session", {})
    if not isinstance(session, Mapping) or session.get("is_trading_day") is not True:
        return Decision.reject("session_eligibility_unconfirmed")
    if session_date(session.get("date")) != local.date() or local.weekday() >= 5:
        return Decision.reject("session_ineligible")
    mid = (quote.bid + quote.ask) / 2
    spread_bps = (quote.ask - quote.bid) / mid * 10000
    metrics: dict[str, Any] = {"spread_bps_of_mid": spread_bps}
    if spread_bps > cfg.max_spread_bps:
        return Decision.reject("spread_too_wide", metrics=metrics)
    if not cfg.min_price <= quote.ask <= cfg.max_price:
        return Decision.reject("price_outside_profile", metrics=metrics)
    rvol = rvol_fn()
    metrics["rvol"] = rvol
    if rvol < cfg.min_rvol:
        return Decision.reject("rvol_below_threshold", metrics=metrics)
    bars = _parse_bars(snapshot.get("bars_5m", []))
    needed = max(EMA_SLOW, cfg.volume_lookback_bars + 1, ATR_PERIOD + 2, cfg.breakout_lookback_bars + 1)
    if len(bars) < needed:
        return Decision.reject("insufficient_5m_history", metrics={**metrics, "bars": len(bars), "needed": needed})
    signal = bars[-1]
    end = signal["start"] + timedelta(minutes=BAR_MINUTES)
    if signal["start"].astimezone(NY).date() != local.date():
        return Decision.reject("no_completed_5m_bar_today", metrics=metrics)
    if not end <= now < end + timedelta(minutes=BAR_MINUTES):
        return Decision.reject("stale_completed_bars", metrics=metrics)
    vwap_raw = snapshot.get("session_vwap")
    if vwap_raw is None:
        return Decision.reject("session_vwap_unavailable", metrics=metrics)
    vwap = positive_decimal(vwap_raw, "session_vwap")
    closes = [b["close"] for b in bars]
    fast, slow = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    prior = bars[-cfg.breakout_lookback_bars - 1:-1]
    prior_high = max(b["high"] for b in prior)
    trigger = prior_high * (1 + cfg.breakout_pct)
    vol_avg = sum(b["volume"] for b in bars[-cfg.volume_lookback_bars - 1:-1]) / cfg.volume_lookback_bars
    atr14 = atr(bars[:-1], ATR_PERIOD)
    rng = signal["high"] - signal["low"]
    close_pos = (signal["close"] - signal["low"]) / rng if rng > 0 else Decimal(0)
    metrics.update({"close": signal["close"], "vwap": vwap, "ema20": fast, "ema50": slow, "prior_high": prior_high,
                    "trigger": trigger, "bar_volume": signal["volume"], "volume_avg": vol_avg, "atr14": atr14,
                    "bar_range": rng, "close_position": close_pos, "signal_bar": signal["start"]})
    if signal["close"] <= vwap:
        return Decision.reject("below_session_vwap", metrics=metrics)
    if fast is None or slow is None or fast <= slow:
        return Decision.reject("ema20_not_above_ema50", metrics=metrics)
    if signal["close"] <= trigger:
        return Decision.reject("no_breakout_close", metrics=metrics)
    if vol_avg <= 0 or signal["volume"] < cfg.volume_multiple * vol_avg:
        return Decision.reject("breakout_volume_too_low", metrics=metrics)
    if atr14 is None or atr14 <= 0 or rng > cfg.max_bar_atr_multiple * atr14:
        return Decision.reject("breakout_bar_too_large", metrics=metrics)
    if close_pos < cfg.min_close_position:
        return Decision.reject("weak_close_in_range", metrics=metrics)
    entry = cents_down(quote.ask * (1 + cfg.entry_chase_pct))
    if entry < quote.ask:
        entry = quote.ask
    stop = cents_down(entry * (1 - cfg.stop_pct))
    target = cents_up(entry * (1 + cfg.target_pct))
    if not 0 < stop < entry < target:
        return Decision.reject("invalid_stop_distance", metrics=metrics)
    identity = f"{cfg.profile}|{cfg.config_id}|{symbol}|{feed}|{signal['start'].isoformat()}"
    intent = plain({"symbol": symbol, "side": "buy", "mode": "paper", "profile": cfg.profile,
                    "config_id": cfg.config_id, "entry_limit": entry, "limit_price": entry,
                    "stop_price": stop, "target_price": target, "time_in_force": "ioc",
                    "setup_id": sha256(identity.encode()).hexdigest()[:24], "observed_at": now, "feed": feed,
                    "liquidity_volume": int(signal["volume"]), "reason": RULE})
    return Decision(True, (RULE,), intent, plain(metrics))


# ---- exits ----------------------------------------------------------------------
def momentum_exit_reason(position: Mapping[str, Any], cfg, now, quote, entry, stop, target, opened) -> str | None:
    """Stop, trailing stop, target, end of day, then max hold (first match wins)."""
    if quote.bid <= stop:
        return "stop_reached"
    high = position.get("trail_high")
    high = max(_d(high), quote.bid) if high not in (None, "") else quote.bid
    if high >= entry * (1 + cfg.trail_activate_pct) and quote.bid <= high * (1 - cfg.trail_pct):
        return "trailing_stop"
    if quote.bid >= target:
        return "target_reached"
    local = now.astimezone(NY)
    if local.date() > opened.astimezone(NY).date() or local.time() >= time.fromisoformat(cfg.trade_end_et):
        return "session_end"
    if now - opened >= timedelta(seconds=cfg.max_hold_seconds):
        return "maximum_holding_time"
    return None


def entry_limit_reason(cfg, symbol: str, day: str, requests: Iterable[Mapping[str, Any]]) -> str | None:
    """Daily entry caps from this session's durable buy requests (restart-safe)."""
    today = [r for r in requests if (r.get("intent") or {}).get("side") == "buy"
             and _ny_day((r.get("intent") or {}).get("observed_at")) == day]
    if len(today) >= cfg.max_entries_per_day:
        return "max_entries_per_day_reached"
    if sum(1 for r in today if r["intent"].get("symbol") == symbol) >= cfg.max_entries_per_symbol_per_day:
        return "max_entries_per_symbol_per_day_reached"
    return None


def _ny_day(value) -> str | None:
    try:
        return timestamp(value, "observed_at").astimezone(NY).date().isoformat()
    except Exception:
        return None
