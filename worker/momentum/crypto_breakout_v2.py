"""Crypto Confirmed Breakout V2 (strategy draft dcdd64e3, paper only).

Pure decision helpers plus a read-only 5-minute bar source. No orders here:
the CryptoPaperLoop turns an accepted signal into a passive limit buy at the
best bid through the paper-only CryptoPaperClient.

Entry (completed 5-minute bars only):
* close > highest high of the prior 12 bars by at least 0.10%
* breakout bar volume >= 1.5x the average of the prior 20 bars
* EMA20 > EMA50 on closes
* 0.6% <= ATR14 / price <= 2.0%
* close in the top 25% of the bar's range
* spread <= 0.12% of mid, fresh quote
* weekdays inside the configured Central-time windows
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

RULE_NAME = "crypto_confirmed_breakout_v2"
STRATEGY_ID = "confirmed_breakout_v2"
CT = ZoneInfo("America/Chicago")
BAR_SECONDS = 300
BARS_URL = "https://data.alpaca.markets/v1beta3/crypto/us/bars"


@dataclass(frozen=True)
class BreakoutParams:
    prior_high_lookback_bars: int = 12
    close_above_prior_high_pct: Decimal = Decimal("0.1")
    volume_avg_bars: int = 20
    breakout_volume_multiple: Decimal = Decimal("1.5")
    ema_fast: int = 20
    ema_slow: int = 50
    atr_period: int = 14
    atr_min_pct: Decimal = Decimal("0.6")
    atr_max_pct: Decimal = Decimal("2.0")
    close_position_in_range_min: Decimal = Decimal("0.75")
    max_spread_pct: Decimal = Decimal("0.12")
    # Passive entry: limit at best bid, cancel after 20 s, one reprice to the new bid, then skip.
    entry_cancel_after_seconds: int = 20
    entry_reprices: int = 1

    def review(self):
        return {key: (format(value, "f") if isinstance(value, Decimal) else value)
                for key, value in asdict(self).items()}

    @property
    def bars_needed(self):
        return max(self.ema_slow, self.volume_avg_bars + 1, self.prior_high_lookback_bars + 1,
                   self.atr_period + 1) + 5


PARAMS = BreakoutParams()


def parse_windows(text):
    """'09:15-11:30,14:00-17:00' -> ((time, time), ...). Blank -> ()."""
    text = (text or "").strip()
    if not text:
        return ()
    windows = []
    for part in text.split(","):
        start, sep, end = part.strip().partition("-")
        if not sep:
            raise ValueError("window must be HH:MM-HH:MM")
        begin, finish = time.fromisoformat(start.strip()), time.fromisoformat(end.strip())
        if not begin < finish:
            raise ValueError("window start must be before end")
        windows.append((begin, finish))
    return tuple(windows)


def in_entry_window(now, windows):
    """True when `now` is Mon-Fri inside one Central-time window (no windows = always)."""
    if not windows:
        return True
    local = now.astimezone(CT)
    if local.weekday() >= 5:
        return False
    moment = local.time()
    return any(begin <= moment < end for begin, end in windows)


def _d(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("nonfinite")
    return number


def normalize_bars(raw):
    """Alpaca bar dicts -> ascending [{t, o, h, l, c, v}] with Decimal prices."""
    bars = []
    for row in raw or ():
        t = datetime.fromisoformat(str(row["t"]).replace("Z", "+00:00"))
        if t.tzinfo is None:
            raise ValueError("naive bar time")
        bar = {"t": t.astimezone(timezone.utc), "o": _d(row["o"]), "h": _d(row["h"]),
               "l": _d(row["l"]), "c": _d(row["c"]), "v": _d(row["v"])}
        if min(bar["o"], bar["h"], bar["l"], bar["c"]) <= 0 or bar["v"] < 0 or bar["l"] > bar["h"]:
            raise ValueError("invalid bar")
        bars.append(bar)
    bars.sort(key=lambda bar: bar["t"])
    return bars


def completed(bars, now):
    """Only bars whose 5-minute interval has fully ended."""
    return [bar for bar in bars if bar["t"] + timedelta(seconds=BAR_SECONDS) <= now]


def ema(values, period):
    if len(values) < period:
        return None
    k = Decimal(2) / Decimal(period + 1)
    value = sum(values[:period], Decimal(0)) / period
    for price in values[period:]:
        value = price * k + value * (1 - k)
    return value


def atr(bars, period):
    if len(bars) < period + 1:
        return None
    trs = []
    for prev, bar in zip(bars[-period - 1:-1], bars[-period:]):
        trs.append(max(bar["h"] - bar["l"], abs(bar["h"] - prev["c"]), abs(bar["l"] - prev["c"])))
    return sum(trs, Decimal(0)) / period


def breakout_signal(bars, params=PARAMS):
    """Evaluate the newest completed bar. Returns {"ok", "reason", "bar_t", metrics...}."""
    if len(bars) < params.bars_needed - 5:
        return {"ok": False, "reason": "crypto_breakout_bars_insufficient", "bars": len(bars)}
    last = bars[-1]
    prior = bars[-1 - params.prior_high_lookback_bars:-1]
    prior_high = max(bar["h"] for bar in prior)
    vols = [bar["v"] for bar in bars[-1 - params.volume_avg_bars:-1]]
    avg_vol = sum(vols, Decimal(0)) / len(vols)
    closes = [bar["c"] for bar in bars]
    fast, slow = ema(closes, params.ema_fast), ema(closes, params.ema_slow)
    atr_value = atr(bars, params.atr_period)
    rng = last["h"] - last["l"]
    metrics = {
        "bar_t": last["t"].isoformat(), "close": format(last["c"], "f"), "prior_high": format(prior_high, "f"),
        "volume": format(last["v"], "f"), "avg_volume": format(avg_vol, "f"),
        "ema_fast": format(fast, "f") if fast is not None else None,
        "ema_slow": format(slow, "f") if slow is not None else None,
        "atr_pct": format((atr_value / last["c"] * 100).quantize(Decimal("0.0001")), "f") if atr_value else None,
        "close_position": format((last["c"] - last["l"]) / rng, "f") if rng > 0 else None,
    }
    threshold = prior_high * (1 + params.close_above_prior_high_pct / 100)
    checks = (
        (last["c"] > threshold, "crypto_breakout_no_close_above_prior_high"),
        (avg_vol > 0 and last["v"] >= params.breakout_volume_multiple * avg_vol, "crypto_breakout_volume_low"),
        (fast is not None and slow is not None and fast > slow, "crypto_breakout_trend_down"),
        (atr_value is not None and params.atr_min_pct <= atr_value / last["c"] * 100 <= params.atr_max_pct,
         "crypto_breakout_atr_out_of_range"),
        (rng > 0 and (last["c"] - last["l"]) / rng >= params.close_position_in_range_min,
         "crypto_breakout_weak_close"),
    )
    for passed, reason in checks:
        if not passed:
            return {"ok": False, "reason": reason, **metrics}
    return {"ok": True, "reason": "confirmed_breakout", **metrics}


def spread_pct(bid, ask):
    mid = (bid + ask) / 2
    return (ask - bid) / mid * 100 if mid > 0 else None


class CryptoBarSource:
    """Read-only 5-minute crypto bars from the free Alpaca US crypto feed.

    One request per pair per completed 5-minute bar; failures return None so
    the caller holds (no entry). Credentials only ever go in headers."""

    def __init__(self, config, *, transport=None, clock=None, params=PARAMS):
        self.config = config
        self.params = params
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._transport = transport or self._http
        self._opener = build_opener()
        self._cache = {}

    def _http(self, method, url, headers, payload):
        request = Request(url, headers=headers, method=method)
        with self._opener.open(request, timeout=10) as response:
            body = response.read(2_000_001)
            if len(body) > 2_000_000:
                raise ValueError("bars_response_too_large")
            return json.loads(body)

    def bars(self, pair, now=None):
        now = now or self.clock()
        bucket = int(now.timestamp()) // BAR_SECONDS
        cached = self._cache.get(pair)
        expected = datetime.fromtimestamp((bucket - 1) * BAR_SECONDS, timezone.utc)
        if cached is not None and cached[0] == bucket and (
                (cached[1] and cached[1][-1]["t"] >= expected) or (now - cached[2]).total_seconds() < 15):
            # Re-read at most every 15 s until the just-closed bar is published.
            return cached[1]
        if (getattr(self.config, "mode", None) != "paper" or not getattr(self.config, "api_key", "")
                or not getattr(self.config, "api_secret", "")):
            return None
        start = now - timedelta(seconds=BAR_SECONDS * (self.params.bars_needed + 30))
        url = BARS_URL + "?" + urlencode({"symbols": pair, "timeframe": "5Min",
                                          "start": start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                                          "limit": 1000, "sort": "asc"})
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "data.alpaca.markets" or parts.path != "/v1beta3/crypto/us/bars":
            return None
        headers = {"APCA-API-KEY-ID": self.config.api_key, "APCA-API-SECRET-KEY": self.config.api_secret,
                   "Accept": "application/json"}
        try:
            data = self._transport("GET", url, headers, None)
            rows = (data or {}).get("bars", {}).get(pair) or []
            bars = completed(normalize_bars(rows), now)
        except (HTTPError, URLError, OSError, ValueError, TypeError, KeyError, ArithmeticError, AttributeError):
            return None
        self._cache[pair] = (bucket, bars, now)
        return bars
