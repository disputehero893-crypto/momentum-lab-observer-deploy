# Automatic paper crypto orders

Paper only. The bot can buy and sell spot crypto by itself when every gate is open. With `CRYPTO_PAPER_EXECUTION_ENABLED` left false, the observer does what it does today and this loop does not place an order.

The equity strategy is an intraday bull flag. It needs a New York session, a $2–$20 price, float, and a news catalyst. Crypto quotes are a bid and an ask, and the market runs all week, so that rule does not fit. The crypto rule is the smaller version of the same idea.

## Rule (`crypto_spot_momentum_v1`)

Long only. No shorts. At most one order each cycle.

- Remember the last few mids for each pair on the watchlist (`BTC/USD`, `ETH/USD`, `SOL/USD`).
- **Buy** when the newest mid is at least `CRYPTO_MOMENTUM_MIN_RISE_PCT` (default 0.50, meaning 0.50%) above the mid from three quotes earlier, and each step in between was flat or higher. The order is a limit buy at the ask, `time_in_force=gtc`, with a fractional quantity. The setting is in `review_hash()` only when crypto paper execution is on and the value is not 0.5.
- Size comes from the existing risk settings: the smaller of the max notional and a 1% stop against `per_trade_risk`. The shared risk screen still has to pass (exposure, daily loss, open positions, quote age, kill switch).
- **Sell** the whole position when the mid falls to 1% under the entry. That order is a market sell with `time_in_force=ioc`. It still needs the paper lock and a clear kill switch.
- A wide spread (more than the existing basis-point cap) or a quote older than the existing quote-age cap is skipped. The stock rule's five-cent spread cap is not used; it would reject every normal Bitcoin quote.
- Weekend and overnight quotes are allowed. Crypto does not use the equity session clock.

Orders go only to `https://paper-api.alpaca.markets/v2/orders`. The live host is refused by the order client.

## Recovering a previously attempted paper sell

An acknowledged or partially filled order stays pending until Alpaca reports a terminal state. A terminal partial fill reduces the paper book by the actual filled amount. A definite rejection or a zero-fill terminal result permits a fresh attempt after a 60-second pause. A timeout or missing lookup result stays pending, with new crypto orders held while the worker reconciles the existing client ID.

1. While the paper worker is halted, back up its SQLite journal and stop the sole writer before making a local correction. Inspect the ETH/USD request IDs in `crypto_paper_order_requested` and their acknowledgement or rejection records. Look up each unresolved ID in Alpaca **Paper Trading** and check paper positions, open orders, and fill activity for ETH/USD. If Alpaca reports a routed order, keep its journal record and let the worker reconcile it. A lookup returning 404 after a timeout needs confirmation from Alpaca before a replacement.
2. Compare the broker's sellable ETH quantity and actual entry fills with the local `crypto_paper_position` row. An old buy acknowledgement may have been recorded as a fill. Crypto fees can also reduce the amount available to sell. Before making the correction below, confirm how much belongs to the worker and that no open order reserves those units. A flat broker position can be recorded as a zero-quantity correction.
3. For each lookup miss that Alpaca confirms was never routed, append a `crypto_paper_order_not_sent` event to the halted worker's existing journal. This records the operator decision and allows a new sell client ID. Leave the original request rows in place. Use only verified paper order IDs.

```python
# Run in the worker environment against its configured paper SQLite journal.
from momentum.config import Config
from momentum.journal import Journal

cfg = Config.from_env()
assert cfg.mode == "paper"
journal = Journal(cfg.db_path)
assert journal.kill_switch()["enabled"] is True
client_id = input("Paper client order ID confirmed never routed: ").strip()
request = journal.event_by_key("crypto-paper-request:" + client_id)
assert request and request["payload"]["request"]["symbol"] == "ETH/USD"
assert request["payload"]["request"]["side"] == "sell"
assert journal.event_by_key("crypto-paper-ack:" + client_id) is None
journal.append("crypto-paper", "crypto_paper_order_not_sent",
               {"client_order_id": client_id, "reason": "operator_broker_confirmed_not_routed"},
               key="crypto-paper-not-sent:" + client_id)
```

4. A corrected request ID alone becomes eligible for a new sell when a fresh quote triggers the strategy. To correct quantity or explicitly carry forward the confirmed ETH exit, use this separate append in the same halted environment after inspecting all of the original sell IDs. Use a new operator ticket ID for each correction. The append captures operator intent and has no fill payload.

```python
from decimal import Decimal

rows = journal.events(event_type="crypto_paper_position")
last = next(row["payload"] for row in reversed(rows) if row["payload"]["pair"] == "ETH/USD")
qty = Decimal(input("Verified worker-owned, sellable paper ETH (round down to 9 decimals): "))
assert qty.is_finite() and 0 <= qty <= Decimal(last["qty"])
assert qty.as_tuple().exponent >= -9
entry = Decimal(input("Broker-confirmed entry price: ")) if qty else Decimal("0")
assert entry.is_finite() and (entry > 0 if qty else entry == 0)
retry = bool(qty) and input("Carry forward the verified exit? Type yes: ").strip() == "yes"
ticket = input("Operator correction ticket ID: ").strip()
assert ticket
journal.append("crypto-paper", "crypto_paper_position", {
    "pair": "ETH/USD", "qty": format(qty, "f"), "entry": format(entry, "f"),
    "realized_pnl": rows[-1]["payload"].get("realized_pnl", "0"),
    "sell_anchor": last.get("sell_anchor") or format(Decimal(last["entry"]).normalize(), "f"),
    "exit_due": "operator_verified_exit_retry" if retry else None,
    "reason": "operator_broker_verified_position_correction",
}, key="crypto-paper-operator-position:" + ticket)
```

5. Restart the worker on its paper configuration and use the authenticated paper resume procedure once the command channel and account have been checked. The worker reconciles routed orders by their original IDs. A carried-forward exit still requires a fresh quote, a clear kill switch, and the paper lock. See [Paper resume](PAPER_RESUME.md).

## Where it runs

The observer calls this once per cycle, after it has already collected the crypto watch. `serve-observe` keeps stock orders off (`execute=False`). `serve-paper` is that same cycle and may submit stock orders when the equity gates are open. The crypto step is skipped entirely when the flag is false, and a crypto failure does not fail the stock cycle. Both paths use the same journal kill switch and `paper_blockers()`.

`python -m momentum.crypto_paper_loop` runs the same cycle on a timer. Do not start it beside `serve-paper` or `serve-observe`. One process, one journal, one loop.

## How the reviewed hash is produced

Do not paste a hash from this repository. The worker computes it from the environment it is actually running with:

`Config.from_env().review_hash()`

That is the same value `Config.public()["paper_configuration_hash"]` shows. Set `PAPER_REVIEWED_CONFIG_HASH` to that hex string in the server environment. Turning `CRYPTO_PAPER_EXECUTION_ENABLED` on changes the hash, because the hash then includes the paper host, the crypto pairs, and `gtc`/`ioc`. A hash taken while the flag was off will not match.

## Env names that would have to be set to arm it

Names only. This pull request does not set them.

- `CRYPTO_PAPER_EXECUTION_ENABLED`
- `CRYPTO_WATCHLIST`
- `PAPER_TRADING_ENABLED`
- `PAPER_REVIEWED_CONFIG_HASH`

`MOMENTUM_MODE`, `ALPACA_API_KEY`, and `ALPACA_SECRET_KEY` stay the paper values already used for quotes. The order path reads those same key names and still refuses the live trading host.

## Entry and exit policy keys (paper only)

All keys are optional env settings read by `Config.from_env`. Defaults keep the
legacy rules. Once any key is active, all eight are part of `review_hash()`
(`crypto_paper_orders.entry_exit_policy`), so `PAPER_REVIEWED_CONFIG_HASH` must
be recomputed. Stacking defaults to off: a held position or a pending/unsettled
buy for a symbol blocks another buy (`crypto_position_open`).

| Key | Default | Meaning |
|---|---|---|
| `CRYPTO_STACKED_ENTRIES_ENABLED` | `false` | `true` allows scale-in on a held or pending symbol |
| `CRYPTO_MIN_ENTRY_SPACING_MINUTES` | `0` (off) | minutes between filled entries on one symbol (`crypto_entry_spacing`) |
| `CRYPTO_MAX_SYMBOL_NOTIONAL_USD` | `0` (off), max 1000 | cap on open cost basis + pending buys + new order per symbol (`crypto_symbol_notional_cap`) |
| `CRYPTO_STOP_COOLDOWN_MINUTES` | `0` (off) | no new buy on a symbol this long after a `stop_hit` (`crypto_stop_cooldown`) |
| `CRYPTO_STOP_PCT` | `0` (legacy net stop, about 0.5% of price) | price stop as a fraction of entry (`0.02` = 2%) |
| `CRYPTO_TARGET_PCT` | `0` (legacy net +1% take-profit) | price target as a fraction of entry (`0.04` = 4%), exits as `take_profit` |
| `CRYPTO_RISK_PER_TRADE_USD` | `0` (off), max 25 | sizes each entry so a stop-out loses about this much net of fees |
| `CRYPTO_MAX_HOLD_MINUTES` | `0` (ranked 900 s hard exit), max 1440 | maximum hold exit |

Entries stay taker (limit IOC at the ask) and exits stay market IOC. The
break-even timed exit (`time_exit_net_nonnegative`, 300 s) is unchanged.
