"""Reviewed spot-crypto cost assumptions shared by paper risk and recovery."""
from decimal import Decimal, ROUND_DOWN, ROUND_UP

TAKER_FEE_RATE = Decimal("0.0025")
ADOPTION_FEE_TOLERANCE = Decimal("0.003")
NET_STOP_LOSS = Decimal("0.01")
NET_TAKE_PROFIT = Decimal("0.01")
TIMED_EXIT_SECONDS = 300
TIMED_EXIT_NET_FLOOR = Decimal("0")
HARD_EXIT_SECONDS = 900
QTY_STEP = Decimal("0.000000001")
RANKED_MAX_SPREAD_BPS = Decimal("25")


def crypto_entry_spread_limit(config):
    """Return the reviewed execution cap, if the paper configuration has one."""
    override = getattr(config, "crypto_entry_max_spread_bps", None)
    if override is not None:
        return Decimal(str(override))
    return RANKED_MAX_SPREAD_BPS if getattr(config, "crypto_ranked", False) else None


def quote_spread_bps(bid, ask):
    return (ask - bid) / ((bid + ask) / 2) * 10000


def reviewed_cost_policy():
    return {
        "policy": "paper_crypto_net_basis_v1",
        "estimated_taker_fee_rate": str(TAKER_FEE_RATE),
        "adoption_fee_tolerance": str(ADOPTION_FEE_TOLERANCE),
        "net_stop_loss": str(NET_STOP_LOSS),
        "dynamic_net_take_profit": str(NET_TAKE_PROFIT),
        "dynamic_timed_exit_seconds": TIMED_EXIT_SECONDS,
        "dynamic_timed_exit_net_floor": str(TIMED_EXIT_NET_FLOOR),
        "dynamic_hard_exit_seconds": HARD_EXIT_SECONDS,
        "daily_risk": "UTC_confirmed_fills_and_unattributed_losses",
    }


def round_qty_down(qty, increment=QTY_STEP):
    return (qty / increment).to_integral_value(rounding=ROUND_DOWN) * increment


def position_cost(position):
    """Preserve historical total USD cost as coin fees shrink available units."""
    if "cost_basis_usd" in position:
        return Decimal(str(position["cost_basis_usd"]))
    return Decimal(str(position["qty"])) * Decimal(str(position["entry"]))


def net_sale_proceeds(qty, bid):
    return qty * bid * (1 - TAKER_FEE_RATE)


# Alpaca crypto price increment for BTC/USD and ETH/USD (checked Dec 7, 2026).
CRYPTO_PRICE_STEP = Decimal("0.000000001")


def exit_net_pnl(qty, exit_price, basis):
    """Net USD P&L of selling `qty` at `exit_price` against USD cost `basis`.

    This is the settlement formula in crypto_paper_loop._settle for a sell
    (proceeds = net_sale_proceeds(filled, fill_price); pnl = proceeds - allocated
    basis). The buy-side taker fee is carried in `basis` (gross USD paid) while
    `qty` is the net coin balance after the coin-denominated buy fee, so both
    0.25% sides are counted once each."""
    return net_sale_proceeds(Decimal(str(qty)), Decimal(str(exit_price))) - Decimal(str(basis))


def break_even_exit_price(qty, basis, price_step=CRYPTO_PRICE_STEP):
    """Lowest sell price at which exit_net_pnl(qty, price, basis) >= 0, rounded up."""
    qty = Decimal(str(qty))
    basis = Decimal(str(basis))
    if qty <= 0 or basis <= 0:
        return None
    raw = basis / (qty * (1 - TAKER_FEE_RATE))
    step = Decimal(str(price_step))
    return (raw / step).to_integral_value(rounding=ROUND_UP) * step


def planned_unit_loss(price, stop):
    return price - (1 - TAKER_FEE_RATE) * net_sale_proceeds(Decimal(1), stop)


def net_stop_bid(fill_price):
    return fill_price * (1 - NET_STOP_LOSS) / (1 - TAKER_FEE_RATE) ** 2


def price_stop_bid(entry_price, stop_pct):
    """Bid at or below which a long is stopped: a price stop as a fraction of entry."""
    return Decimal(str(entry_price)) * (1 - Decimal(str(stop_pct)))


def price_target_bid(entry_price, target_pct):
    return Decimal(str(entry_price)) * (1 + Decimal(str(target_pct)))


def position_stop_bid(position, stop_pct=None):
    """Legacy net stop, or a configured price stop from the entry price."""
    if stop_pct:
        return price_stop_bid(position["entry"], stop_pct)
    return _legacy_position_stop_bid(position)


def _legacy_position_stop_bid(position):
    qty = Decimal(str(position["qty"]))
    return max(Decimal(str(position.get("stop_price") or 0)),
               position_cost(position) * (1 - NET_STOP_LOSS) / (qty * (1 - TAKER_FEE_RATE)))
