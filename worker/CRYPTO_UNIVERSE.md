# Paper crypto universe, selection and risk

The paper broker catalog in `momentum.crypto_discovery.PaperCryptoUniverse` is the single source of active, tradable USD spot symbols and instrument precision. The market-data reader uses Alpaca's free US quotes and snapshots. The account, asset, position and order adapters keep their exact paper trading origin. The quote mirror is display data and cannot authorize orders.

| `CRYPTO_UNIVERSE_MODE` | `PAPER_EXPLORATION_ENABLED` | Buy scope |
|---|---|---|
| `static` | `false` | Reviewed `CRYPTO_WATCHLIST` from the existing BTC/USD, ETH/USD and SOL/USD candidates. |
| `static` | `true` | Active tradable USD pairs from the same paper catalog. |
| `dynamic` | Either | Up to three ranked buy candidates from the same catalog. Exploration does not override this scope. |

Catalog modes quote every discovered pair and also quote held or pending pairs that leave the catalog. A return to static still watches durable holdings and pending requests. Those symbols can be reconciled and reduced without expanding the configured static buy scope. `CRYPTO_PAPER_EXECUTION_ENABLED=false` disables order execution, including automatic protective exits. Stop new buys through the paper control if positions still need management.

The fee, daily-loss, admission and protective policies are included in `Config.review_hash()` when crypto execution is enabled, including for static. Rankings and ordinary venue data do not alter the reviewed hash. Any old crypto hash from PR #81 or the previous recovery patch needs a new review. The optional large-cap pause keeps its separate operational meaning.

## Dynamic mode

The stock and crypto observation blocks run independently within each worker cycle. A failed stock snapshot or ledger cannot erase crypto ranking authority. The worker waits 60 seconds between a completed rank attempt and its next attempt. It requests snapshots in 50-pair batches and ranks up to a 300-pair catalog. An oversized catalog leaves all-pair quote observation available, but ranking and new ranked entries are disabled. The last successful rank is valid for 120 seconds starting at completion, including across a temporary failed or empty snapshot response. A successful result with data and zero eligible symbols replaces the preceding result. Review `latest_cycle.crypto_scan` in `/api/state` for the rank time, current selected names, retained-rank indicator, safe error code and HTTP status when known.

Rank factors are 40% momentum, 20% volume, 20% tighter spread and 20% volatility. The minute move receives twice the weight of the move since the last daily close. Active pairs need a recent quote and minute bar, last complete-day dollar volume of at least $50,000, spread no wider than 25 bps and positive movement in at least one window. The last complete-day value is a liquidity proxy. The order loop still needs the reviewed momentum, a fresh quote and enough risk and notional room. A worker that repeatedly spends longer than the momentum window between quotes will correctly skip new ranked entries. Check quote cadence and source ages rather than extending the price evidence window silently. [Alpaca US crypto snapshots](https://docs.alpaca.markets/us/reference/cryptosnapshots-1)

The 25 bps ranked cap also applies at buy submission, using the current bid and the larger of the current ask and the rounded buy limit. Set `CRYPTO_ENTRY_MAX_SPREAD_BPS=10` to try a tighter paper policy. Dynamic ranking and submission both use the override. It also applies at submission in static mode when set. The review hash includes the effective cap, the existing net stop and the ranked net take-profit. Protective sells remain available when the entry spread is too wide.

## Fee and spread sensitivity

At 0.25% taker fees per side, the proceeds factor after both fees is 0.99500625. Relative to an ask-priced fill, the stop bid is 0.503% lower and the target bid is 1.507% higher. Under a driftless, continuous bid-price model with no time exit, the chance of hitting the upper barrier first is the starting bid’s distance above the lower barrier divided by the full barrier width. [Alpaca crypto spot fees](https://docs.alpaca.markets/us/docs/crypto-fees) · [MIT OpenCourseWare on barrier hitting probabilities](https://ocw.mit.edu/courses/15-450-analytics-of-finance-fall-2010/resources/mit15_450f10_handout01/)

| Quoted spread | Distance from current bid to stop | Target first | Expected net return at the two barriers |
| --- | --- | --- | --- |
| 10 bps | 0.404% | 20.06% | −0.599% |
| 25 bps | 0.254% | 12.61% | −0.748% |

The 50% break-even rate applies to exactly +1% and −1% realized outcomes. Time exits, stale quotes, fees that differ from the estimate, partial fills, and slippage can change realized outcomes. The fee-and-spread baseline still requires a measured momentum edge.

Test the 10 bps cap before testing a volatility-scaled stop. Tighter entry quotes directly reduce spread cost and may reduce eligible opportunities. A wider stop increases the chance of reaching the target at the cost of a larger losing outcome, leaving the driftless model's expected return unchanged. Its paper test would need fresh, complete one-minute ranges and smaller order sizes where necessary to retain the $25 planned-loss ceiling. The worker keeps the existing reviewed stop while that alternative is untested.

## All-mode protection

The absolute crypto ceilings are $25 planned loss per order, $75 daily loss, $1,000 order notional and $1,000 aggregate exposure. More than one buy may fill in an eligible exploration cycle only while there is fresh broker evidence and room under the same caps. Known rejected sells and an unsellable dust position must not freeze unrelated exits or buy candidates once reconciled. An ambiguous submission still needs client-ID and broker-history reconciliation. A manual halt blocks every buy. An owner-authorized exit-only permit allows eligible protective sells while leaving the halt set. Full resume is a separate owner action.

Confirm the broker's net asset quantity, the minimum increment, and the actual position available to sell. Fill quantity alone is gross. Paper buys can receive less of the asset after fees. Protective sales are bounded by available quantity and rounded down. An amount below the venue minimum is journaled and shown as dust. Review `CRYPTO_ORPHAN_RECOVERY.md` for the authenticated recovery paths and evidence requirements. Never substitute a fabricated fill or infer an actual exit from a missing order.
