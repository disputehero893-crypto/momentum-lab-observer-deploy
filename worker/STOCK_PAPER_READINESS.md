# Paper stock readiness

The hosted worker uses one activity import and one independent rescan over identical bounds. It compares both exhausted results and reconciles equity quantities against the bound Alpaca paper account before certifying costs. The same certified ledger drives the stock gate, health status and candle diagnostics. Alpaca paper omits regulatory fees. The worker uses any `FEE` rows the paper venue actually reports and treats incomplete fee coverage as unknown. [Alpaca paper trading](https://docs.alpaca.markets/us/docs/paper-trading) · [Trading API activities](https://docs.alpaca.markets/us/reference/getaccountactivities-2)

## Configure the accounting window

1. Read the bound paper account's `created_at` using `GET /v2/account` on `https://paper-api.alpaca.markets`. Set `ACCOUNTING_HISTORY_START` to one second before the earlier of that timestamp and the current New York session's midnight, expressed as UTC RFC 3339. Keep this anchor across sessions. An anchor after account creation requires proven opening lots or the existing flat-account proof. [Paper account endpoint](https://docs.alpaca.markets/us/reference/getaccount-1)
2. Set `ACCOUNTING_BASELINE_AUTO=true` and leave `ACCOUNTING_BASELINE_PATH` unset for that pre-creation anchor. An exhausted, unblocked activity scan with the bound account creation timestamp establishes empty opening lots even if the account has since traded. Historical coverage and broker positions must still reconcile. If account creation evidence is missing, use a verified account-bound `ACCOUNTING_BASELINE_PATH` or the existing flat-account proof.
3. Keep `ACCOUNTING_COST_POLICY=actual`. Two complete, identical scans and matched inventory can certify zero reported equity fees when the paper broker sends no regulatory `FEE` rows. Unsupported fee activity or incomplete scans still block. Keep the same journal and bound paper credentials. Recompute `Config.from_env().review_hash()` against the final environment and approve the resulting `PAPER_REVIEWED_CONFIG_HASH`. ACCOUNTING_HISTORY_START and ACCOUNTING_BASELINE_AUTO change the hash.
4. Verify `/health.stock_strategy.ledger.ready=true` and inspect `as_of` and `blockers` during regular hours. `accounting_history_start_missing`, `opening_inventory_unproven`, `activity_rescan_*`, `equity_positions_do_not_reconcile`, and `coverage_stale` require different fixes. A journal/database or cloud logging problem also needs attention if it persists.

## Validate a stock session

- Use `serve-paper`, `DAY_TRADE_PROFILE=small_cap_candle_patterns_iex_v1`, `DAY_TRADE_DATA_PROVIDERS_ENABLED=true`, IEX and a verified float source. Watch `day_trade_session.scan`, `entry_blockers`, and `candle_decisions`. A passing scanner pick only admits candle evaluation. Missing float, incomplete bars, weak pattern confirmation, stale receipts, a working equity order, the kill switch, and risk checks can legitimately block a buy. For Monday use the ordinary candle policy with `PAPER_EXPLORATION_ENABLED=false` if you want to preserve the strategy's price and volume filters.
- The normal buy window ends at 3:30 p.m. ET and flatten starts at 3:50 p.m. ET. Early-close sessions move both cutoffs. In ordinary mode each cycle reads up to nine symbols, with held symbols first and remaining symbols in the scanner's rank order. The engine records the actual candle receipt time and rejects stale signals. Keep polling near the default five seconds and verify provider and batch latency is below the existing freshness windows.
- The real candle engine, paper adapter and actual certified ledger path are covered together against an invented Monday fixture. The fixture sends one paper limit buy only after the setup qualifies. Actual Monday trading still depends on fresh IEX data, a qualified setup, reconciled accounts and open gates.

### Free float screening

Keep the default `DAY_TRADE_FLOAT_MODE=legacy` for rollout. Treat `sec_outstanding` as opt-in for verification runs. In the reported November 25 through December 4 scanner sample, EDGAR established a bound for 2 of 29 symbols and both exceeded 20 million. The sample produced zero eligible entries. Missing qualifying periodic filings and later filings that supersede the bound accounted for most skips. The small-cap path still needs a verified float source to admit orders.

For an EDGAR verification run, supply `SEC_EDGAR_USER_AGENT` containing your organization and a contact email, and leave `DAY_TRADE_FLOAT_FACTS_JSON` empty. This reviews the source and verification policy once. The runtime facts and contact string do not enter the hash. The legacy operator facts remain hashed because manually supplied values can authorize a candidate directly. FMP currently lists its Basic float endpoint for a limited set of 87 symbols. A free key does not establish float coverage for arbitrary gainers. [FMP pricing and endpoint coverage](https://site.financialmodelingprep.com/pricing-plans)

The SEC path matches the directory ticker to the issuer's common ticker and a noncustom, entire-entity `dei:EntityCommonStockSharesOutstanding` fact. Same-root warrants, units, and rights can accompany the common ticker. Another common class or ambiguous suffix leaves issuer identity unverified. [Nasdaq suffixes](https://www.nasdaqtrader.com/content/technicalsupport/specifications/dataproducts/nasdaqfifthcharactersuffixlist.pdf) · [NYSE symbology](https://www.nyse.com/publicdocs/nyse/data/NYSE_Symbology_Spec.pdf)

A verified 10-K or 10-Q cover date may be up to 135 calendar days old. Check every submission from the cover date through the scan date. An S-1, S-3, 424B prospectus or 8-K with Item 3.02 in that interval invalidates the bound pending a newer qualifying fact. Clearly routine 8-K items can coexist with the bound. Missing item codes, potentially capital-changing or otherwise ambiguous filings, and same-day share facts do not authorize a trade. The adapter takes the larger value when it finds a nearby balance-sheet share count. The stock gate still requires a bound strictly below 20 million. Filing publication can lag actual issuance. [EDGAR APIs](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) · [SEC 8-K item definitions](https://www.sec.gov/submit-filings/filer-support-resources/how-do-i-guides/understand-automated-conformance-rules-edgar-data-fields)

Check `/health.day_trade_session.scan.float_provider.skip_reasons` for a distinct candidate count by reason from the last scan. `sec_scan_evidence_pending` can reflect the rotating request budget. `sec_dilutive_filing_after_cover` requires a newer filing to re-establish the bound. The SEC hosts have an 8,000,000-byte streamed response limit. The other data providers retain their 2,000,000-byte limit. [SEC fair access](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)

## Read candle outcomes

Every evaluated 1-minute or 5-minute decision is journaled with its candle time, pattern diagnostics and order outcome. The service-role logger mirrors individual rows into `paper_events` in bounded batches. It resumes after a cloud timeout or restart using stable event keys and a persistent checkpoint. Check logs for `paper candle-decision logging failed` and `/health.day_trade_session.errors` for `candle_decision_journal_unavailable`. The existing journal disk reserve still protects the volume.

```sql
select occurred_at, payload->>'symbol' as symbol, payload->>'timeframe' as timeframe,
       payload->'reasons' as reasons, payload->'pattern_reasons' as pattern_reasons,
       payload->>'outcome' as outcome, payload->'entry_blockers' as entry_blockers
from public.paper_events
where kind = 'signal_evaluated' and event_key like 'candle:%'
order by occurred_at desc
limit 100;
```

An ordinary full equity session has up to 390 one-minute and 78 five-minute evaluations per continuously tracked symbol, so nine symbols produce up to about 4,200 rows. Exploration with 20 mover symbols and one held symbol can approach 9,800. Accepted one-minute setups suppress some five-minute evaluations. Rotating names, historical candle loads, or worker restarts can add rows. Separately, one durable heartbeat event every five seconds can produce 17,280 rows per 24 hours. Set a retention budget for diagnostic candles and redundant heartbeat events before sustained operation. A 30-session hot window is roughly 126,000–294,000 candle rows at those steady counts. Archive before deleting diagnostics, preserve command, recovery and fill audit events, and measure row bytes and query latency before considering partitioning.
