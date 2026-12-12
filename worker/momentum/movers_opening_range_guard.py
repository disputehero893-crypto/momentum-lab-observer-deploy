"""Stocks Movers Opening-Range Guard V1 (PAPER ONLY, OFF by default).

Strategist draft af8e0f6a-d036-47a6-a4d9-1aa52159b560. Enabled with
``DAY_TRADE_OPENING_RANGE_GUARD_ENABLED=true`` and only on the
``DAY_TRADE_WATCH_POLICY=market_movers`` path. It never changes which movers
are scanned, watched or given bars (scanner, ``MOVERS_MAX_EVAL`` and the
watchlist are untouched). It only changes ENTRY decisions the candle engine
already accepted, before the pending slot is taken:

* No entries until the opening range is complete: 09:30 ET + 15 minutes
  (08:45 CT). The range is the high/low of the session's IEX 1-minute bars
  that start inside it; no bars in the range = no entry.
* Stop at the opening-range low (one tick under). A stop closer than 1% of
  the entry is widened to 1%. A long entry at or below the range low is
  rejected. The engine's existing stop caps (``max_stop_pct``), chase cap,
  dollar risk sizing and the global RiskConfig caps still apply on top.
* Small-cap gapper (gap >= 10% from the prior close to the first regular
  session bar's open, and market cap under $300M OR unknown -- the movers
  path has no market-cap source, so unknown is treated as small cap): half
  size, and after 10:00 ET (09:00 CT) an entry needs a new high of day above
  the premarket high (premarket high when the scanner row carries it; the
  IEX regular-session high so far always).

Pure functions, no I/O, no API calls.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_FLOOR
from typing import Any, Sequence

from .day_trade_core import cents_down, local
from .models import plain

POLICY_ID = "movers_opening_range_guard_v1"
DRAFT_ID = "af8e0f6a-d036-47a6-a4d9-1aa52159b560"
REGULAR_OPEN_ET = time(9, 30)


@dataclass(frozen=True)
class OpeningRangeGuardParams:
    opening_range_minutes: int = 15                 # entries from 09:45 ET = 08:45 CT
    min_stop_distance_pct: Decimal = Decimal("1")
    stop_at_opening_range_low: bool = True
    small_cap_max_market_cap_usd: int = 300_000_000
    small_cap_min_gap_pct: Decimal = Decimal("10")
    small_cap_size_multiplier: Decimal = Decimal("0.5")
    small_cap_breakout_cutoff_et: str = "10:00"     # 09:00 CT
    after_cutoff_require_new_high_above_premarket_high: bool = True
    full_size_market_cap_usd_min: int = 2_000_000_000  # logged preference only (no market-cap source)

    def public(self) -> dict:
        return plain({"policy": POLICY_ID, "draft_id": DRAFT_ID, **asdict(self)})


DEFAULT_GUARD = OpeningRangeGuardParams()


@dataclass(frozen=True)
class GuardResult:
    reject: str | None
    stop: Decimal
    size_multiplier: Decimal
    info: dict


def _hm(text: str) -> time:
    h, m = text.split(":")
    return time(int(h), int(m))


def opening_range(bars: Sequence[Any], minutes: int) -> tuple[Decimal, Decimal] | None:
    """(high, low) of regular-session 1-minute bars starting inside the range."""
    if not bars:
        return None
    day = local(bars[0].start).date()
    start = datetime.combine(day, REGULAR_OPEN_ET, local(bars[0].start).tzinfo)
    end = start + timedelta(minutes=minutes)
    inside = [b for b in bars if start <= local(b.start) < end]
    if not inside:
        return None
    return max(b.high for b in inside), min(b.low for b in inside)


def gap_pct(prior_close, first_open) -> Decimal | None:
    try:
        prior, first = Decimal(str(prior_close)), Decimal(str(first_open))
    except Exception:
        return None
    if not prior.is_finite() or not first.is_finite() or prior <= 0:
        return None
    return (first - prior) / prior * Decimal(100)


def evaluate(*, now: datetime, entry: Decimal, stop: Decimal, one_minute_bars: Sequence[Any],
             current_bar: Any, row: Any = None, market_cap_usd=None, tick: Decimal = Decimal("0.01"),
             params: OpeningRangeGuardParams = DEFAULT_GUARD) -> GuardResult:
    """Guard one accepted long entry. ``one_minute_bars`` is the session's 1m series."""
    info: dict = {"policy": POLICY_ID, "pattern_stop": stop}
    local_now = local(now)
    range_end = (datetime.combine(local_now.date(), REGULAR_OPEN_ET, local_now.tzinfo)
                 + timedelta(minutes=params.opening_range_minutes))
    if local_now < range_end:
        return GuardResult("opening_range_not_complete", stop, Decimal(1), plain(info))
    rng = opening_range(one_minute_bars, params.opening_range_minutes)
    if rng is None:
        return GuardResult("opening_range_unavailable", stop, Decimal(1), plain(info))
    or_high, or_low = rng
    info.update({"opening_range_high": or_high, "opening_range_low": or_low})
    new_stop = stop
    if params.stop_at_opening_range_low:
        new_stop = cents_down(or_low - tick)
        if not new_stop < entry:
            return GuardResult("entry_at_or_below_opening_range_low", stop, Decimal(1), plain(info))
    floor_stop = cents_down(entry * (1 - params.min_stop_distance_pct / Decimal(100)))
    if new_stop > floor_stop:
        new_stop = floor_stop
        info["min_stop_distance_applied"] = True
    if not new_stop > 0:
        return GuardResult("invalid_opening_range_stop", stop, Decimal(1), plain(info))
    info["guard_stop"] = new_stop

    prior_close = getattr(row, "prior_close", None) if row is not None else None
    first_open = one_minute_bars[0].open if one_minute_bars else None
    gap = gap_pct(prior_close, first_open) if first_open is not None else None
    cap = None
    if market_cap_usd is not None:
        try:
            cap = Decimal(str(market_cap_usd))
        except Exception:
            cap = None
    info.update({"gap_pct": gap, "market_cap_usd": cap, "market_cap_known": cap is not None})
    small_cap = (gap is not None and gap >= params.small_cap_min_gap_pct
                 and (cap is None or cap < params.small_cap_max_market_cap_usd))
    info["small_cap_gapper"] = small_cap
    if cap is not None and cap >= params.full_size_market_cap_usd_min:
        info["full_size_market_cap_preferred"] = True
    multiplier = Decimal(1)
    if small_cap:
        multiplier = params.small_cap_size_multiplier
        if local_now.time() >= _hm(params.small_cap_breakout_cutoff_et) and \
                params.after_cutoff_require_new_high_above_premarket_high:
            prior = [b for b in one_minute_bars if b.start < current_bar.start]
            hod = max((b.high for b in prior), default=None)
            pmh = getattr(row, "premarket_high", None) if row is not None else None
            info.update({"prior_high_of_day": hod, "premarket_high": pmh})
            level = max(x for x in (hod, pmh) if x is not None) if (hod is not None or pmh is not None) else None
            if level is None or not current_bar.high > level or not entry > level:
                return GuardResult("small_cap_gapper_after_cutoff_needs_new_high", stop, multiplier, plain(info))
    info["size_multiplier"] = multiplier
    return GuardResult(None, new_stop, multiplier, plain(info))


def scaled_qty(qty: int, multiplier: Decimal) -> int:
    return int((Decimal(qty) * multiplier).to_integral_value(rounding=ROUND_FLOOR))
