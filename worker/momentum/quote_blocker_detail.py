"""Per-symbol detail for the legacy ``current_same_feed_quotes_unavailable`` blocker.

PAPER TRADING ONLY. Display/diagnostic data; nothing here gates an order.

``ObservationWorker._snapshots`` appends the bare string
``current_same_feed_quotes_unavailable`` whenever
``market_data_evidence(watch)["verified"]`` is false, i.e. whenever ANY
configured watchlist row is not ``fresh`` (or there are no rows at all). The
string stays unchanged for compatibility (result blockers are deduped into a
sorted string list). This module derives a separate, bounded, structured payload
that says which symbols were stale, missing or invalid.

Why ``gates_entries`` is False (verified against observation.py on main c77c92e):

* ``market_skip_reason`` only looks for ``strategy_idle_regular_session_closed``
  and ``strategy_calendar_unavailable``; this blocker is not one of them.
* ``strategy_inputs_unavailable`` is decided before this blocker is appended.
* ``PaperSession.cycle`` (large-cap stock path), ``DayTradeSession.cycle``
  (market movers / day-trade path) and ``evaluate_paper_gates`` never receive
  the result blocker list or ``market_data_evidence``; each reads and checks its
  own quotes per symbol.
* serve-paper readiness/health report ``execution_reason``, not result blockers.

Where the string IS visible (unchanged): /api/state ``latest_cycle.blockers``,
serve-observe ``/readiness`` ``launch_blockers`` (that runtime can never submit
orders), the sampled ``paper_observation_cycle`` journal record, and
``paper_events`` blocker rows. The detail is attached alongside in those places.
"""
from __future__ import annotations

from .activities import timestamp_parts

BLOCKER = "current_same_feed_quotes_unavailable"
SYMBOL_CAP = 25
NOTE = "legacy display blocker; does not gate stock or movers entries"
DISPLAY_SURFACES = ("api_state_latest_cycle_blockers", "serve_observe_readiness_launch_blockers",
                    "paper_observation_cycle_journal_record", "paper_events_blocker_rows")
_MISSING = frozenset({"symbol_missing", "quote_missing"})
_ERRORS = frozenset({"symbol_invalid", "quote_invalid", "quote_timestamp_invalid", "market_data_unavailable"})


def _ns(value):
    try:
        return timestamp_parts(value)[1]
    except (ValueError, TypeError, ArithmeticError, AttributeError):
        return None


def _age(stamp, now_ns):
    then = _ns(stamp) if stamp is not None else None
    if then is None or now_ns is None:
        return None
    return round((now_ns - then) / 1_000_000_000, 3)


def _code(value, allowed, default):
    return value if isinstance(value, str) and value in allowed else default


def quote_blocker_detail(watch, *, cap=SYMBOL_CAP):
    """Bounded per-symbol breakdown of a sanitized Market Watch envelope.

    Returns None when every row is fresh (no blocker). Never raises: anything
    unreadable degrades to an empty breakdown with ``reason``.
    """
    cap = max(0, int(cap))
    watch = watch if isinstance(watch, dict) else {}
    rows = watch.get("rows") if isinstance(watch.get("rows"), list) else []
    rows = [row for row in rows if isinstance(row, dict)]
    if rows and all(row.get("status") == "fresh" for row in rows):
        return None
    now_ns = _ns(watch.get("collected_at"))
    stale, missing, invalid = [], [], []
    ages, codes = {}, {}
    fresh = 0
    for row in rows:
        symbol = row.get("symbol")
        symbol = symbol[:16] if isinstance(symbol, str) else "?"
        status = row.get("status")
        if status == "fresh":
            fresh += 1
        elif status == "stale":
            stale.append(symbol)
            ages[symbol] = {"quote_age_seconds": _age(row.get("source_at"), now_ns),
                            "receipt_age_seconds": _age(row.get("received_at"), now_ns)}
        elif status == "missing":
            missing.append(symbol)
            codes[symbol] = _code(row.get("error_code"), _MISSING, "symbol_missing")
        else:
            invalid.append(symbol)
            codes[symbol] = _code(row.get("error_code"), _ERRORS, "quote_invalid")
    keep = set(stale[:cap]) | set(missing[:cap]) | set(invalid[:cap])
    feed = watch.get("feed")
    maximum = watch.get("max_age_seconds")
    return {
        "stale_symbols": stale[:cap],
        "missing_symbols": missing[:cap],
        "invalid_symbols": invalid[:cap],
        "stale_quote_ages": {k: v for k, v in ages.items() if k in keep},
        "symbol_error_codes": {k: v for k, v in codes.items() if k in keep},
        "counts": {"rows": len(rows), "fresh": fresh, "stale": len(stale),
                   "missing": len(missing), "invalid": len(invalid)},
        "truncated": any(len(group) > cap for group in (stale, missing, invalid)),
        "symbol_cap": cap,
        "reason": None if rows else "no_quote_rows",
        "feed": feed if isinstance(feed, str) and len(feed) <= 8 else None,
        "max_age_seconds": maximum if type(maximum) in {int, float} else None,
        "collected_at": watch.get("collected_at") if now_ns is not None else None,
        # symbol_invalid also covers a row whose feed differs from the configured feed.
        "gates_entries": False,
        "display_surfaces": list(DISPLAY_SURFACES),
        "note": NOTE,
    }
