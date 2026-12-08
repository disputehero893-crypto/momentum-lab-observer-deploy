"""Execution & Safety Foundation V2 helpers (paper only; no network, no orders).

* Daily loss cutoffs: stop NEW entries for the day once realized net P&L
  (fees included) is at or below the configured negative cutoff. Exits,
  stops and reconciliation are never blocked by these helpers.
* Trade excursion tracking (MFE/MAE) for crypto positions, logged on exit.
"""
from __future__ import annotations

from decimal import Decimal

STOCK_DAILY_LOSS_CUTOFF = "stock_daily_loss_cutoff"
CRYPTO_DAILY_LOSS_CUTOFF = "crypto_daily_loss_cutoff"


def _cutoff(config, name):
    try:
        value = Decimal(str(getattr(config, name, 0) or 0))
    except (ArithmeticError, TypeError, ValueError):
        return Decimal(0)
    return value if value.is_finite() and value > 0 else Decimal(0)


def crypto_daily_loss_cutoff_hit(config, realized_net_pnl) -> bool:
    """True when CRYPTO_DAILY_LOSS_CUTOFF_USD is set and today's net crypto P&L is at/below -cutoff."""
    cutoff = _cutoff(config, "crypto_daily_loss_cutoff_usd")
    if not cutoff:
        return False
    try:
        return Decimal(str(realized_net_pnl)) <= -cutoff
    except (ArithmeticError, TypeError, ValueError):
        return True  # unreadable P&L with a cutoff armed: fail closed for new entries


def stock_session_net_pnl(ledger):
    """Net stock P&L from a session ledger (realized_pnl gross minus fees), or None."""
    if not isinstance(ledger, dict):
        return None
    try:
        return Decimal(str(ledger["realized_pnl"])) - Decimal(str(ledger.get("fees") or 0))
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None


def stock_daily_loss_cutoff_hit(config, ledger) -> bool:
    """True when STOCK_DAILY_LOSS_CUTOFF_USD is set and the session's net stock P&L is at/below -cutoff.

    An unreadable ledger is not treated as a hit here: every stock entry path
    already refuses entries without a complete, fresh session ledger."""
    cutoff = _cutoff(config, "stock_daily_loss_cutoff_usd")
    if not cutoff:
        return False
    net = stock_session_net_pnl(ledger)
    return net is not None and net <= -cutoff


class ExcursionTracker:
    """Highest and lowest executable bid seen while a long is held.

    In memory only: after a restart tracking resumes from the first quote seen,
    and `tracked_since` records when tracking began for the exit log."""

    def __init__(self):
        self._rows = {}

    def start(self, pair, bid, at):
        self._rows[pair] = {"high": Decimal(str(bid)), "low": Decimal(str(bid)), "since": at}

    def observe(self, pair, bid, at):
        bid = Decimal(str(bid))
        row = self._rows.get(pair)
        if row is None:
            self._rows[pair] = {"high": bid, "low": bid, "since": at}
            return
        if bid > row["high"]:
            row["high"] = bid
        if bid < row["low"]:
            row["low"] = bid

    def clear(self, pair):
        self._rows.pop(pair, None)

    def get(self, pair):
        row = self._rows.get(pair)
        return dict(row) if row else None

    def summary(self, pair, entry, qty, *, exit_price=None):
        """MFE/MAE versus the average entry, as percent and USD on `qty`."""
        row = self._rows.get(pair)
        try:
            entry = Decimal(str(entry))
            qty = Decimal(str(qty))
        except (ArithmeticError, TypeError, ValueError):
            return {}
        if row is None or entry <= 0:
            return {}
        high, low = row["high"], row["low"]
        if exit_price is not None:
            exit_price = Decimal(str(exit_price))
            high, low = max(high, exit_price), min(low, exit_price)
        return {
            "mfe_bid": _text(high), "mae_bid": _text(low),
            "mfe_pct": _text(((high - entry) / entry * 100).quantize(Decimal("0.0001"))),
            "mae_pct": _text(((low - entry) / entry * 100).quantize(Decimal("0.0001"))),
            "mfe_usd": _text(((high - entry) * qty).quantize(Decimal("0.0001"))),
            "mae_usd": _text(((low - entry) * qty).quantize(Decimal("0.0001"))),
            "excursion_tracked_since": row["since"],
        }


def _text(value):
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
