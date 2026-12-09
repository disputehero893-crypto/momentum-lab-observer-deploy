"""Spot-crypto momentum decisions. No network and no orders.

The equity strategy is an intraday bull flag: New York session, a $2–$20
price band, float, and a news catalyst. Crypto quotes are only a bid and an
ask, and the market does not close. This rule keeps the same idea in a
smaller form: buy a short rise, one long position, and sell if that rise is
given back. It never shorts.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN

from .crypto_costs import (CRYPTO_PRICE_STEP, HARD_EXIT_SECONDS, NET_STOP_LOSS, NET_TAKE_PROFIT, QTY_STEP,
                           TIMED_EXIT_NET_FLOOR, TIMED_EXIT_SECONDS, break_even_exit_price,
                           exit_net_pnl, net_sale_proceeds,
                           net_stop_bid, planned_unit_loss, position_cost, position_stop_bid,
                           price_stop_bid, price_target_bid)
from .models import InputError
from .risk import paper_allocation_notional

RULE_NAME = "crypto_spot_momentum_v1"
# Four fresh mids. The newest must be at least this far above the oldest.
HISTORY_POINTS = 4
# Default 0.50% rise. Overridable via Config.crypto_momentum_min_rise_pct.
MIN_RISE = Decimal("0.005")
STOP_FRACTION = NET_STOP_LOSS
# Same open-position cap as the shared paper risk screen.
MAX_OPEN_POSITIONS = 3
PROTECTIVE_REASONS = {"stop_hit", "take_profit", "time_exit", "take_profit_net",
                      "maximum_hold_exit", "time_exit_net_nonnegative", "trailing_stop"}


def _decimal(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("nonfinite")
    return number


def _aware(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("naive timestamp")
    return parsed.astimezone(timezone.utc)


def quote_from_row(row, *, now, paper_exploration_enabled=False):
    """A fresh crypto-watch row, or None when it cannot be traded."""
    statuses = {"fresh", "stale"} if paper_exploration_enabled is True else {"fresh"}
    if not isinstance(row, dict) or row.get("status") not in statuses:
        return None
    try:
        bid = _decimal(row.get("bid"))
        ask = _decimal(row.get("ask"))
        source_at = _aware(row.get("source_at"))
        received_at = _aware(row.get("received_at"))
        moment = _aware(now)
    except (ValueError, TypeError, ArithmeticError):
        return None
    if bid <= 0 or ask <= 0 or bid > ask:
        return None
    if source_at > received_at or received_at > moment or source_at > moment:
        return None
    mid = (bid + ask) / Decimal("2")
    age_ms = int((moment - source_at).total_seconds() * 1000)
    if age_ms < 0:
        return None
    return {
        "pair": row.get("pair"),
        "bid": bid,
        "ask": ask,
        "mid": mid,
        "source_at": source_at,
        "age_ms": age_ms,
    }


def _qty(ask, *, max_notional, max_shares, room):
    """Largest fractional qty that stays inside the notional and exposure room."""
    if ask <= 0 or room <= 0 or max_notional <= 0:
        return Decimal("0")
    cap = min(max_notional / ask, room / ask, Decimal(max_shares))
    qty = cap.quantize(QTY_STEP, rounding=ROUND_DOWN)
    if qty <= 0 or qty * ask > max_notional or qty * ask > room:
        return Decimal("0")
    return qty


def min_rise_from_config(config) -> Decimal:
    """Convert CRYPTO_MOMENTUM_MIN_RISE_PCT (percent) to the fraction decide_crypto uses."""
    pct = getattr(config, "crypto_momentum_min_rise_pct", 0.5)
    return Decimal(str(pct)) / Decimal("100")


def exit_policy_from_config(config):
    """Reviewed crypto exit settings: stop/target fractions and max hold seconds. 0 = legacy."""
    minutes = int(getattr(config, "crypto_max_hold_minutes", 0) or 0)
    policy = {"stop_pct": Decimal(str(getattr(config, "crypto_stop_pct", 0) or 0)),
              "target_pct": Decimal(str(getattr(config, "crypto_target_pct", 0) or 0)),
              "max_hold_seconds": minutes * 60}
    # Crypto Confirmed Breakout V2 exits; present only when configured.
    activate = Decimal(str(getattr(config, "crypto_trail_activate_pct", 0) or 0))
    trail = Decimal(str(getattr(config, "crypto_trail_pct", 0) or 0))
    if activate and trail:
        policy["trail_activate_pct"], policy["trail_pct"] = activate, trail
    band = Decimal(str(getattr(config, "crypto_exit_limit_band_pct", 0) or 0))
    if band:
        policy["exit_band_pct"] = band
    # Execution & Safety Foundation V2 switches; present only when turned off.
    if getattr(config, "crypto_break_even_exit_enabled", True) is False:
        policy["break_even_exit"] = False
    if getattr(config, "crypto_legacy_hard_exit_enabled", True) is False:
        policy["legacy_hard_exit"] = False
    return policy


def protection_decision(quote, held, *, now, time_and_profit=False, stop_pct=None, target_pct=None,
                        max_hold_seconds=None, break_even_exit=True, legacy_hard_exit=True,
                        trail_activate_pct=None, trail_pct=None, trail_high=None, exit_band_pct=None):
    """Mark a long at executable bid, with coin fees in its USD basis.

    `stop_pct`/`target_pct` (fractions of the entry price) and `max_hold_seconds`
    come from reviewed config; falsy keeps the legacy net stop, net take-profit
    and 900 s hard exit. A configured max hold also applies outside ranked mode.
    `break_even_exit=False` turns off the ranked 300 s time_exit_net_nonnegative
    exit; `legacy_hard_exit=False` turns off the 900 s fallback used when no max
    hold is configured (Execution & Safety Foundation V2).
    Crypto Confirmed Breakout V2: once `trail_high` (highest bid since entry)
    reaches entry x (1 + trail_activate_pct), a bid at or below
    trail_high x (1 - trail_pct) exits as "trailing_stop" (never lowered,
    because trail_high only rises). `exit_band_pct` sends protective exits as
    a marketable limit IOC that far under the bid; any remainder is retried
    at market by the loop."""
    if not held:
        return None
    bid, qty = quote["bid"], held["qty"]
    basis = position_cost(held)
    # Same fee math as the recorded sell pnl (crypto_paper_loop._settle).
    projected_net_pnl = exit_net_pnl(qty, bid, basis)
    net_return = projected_net_pnl / basis
    opened_at = held.get("opened_at")
    age = None
    if opened_at:
        try:
            age = (now - _aware(opened_at)).total_seconds()
        except (ValueError, TypeError):
            pass
    info = {
        "pair": quote["pair"], "rule": RULE_NAME, "action": "sell",
        "projected_net_return": format(net_return, "f"),
        "order": {"symbol": quote["pair"], "side": "sell", "type": "market", "time_in_force": "ioc",
                  "qty": format(qty, "f"), "price": format(bid, "f"), "protective": True},
    }
    if exit_band_pct:
        limit = (bid * (1 - Decimal(str(exit_band_pct))) / CRYPTO_PRICE_STEP).to_integral_value(
            rounding=ROUND_DOWN) * CRYPTO_PRICE_STEP
        info["order"] = {"symbol": quote["pair"], "side": "sell", "type": "limit", "time_in_force": "ioc",
                         "qty": format(qty, "f"), "limit_price": format(limit, "f"), "price": format(bid, "f"),
                         "protective": True}
    if bid <= position_stop_bid(held, stop_pct):
        return {**info, "reason": "stop_hit"}
    if trail_activate_pct and trail_pct and trail_high is not None:
        high = max(Decimal(str(trail_high)), bid)
        entry = Decimal(str(held["entry"]))
        if high >= entry * (1 + Decimal(str(trail_activate_pct))):
            trail_stop = high * (1 - Decimal(str(trail_pct)))
            info["trail_stop"] = format(trail_stop, "f")
            if bid <= trail_stop:
                return {**info, "reason": "trailing_stop"}
    if target_pct and bid >= price_target_bid(held["entry"], target_pct):
        return {**info, "reason": "take_profit"}
    if max_hold_seconds and not time_and_profit and age is not None and age >= max_hold_seconds:
        return {**info, "reason": "maximum_hold_exit"}
    if time_and_profit:
        if not target_pct and net_return >= NET_TAKE_PROFIT:
            return {**info, "reason": "take_profit_net"}
        hard_exit = max_hold_seconds or (HARD_EXIT_SECONDS if legacy_hard_exit else None)
        if hard_exit and age is not None and age >= hard_exit:
            return {**info, "reason": "maximum_hold_exit"}
        if (break_even_exit and age is not None and age >= TIMED_EXIT_SECONDS
                and projected_net_pnl >= TIMED_EXIT_NET_FLOOR):
            floor = break_even_exit_price(qty, basis)
            if floor is None or floor > bid:
                return None
            # Limit IOC at the fee-inclusive break-even price: a market IOC sell
            # can fill below the decision bid (Dec 7 BTC: bid 47,800.18, fill
            # 47,780.111, recorded -$0.16). The limit keeps any fill at or above
            # the price where the recorded pnl is zero.
            order = {"symbol": quote["pair"], "side": "sell", "type": "limit", "time_in_force": "ioc",
                     "qty": format(qty, "f"), "limit_price": format(floor, "f"), "protective": True}
            return {**info, "order": order, "reason": "time_exit_net_nonnegative",
                    "projected_net_pnl": format(projected_net_pnl, "f"),
                    "break_even_exit_price": format(floor, "f")}
    return None


def decide_crypto(quote, history, position, *, risk_cfg, exposure, open_positions, realized_pnl,
                  min_rise=None, account_equity=None, buying_power=None, ranked=False,
                  practice_notional=None, exit_policy=None):
    """`practice_notional` (paper continuous practice only) removes the automatic
    entry holds (quote age, daily loss, position count, open pair, risk and
    notional caps) and sizes the buy to that USD target, bounded only by the
    buying power the broker reports. The momentum signal and spread still apply."""
    practice = practice_notional is not None
    """Return a buy, a sell, or a hold. `history` is older mids, not including `quote`."""
    exploration = getattr(risk_cfg, "paper_exploration_enabled", False)
    rise_floor = MIN_RISE if min_rise is None else _decimal(min_rise)
    pair = quote["pair"]
    if exploration:
        try:
            bid, ask, mid = (_decimal(quote[name]) for name in ("bid", "ask", "mid"))
            exposure_value, pnl_value = _decimal(exposure), _decimal(realized_pnl)
            if (bid <= 0 or ask <= 0 or mid <= 0 or not bid <= mid <= ask
                    or exposure_value < 0 or type(open_positions) is not int or open_positions < 0
                    or type(quote["age_ms"]) is not int or quote["age_ms"] < 0):
                raise ValueError("invalid_crypto_input")
            if position:
                held_qty, held_entry = _decimal(position["qty"]), _decimal(position["entry"])
                if held_qty < 0 or (held_qty > 0 and held_entry <= 0):
                    raise ValueError("invalid_crypto_position")
        except (ValueError, TypeError, KeyError, ArithmeticError):
            return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "invalid_crypto_input", "order": None}
    held = position if position and position.get("qty", Decimal("0")) > 0 else None
    if not practice and quote["age_ms"] > risk_cfg.max_quote_age_seconds * 1000:
        return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "stale_quote", "order": None}
    if held is not None:
        now = quote["source_at"] + timedelta(milliseconds=quote["age_ms"])
        protection = protection_decision(quote, held, now=now, time_and_profit=ranked,
                                          **(exit_policy or {}))
        if protection is not None:
            return protection
        if not exploration and not practice:
            return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "position_open", "order": None}
    points = [_decimal(value) for value in history] + [_decimal(quote["mid"])]
    if any(value <= 0 for value in points):
        return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "invalid_price_history", "order": None}
    faster = exploration and not ranked
    history_points = 2 if faster else HISTORY_POINTS
    # Exploration evaluates actual net movement; the loop supplies distinct
    # source timestamps. It does not require every intervening tick to rise.
    rise_anchor = points[0] if faster and len(points) >= 2 else (
        points[-HISTORY_POINTS] if len(points) >= HISTORY_POINTS else None)
    trend_up = (rise_anchor is not None and rise_anchor > 0 and (
        quote["mid"] > rise_anchor if faster else (
            all(points[index] <= points[index + 1] for index in range(len(points) - HISTORY_POINTS, len(points) - 1))
            and (quote["mid"] - rise_anchor) / rise_anchor >= rise_floor)))
    spread_bps = (quote["ask"] - quote["bid"]) / quote["mid"] * Decimal("10000")

    if spread_bps > risk_cfg.max_spread_bps:
        return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "spread_too_wide", "order": None}
    if not practice and realized_pnl <= -min(risk_cfg.max_daily_loss, Decimal("75")):
        return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "daily_loss_limit", "order": None}
    if not practice and open_positions >= MAX_OPEN_POSITIONS:
        return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "position_limit", "order": None}
    if not trend_up:
        reason = "momentum_history_short" if len(points) < history_points else "momentum_not_rising"
        return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": reason, "order": None}

    stop = net_stop_bid(quote["ask"]).quantize(QTY_STEP, rounding=ROUND_DOWN)
    if practice:
        target = _decimal(practice_notional)
        if buying_power is not None:
            target = min(target, _decimal(buying_power))
        qty = (target / quote["ask"]).quantize(QTY_STEP, rounding=ROUND_DOWN) if quote["ask"] > 0 else Decimal(0)
        if qty <= 0 or stop <= 0:
            return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "practice_size_zero", "order": None}
        return _buy(pair, qty, quote, stop, rise_anchor)
    risk_unit = planned_unit_loss(quote["ask"], min(stop, quote["bid"]))
    trade_budget = min(risk_cfg.per_trade_risk, Decimal("25"),
                       min(risk_cfg.max_daily_loss, Decimal("75")) + min(realized_pnl, Decimal(0)))
    room = min(risk_cfg.max_notional, Decimal("1000")) - exposure
    notional_cap = min(risk_cfg.max_notional, Decimal("1000"))
    if exploration:
        try:
            allocation = paper_allocation_notional(risk_cfg, account_equity=account_equity, buying_power=buying_power)
        except (InputError, ValueError, TypeError, ArithmeticError):
            return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "paper_account_unavailable", "order": None}
        notional_cap = min(notional_cap, allocation)
    notional_qty = _qty(quote["ask"], max_notional=notional_cap, max_shares=risk_cfg.max_shares, room=room)
    risk_qty = (trade_budget / risk_unit).quantize(QTY_STEP, rounding=ROUND_DOWN)
    qty = min(risk_qty, notional_qty)
    if qty <= 0 or qty * risk_unit > trade_budget:
        return {"rule": RULE_NAME, "pair": pair, "action": "hold", "reason": "quantity_below_risk_step", "order": None}
    return _buy(pair, qty, quote, stop, rise_anchor)


def _buy(pair, qty, quote, stop, rise_anchor):
    return {
        "rule": RULE_NAME, "pair": pair, "action": "buy", "reason": "momentum_rise",
        "order": {
            "symbol": pair, "side": "buy", "type": "limit", "time_in_force": "gtc",
            "qty": format(qty, "f"), "limit_price": format(quote["ask"], "f"),
            "stop_price": format(stop, "f"), "protective": False,
            "anchor": format(rise_anchor, "f"),
        },
    }
