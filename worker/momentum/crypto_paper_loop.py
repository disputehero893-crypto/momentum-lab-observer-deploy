"""Automatic PAPER-ONLY crypto orders from the spot momentum rule.

The comparison profile may submit one order per cycle. Exploration continues
across broker-supported pairs after confirmed fills, never across ambiguity.
The order client is the paper-host client: https://api.alpaca.markets is refused
there. CRYPTO_PAPER_EXECUTION_ENABLED defaults false; a false flag returns
before any quote decision or HTTP call.

The existing observer calls `CryptoPaperLoop.cycle` only when the flag is on.
`python -m momentum.crypto_paper_loop` runs the same cycle on a timer for a
process that is not serve-paper. After the equity serve-paper release lands,
that process can call `cycle` with the watch it already collected.
"""
from __future__ import annotations

from dataclasses import replace

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import time

from .crypto_execution import CryptoPaperClient, CryptoPaperError, PAPER_HOST
from .crypto_costs import (ADOPTION_FEE_TOLERANCE, NET_STOP_LOSS, TAKER_FEE_RATE, break_even_exit_price,
                           crypto_entry_spread_limit, exit_net_pnl, net_sale_proceeds, net_stop_bid, planned_unit_loss, position_cost, price_stop_bid,
                           quote_spread_bps, round_qty_down)
from .crypto_inventory import SELL_REVIEW_STATUSES, recovered_inventory
from .crypto_pnl import fill_pnl_attribution, realized_risk_pnl, replay_crypto_pnl
from .execution_safety import CRYPTO_DAILY_LOSS_CUTOFF, ExcursionTracker, crypto_daily_loss_cutoff_hit
from .crypto_paper_strategy import (PROTECTIVE_REASONS, RULE_NAME, decide_crypto, exit_policy_from_config,
                                    min_rise_from_config, protection_decision, quote_from_row)
from .paper_risk import CRYPTO_PAPER_FEED, CRYPTO_PAPER_PAIRS, RiskState, limits_for_risk
from .risk import RiskConfig

RUN_ID = "crypto-paper"
_TERMINAL = {"filled", "canceled", "expired", "rejected"}
_RETRY_DELAY = timedelta(seconds=60)
_LOOKUP_DELAY = timedelta(seconds=15)


def _client_id(pair, side, anchor):
    digest = sha256(f"{pair}|{side}|{anchor}".encode()).hexdigest()[:20]
    return "mlab_" + digest


def _money(value):
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


class CryptoPaperLoop:
    def __init__(self, config, *, journal=None, clock=None, transport=None, client=None, universe=None):
        self.config = config
        self.journal = journal
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.client = client or CryptoPaperClient(
            config, transport=transport, clock=self.clock)
        self.universe = universe
        self.client.allowed_pairs = self.allowed_pairs
        self.client.entry_pairs = self.entry_pairs
        self.client.asset_metadata = self.asset_metadata
        # The client journals the order. The loop journals the position book.
        self.history = {pair: [] for pair in CRYPTO_PAPER_PAIRS}
        self.positions = {}
        self.pending = {}
        self.retry_after = {}
        self._last_entry_quote = {}
        # Filled-entry and stop-exit times per pair, rebuilt from the journal.
        self._last_entry_at = {}
        self._stop_cooldown_until = {}
        self._account_cache = None
        self._account_as_of = None
        self.realized = Decimal("0")
        self.realized_by_day = {}
        self.loss_debits_by_day = {}
        self.itemized_pnl = Decimal(0)
        self.realized_pnl_unknown = False
        self.inventory_restrictions = {}
        self.last_fill = None
        # MFE/MAE per held position (Execution & Safety Foundation V2), logged on exit.
        self.excursions = ExcursionTracker()
        # Crypto Confirmed Breakout V2 state.
        self.bar_source = None
        self._breakout_attempts = {}
        self._trail_highs = {}
        self._load_book()

    @property
    def exploration(self):
        return getattr(self.config, "paper_exploration_enabled", False) is True

    @property
    def practice(self):
        """Paper-only continuous practice (Config.paper_practice). Never true in live."""
        return getattr(self.config, "paper_practice", False) is True

    @property
    def ranked(self):
        return getattr(self.config, "crypto_ranked", False)

    @property
    def breakout_v2(self):
        return getattr(self.config, "crypto_strategy", "momentum_v1") == "confirmed_breakout_v2"

    @property
    def catalog_entries(self):
        return getattr(self.config, "crypto_uses_catalog", False)

    def open_pairs(self):
        return tuple(dict.fromkeys((*self.positions,
                                   *(row["symbol"] for row in self.pending.values()))))

    def allowed_pairs(self):
        assets = (self.universe.assets() if self.catalog_entries and self.universe is not None
                  else tuple(getattr(self.config, "crypto_watchlist", ()) or ()))
        return tuple(dict.fromkeys((*assets, *self.open_pairs())))

    def entry_pairs(self):
        if self.catalog_entries:
            return self.universe.entry_pairs() if self.universe is not None else ()
        return tuple(getattr(self.config, "crypto_watchlist", ()) or ())

    def asset_metadata(self, pair):
        return self.universe.assets().get(pair) if self.universe is not None else None

    def _valid_pair(self, pair):
        from .crypto_discovery import is_usd_crypto_pair
        return is_usd_crypto_pair(pair)

    def _risk_pnl(self):
        return realized_risk_pnl(self.realized, self.itemized_pnl, self.realized_by_day,
                                 self.loss_debits_by_day, self._now().date())

    def _attribute_fill(self, fill, observed_at):
        pnl, day = fill_pnl_attribution(fill, observed_at)
        self.itemized_pnl += pnl
        if day is not None:
            self.realized_by_day[day] = self.realized_by_day.get(day, Decimal(0)) + pnl

    def _account_state(self):
        """Shared by rule and AI loops; never synthesize broker buying power."""
        now = self._now()
        if (self._account_cache is None or self._account_as_of is None
                or (now - self._account_as_of).total_seconds() >= 5):
            self._account_cache = self.client.account()
            self._account_as_of = now
        return dict(self._account_cache)

    def _load_book(self):
        if self.journal is None:
            return
        accounting = replay_crypto_pnl(self.journal)
        self.realized = accounting.realized
        self.itemized_pnl = accounting.itemized_pnl
        self.realized_by_day = accounting.realized_by_day
        self.loss_debits_by_day = accounting.loss_debits_by_day
        self.realized_pnl_unknown = bool(accounting.unknown_event_seqs)
        self.inventory_restrictions = recovered_inventory(self.journal)
        for row in accounting.positions:
            payload, pair, fill = row.payload, row.pair, row.fill
            qty, entry, basis = row.qty, row.entry, row.basis
            if row.retry_after is not None:
                self.retry_after[pair] = row.retry_after
            self._note_fill_times(pair, fill, row.timestamp)
            if qty > 0 and entry > 0:
                previous = self.positions.get(pair, {})
                self.positions[pair] = {"qty": qty, "entry": entry, "cost_basis_usd": basis}
                for key in ("sell_anchor", "exit_due", "opened_at", "stop_price"):
                    if payload.get(key):
                        self.positions[pair][key] = payload[key]
                if fill.get("side") == "buy":
                    if "stop_price" not in self.positions[pair] and fill.get("stop_price"):
                        self.positions[pair]["stop_price"] = fill["stop_price"]
                    self.positions[pair].setdefault("opened_at", fill.get("filled_at") or row.timestamp)
                for key in ("opened_at", "stop_price"):
                    if key in previous:
                        self.positions[pair].setdefault(key, previous[key])
                marker = self.journal.event_by_key("crypto-paper-dust:" + pair + ":" + self._position_anchor(self.positions[pair]))
                if marker is not None:
                    self.positions[pair]["dust"] = True
            else:
                self.positions.pop(pair, None)
        for event in self.journal.events(event_type="crypto_paper_trail_high"):
            payload = event.get("payload") or {}
            try:
                key, high = (payload["pair"], payload["opened_at"]), Decimal(str(payload["high"]))
            except (KeyError, ArithmeticError, TypeError, ValueError):
                continue
            if high > self._trail_highs.get(key, Decimal(0)):
                self._trail_highs[key] = high
        for event in self.journal.events(run_id=RUN_ID, event_type="crypto_paper_order_requested"):
            payload = event["payload"]
            order = payload.get("request") or {}
            client_id = order.get("client_order_id")
            if not client_id or not self._valid_pair(order.get("symbol")):
                continue
            context = payload.get("context") or {}
            if (order.get("side") == "buy" and context.get("entry_quote_at")
                    and not self.journal.event_by_key("crypto-paper-not-sent:" + client_id)):
                self._last_entry_quote[order["symbol"]] = context["entry_quote_at"]
            if any(self.journal.event_by_key(prefix + client_id) for prefix in (
                "crypto-paper-position:", "crypto-paper-not-sent:",
            )):
                continue
            rejected = self.journal.event_by_key("crypto-paper-rejected:" + client_id)
            self.pending[client_id] = {
                **(payload.get("context") or {}), **order, "rejected": rejected is not None,
            }

    def _note_fill_times(self, pair, fill, stamp):
        """Track the last filled entry and the stop-exit cooldown end for a pair."""
        if not isinstance(fill, dict) or not fill:
            return
        try:
            moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                return
            moment = moment.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return
        if fill.get("side") == "buy":
            if pair not in self._last_entry_at or moment > self._last_entry_at[pair]:
                self._last_entry_at[pair] = moment
        elif fill.get("side") == "sell" and fill.get("reason") == "stop_hit":
            minutes = int(getattr(self.config, "crypto_stop_cooldown_minutes", 0) or 0)
            if minutes:
                until = moment + timedelta(minutes=minutes)
                if until > self._stop_cooldown_until.get(pair, until - timedelta(seconds=1)):
                    self._stop_cooldown_until[pair] = until

    def _symbol_notional(self, pair):
        """Open cost basis plus resting/unsettled buy orders for one pair."""
        held = self.positions.get(pair)
        total = position_cost(held) if held and not held.get("dust") else Decimal(0)
        for row in self.pending.values():
            if row.get("symbol") == pair and row.get("side") == "buy" and not row.get("rejected"):
                try:
                    total += Decimal(str(row["qty"])) * Decimal(str(row["limit_price"]))
                except (ArithmeticError, KeyError, TypeError, ValueError):
                    pass
        return total

    def _entry_block(self, pair, now):
        """Reviewed entry rules (paper only). Returns a skip reason, or None.

        Stacking off: a held position or a pending/unsettled buy for the pair
        blocks a new buy, which closes the race with the position_open guard."""
        config = self.config
        if crypto_daily_loss_cutoff_hit(config, self._risk_pnl()):
            return CRYPTO_DAILY_LOSS_CUTOFF
        windows = getattr(config, "crypto_entry_windows_ct", "") or ""
        if windows:
            from .crypto_breakout_v2 import in_entry_window, parse_windows
            if not in_entry_window(now, parse_windows(windows)):
                return "crypto_outside_entry_window"
        max_open = int(getattr(config, "crypto_max_open_positions", 0) or 0)
        if max_open:
            busy = {held_pair for held_pair, held_row in self.positions.items() if not held_row.get("dust")}
            busy.update(row.get("symbol") for row in self.pending.values()
                        if row.get("side") == "buy" and not row.get("rejected"))
            if len(busy) >= max_open:
                return "crypto_max_open_positions"
        if not getattr(config, "crypto_stacked_entries_enabled", False):
            held = self.positions.get(pair)
            if (held is not None and not held.get("dust")) or any(
                    row.get("symbol") == pair and row.get("side") == "buy" and not row.get("rejected")
                    for row in self.pending.values()):
                return "crypto_position_open"
        until = self._stop_cooldown_until.get(pair)
        if until is not None and now < until:
            return "crypto_stop_cooldown"
        spacing = int(getattr(config, "crypto_min_entry_spacing_minutes", 0) or 0)
        last = self._last_entry_at.get(pair)
        if spacing and last is not None and now < last + timedelta(minutes=spacing):
            return "crypto_entry_spacing"
        return None

    def _now(self):
        moment = self.clock()
        if not isinstance(moment, datetime) or moment.tzinfo is None:
            raise CryptoPaperError("crypto_clock_must_be_timezone_aware")
        return moment.astimezone(timezone.utc)

    def _disabled(self, reason):
        return {
            "enabled": reason != "crypto_paper_execution_disabled",
            "orders_submitted": 0,
            "skipped": reason,
            "decisions": [],
            "host": PAPER_HOST,
            "live_execution_supported": False,
        }

    def _risk_cfg(self):
        """Shared RiskConfig with the crypto-only quote freshness swapped in.

        Only ``max_quote_age_seconds`` differs; every other limit is the
        shared value. Stocks and the candle session never call this.
        """
        overrides = getattr(self.config, "risk_overrides", None) or {}
        base = RiskConfig(**overrides)
        if self.catalog_entries and "max_shares" not in overrides:
            base = replace(base, max_shares=1_000_000)
        age = getattr(self.config, "crypto_max_quote_age_seconds", None)
        if age is None:
            return base
        return replace(base, max_quote_age_seconds=Decimal(str(age)))

    def _limits(self, risk_cfg):
        return limits_for_risk(risk_cfg, feed=CRYPTO_PAPER_FEED)

    def _exposure(self):
        return sum(map(position_cost, self.positions.values()), Decimal(0))

    def _position_count(self, *, same_pair=None):
        return sum(pair != same_pair and not pos.get("dust") for pair, pos in self.positions.items())

    def _exit_only(self):
        from .crypto_execution import _journal_halted
        from .resume import crypto_exits_permitted

        halted = _journal_halted(self.journal)
        return halted, halted and crypto_exits_permitted(self.journal)

    def _remember(self, quote):
        series = self.history.setdefault(quote["pair"], [])
        stamp = quote["source_at"].isoformat()
        if series and series[-1][0] >= stamp:
            return False
        if self.ranked:
            since = (quote["source_at"] - timedelta(seconds=60)).isoformat()
            series[:] = [row for row in series if row[0] >= since]
        series.append((stamp, quote["mid"]))
        del series[:-8]
        return True

    def _record_position(self, pair, qty, entry, client_order_id, *, realized, basis, opened_at=None,
                         stop_price=None, anchor=None,
                         exit_due=None, retry_after=None, fill=None):
        if self.journal is None:
            return
        self.journal.append(RUN_ID, "crypto_paper_position", {
            "pair": pair, "qty": _money(qty), "entry": _money(entry) if entry else "0",
            "realized_pnl": _money(realized), "client_order_id": client_order_id,
            "cost_basis_usd": _money(basis), "opened_at": opened_at, "stop_price": stop_price,
            "sell_anchor": anchor, "exit_due": exit_due,
            "retry_after": retry_after.isoformat() if retry_after else None,
            **({"fill": fill} if fill else {}),
        }, key="crypto-paper-position:" + client_order_id, timestamp=self._now().isoformat())

    @staticmethod
    def _position_anchor(held):
        return held.get("sell_anchor") or _money(held["entry"])

    def _record_dust(self, pair, held, detail):
        held["dust"] = True
        if self.journal is not None:
            key = "crypto-paper-dust:" + pair + ":" + self._position_anchor(held)
            if self.journal.event_by_key(key) is None:
                self.journal.append(RUN_ID, "crypto_paper_position_dust", {
                    "pair": pair, "journal_qty": _money(held["qty"]), **(detail or {}),
                }, key=key, timestamp=self._now().isoformat())

    def _risk_state(self, quote, *, buying=False):
        seen = set()
        if self.journal is not None:
            try:
                for event in self.journal.events(event_type="crypto_paper_order_requested"):
                    request = (event.get("payload") or {}).get("request") or {}
                    if request.get("client_order_id"):
                        seen.add(request["client_order_id"])
            except Exception:
                seen.add("journal_unreadable")
        halted = False
        if self.journal is not None:
            try:
                halted = self.journal.kill_switch().get("enabled") is not False
            except Exception:
                halted = True
        return RiskState(
            exposure=self._exposure(),
            realized_daily_pnl=self._risk_pnl(),
            open_positions=self._position_count(same_pair=quote["pair"] if buying else None),
            feed_age_ms=quote["age_ms"],
            kill_switch=halted,
            seen_order_ids=frozenset(seen),
        )

    def _submit(self, decision, quote, limits):
        order = dict(decision["order"])
        pair = quote["pair"]
        buying = decision["action"] == "buy"
        held = self.positions.get(pair)
        risk_cfg = self._risk_cfg()
        age = (self._now() - quote["source_at"]).total_seconds()
        if age < 0 or (not self.practice and age > float(risk_cfg.max_quote_age_seconds)):
            raise CryptoPaperError("stale_quote")
        previous_qty = None
        if buying:
            if self.realized_pnl_unknown and not self.practice:
                raise CryptoPaperError("crypto_realized_pnl_unknown")
            if pair in self.inventory_restrictions and not self.practice:
                raise CryptoPaperError("crypto_inventory_review_required")
            if pair not in self.entry_pairs():
                raise CryptoPaperError("crypto_pair_not_entry_eligible")
            blocked = self._entry_block(pair, self._now())
            if blocked:
                raise CryptoPaperError(blocked)
            order = self._entry_order(order, quote, risk_cfg)
            if held:
                before = self.client.position(pair)
                if before is None:
                    raise CryptoPaperError("crypto_scale_in_position_unverified")
                previous_qty = _money(before["qty"])
        else:
            if held is None:
                raise CryptoPaperError("crypto_exit_position_unverified")
            order["qty"] = _money(min(held["qty"], Decimal(str(order["qty"]))))
        protective = order.pop("protective", False) is True
        anchor = order.pop("anchor", None)
        if buying:
            anchor = f"{anchor or ''}|{quote['source_at'].isoformat()}"
        else:
            anchor = self._position_anchor(held)
        client_id = order["client_order_id"] = _client_id(quote["pair"], decision["action"], anchor)
        if self.journal is not None:
            while self.journal.event_by_key("crypto-paper-not-sent:" + client_id):
                client_id = _client_id(quote["pair"], decision["action"], client_id)
            order["client_order_id"] = client_id
        context = {"reason": decision["reason"], "rule": decision.get("rule"),
                   "stop_price": order.get("stop_price"), "quote_at": quote["source_at"].isoformat()}
        if previous_qty is not None:
            context["broker_qty_before"] = previous_qty
        if self.catalog_entries and buying:
            context["entry_quote_at"] = quote["source_at"].isoformat()
        extra_context = decision.get("fill_context") or {}
        context.update({key: value for key, value in extra_context.items() if key not in context})
        if extra_context:
            context["fill_context"] = dict(extra_context)
        pending = {**order, **context}
        self._account_cache = None
        try:
            result = self.client.submit_order(
                order, risk_state=self._risk_state(quote, buying=buying), limits=limits, journal=self.journal,
                run_id=RUN_ID, protective=protective, context=context,
            )
        except CryptoPaperError as exc:
            if str(exc) == "crypto_exit_dust" and held is not None:
                self._record_dust(pair, held, exc.detail)
            if exc.outcome in {"rejected", "uncertain"}:
                if context.get("entry_quote_at"):
                    self._last_entry_quote[quote["pair"]] = context["entry_quote_at"]
                pending.update(getattr(exc, "order_request", {}))
                self.pending[client_id] = pending
                if exc.outcome == "rejected":
                    pending["rejected"] = True
                    self._settle(pending, {"status": "rejected", "filled_qty": "0"})
            raise
        if context.get("entry_quote_at"):
            self._last_entry_quote[quote["pair"]] = context["entry_quote_at"]
        pending.update(result["request"])
        if isinstance(result.get("order"), dict) and result["order"].get("id"):
            pending["broker_order_id"] = result["order"]["id"]
        self.pending[client_id] = pending
        return self._settle(pending, result["order"])

    def _entry_order(self, order, quote, risk_cfg):
        qty = Decimal(str(order["qty"]))
        price = Decimal(str(order["limit_price"]))
        asset = None
        if self.catalog_entries:
            if not self.practice and self._last_entry_quote.get(quote["pair"]) == quote["source_at"].isoformat():
                raise CryptoPaperError("crypto_quote_already_used")
            asset = self.universe.asset_rules(quote["pair"]) if self.universe is not None else None
            if asset is None:
                raise CryptoPaperError("crypto_asset_not_available")
            price = asset.marketable_limit(price)
        spread_cap = crypto_entry_spread_limit(self.config)
        if (spread_cap is not None
                and quote_spread_bps(quote["bid"], max(quote["ask"], price)) > min(spread_cap, risk_cfg.max_spread_bps)):
            raise CryptoPaperError("spread_too_wide")
        stop_pct = Decimal(str(getattr(self.config, "crypto_stop_pct", 0) or 0))
        stop = round_qty_down(price_stop_bid(price, stop_pct) if stop_pct else net_stop_bid(price))
        risk_budget = Decimal(str(getattr(self.config, "crypto_risk_per_trade_usd", 0) or 0))
        symbol_cap = Decimal(str(getattr(self.config, "crypto_max_symbol_notional_usd", 0) or 0))
        if risk_budget > 0 and stop > 0:
            unit_loss = planned_unit_loss(price, min(stop, quote["bid"]))
            if unit_loss > 0:
                qty = min(qty, risk_budget / unit_loss)
        if symbol_cap > 0:
            qty = min(qty, (symbol_cap - self._symbol_notional(quote["pair"])) / price) if price > 0 else Decimal(0)
            if qty <= 0:
                raise CryptoPaperError("crypto_symbol_notional_cap")
        if self.practice:
            # Practice sizing only: target notional, bounded by reported buying power.
            target = Decimal(str(self.config.paper_practice_trade_notional))
            try:
                target = min(target, Decimal(str(self._account_state()["buying_power"])))
            except CryptoPaperError:
                pass
            qty = min(qty, target / price) if price > 0 else Decimal(0)
            qty = asset.floor_qty(qty) if asset is not None else round_qty_down(qty)
            if qty <= 0 or stop <= 0 or (asset is not None and not asset.valid_buy(qty, price)):
                raise CryptoPaperError("below_min_order_size")
            return {**order, "qty": _money(qty), "limit_price": _money(price), "stop_price": _money(stop),
                    "time_in_force": "ioc" if self.ranked else order["time_in_force"]}
        cost = planned_unit_loss(price, min(stop, quote["bid"]))
        notional = min(risk_cfg.max_notional, Decimal("1000"))
        risk = min(risk_cfg.per_trade_risk, Decimal("25"),
                   min(risk_cfg.max_daily_loss, Decimal("75")) + min(self._risk_pnl(), Decimal(0)))
        unit_cap = min(Decimal("1000000"), Decimal(risk_cfg.max_shares))
        if risk <= 0:
            raise CryptoPaperError("paper_risk_rejected:daily_loss_limit")
        if stop <= 0 or cost <= 0:
            raise CryptoPaperError("crypto_entry_risk_unavailable")
        qty = min(qty, unit_cap, (notional - self._exposure()) / price, risk / cost)
        qty = asset.floor_qty(qty) if asset is not None else round_qty_down(qty)
        if qty <= 0 or (asset is not None and not asset.valid_buy(qty, price)):
            raise CryptoPaperError("below_min_order_size")
        return {**order, "qty": _money(qty), "limit_price": _money(price), "stop_price": _money(stop),
                "time_in_force": "ioc" if self.ranked else order["time_in_force"]}

    def _net_acquired(self, pending, filled, prior_qty):
        """Prefer a consistent paper balance delta; reserve the reviewed debit otherwise."""
        estimated = filled * (1 - TAKER_FEE_RATE)
        try:
            position = self.client.position(pending["symbol"])
            before = Decimal(str(pending.get("broker_qty_before", prior_qty)))
            observed = position["qty"] - before if position is not None else Decimal(0)
            # A gross/stale read cannot confirm a deferred fee. A larger
            # outside move cannot be attributed to this fill.
            if (position is not None and position["qty_available"] == position["qty"]
                    and 0 < observed < filled and filled - observed <= filled * ADOPTION_FEE_TOLERANCE):
                return observed, "paper_net_balance"
        except (CryptoPaperError, ArithmeticError, TypeError, ValueError):
            pass
        return estimated, "reviewed_taker_fee_estimate"

    def _settle(self, pending, order):
        pair, side, client_id = pending["symbol"], pending["side"], pending["client_order_id"]
        reason = pending.get("reason") or ("stop_hit" if side == "sell" else "momentum_rise")
        row = {"pair": pair, "action": "hold", "intent": side, "rule": pending.get("rule") or RULE_NAME,
               "client_order_id": client_id, "reason": "crypto_order_pending"}
        if order is None:
            return {**row, "reason": "crypto_order_reconciliation_required"}
        if not pending.get("rejected") and (
            order.get("client_order_id") != client_id or order.get("side") != side
            or str(order.get("symbol")).replace("/", "").upper() != pair.replace("/", "")
        ):
            return {**row, "reason": "crypto_order_identity_unverified"}
        status = order.get("status")
        if status not in _TERMINAL:
            return row
        try:
            filled = Decimal(str(order.get("filled_qty")))
            ordered = Decimal(str(pending["qty"]))
            price = Decimal(str(order["filled_avg_price"])) if filled > 0 else Decimal(0)
            if (not filled.is_finite() or not 0 <= filled <= ordered
                    or (status == "filled" and filled != ordered)
                    or (status == "rejected" and filled != 0)
                    or (filled > 0 and (not price.is_finite() or price <= 0))):
                raise ValueError("invalid fill")
        except (ArithmeticError, KeyError, ValueError):
            return {**row, "reason": "crypto_order_fill_unverified"}

        held = self.positions.get(pair)
        pnl = buy_fee_qty = sell_fee_usd = Decimal(0)
        exit_due = None
        prior_qty = held["qty"] if held else Decimal(0)
        prior_basis = position_cost(held) if held else Decimal(0)
        fee_source = "reviewed_taker_fee_estimate"
        moment = self._now()
        observed_at = moment.isoformat()
        opened_at = held.get("opened_at") if held else None
        stop_price = held.get("stop_price") if held else None
        if side == "buy":
            if held is not None and not self.catalog_entries:
                return {**row, "reason": "crypto_order_position_mismatch"}
            net, fee_source = self._net_acquired(pending, filled, prior_qty) if filled else (Decimal(0), fee_source)
            buy_fee_qty = filled - net
            qty = prior_qty + net
            basis = prior_basis + filled * price
            prior_gross = prior_basis / held["entry"] if prior_qty else Decimal(0)
            entry = basis / (prior_gross + filled) if qty else Decimal(0)
            if filled:
                opened_at = opened_at or observed_at
                broker_at = order.get("filled_at")
                if isinstance(broker_at, str):
                    try:
                        parsed = datetime.fromisoformat(broker_at.replace("Z", "+00:00"))
                        if parsed.utcoffset() is not None and parsed <= moment:
                            opened_at = min(datetime.fromisoformat(opened_at.replace("Z", "+00:00")), parsed).isoformat()
                    except (TypeError, ValueError):
                        pass
                stop_pct = Decimal(str(getattr(self.config, "crypto_stop_pct", 0) or 0))
                stop_price = _money(round_qty_down(
                    price_stop_bid(entry, stop_pct) if stop_pct
                    else basis * (1 - NET_STOP_LOSS) / (qty * (1 - TAKER_FEE_RATE))))
        else:
            if held is None or filled > held["qty"]:
                return {**row, "reason": "crypto_order_position_mismatch"}
            qty, entry = held["qty"] - filled, held["entry"]
            allocated_basis = prior_basis if qty == 0 else prior_basis * filled / held["qty"]
            basis = prior_basis - allocated_basis
            proceeds = net_sale_proceeds(filled, price)
            sell_fee_usd = filled * price - proceeds
            pnl = exit_net_pnl(filled, price, allocated_basis)
            exit_due = reason if qty and filled > 0 else None
        retry_after = self._now() + _RETRY_DELAY if filled == 0 and not pending.get("passive_entry") else None
        fill = None
        if filled:
            fill = {"pair": pair, "action": side, "side": side, "reason": reason, "rule": row["rule"],
                    "qty": _money(filled), "gross_qty": _money(filled), "price": _money(price),
                    "client_order_id": client_id, "fee_source": fee_source,
                    "order_status": status}
            # Preserve broker evidence verbatim; never manufacture execution times.
            if isinstance(order.get("id"), str) and order["id"]:
                fill["broker_order_id"] = order["id"]
            for key in ("filled_at", "updated_at"):
                if isinstance(order.get(key), str) and order[key]:
                    fill[key] = order[key]
            if isinstance(pending.get("fill_context"), dict):
                fill["fill_context"] = dict(pending["fill_context"])
            if side == "buy":
                fill.update(stop_price=stop_price, net_qty=_money(filled - buy_fee_qty), buy_fee_qty=_money(buy_fee_qty),
                            buy_fee_usd=_money(buy_fee_qty * price), fee_usd=_money(buy_fee_qty * price))
            else:
                fill.update(entry_price=_money(entry), pnl=_money(pnl), sell_fee_usd=_money(sell_fee_usd),
                            fee_usd=_money(sell_fee_usd), allocated_cost_basis_usd=_money(allocated_basis),
                            **self.excursions.summary(pair, entry, filled, exit_price=price))
        self._record_position(pair, qty, entry, client_id, realized=self.realized + pnl, basis=basis,
                              opened_at=opened_at, stop_price=stop_price,
                              anchor=client_id, exit_due=exit_due, retry_after=retry_after, fill=fill)
        self.realized += pnl
        if fill is not None:
            self._note_fill_times(pair, fill, observed_at)
        if fill is not None and side == "sell":
            self._attribute_fill(fill, observed_at)
        if fill is not None and side == "buy" and not prior_qty:
            self.excursions.start(pair, price, observed_at)
        elif not qty:
            self.excursions.clear(pair)
        if qty:
            self.positions[pair] = {"qty": qty, "entry": entry, "sell_anchor": client_id,
                                    "cost_basis_usd": basis, "opened_at": opened_at, "stop_price": stop_price,
                                    "exit_due": exit_due}
        else:
            self.positions.pop(pair, None)
        self.pending.pop(client_id)
        if retry_after:
            self.retry_after[pair] = retry_after
        if fill is None:
            return {**row, "reason": "crypto_order_" + status, "order_status": status}
        self.last_fill = fill
        self._on_fill(pair, pending, fill)
        return {**row, **fill}

    def _on_fill(self, pair, pending, fill):
        """Hook for the optional AI learning book after a confirmed paper fill."""

    def _reconcile_pending(self, now):
        if not self.pending:
            return None
        client_id, pending = next(iter(self.pending.items()))
        if pending.get("check_after", now) > now:
            return {"pair": pending["symbol"], "action": "hold", "reason": "crypto_order_pending"}
        pending["check_after"] = now + _LOOKUP_DELAY
        try:
            order = ({"status": "rejected", "filled_qty": "0"} if pending.get("rejected")
                     else self.client.lookup_order(client_id))
        except CryptoPaperError as exc:
            self.pending[client_id] = self.pending.pop(client_id)
            return self._error_decision(pending["symbol"], pending["side"], exc)
        row = self._settle(pending, order)
        if client_id in self.pending:
            # Give older journaled attempts and other pairs a turn without re-POSTing.
            self.pending[client_id] = self.pending.pop(client_id)
        return row

    def _retry_wait(self, pair, now):
        return pair in self.retry_after and now < self.retry_after[pair]

    def _exit_waiting(self):
        return any(held.get("exit_due") and not held.get("dust")
                   and pair not in self.inventory_restrictions
                   for pair, held in self.positions.items())

    def _exit_retry(self, quote, held, risk_cfg):
        if held and held.get("exit_due") and (self.practice or quote["age_ms"] <= risk_cfg.max_quote_age_seconds * 1000):
            order = {
                "symbol": quote["pair"], "side": "sell", "type": "market", "time_in_force": "ioc",
                "qty": _money(held["qty"]), "price": _money(quote["bid"]), "protective": True,
            }
            if held["exit_due"] == "time_exit_net_nonnegative":
                # Remainder of a break-even exit keeps the fee-inclusive floor.
                floor = break_even_exit_price(held["qty"], position_cost(held))
                if floor is None or floor > quote["bid"]:
                    return None
                order = {"symbol": quote["pair"], "side": "sell", "type": "limit", "time_in_force": "ioc",
                         "qty": _money(held["qty"]), "limit_price": _money(floor), "protective": True}
            return {"action": "sell", "reason": held["exit_due"], "rule": RULE_NAME, "order": order}
        return None

    def _protect(self, quote, held, risk_cfg, now, *, exits_only=False):
        if not self.practice and (quote["age_ms"] > risk_cfg.max_quote_age_seconds * 1000
                or self.inventory_restrictions.get(quote["pair"], (None,))[0] in SELL_REVIEW_STATUSES):
            return None
        if not exits_only or held.get("exit_due") in PROTECTIVE_REASONS:
            retry = self._exit_retry(quote, held, risk_cfg)
            if retry is not None:
                return retry
        policy = exit_policy_from_config(self.config)
        if policy.get("trail_activate_pct"):
            policy["trail_high"] = self._trail_high(quote["pair"], held, policy)
        return protection_decision(quote, held, now=now, time_and_profit=self.ranked, **policy)

    def _trail_high(self, pair, held, policy):
        """Highest bid since entry, persisted once trailing is active so a restart never lowers it."""
        row = self.excursions.get(pair)
        key = (pair, held.get("opened_at"))
        candidates = [value for value in (row["high"] if row else None, self._trail_highs.get(key))
                      if value is not None]
        if not candidates:
            return None
        high = max(candidates)
        try:
            active = high >= Decimal(str(held["entry"])) * (1 + policy["trail_activate_pct"])
        except (ArithmeticError, KeyError, TypeError, ValueError):
            active = False
        if active and high > self._trail_highs.get(key, Decimal(0)):
            self._trail_highs[key] = high
            if self.journal is not None and held.get("opened_at"):
                event_key = "crypto-trail:" + pair + ":" + str(held["opened_at"]) + ":" + _money(high)
                if self.journal.event_by_key(event_key) is None:
                    self.journal.append(RUN_ID, "crypto_paper_trail_high", {
                        "pair": pair, "opened_at": held["opened_at"], "high": _money(high),
                    }, key=event_key, timestamp=self._now().isoformat())
        return high

    def _expire_passive_entries(self, now):
        """Crypto Confirmed Breakout V2: cancel a resting bid entry after 20 s (paper host only).

        The order is re-read by client id first; the cancel is never assumed to
        have worked. _reconcile_pending settles whatever the broker reports
        (canceled, partially filled or filled), so a fill is never orphaned."""
        from .crypto_breakout_v2 import PARAMS
        for client_id, row in list(self.pending.items()):
            if row.get("side") != "buy" or not row.get("passive_entry") or row.get("rejected"):
                continue
            try:
                placed = datetime.fromisoformat(str(row["placed_at"]).replace("Z", "+00:00"))
            except (KeyError, TypeError, ValueError):
                continue
            if (now - placed).total_seconds() < PARAMS.entry_cancel_after_seconds:
                continue
            last = row.get("cancel_requested_at")
            if last is not None and (now - last).total_seconds() < 30:
                continue
            try:
                order = self.client.lookup_order(client_id)
            except CryptoPaperError:
                continue
            if order is None:
                continue
            row["check_after"] = now
            if order.get("status") in _TERMINAL:
                continue
            try:
                outcome = self.client.cancel_order(str(order.get("id") or row.get("broker_order_id") or ""))
            except CryptoPaperError:
                continue
            row["cancel_requested_at"] = now
            if self.journal is not None:
                key = "crypto-paper-entry-cancel:" + client_id + ":" + now.isoformat()
                self.journal.append(RUN_ID, "crypto_paper_entry_cancel_requested", {
                    "client_order_id": client_id, "outcome": outcome, "reason": "passive_entry_timeout",
                }, key=key, timestamp=now.isoformat())

    def _breakout_decision(self, quote, now):
        """Crypto Confirmed Breakout V2 entry: a passive limit buy at the best bid, or a hold."""
        from .crypto_breakout_v2 import PARAMS, RULE_NAME as BREAKOUT_RULE, CryptoBarSource, breakout_signal, spread_pct
        pair = quote["pair"]

        def hold(reason, **extra):
            return {"rule": BREAKOUT_RULE, "pair": pair, "action": "hold", "reason": reason, "order": None, **extra}

        max_age = Decimal(str(getattr(self.config, "crypto_max_quote_age_seconds", 2) or 2))
        if quote["age_ms"] > max_age * 1000:
            return hold("stale_quote")
        spread = spread_pct(quote["bid"], quote["ask"])
        if spread is None or spread > PARAMS.max_spread_pct:
            return hold("spread_too_wide")
        if self.bar_source is None:
            self.bar_source = CryptoBarSource(self.config, clock=self._now)
        bars = self.bar_source.bars(pair, now)
        if not bars:
            return hold("crypto_bars_unavailable")
        signal = breakout_signal(bars[-(PARAMS.bars_needed + 10):])
        if not signal["ok"]:
            return hold(signal["reason"])
        key = (pair, signal["bar_t"])
        attempts = self._breakout_attempts.get(key, 0)
        if attempts > PARAMS.entry_reprices:
            return hold("crypto_breakout_entry_attempts_exhausted")
        self._breakout_attempts = {k: v for k, v in self._breakout_attempts.items() if k[1] >= signal["bar_t"]}
        self._breakout_attempts[key] = attempts + 1
        bid = quote["bid"]
        notional = Decimal(str(getattr(self.config, "crypto_max_symbol_notional_usd", 0) or 0)) or Decimal("500")
        qty = round_qty_down(notional / bid)
        stop_pct = Decimal(str(getattr(self.config, "crypto_stop_pct", 0) or 0))
        stop = round_qty_down(price_stop_bid(bid, stop_pct) if stop_pct else net_stop_bid(bid))
        metrics = {k: v for k, v in signal.items() if k not in {"ok", "reason"}}
        return {"rule": BREAKOUT_RULE, "pair": pair, "action": "buy", "reason": "confirmed_breakout",
                "order": {"symbol": pair, "side": "buy", "type": "limit", "time_in_force": "gtc",
                          "qty": _money(qty), "limit_price": _money(bid), "stop_price": _money(stop),
                          "protective": False, "anchor": signal["bar_t"] + "|" + str(attempts)},
                "fill_context": {"passive_entry": True, "placed_at": now.isoformat(),
                                 "breakout_bar_t": signal["bar_t"], "entry_attempt": attempts + 1,
                                 "signal": metrics}}

    @staticmethod
    def _error_decision(pair, side, exc):
        return {"pair": pair, "action": "hold", "intent": side, "reason": str(exc),
                **({"broker_error": exc.detail} if exc.detail else {})}

    def _context(self, quote):
        """Display-only quote and recent-window detail for the live feed. Never used to decide."""
        try:
            window = [{"t": stamp, "mid": _money(mid)} for stamp, mid in self.history.get(quote["pair"], [])]
            return {
                "bid": _money(quote["bid"]), "ask": _money(quote["ask"]), "mid": _money(quote["mid"]),
                "quote_at": quote["source_at"].isoformat(), "window": window,
            }
        except Exception:
            return {}

    def cycle(self, watch, *, exits_only=False):
        """One pass over a crypto watch. Flag off performs no order work."""
        if getattr(self.config, "crypto_paper_execution_enabled", False) is not True:
            return {
                "enabled": False, "orders_submitted": 0,
                "skipped": "crypto_paper_execution_disabled", "decisions": [],
                "host": PAPER_HOST, "live_execution_supported": False,
            }
        blockers = list(self.config.paper_blockers()) if hasattr(self.config, "paper_blockers") else ["paper_lock_unavailable"]
        if blockers:
            summary = self._disabled("paper_lock")
            summary["blockers"] = blockers
            return summary
        halted, authorized = self._exit_only()
        if halted and not authorized:
            return self._disabled("kill_switch")
        exits_only = exits_only or halted

        now = self._now()
        if self.breakout_v2 and self.pending:
            self._expire_passive_entries(now)
        pending = self._reconcile_pending(now)
        if pending and not self.practice and (not self.catalog_entries or self.pending):
            return {"enabled": True, "orders_submitted": 0, "skipped": None,
                    "decisions": [pending], "host": PAPER_HOST, "live_execution_supported": False}
        risk_cfg = self._risk_cfg()
        limits = self._limits(risk_cfg)
        rows = watch.get("rows") if isinstance(watch, dict) else None
        if not isinstance(rows, list):
            rows = []
        decisions = [pending] if pending else []
        orders = 0
        # Exits first. Exploration proceeds across resolved orders without a count cap.
        quotes = []
        for row in rows:
            # Practice prices from the latest quote fetched this cycle even when
            # the venue's quote is old; the row itself is always freshly read.
            quote = quote_from_row(row, now=now, paper_exploration_enabled=self.practice)
            if quote is None or not self._valid_pair(quote["pair"]):
                decisions.append({"pair": (row or {}).get("pair") if isinstance(row, dict) else None,
                                  "action": "hold", "reason": "quote_unusable"})
                continue
            if quote["pair"] not in self.allowed_pairs():
                decisions.append({"pair": quote["pair"], "action": "hold", "reason": "not_in_watchlist"})
                continue
            previous = self.history.get(quote["pair"], ())
            if self.catalog_entries and previous and quote["source_at"] < datetime.fromisoformat(previous[-1][0]):
                decisions.append({"pair": quote["pair"], "action": "hold", "reason": "out_of_order_quote"})
                continue
            quote["advanced"] = self._remember(quote)
            if quote["pair"] in self.positions:
                self.excursions.observe(quote["pair"], quote["bid"], quote["source_at"].isoformat())
            quotes.append(quote)

        acted = False
        exited = set()
        for quote in quotes:
            if acted and not self.practice and (not self.catalog_entries or self.pending):
                break
            if quote["pair"] not in self.positions:
                continue
            if not self.practice and self._retry_wait(quote["pair"], now):
                continue
            held = self.positions[quote["pair"]]
            decision = self._protect(quote, held, risk_cfg, now, exits_only=exits_only)
            if decision is None:
                continue
            try:
                row = self._submit(decision, quote, limits)
            except CryptoPaperError as exc:
                decisions.append({**self._error_decision(quote["pair"], "sell", exc),
                                  "signal_reason": decision["reason"],
                                  "rule": decision.get("rule"), **self._context(quote)})
                acted = acted or (quote["pair"] not in self.inventory_restrictions and
                                  str(exc) not in {"crypto_exit_dust", "crypto_exit_balance_reserved", "stale_quote"})
                exited.add(quote["pair"])
                continue
            decisions.append({**self._context(quote), **row})
            orders += 1
            acted = True
            exited.add(quote["pair"])

        if self.realized_pnl_unknown:
            decisions.append({"action": "hold", "reason": "crypto_realized_pnl_unknown"})
        practice = self.practice
        if not exits_only and (practice or (not self.realized_pnl_unknown and (not acted or self.catalog_entries)
                                            and not self.pending and not self._exit_waiting())):
            for quote in quotes:
                pair = quote["pair"]
                if pair not in self.entry_pairs():
                    continue
                if not practice and (pair in exited or self._retry_wait(pair, now)
                                     or (pair in self.positions and not self.catalog_entries)):
                    continue
                if pair in self.inventory_restrictions and not practice:
                    decisions.append({"pair": pair, "action": "hold", "reason": "crypto_inventory_review_required"})
                    continue
                blocked = self._entry_block(pair, now)
                if blocked:
                    decisions.append({"pair": pair, "action": "hold", "reason": blocked})
                    continue
                if not practice and self.catalog_entries and (not quote["advanced"] or
                                             self._last_entry_quote.get(pair) == quote["source_at"].isoformat()):
                    decisions.append({"pair": pair, "action": "hold", "reason": "crypto_quote_already_used"})
                    continue
                account_args = {}
                if self.exploration or practice:
                    try:
                        account = self._account_state()
                        account_args = {"account_equity": account["equity"],
                                        "buying_power": account["buying_power"]}
                    except CryptoPaperError as exc:
                        decisions.append(self._error_decision(quote["pair"], "buy", exc))
                        break
                decision = self._breakout_decision(quote, now) if self.breakout_v2 else decide_crypto(
                    quote, [mid for _, mid in self.history.get(quote["pair"], [])][:-1],
                    None,
                    risk_cfg=risk_cfg, exposure=self._exposure(),
                    open_positions=self._position_count(same_pair=pair), realized_pnl=self._risk_pnl(),
                    min_rise=min_rise_from_config(self.config),
                    ranked=self.ranked,
                    practice_notional=self.config.paper_practice_trade_notional if practice else None,
                    **account_args,
                )
                if decision["action"] != "buy":
                    decisions.append({"pair": quote["pair"], "action": "hold", "reason": decision["reason"],
                                      "rule": decision.get("rule"), **self._context(quote)})
                    continue
                try:
                    row = self._submit(decision, quote, limits)
                except CryptoPaperError as exc:
                    decisions.append({**self._error_decision(quote["pair"], "buy", exc),
                                      "signal_reason": decision["reason"],
                                      "rule": decision.get("rule"), **self._context(quote)})
                    if not practice and (not self.catalog_entries or self.pending):
                        break
                    continue
                decisions.append({**self._context(quote), **row})
                orders += 1
                if not practice and (not self.catalog_entries or self.pending):
                    break

        return {
            "enabled": True, "orders_submitted": orders, "skipped": None,
            "decisions": decisions, "host": PAPER_HOST, "live_execution_supported": False,
        }

    def run(self, quote_source, *, max_cycles=None, wait=None):
        """Repeat `cycle` on the caller's clock. `wait` receives poll_seconds."""
        if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
            raise ValueError("max_cycles must be a positive integer")
        completed = 0
        while max_cycles is None or completed < max_cycles:
            self.cycle(quote_source())
            completed += 1
            if max_cycles is not None and completed >= max_cycles:
                break
            if wait is not None:
                wait(max(1.0, float(self.config.poll_seconds)))
        return completed


def _watch_from_reader(config, clock):
    from .crypto_observation import CryptoQuoteReader, CryptoWatchCollector
    collector = CryptoWatchCollector(
        CryptoQuoteReader(config), pairs=config.crypto_watchlist, clock=clock)
    return collector.collect()


def main(argv=None):
    """Standalone paper loop. Does not start unless this module is executed."""
    from .config import Config, ConfigError
    from .journal import Journal
    import sys
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"Crypto paper loop stopped: {exc}", file=sys.stderr)
        return 2
    journal = Journal(config.db_path)
    loop = CryptoPaperLoop(config, journal=journal)
    if config.crypto_paper_execution_enabled:
        from .crypto_discovery import DynamicCryptoWatchCollector
        collector = DynamicCryptoWatchCollector(config, clock=loop.clock, sticky=loop.open_pairs)
        loop.universe = collector.universe
        source = collector.collect
    else:
        source = lambda: _watch_from_reader(config, loop.clock)
    loop.run(source, wait=time.sleep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
