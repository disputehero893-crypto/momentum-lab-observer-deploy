"""Automatic PAPER-ONLY crypto orders from the spot momentum rule.

One cycle looks at the latest crypto watch and may submit at most one order.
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
from .crypto_paper_strategy import RULE_NAME, decide_crypto, min_rise_from_config, quote_from_row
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
    def __init__(self, config, *, journal=None, clock=None, transport=None, client=None):
        self.config = config
        self.journal = journal
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.client = client or CryptoPaperClient(
            config, transport=transport, clock=self.clock)
        # The client journals the order. The loop journals the position book.
        self.history = {pair: [] for pair in CRYPTO_PAPER_PAIRS}
        self.positions = {}
        self.pending = {}
        self.retry_after = {}
        self.realized = Decimal("0")
        self.last_fill = None
        self._load_book()

    def _load_book(self):
        if self.journal is None:
            return
        for event in self.journal.events(event_type="crypto_paper_position"):
            payload = event.get("payload") or {}
            pair = payload.get("pair")
            if pair not in CRYPTO_PAPER_PAIRS:
                continue
            try:
                qty = Decimal(str(payload.get("qty") or "0"))
                entry = Decimal(str(payload.get("entry") or "0"))
                self.realized = Decimal(str(payload.get("realized_pnl") or self.realized))
                if payload.get("retry_after"):
                    self.retry_after[pair] = datetime.fromisoformat(payload["retry_after"])
            except (ArithmeticError, ValueError, TypeError):
                continue
            if qty > 0 and entry > 0:
                self.positions[pair] = {"qty": qty, "entry": entry}
                for key in ("sell_anchor", "exit_due"):
                    if payload.get(key):
                        self.positions[pair][key] = payload[key]
            else:
                self.positions.pop(pair, None)
        for event in self.journal.events(run_id=RUN_ID, event_type="crypto_paper_order_requested"):
            payload = event["payload"]
            order = payload.get("request") or {}
            client_id = order.get("client_order_id")
            if not client_id or order.get("symbol") not in CRYPTO_PAPER_PAIRS:
                continue
            if any(self.journal.event_by_key(prefix + client_id) for prefix in (
                "crypto-paper-position:", "crypto-paper-not-sent:",
            )):
                continue
            rejected = self.journal.event_by_key("crypto-paper-rejected:" + client_id)
            self.pending[client_id] = {
                **(payload.get("context") or {}), **order, "rejected": rejected is not None,
            }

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
        age = getattr(self.config, "crypto_max_quote_age_seconds", None)
        if age is None:
            return base
        return replace(base, max_quote_age_seconds=Decimal(str(age)))

    def _limits(self, risk_cfg):
        return limits_for_risk(risk_cfg, feed=CRYPTO_PAPER_FEED)

    def _exposure(self):
        total = Decimal("0")
        for position in self.positions.values():
            total += position["qty"] * position["entry"]
        return total

    def _remember(self, quote):
        series = self.history.setdefault(quote["pair"], [])
        stamp = quote["source_at"].isoformat()
        if series and series[-1][0] == stamp:
            return
        series.append((stamp, quote["mid"]))
        del series[:-8]

    def _record_position(self, pair, qty, entry, client_order_id, *, realized, anchor=None,
                         exit_due=None, retry_after=None, fill=None):
        if self.journal is None:
            return
        self.journal.append(RUN_ID, "crypto_paper_position", {
            "pair": pair, "qty": _money(qty), "entry": _money(entry) if entry else "0",
            "realized_pnl": _money(realized), "client_order_id": client_order_id,
            "sell_anchor": anchor, "exit_due": exit_due,
            "retry_after": retry_after.isoformat() if retry_after else None,
            **({"fill": fill} if fill else {}),
        }, key="crypto-paper-position:" + client_order_id, timestamp=self._now().isoformat())

    def _risk_state(self, quote):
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
            realized_daily_pnl=self.realized,
            open_positions=len(self.positions),
            feed_age_ms=quote["age_ms"],
            kill_switch=halted,
            seen_order_ids=frozenset(seen),
        )

    def _submit(self, decision, quote, limits):
        order = dict(decision["order"])
        protective = order.pop("protective", False) is True
        anchor = order.pop("anchor", None)
        if decision["action"] == "buy":
            anchor = f"{anchor or ''}|{quote['source_at'].isoformat()}"
        else:
            held = self.positions[quote["pair"]]
            anchor = held.get("sell_anchor") or _money(held["entry"])
        client_id = order["client_order_id"] = _client_id(quote["pair"], decision["action"], anchor)
        if self.journal is not None:
            while self.journal.event_by_key("crypto-paper-not-sent:" + client_id):
                client_id = _client_id(quote["pair"], decision["action"], client_id)
            order["client_order_id"] = client_id
        context = {"reason": decision["reason"], "rule": decision.get("rule"),
                   "stop_price": order.get("stop_price")}
        context.update(decision.get("fill_context") or {})
        pending = {**order, **context}
        try:
            result = self.client.submit_order(
                order, risk_state=self._risk_state(quote), limits=limits, journal=self.journal,
                run_id=RUN_ID, protective=protective, context=context,
            )
        except CryptoPaperError as exc:
            if exc.outcome in {"rejected", "uncertain"}:
                self.pending[client_id] = pending
                if exc.outcome == "rejected":
                    pending["rejected"] = True
                    self._settle(pending, {"status": "rejected", "filled_qty": "0"})
            raise
        self.pending[client_id] = pending
        return self._settle(pending, result["order"])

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
        pnl = Decimal(0)
        exit_due = None
        if side == "buy":
            if held is not None:
                return {**row, "reason": "crypto_order_position_mismatch"}
            qty, entry = filled, price
        else:
            if held is None or filled > held["qty"]:
                return {**row, "reason": "crypto_order_position_mismatch"}
            qty, entry = held["qty"] - filled, held["entry"]
            pnl = (price - entry) * filled
            exit_due = reason if qty else None
        retry_after = self._now() + _RETRY_DELAY if filled == 0 else None
        fill = None
        if filled:
            fill = {"pair": pair, "action": side, "side": side, "reason": reason, "rule": row["rule"],
                    "qty": _money(filled), "price": _money(price), "client_order_id": client_id,
                    "order_status": status}
            if side == "buy":
                fill["stop_price"] = pending.get("stop_price")
            else:
                fill.update(entry_price=_money(entry), pnl=_money(pnl))
        self._record_position(pair, qty, entry, client_id, realized=self.realized + pnl,
                              anchor=client_id, exit_due=exit_due, retry_after=retry_after, fill=fill)
        self.realized += pnl
        if qty:
            self.positions[pair] = {"qty": qty, "entry": entry, "sell_anchor": client_id,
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

    def _exit_retry(self, quote, held, risk_cfg):
        if held and held.get("exit_due") and quote["age_ms"] <= risk_cfg.max_quote_age_seconds * 1000:
            return {"action": "sell", "reason": held["exit_due"], "rule": RULE_NAME, "order": {
                "symbol": quote["pair"], "side": "sell", "type": "market", "time_in_force": "ioc",
                "qty": _money(held["qty"]), "price": _money(quote["bid"]), "protective": True,
            }}
        return None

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

    def cycle(self, watch):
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
        if self.journal is not None:
            try:
                halted = self.journal.kill_switch().get("enabled") is not False
            except Exception:
                halted = True
            if halted:
                return self._disabled("kill_switch")

        now = self._now()
        pending = self._reconcile_pending(now)
        if pending:
            return {"enabled": True, "orders_submitted": 0, "skipped": None,
                    "decisions": [pending], "host": PAPER_HOST, "live_execution_supported": False}
        risk_cfg = self._risk_cfg()
        limits = self._limits(risk_cfg)
        rows = watch.get("rows") if isinstance(watch, dict) else None
        if not isinstance(rows, list):
            rows = []
        decisions = []
        orders = 0
        # Exits first, then at most one new buy.
        quotes = []
        for row in rows:
            quote = quote_from_row(row, now=now)
            if quote is None or quote["pair"] not in CRYPTO_PAPER_PAIRS:
                decisions.append({"pair": (row or {}).get("pair") if isinstance(row, dict) else None,
                                  "action": "hold", "reason": "quote_unusable"})
                continue
            if quote["pair"] not in tuple(getattr(self.config, "crypto_watchlist", ()) or ()):
                decisions.append({"pair": quote["pair"], "action": "hold", "reason": "not_in_watchlist"})
                continue
            self._remember(quote)
            quotes.append(quote)

        acted = False
        for quote in quotes:
            if acted:
                break
            if quote["pair"] not in self.positions:
                continue
            if self._retry_wait(quote["pair"], now):
                continue
            held = self.positions[quote["pair"]]
            decision = self._exit_retry(quote, held, risk_cfg) or decide_crypto(
                quote, [mid for _, mid in self.history.get(quote["pair"], [])][:-1],
                held, risk_cfg=risk_cfg,
                exposure=self._exposure(), open_positions=len(self.positions),
                realized_pnl=self.realized, min_rise=min_rise_from_config(self.config),
            )
            if decision["action"] != "sell":
                decisions.append({"pair": quote["pair"], "action": "hold", "reason": decision["reason"],
                                  "rule": decision.get("rule"), **self._context(quote)})
                continue
            if quote["age_ms"] > risk_cfg.max_quote_age_seconds * 1000:
                continue
            try:
                row = self._submit(decision, quote, limits)
            except CryptoPaperError as exc:
                decisions.append({**self._error_decision(quote["pair"], "sell", exc),
                                  "signal_reason": decision["reason"],
                                  "rule": decision.get("rule"), **self._context(quote)})
                acted = True
                continue
            decisions.append({**self._context(quote), **row})
            orders += 1
            acted = True

        if not acted and not any(row.get("exit_due") for row in self.positions.values()):
            for quote in quotes:
                if quote["pair"] in self.positions or self._retry_wait(quote["pair"], now):
                    continue
                decision = decide_crypto(
                    quote, [mid for _, mid in self.history.get(quote["pair"], [])][:-1],
                    None, risk_cfg=risk_cfg, exposure=self._exposure(),
                    open_positions=len(self.positions), realized_pnl=self.realized,
                    min_rise=min_rise_from_config(self.config),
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
                    break
                decisions.append({**self._context(quote), **row})
                orders += 1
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
    loop.run(lambda: _watch_from_reader(config, loop.clock), wait=time.sleep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
