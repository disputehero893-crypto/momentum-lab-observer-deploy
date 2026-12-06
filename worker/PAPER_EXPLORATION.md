# Paper exploration and shared Gemini learning

## Purpose

`PAPER_EXPLORATION_ENABLED=true` selects the broader paper-only strategy and
shared Gemini execution memory. It changes selection and sizing heuristics
under the $25 planned loss, $75 daily loss, $1,000 order and aggregate exposure,
and one-stock-position limits. The deployment still requires reviewed settings.

This change connects Gemini entries and exits to both stock sessions and the
crypto paper loop. It also gives both markets persistent execution memory.
It does not claim that a model or strategy is profitable, retrain Gemini's
weights, or place a test order merely to make a deployment appear successful.

## Execution behavior

| Area | Exploration behavior |
| --- | --- |
| Crypto universe | Use the same paper catalog and quote batches in both modes. Exploration admits the available catalog under `CRYPTO_UNIVERSE_MODE=static`; `dynamic` retains the ranked top-three buy scope. Held/pending pairs are retained for reconciliation. |
| Stock discovery | Existing mover discovery and configured stock coverage feed the rule and Gemini paths. Both stock sessions share one equity slot, paper accounting and the same broker safeguards. |
| Selection | Exploration loosens signal heuristics, including reliance on historical stock volume gates. Account reconciliation, quote freshness, instrument precision, review permissions and risk sizing still apply. |
| Counts and losses | One stock slot and three crypto positions remain. Multiple confirmed crypto submissions can proceed in an eligible exploration cycle under the reviewed exposure and daily-loss ceilings. An unresolved submission pauses further activity while the worker reconciles it. |
| Sizing | Verified account equity fraction and available buying power can lower the configured and absolute notional limits. The stop, fees and remaining daily budget determine risk headroom. Gemini `size_fraction` can only reduce the available allocation. |
| Sessions and exits | Equities use the actual exchange calendar. New stock buys stop 30 minutes before close and scheduled protective flatten starts ten minutes before close. Crypto runs continuously. Net sizing and actual available quantity govern automatic crypto exits. |
| API usage | Existing Gemini request budgets and network batching remain. They are reported separately from entry eligibility; this change does not buy market data or expand paid model usage. |

The exact paper broker host, paper-only modes, manual stop, duplicate-order
protection, positive finite numbers, causal timestamps, actual broker capital,
broker quantity increments and reconciliation stay enforced. A known rejected
sell does not freeze unrelated crypto buys. An unresolved order or confirmed
partial exit still needs reconciliation so exposure is not invented or duplicated.
Stock sells reconcile their own symbol's opening remainder without canceling
unrelated buys.

The reviewed configuration hash identifies the admission strategy and the
fee and risk policy. Routine changes in discovered instruments do not change
that hash. Review and approve the new hash before arming crypto on this revision,
including for a static buy policy.

## What Gemini learns from

`ExecutionLearningMemory` stores `trade_learning.sqlite3` beside the shared AI
logs. Both stock and crypto use the same `AI_ADVISOR_LOG_DIR`; the default is
`ai_advisor/` beside `JOURNAL_PATH`. Use the existing persistent disk.

1. **Decision evidence:** observed prices/bars, features, model, action, reason,
   source and stable decision/order identifiers. The exploration prompt includes
   versioned signal concepts sourced from the repository handbook. Historical
   fixed caps and old time windows are not reintroduced as prompt instructions.
2. **Execution evidence:** reconciled broker order identity, cumulative filled
   quantity, average fill price and broker execution timestamps. An intention,
   acknowledgment, rejected order or unfilled remainder is not a trade outcome.
3. **Outcome evidence:** FIFO matching gives gross results only. Authoritative
   accounting matches add known fees and net results. Unknown fees stay unknown;
   explicit simulated zero fees remain labeled as simulation. Unowned sells have
   no invented cost basis.
4. **Retrieval:** each new decision receives relevant outcomes from durable
   history, prioritizing its market/symbol and matching supplied features. The
   prompt contains at most 20 examples; storage is not limited to the last 20
   trades. Sample counts describe matched lot outcomes, not independent trials.
5. **Comparison:** summaries distinguish gross wins from net wins, known costs,
   recent/relevant examples, and missing evidence. A losing streak or lack of
   historical examples does not become another entry prohibition.

Cumulative fills are idempotent across partial updates and restarts. Crypto's
confirmed position-event journal can repair a crash between the position commit
and memory write. Stock decisions link to their exact deterministic client order
IDs, including distinct entry and exit orders under the same setup.

The accounting ledger and broker orders may expose different identifiers.
Headline totals prefer authoritative accounting through each symbol's latest
matched exit and retain newer gross-only fill outcomes while accounting lags.
The full fill-derived and ledger evidence remains separately visible rather than
guessing equivalence or adding duplicate profit.

This is persistent evidence retrieval and feedback during inference. It provides
the inputs for adaptation; it does not establish improvement. Historical replay,
later unseen paper results, cost sensitivity and comparison with a baseline are
the appropriate ways to measure whether a changed decision policy improves.

## Activation on the existing worker

Target the existing active service and persistent journal. Do not start a second
worker against the same account or modify the obsolete suspended service.

Prepare these settings together with the exact reviewed hash from the tested
revision, preserving all other existing environment values:

```dotenv
MOMENTUM_MODE=paper
ALPACA_PAPER_TRADE=true
PAPER_TRADING_ENABLED=true
PAPER_EXPLORATION_ENABLED=true
PAPER_ORDER_EQUITY_FRACTION=0.05
CRYPTO_UNIVERSE_MODE=static
CRYPTO_PAPER_EXECUTION_ENABLED=true
AI_ADVISOR_ENABLED=true
AI_ADVISOR_MODE=paper_execute
PAPER_REVIEWED_CONFIG_HASH=<computed from this revision and the effective environment>
```

`GEMINI_API_KEY` and broker credentials stay in the server environment.
`CRYPTO_UNIVERSE_MODE=dynamic` explicitly selects ranked admission. Preserve the
current stock profile and free IEX feed unless reviewing an intentional scope
change. [Crypto mode and readiness details](CRYPTO_UNIVERSE.md)

Compute the hash with this revision and the complete effective environment in a
secure environment; the following prints only the hash:

```sh
python -c 'from momentum.config import Config; print(Config.from_env().review_hash())'
```

Merge the intended settings and hash in the same environment write. When that
write triggers deployment, do not trigger a second deploy. Retain the existing
manual stop state; reconcile old orders against broker evidence before clearing
any hold. Never append a made-up not-sent event to dismiss an ambiguous order.

## Verification

Offline tests use injected broker/model responses, never credentials or real
orders. The release verification command is:

```sh
cd worker
python run_offline_tests.py
```

The tests cover catalog quote breadth, ranked freshness and rollover, reviewed
hashes, multiple submissions within authorized limits, actual account sizing,
broker fee and quantity evidence, stops, rejected and partial orders, journal
recovery and shared prompt memory. `PAPER_EXPLORATION_VERIFICATION.json` records
the historical PR #81 comparison and does not verify this revision.

After deployment, verify the deployed commit, exact configuration hash,
`paper_exploration_enabled`, both AI paths, discovered universe and current
broker/reconciliation state. An advancing heartbeat or `paper_gates_open` alone
does not establish that Gemini is enabled or that an order filled. A confirmed
fill must appear under its broker order ID, and a later decision must include
that outcome before describing the feedback loop as operating on the host.
