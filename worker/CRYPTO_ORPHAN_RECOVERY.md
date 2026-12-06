# Recovering the hosted paper crypto journal

The Round 3 migration at `control-plane/migrations/20261205_reconcile_crypto_orphans.sql` covers these commands and receipts. Install it if it is absent from the paper project. The running Render worker owns the mounted journal and suppresses all order work and resume for the recovery cycle. Use an authorized server-side or SQL session for the commands below and substitute the worker's existing `OWNER_USER_ID`.

1. Queue the ordinary halt and verify `/health.kill_switch.enabled=true`, `/health.kill_switch.flatten_requested=false` and `/health.crypto_exits_only=false`. Keep other clients idle on the same paper account until reconciliation completes. Emergency flatten follows its separate procedure. Open crypto orders anywhere in the account prevent corrections. The worker verifies order and inventory state twice, but its reads cannot lock out external users of the same account.

   ```sql
   insert into public.paper_commands (id, owner_id, kind, nonce, status)
   values (gen_random_uuid(), '<owner uuid>', 'halt_new_entries', gen_random_uuid(), 'queued')
   returning id;
   ```

2. Queue a preview. Wait for `paper_commands.status='acknowledged'` and `result.outcome='preview'`. The result contains `pending_request_count`, order proof, position dispositions and `realized_pnl_unknown_event_seqs`. The sequence list uses the same journal replay as the order loop. `unattributed_realized_loss_usd` is a signed USD string, with `"0"` when there is no historical loss left unitemized. A negative residual continues to count against daily risk after UTC rollover. The separately attested unknown-P&L debit is scoped to the UTC day of apply. `/health.crypto_reconciliation_status` reports the current processing outcome. Durable history remains in `paper_commands.result`, `paper_events` and the worker log.

   ```sql
   insert into public.paper_commands (id, owner_id, kind, nonce, status, request_payload)
   values (gen_random_uuid(), '<owner uuid>', 'reconcile_crypto_orphans',
           gen_random_uuid(), 'queued', '{"dry_run":true}')
   returning id;
   ```

3. Read the evidence for each request. A request is `eligible_not_sent` only when the client-ID lookup is a genuine HTTP 404, fully paginated all-status order history has neither a matching ID nor an unidentified order in the window, and the completed FILL history contains no unaccounted fill for the pair. The worker checks each window from five minutes before request time to one day after it. It uses the order-ID cursor for full order pages and filters account-level FILL pages locally because the FILL endpoint does not support symbol filtering. Lost or conflicting evidence remains `missing_needs_confirmation`. A 404 alone does not prove the submission never routed. Alpaca recommends checking the broker dashboard and getting confirmation for a timed-out submission. The worker's bounded proof is the application threshold for this administrative paper recovery. A case that fails it requires independent investigation. Run a fresh preview after 15 minutes or any change to the halt. [Alpaca orders](https://docs.alpaca.markets/us/reference/getallorders-1) · [FILL history](https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1) · [Timeout guidance](https://docs.alpaca.markets/us/docs/working-with-orders#faq)

   The December 5 read-only paper-account check returned the ETH order for `symbols=ETH%2FUSD`. The reference lists slashless examples, and that form returned an empty result in the same check. The worker sends the canonical pair `ETH/USD` through query encoding. To trust the filter, the worker looks for every matching journal acknowledgment in the scan window. Without an in-window acknowledgment, the filtered list must agree with a bounded, symbol-unfiltered crypto scan. A missing acknowledgment or a failed cross-check produces `order_history_filter_unverified` and the request stays ineligible. [Alpaca orders](https://docs.alpaca.markets/us/reference/getallorders-1)

4. Queue the apply using only IDs with `eligible_not_sent` in that fresh preview. List a pair in `adopt_broker_qty` only if its report has `fee_adoption` evidence and you attest the delta as a buy-side coin fee or rounding adjustment. An empty ID or pair list attests nothing. The worker rechecks the actual broker evidence, locks the journal update to the same halt receipt and refuses to adopt changed or ineligible balances.

   ```sql
   insert into public.paper_commands (id, owner_id, kind, nonce, status, request_payload)
   values (gen_random_uuid(), '<owner uuid>', 'reconcile_crypto_orphans',
           gen_random_uuid(), 'queued', jsonb_build_object(
             'dry_run', false,
             'preview_command_id', '<preview UUID>',
             'eligible_not_sent_ids', jsonb_build_array('<eligible paper client order ID>'),
             'adopt_broker_qty', jsonb_build_array('ETH/USD')
           ))
   returning id;
   ```

   For a confirmed outside holding, add `'ignore_broker_excess', jsonb_build_array('<pair>')` to the payload for pairs reported as `broker_excess_review_required`. The apply must see the same journal quantity, broker quantity, and reserved amount. Known excess below the broker minimum is classified as `broker_dust_ignored` automatically. For unexplained P&L, review the preview's source sequences and add `'acknowledge_unknown_pnl', true, 'unknown_pnl_loss_debit_usd', '75.00'` using your attested USD amount of at least $75. The amount applies as a loss debit on the UTC day of apply. Same-day gains cannot offset it. A newly detected anomaly or a changed sequence set requires a fresh preview.

5. Verify `result.outcome='applied'`, `result.orders_placed=0`, and `/health.kill_switch.enabled=true`. A downward fee adjustment of at most 0.30% plus one venue increment preserves the recorded entry and basis. Broker excess stays reserved outside the strategy. The pair remains closed to new buys pending verified clearance, and protective sells use only the journaled amount and available balance after the reserve. Other pairs can proceed through their normal gates after resume. An unexplained broker-flat correction records unknown P&L, so obtain a fresh preview before acknowledging newly created sequences. Review both `remaining_review_required` and `protective_exits_review_required`. If a database acknowledgment is lost, the same command republishes the receipt without repeating journal corrections or debits.

6. Inspect `pending_protective_exits` and `protective_exit_assessment` in the apply report. They show pair, currently observed available units, stop, bid and quote freshness. A fresh bid at or below the active stop can cause a protective paper sell when authorized. An unavailable quote leaves that assessment unknown. The December 5 paper-account check reported `0.59075849 ETH` available against `0.591645959 ETH` gross at $1,690.20. The difference is about 0.15%, consistent with the published tier-one maker fee. Adopting the observed quantity, if the fresh evidence agrees, preserves approximately $1,000 basis. The tighter modeled 1% net-loss bid threshold is about $1,680.01 using the reviewed sell fee. The actual account result and quote determine whether an exit is due. [Alpaca crypto fees](https://docs.alpaca.markets/us/docs/crypto-fees)

7. Choose one control action. To keep all orders halted, leave the latch in place. An applied report with `protective_exits_review_required=false` and `remaining_order_count=0` allows `resume_crypto_exits`. An isolated broker excess can leave `remaining_review_required=true` while eligible owned exits can proceed. Verify `/health.kill_switch.enabled=true`, `/health.crypto_exits_only=true` and the command acknowledgment. A later halt or recovery receipt revokes this scoped authority.

   ```sql
   insert into public.paper_commands (id, owner_id, kind, nonce, status)
   values (gen_random_uuid(), '<owner uuid>', 'resume_crypto_exits', gen_random_uuid(), 'queued')
   returning id;
   ```

   When the applied result and risk state are reviewed and you intend to resume normal entries, queue a fresh `resume_entries`. Verify `/health.kill_switch.enabled=false`, `/health.crypto_exits_only=false`, a matching paper review hash, and the normal order gates. A resume created at or before the latest reconciliation receipt is superseded.

   ```sql
   insert into public.paper_commands (id, owner_id, kind, nonce, status)
   values (gen_random_uuid(), '<owner uuid>', 'resume_entries', gen_random_uuid(), 'queued')
   returning id;
   ```

If `/health.crypto_reconciliation_status` reports `crypto_reconciliation_schema_missing`, finish the migration and allow the Data API schema cache to refresh. The worker permits ordinary resume during a verified empty old-schema queue. When it cannot prove the queue is empty, it leaves the halt in force. For a persistent `reconcile_channel_unavailable`, restore access to the owner-scoped command channel, then check the result and queue a fresh resume. Avoid editing the hosted journal or bypassing the latch.
