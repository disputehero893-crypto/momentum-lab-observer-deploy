# Worker test coverage

Tests and documentation only. This file records how statement coverage of the
`momentum` package is measured and which remaining uncovered lines are
deliberately left uncovered because they cannot be reached through any input
the code accepts. Nothing here changes runtime behavior, paper-only mode, or
the GET-only observer.

## Measure it

Python 3.12, no third-party runtime dependencies (`coverage` is a local dev tool only):

```bash
cd worker
python -m coverage run --source=momentum -m unittest discover -s tests
python -m coverage report -m --skip-covered
```

The offline suite (568 tests at the time of writing) uses synthetic fixtures,
in-memory transports/brokers and temporary SQLite files; network openers are
blocked and broker-facing tests assert that no order POST is sent. On a host
without a `python` executable on `PATH`, the two `test_worker_launcher` tests
fail with `exec: python: not found`; CI links `python` and runs them green.

Result when this file was first written: 4556 statements, 8 missed (99%); 18 of 23 modules at 100%. All 8 missed lines are listed below.

Result on 2026-12-10 (main c77c92e plus `tests/test_v2_coverage_gaps.py`): 1668 tests, 19483 statements, 1842 missed (91%) across the much larger package. The three live V2 helpers are at 100%: `execution_safety.py` (V2 safety foundation, PR #91), `stock_momentum_v2.py` (Stocks Liquid Momentum V2, PR #93) and `stock_quote_fallback.py` (observe-only IEX quote fallback, PR #88). See "Live V2 helper edge cases" below.

Result on 2026-12-10 (main c77c92e plus `tests/test_candle_replay_coverage.py`): 1670 tests, 19483 statements, 1718 missed (91%; main alone: 1646 tests, 1879 missed, 90%). `candle_replay.py` (the offline research replay for `small_cap_candle_patterns_iex_v1`) goes 49% -> 100% (309 statements). See "Research replay harness" below. Lowest remaining: `stream_benchmark.py` 0% (benchmark helper), `__main__.py` 64%, `paper_runtime.py` 68%, `oanda.py` 70%.

Result on 2026-12-10 (main c77c92e plus `tests/test_paper_runtime_coverage.py`): 1688 tests, 19483 statements, 1813 missed (91%; main alone: 1646 tests, 1879 missed, 90%). `paper_runtime.py` (the `serve-paper` stock gates, lease, cycle and scheduler) goes 68% -> 100% (204 statements). See "Paper runtime gates and scheduler" below. Lowest remaining on main: `stream_benchmark.py` 0% (benchmark helper), `candle_replay.py` 49% (PR #99 takes it to 100%), `__main__.py` 64%, `oanda.py` 70%.

Result on 2026-12-11 (main c77c92e plus `tests/test_oanda_coverage.py`): 1697 tests, 19483 statements, 1750 missed (91%; main alone: 1646 tests, 1879 missed, 90%). `oanda.py` (OANDA v20 practice REST/stream adapter) goes 70% -> 100% (415 statements). See "OANDA practice adapter" below. Lowest remaining on main: `stream_benchmark.py` 0% (benchmark helper), `candle_replay.py` 49% (PR #99 -> 100%), `__main__.py` 64%, `paper_runtime.py` 68% (PR #100 -> 100%).

Result on 2026-12-11 (main c77c92e plus `tests/test_main_cli_coverage.py`): 1697 tests, 19483 statements, 1783 missed (91%; main alone: 1646 tests, 1879 missed, 90%). `__main__.py` (worker CLI) goes 64% -> 100% (266 statements). See "`__main__` CLI" below. Lowest remaining on main: `stream_benchmark.py` 0% (benchmark helper), `candle_replay.py` 49% (PR #99 -> 100%), `paper_runtime.py` 68% (PR #100 -> 100%), `oanda.py` 70% (PR #101 -> 100%).

Result on 2026-12-11 (main c77c92e plus `tests/test_stream_benchmark_coverage.py`): 1666 tests, 19483 statements, 1843 missed (91%; main alone: 1646 tests, 1879 missed, 90%). `stream_benchmark.py` (opt-in Alpaca stream benchmark CLI) goes 0% -> 100% (35 statements). See "Stream benchmark CLI" below. Lowest remaining on main: `candle_replay.py` 49% (PR #99 -> 100%), `__main__.py` 64% (PR #102 -> 100%), `paper_runtime.py` 68% (PR #100 -> 100%), `oanda.py` 70% (PR #101 -> 100%), then `paper_run_logging.py` 78%.

Result on 2026-12-11 (main c77c92e plus `tests/test_paper_run_logging_coverage.py`): 1700 tests, 19483 statements, 1789 missed (91%; main alone: 1646 tests, 1879 missed, 90%). `paper_run_logging.py` (paper_runs / paper_events Supabase logger) goes 78% -> 100% (400 statements, 90 -> 0 missed). See "Paper run logging edge cases" below. Lowest remaining on main: `candle_replay.py` 49% (PR #99 -> 100%), `__main__.py` 64% (PR #102 -> 100%), `paper_runtime.py` 68% (PR #100 -> 100%), `oanda.py` 70% (PR #101 -> 100%), `stream_benchmark.py` 0% (PR #103 -> 100%), then `stream_events.py` 79%, `forex_risk.py` 79%.

Result on 2026-12-12 (main 5e4d91d plus `tests/test_stream_events_coverage.py` and `tests/test_forex_risk_coverage.py`): 2055 tests, 19766 statements, 1231 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `stream_events.py` (fail-closed Alpaca stream frame decoder) goes 79% -> 100% (61 statements, 13 -> 0 missed) and `forex_risk.py` (OANDA practice leverage/margin entry screen) goes 82% -> 100% (201 statements, 36 -> 0 missed). See "Stream event decoder" and "Forex risk screen" below. Lowest remaining on main: `crypto_execution.py` 80%, `ai_eval.py` 82%, `forex_observation.py` 83%, `crypto_inventory.py` 84%, `stream_receiver.py` 84%, `forex_execution.py` 85%.

Result on 2026-12-12 (main 5e4d91d plus `tests/test_ai_eval_coverage.py` and `tests/test_forex_observation_coverage.py`): 2033 tests, 19766 statements, 1212 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `ai_eval.py` (offline watch-only AI advisor replay) goes 82% -> 100% (223 statements, 41 -> 0 missed) and `forex_observation.py` (GET-only OANDA practice quote projection) goes 83% -> 100% (156 statements, 26 -> 0 missed). See "AI advisor watch-only replay" and "Forex practice quote observation" below. Lowest remaining on main: `stream_events.py` 79% (PR #106 -> 100%), `crypto_execution.py` 80%, `forex_risk.py` 82% (PR #106 -> 100%), `crypto_inventory.py` 84%, `stream_receiver.py` 84%, `forex_execution.py` 85%.

Result on 2026-12-12 (main 5e4d91d plus `tests/test_stream_receiver_coverage.py` and `tests/test_forex_execution_coverage.py`): 2043 tests, 19766 statements, 1247 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `stream_receiver.py` (opt-in read-only Alpaca WebSocket receiver) goes 84% -> 100% (62 statements, 10 -> 0 missed) and `forex_execution.py` (OANDA practice live-price trader and performance summary) goes 85% -> 100% (152 statements, 23 -> 0 missed). See "Read-only stream receiver" and "Forex practice trader" below. Lowest remaining on main: `stream_events.py` 79% (PR #106 -> 100%), `crypto_execution.py` 80%, `ai_eval.py` 82% (PR #107 -> 100%), `forex_risk.py` 82% (PR #106 -> 100%), `forex_observation.py` 83% (PR #107 -> 100%), `crypto_inventory.py` 84%, then `ai_paper_trader.py` 86%.

Result on 2026-12-12 (main 5e4d91d plus `tests/test_ai_paper_trader_coverage.py` and `tests/test_ai_cotrade_coverage.py`): 2027 tests, 19766 statements, 1179 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `ai_paper_trader.py` (Gemini `paper_execute` crypto decisions, learning book and `AICryptoPaperLoop`) goes 86% -> 100% (684 statements, 93 -> 0 missed); `ai_cotrade.py` (deterministic AI cotrade entry intents) goes 88% -> 100% (65 statements, 8 -> 0 missed). See "AI crypto paper trader edge cases" and "AI cotrade intent guards" below. Lowest remaining on main: `stream_events.py` 79% (PR #106 -> 100%), `crypto_execution.py` 80% (left alone: crypto order path), `ai_eval.py` 82% (PR #107 -> 100%), `forex_risk.py` 82% (PR #106 -> 100%), `forex_observation.py` 83% (PR #107 -> 100%), `crypto_inventory.py` 84% (left alone), `stream_receiver.py` 84% (PR #108 -> 100%), `forex_execution.py` 85% (PR #108 -> 100%), then `crypto_orphans.py`, `day_trade_session.py`, `journal.py`, `server.py` 87%.

Result on 2026-12-13 (main 5e4d91d plus `tests/test_day_trade_session_coverage.py` and `tests/test_journal_coverage.py`): 2015 tests, 19766 statements, 1141 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `day_trade_session.py` (separate `small_cap_candle_patterns_iex_v1` day-trade equity session inside `serve-paper`) goes 87% -> 100% (756 statements, 95 -> 0 missed); `journal.py` (append-only SQLite event/trade journal) goes 87% -> 100% (338 statements, 44 -> 0 missed). See "Day-trade equity session edge cases" and "Journal edge cases" below. Lowest remaining on main: `stream_events.py` 79% (PR #106 -> 100%), `crypto_execution.py` 80% (left alone: crypto order path), `ai_eval.py` 82% (PR #107 -> 100%), `forex_risk.py` 82% (PR #106 -> 100%), `forex_observation.py` 83% (PR #107 -> 100%), `crypto_inventory.py` 84% (left alone), `stream_receiver.py` 84% (PR #108 -> 100%), `forex_execution.py` 85% (PR #108 -> 100%), `ai_paper_trader.py` 86% (PR #109 -> 100%), `crypto_orphans.py` 87% (left alone: crypto orphan recovery), `server.py` 87%, then `ai_cotrade.py` 88% (PR #109 -> 100%), `crypto_discovery.py`, `crypto_orphan_evidence.py` 88%.

Result on 2026-12-13 (main 5e4d91d plus `tests/test_server_coverage.py`): 2013 tests, 19766 statements, 1224 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `server.py` (authenticated HTTP surface for serve-observe / serve-paper / autopilot; never starts broker execution) goes 87% -> 100% (319 statements, 43 -> 0 missed). See "HTTP server edge cases" below. Lowest remaining on main: `stream_events.py` 79% (PR #106 -> 100%), `crypto_execution.py` 80% (left alone: crypto order path), `ai_eval.py` 82% (PR #107 -> 100%), `forex_risk.py` 82% (PR #106 -> 100%), `forex_observation.py` 83% (PR #107 -> 100%), `crypto_inventory.py` 84% (left alone), `stream_receiver.py` 84% (PR #108 -> 100%), `forex_execution.py` 85% (PR #108 -> 100%), `ai_paper_trader.py` 86% (PR #109 -> 100%), `day_trade_session.py` / `journal.py` 87% (PR #110 -> 100%), `crypto_orphans.py` 87% (left alone: crypto orphan recovery), then `ai_cotrade.py` 88% (PR #109 -> 100%), `crypto_discovery.py`, `crypto_orphan_evidence.py` 88% (left alone: crypto universe / orphan evidence from the crypto rounds).

Result on 2026-12-13 (main 5e4d91d plus `tests/test_alpaca_paper_client_edges.py`, `tests/test_trade_learning_coverage.py`, `tests/test_stock_quote_fallback_coverage.py`): 2014 tests, 19766 statements, 1179 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `alpaca.py` (paper-only Alpaca HTTP adapter) goes 89% -> 100% (525 statements, 58 -> 0 missed), `trade_learning.py` (paper AI execution-learning memory) 91% -> 100% (352 statements, 32 -> 0 missed) and `stock_quote_fallback.py` (observe-only IEX quote fallback, movers path) 92% -> 100% (130 statements, 11 -> 0 missed). See "Paper Alpaca adapter edge cases", "Execution learning memory edge cases" and "Movers quote fallback edge cases" below. Lowest remaining on main not covered by an open draft (#106-#111): the crypto modules left for TactiRise Crypto Builder (`crypto_execution.py` 80%, `crypto_inventory.py` 84%, `crypto_orphans.py` 87%, `crypto_discovery.py` / `crypto_orphan_evidence.py` 88%, `crypto_paper_loop.py` 89%, `crypto_breakout_v2.py` 91%, `crypto_paper_strategy.py` 92%); the next non-crypto modules are at 93% (`autopilot.py`, `candle_patterns.py`, `handbook.py`, `observation.py`, `sec_float.py`, `session.py`).

Result on 2026-12-13 (main 5e4d91d plus `tests/test_autopilot_coverage.py`, `tests/test_handbook_coverage.py`, `tests/test_sec_float_coverage.py`, `tests/test_candle_patterns_coverage.py`): 2039 tests, 19766 statements, 1218 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `autopilot.py` (account-bound paper executor) goes 93% -> 100% (245 statements, 16 -> 0 missed), `handbook.py` (read-only handbook loader) 93% -> 100% (160 statements, 11 -> 0 missed), `sec_float.py` (no-key SEC shares-outstanding float bound) 93% -> 100% (189 statements, 13 -> 0 missed) and `candle_patterns.py` (pure candle-pattern detectors) 93% -> 99% (328 statements, 24 -> 2 missed; the 2 left are unreachable, see the table below). See "Autopilot guard edge cases", "Handbook parser edge cases", "SEC float evidence edge cases" and "Candle-pattern refusal branches" below. Lowest remaining on main not covered by an open draft (#106-#112): the crypto modules left for TactiRise Crypto Builder (`crypto_execution.py` 80%, `crypto_inventory.py` 84%, `crypto_orphans.py` 87%, `crypto_discovery.py` / `crypto_orphan_evidence.py` 88%, `crypto_paper_loop.py` 89%, `crypto_breakout_v2.py` 91%, `crypto_paper_strategy.py` 92%); the next non-crypto modules are `observation.py` 93% (54 missed), `session.py` 93% (41 missed), then `movers_opening_range_guard.py`, `small_cap_candle_patterns_iex_v1.py` and `stock_discovery.py` at 94%.

Result on 2026-12-14 (main 5e4d91d plus `tests/test_observation_worker_coverage.py`, `tests/test_session_edge_coverage.py`): 2007 tests, 19766 statements, 1187 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `observation.py` (single-owner observation / `serve-paper` scheduler) goes 93% -> 100% (753 statements, 54 -> 0 missed) and `session.py` (bounded paper session controller) 93% -> 99% (561 statements, 41 -> 2 missed; the 2 left are unreachable, see the table below). See "Observation worker edge cases" and "Paper session edge cases" below. Lowest remaining on main not covered by an open draft (#106-#113): the crypto modules left for TactiRise Crypto Builder; the next non-crypto modules are `movers_opening_range_guard.py`, `small_cap_candle_patterns_iex_v1.py` and `stock_discovery.py` at 94%.

Result on 2026-12-14 (main 5e4d91d plus `tests/test_movers_opening_range_guard_coverage.py`, `tests/test_small_cap_candle_patterns_iex_v1_coverage.py`, `tests/test_stock_discovery_coverage.py`): 2014 tests, 19766 statements, 1235 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `movers_opening_range_guard.py` (Stocks Movers Opening-Range Guard V1, entry-only) goes 94% -> 100% (103 statements, 6 -> 0 missed), `small_cap_candle_patterns_iex_v1.py` (free-IEX candle-pattern profile) 94% -> 100% (432 statements, 25 -> 0 missed) and `stock_discovery.py` (read-only IEX snapshot discovery) 94% -> 100% (228 statements, 14 -> 0 missed). See "Opening-range guard edge cases", "Free-IEX candle profile edge cases" and "IEX snapshot discovery edge cases" below. Lowest remaining on main not covered by an open draft (#106-#114): the crypto modules left for TactiRise Crypto Builder; the next non-crypto modules are at 95% (`activities.py`, `ai_advisor.py`, `ai_research.py`, `presets.py`, `strategy.py`).

Result on 2026-12-14 (main 5e4d91d plus `tests/test_activities_coverage.py`, `tests/test_ai_advisor_coverage.py`, `tests/test_ai_research_coverage.py`, `tests/test_presets_coverage.py`, `tests/test_strategy_coverage.py`): 2017 tests, 19766 statements, 1195 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `activities.py` (read-only Alpaca account-activity import) goes 95% -> 99% (313 statements, 16 -> 3 missed, all 3 unreachable, see the table below), `ai_advisor.py` (optional Gemini chart advisor) 95% -> 100% (558 statements, 26 -> 0 missed), `ai_research.py` (daily research note) 95% -> 100% (95 statements, 5 -> 0 missed), `presets.py` 95% -> 100% (43 statements, 2 -> 0 missed) and `strategy.py` (first-pullback baseline) 95% -> 100% (530 statements, 29 -> 0 missed). See "Account activity import edge cases", "AI chart advisor edge cases", "Daily research note edge cases", "Strategy preset lookup" and "First-pullback strategy edge cases" below. Lowest remaining on main not covered by an open draft (#106-#115): the crypto modules left for TactiRise Crypto Builder; the next non-crypto module is `stream_latency.py` at 95% (2 missed; also touched by old draft #6).

Result on 2026-12-14 (main 5e4d91d plus `tests/test_stream_latency_coverage.py`): 1980 tests, 19766 statements, 1278 missed (94%; main alone: 1970 tests, 1280 missed, 94%). `stream_latency.py` (paper-only monotonic trade latency primitives) goes 95% -> 100% (38 statements, 2 -> 0 missed). See "Stream latency primitives edge cases" below. Old draft PR #6 (paper stream receiver and latency instrumentation) also edits `stream_latency.py` and `tests/test_stream_latency.py`; this file adds a separate test file only. After this, no non-crypto module at 95% or lower remains that is not covered by an open draft (#106-#116); the rest at 95% or lower are crypto modules left for TactiRise Crypto Builder. Non-crypto modules still between 96% and 99% on main: `config.py`, `customer_gateway.py`, `data.py`, `day_trade_data.py`, `paper_risk.py` (96%), `activity_completeness.py`, `paper_run_hooks.py`, `publisher.py`, `resume.py` (97%), `customer_cloud.py`, `customer_settings.py` (98%), `decision_replay.py`, `large_cap_day_trade_v1.py`, `ledger.py`, `market_observation.py`, `risk.py`, `strategy_review.py` (99%; some of these lines are in the unreachable table).

## Unreachable lines (documented, not tested)

| Module:line | Guard | Why it cannot fire |
|---|---|---|
| `activities.py:145-146` | `except InvalidOperation` around `Decimal(raw)` | `raw` already passed `_DECIMAL` (`[+-]?(\d+(\.\d*)?\|\.\d+)`), and every string that regex admits (including Unicode `\d` digits) is a valid `Decimal` literal. |
| `ledger.py:107-108` | `except InvalidOperation` around `Decimal(encoded)` | Same reasoning: `_NUMBER` only admits ASCII decimal literals that `Decimal` always parses. |
| `crypto_observation.py:79` | `PRICE.fullmatch` failure after formatting | Earlier checks bound the value to `0 < n <= 1e18` with exponent in `[-18, 18]`, so the fixed rendering has at most 19 integer and 18 fractional digits, which `PRICE` always matches. |
| `crypto_observation.py:213` | missing/error row `receipt_ns > now_ns` ("Future receipt") | Every row already enforces `receipt_ns <= collected_ns`, and the envelope enforces `collected_ns <= now_ns`. |
| `market_observation.py:83` | fixed price string longer than 64 chars | Same bounds as above cap the rendering at 38 characters. |
| `strategy_review.py:78` | `whole_digits > 10` in `_nanoseconds_floor` | The preceding guard requires `0 < seconds <= 5`, so the value has at most one integer digit and `len(digits) + exponent + 9 <= 10`. |
| `candle_patterns.py:320` | `len(pullback) > max_pullback_bars` ("flag_pullback_too_long") | The peak is searched only in `[i - max_pullback_bars - 1, i)` (clamped at 0), so `bars[peak + 1:i]` has at most `max_pullback_bars` bars. |
| `candle_patterns.py:322` | a pullback bar high above the peak ("flag_pullback_made_new_high") | The peak is the `max` of `(high, index)` over the same window, so every later bar in it has a strictly lower high (an equal high would itself be chosen as the later peak). |
| `session.py:433` | `type(execute) is not bool` -> "execute must be an explicit boolean" | `cycle()` already raised "Execution flags must be booleans" at its first statement for the same `type(execute) is not bool` check (together with `allow_entries`). |
| `session.py:534` | pre-submit guard "Session changed before submission" | The guard first requires `paper_session_ledger_fresh(ledger["as_of"], now)`, which needs `as_of` and `now` on the same New York date, and `ledger_valid` (only ever turned off after the start) needed `as_of` on the cycle's start date `day`; so `now` is always on `day` when this line is reached. A rollover is refused one line earlier as a stale ledger. |
| `activities.py:190-191` | `except InvalidOperation` around `Decimal(raw)` in `_number` | The `activities.py:145-146` row above at today's line numbers: `raw` already passed `_DECIMAL`, which only admits valid `Decimal` literals. |
| `activities.py:356` | `_segregate_crypto` pair given with a non-crypto `asset_class` (`non_equity_asset_class_conflict`) | Every caller passes a non-`None` pair only when `asset_class` is `None` or `crypto`: a FILL with another asset class and a USD crypto symbol is refused earlier with the same code, `crypto_paper_pair` returns `None` for any other asset class, FEE segregation requires `asset_class == "crypto"`, and the symbol-less CFEE path requires `asset_class` in (`None`, `crypto`). |

These guards are kept as defense in depth (e.g. against a future regex or bound
change) and must not be removed just to raise the percentage.

## Reachable only by tampering (covered by tamper tests)

- `alpaca.py` API host lock (`API host lock rejected request`) and
  `crypto_observation.py` crypto URL lock: requests are built from fixed
  `https://` module constants and paths that are pre-validated (`/v2/...`, no
  `://`, `?`, `#`, `..`), so the lock cannot fire in normal operation.
  `tests/test_coverage_wrapup.py` patches the constant to prove the lock still
  refuses before any transport call (no GET, no POST).
- `server.py` `send()` with no payload: no route uses it today; the helper is
  exercised directly to pin the empty-body response and silent access log.

## Live V2 helper edge cases

`tests/test_v2_coverage_gaps.py` (tests only, offline) pins the defensive branches of the
helpers that run on the paper worker today:

| Module | Behavior pinned |
|---|---|
| `execution_safety.py` | A blank, zero, negative, NaN or unparseable `*_DAILY_LOSS_CUTOFF_USD` disarms the cutoff. With the crypto cutoff armed, unreadable P&L fails closed (no new entries). An unreadable stock ledger is not a cutoff hit, because every stock entry path already refuses entries without a fresh ledger. The MFE/MAE summary returns `{}` on a bad entry/qty or an untracked pair. |
| `stock_quote_fallback.py` | Unknown modes fall back to `off`. Each bad quote is classified (`quote_missing`, `quote_zero`, `quote_stale`). A bad last trade or bar list becomes a reason string, never an exception, and the record still has `accepted: false` and `order_path: "none"`. The spread proxy never goes below one cent. |
| `stock_momentum_v2.py` | Out-of-order minute rows still give the right 5-minute open and close. VWAP skips the still-open minute. EMA/ATR return nothing without enough history. Malformed 5-minute bars are rejected. The live-mode, session, VWAP, prior-day-bar and price-profile guards each give their own reason. The entry limit is never below the ask, and a zero stop distance is refused. |

## Research replay harness

`tests/test_candle_replay_coverage.py` (tests only, offline: fake HTTP client, patched
`urlopen` and clock, temp cache dirs, no keys from the real environment) pins
`momentum/candle_replay.py`, which is a research CLI and never places orders:

| Area | Behavior pinned |
|---|---|
| `replay_day` exits | After the +2R half, the runner leaves on a close under the 9-EMA at close minus cost. A position still open at the end of the data is flattened at the last close minus cost (`end_of_data`). The 15:50 ET session flatten fills at the bar open minus cost. An entry the engine cancels after its 60 s TTL counts as unfilled. |
| 5-minute mode | The engine runs on `5m` only. The entry fills only when the next bar opens at or below the limit (fill price = open); a bar that trades through the limit but opens above it does not fill. |
| `summarize` / `Trade` | Per-pattern win rate and average R, median R, totals, distinct symbols/days. Zero-risk trades give R = 0. |
| `Http` | A cache hit uses no request budget. A miss fetches once (20 s timeout, headers passed) and writes the cache; no cache key means no cache. Requests are spaced by the per-minute budget. Errors retry with 2 s / 5 s backoff; after 3 failures it returns `None`, caches nothing, and the stderr line names only the exception type and cache key (never the URL, which carries the API key). |
| `discover` | Dotted/dashed/blank/non-dict screener rows are dropped. Days outside the window, under +10% high gain, high under $2, low over $20, prior close 0, or fewer than 10 prior volumes are skipped. Symbols without a float, or with float >= 20M, are dropped. Every FMP URL carries the key; the log lines report the counts. |
| `fmp_5m_bars` / `alpaca_iex_bars` | Only clean regular-session (09:30-16:00 ET) rows of the requested day are kept, sorted, as `DTBar5` / 1-minute bars; missing fields and inconsistent OHLC are skipped. Alpaca requests use `feed=iex`, `1Min`, split adjustment, and send the Alpaca headers. |
| `main` | Missing `FMP_API_KEY` (or one Alpaca key with `--bars alpaca-iex`) exits 2 before any request and prints no key. End to end on fake data, both sources produce the report (`timeframe` 5m/1m, sessions, signals, trades, caveats); days with fewer than 6 bars are skipped; `--out` writes the full report and stdout omits the trade list. The `python -m` entry point exits with `main()`'s status. |

Known gap (pinned, not fixed): `fmp_5m_bars` only catches `KeyError`/`TypeError`, but a null or
text price makes `d()` raise `decimal.InvalidOperation`, so one bad FMP row aborts the whole fetch
(`alpaca_iex_bars` has the same gap for text or `NaN` prices). The test asserts today's behavior and
must be updated when that is fixed.

## Paper runtime gates and scheduler

`tests/test_paper_runtime_coverage.py` (tests only, offline: stub provider returning an
account dict, in-memory journal, stub `PaperSession`, patched ledger checks; no Alpaca,
no keys, no network, no orders) pins `momentum/paper_runtime.py`:

| Area | Behavior pinned |
|---|---|
| `kill_latched` | `enabled` or `flatten_requested` latches. An unreadable latch (any exception) or a non-dict row counts as latched (fail closed). |
| `paper_account_confirmed` | Needs a valid identity (UUID id, finite non-negative equity/buying power, `ACTIVE`, not blocked). `paper: false`, or an `environment`/`account_type` other than `paper`/`paper_trading` (case-insensitive; `None` ignored), is refused. |
| `production_session_ledger` | An unconfirmed account returns `paper_account_check_failed` without running `ExecutionAccounting`. A dict ledger without `environment` gets `environment: paper` on a copy (source not mutated); other ledgers pass through. Any provider/accounting exception returns `session_ledger_unavailable`. |
| `evaluate_paper_gates` | Order: mode, flag, broker URL error, broker URL lock (live and non-paper hosts refused), local blockers other than the review hash, then the account read, kill latch, and last the review hash. Nothing before the account step reads the provider. |
| Lease (`__enter__`/`__exit__`) | Instance id normalized; start/stop journal rows carry `live_execution_supported: false`; a refused broker URL is recorded, not raised. Re-entry (while active or after stop) raises. A failed start write releases the session and re-raises. A failed stop write is swallowed; stop clears active and turns `paper_gates_open` into `paper_runtime_stopped` (other reasons kept). The session execution guard follows the stop event. |
| `cycle` | Needs an active lease and refuses a concurrent cycle. Open gates with a valid ledger execute; an invalid given ledger, or an invalid production ledger fetched when none is given, downgrades to `session_ledger_incomplete` (observe only). A closed gate still runs an observe cycle with an empty ledger. A refused broker URL, disabled flag or non-paper mode skips the session entirely. A session that does not confirm `execute_requested` fails the cycle. Fills come only from dict orders; `submitted_actions` counts `submitted is True`. A failed cycle journal write is reported as `journal_error`, and the lock is released. |
| `execution_status` / orders count | Never live; active only while leased and not stopped. If the journal cannot be read, the last known order count is used. |
| `run` | Needs a lease; `max_cycles` must be a positive `int`. Bounded runs wait the rest of `poll_seconds` (floored at 1 s, none after the last cycle) and re-raise cycle errors. Unbounded runs survive `PaperRuntimeError`/`OSError` (`paper_cycle_failed`, inactive, wait `max(1, poll_seconds)`), do not catch other errors, and stop when the stop event is set from another thread. |

Defense in depth: the `isinstance(account, dict)` check in `paper_account_confirmed` cannot fire
today because `_account_identity` already refuses non-dict input; the test reaches it only by
patching `_account_identity`.

Possible bug (pinned, not fixed): if `PaperSession.cycle` raises during an executing cycle, the
fallback session dict copies `execute_requested=True`, so the cycle is not marked
`paper_cycle_failed`: the record and `/health` keep `paper_execution_active: true` and
`execution_reason: paper_gates_open`, and only `session_errors` shows `paper_cycle_failed`.
The next cycle re-evaluates every gate. `test_session_exception_during_execute_currently_keeps_gates_open`
pins today's behavior and should be flipped when it is fixed.

## OANDA practice adapter

`tests/test_oanda_coverage.py` (tests only, offline: injected fake transport or a fake
opener assigned to `client._opener`; placeholder token/account, no network, no orders)
pins `momentum/oanda.py`:

| Area | Behavior pinned |
|---|---|
| Helpers | `_NoRedirect` refuses with the redirect status. `redact_secret` never echoes. Account id, token, instrument and watchlist validation (blank items skipped, 1-10 unique approved pairs). Host/URL override env vars and non-`practice` `OANDA_ENVIRONMENT`/`OANDA_ENV` refused; `VITE_`/`PUBLIC_`/`NEXT_PUBLIC_` OANDA secrets refused. |
| `assert_practice_url` | Only the exact practice host per role; refuses unknown role, non-str/empty/over-long URLs, backslash/whitespace/control characters, non-https, fragments, `;` params, ports, userinfo, trailing dot, live hosts, non-`/v3/`, `..`, `//`, and stream paths on the REST role (and vice versa). |
| REST `_http` | GET/POST through the no-redirect opener with a 12 s timeout, reading at most 1 MB + 1 byte. Decimal JSON parsing; empty body -> `None`; oversize, non-object, duplicate-key, `NaN`, invalid JSON and bad UTF-8 -> `OandaPracticeError`. HTTP errors keep the status; URL/timeout/OS errors become "connection failed or timed out". No provider body or token in any message. |
| `_request` / reads | Observation needs paper mode and both credentials. Every read endpoint hits its fixed path; candles/trades argument validation. Unknown method, GET with a body, non-dict query and any non-allowlisted path are refused before transport. POST/PUT/PATCH/DELETE hit the execution gate first. |
| Execution gate | Order: `OANDA_ENVIRONMENT=practice`, `OANDA_PRACTICE_ORDERS_ENABLED is True`, `PAPER_TRADING_ENABLED`, then an empty `paper_blockers()` (a config without it counts as `paper_lock_unavailable`). |
| `submit_order` | Default LIMIT/GTC order shape; alternate field names (`symbol`, `quantity`, `stopLossOnFill`, `clientExtensions`, `takeProfitOnFill`, `timeInForce`). Refuses bad intent, size/price, missing/invalid stop loss, client id, order type, missing `RiskState`/`ForexRiskState`, non-practice risk feed, bad conversion/margin rates, leverage and #8 paper-risk rejections, MARKET without FOK/IOC, unsupported TIF, bad or wrong-side `priceBound`, bad or wrong-side take profit. Nothing rejected reaches transport. |
| Cancel/close | Fixed PUT paths; bad ids refused before transport (including `..`). |
| Stream client | GET-only, stream host only, NDJSON with blank lines skipped, Decimal prices, same error wrapping, `None` transport yields nothing, paper mode and credentials required. |

Defense in depth: the `..`/`/`/`\` check in `validate_account_id` cannot fire because
`ACCOUNT_ID` only admits `[A-Za-z0-9-]`, and the hostname/port/userinfo checks in
`assert_practice_url` cannot fire because `netloc` must already equal the allowed host. The
tests reach them only by patching `ACCOUNT_ID` / `urlsplit`.

Possible bug (pinned, not fixed): `OandaPracticeStreamClient._http` reads the whole response
(up to 1 MB) before parsing, but a real OANDA pricing stream never closes, so the default
transport would block until the 12 s timeout or the payload limit and raise instead of yielding
prices. The stream client is not used by any runtime path today.
`test_default_transport_buffers_whole_body_before_yielding` pins this.

Hardening note: `ORDER_REF` admits `.`, so `cancel_order(".")` / `close_trade(".")` build
`/orders/./cancel` / `/trades/./close` on the practice host (`..` is refused).
`test_single_dot_id_currently_reaches_transport` pins this.

## `__main__` CLI

`tests/test_main_cli_coverage.py` (tests only, offline: patched and cleared environment, temp
journal, fake `make_server`/`ThreadingHTTPServer`/`Application`/`ObservationWorker`/
`PaperAutopilot`/customer runtime builder, `shutdown_signals` replaced by an immediate stop; no
sockets, no network, no keys, no orders) adds to `tests/test_cli_main_coverage.py`:

| Area | Behavior pinned |
|---|---|
| `_configuration_reason` | Paper-host override / other execution environment -> `live_broker_url_refused`; live mode -> `mode_not_paper`; anything else -> `configuration_invalid`. Also checked end to end against the real `Config.from_env` messages so a reworded error is caught. |
| Invalid config | `serve-observe` serves the degraded `/health` with the default reason, `serve-paper` with the mapped reason; every other command prints `Worker stopped` and exits 2. |
| Degraded `/health` server | `HOST`/`PORT` defaults (`0.0.0.0:10000`), blank host and non-numeric port fallback; `/health` 200 and every other path 503 with the same locked body (execution/live locked, paper off, 0 orders, `no-store`); non-GET methods 501; silent access log; shutdown and close on stop. |
| `serve-autopilot` / `serve-customer-paper` | Control token required before any worker is built; account id from flag or `AUTOPILOT_ACCOUNT_ID`; API thread shut down when the worker stops or fails (exit 2). Customer registry: unset -> `{}`, exact 16384-byte limit accepted, oversize / non-object / invalid JSON / duplicate key / `NaN` / unencodable -> `Invalid server-reviewed customer strategy registry` before the builder runs; builder refusal exits 2. |
| `serve-observe` / `serve-paper` | App built with `defer_journal=True` and the journal opened after listening; unwritable journal degrades with its startup error or `journal_not_writable`; worker failures map to `journal_volume_full_grow_the_disk_or_free_space`, a short single-token `ObservationError` code, or `observation_startup_failed` / `paper_runtime_startup_failed`. `serve-paper` binds the worker as both observation and paper worker with `stock_execution=True`, `--once` runs one cycle, kill-switch latch and config hash status are printed. |
| `archive-journal` | Receipt on stdout for a file, on stderr for `-`; invalid day count exits 2. |
| `python -m momentum` | `raise SystemExit(main())` returns 0 / 2. |

Possible bug (pinned, not fixed): `_serve_configuration_degraded` runs inside `main`'s
`except ConfigError` handler, outside the `(ConfigError, ValueError, RuntimeError, OSError)`
guard, so if the degraded server cannot bind (port in use, out-of-range `PORT`) the exception
escapes `main` with a traceback (exit 1) instead of staying up or exiting 2.
`test_bind_failure_currently_propagates_out_of_main` pins this.

## Stream benchmark CLI

`tests/test_stream_benchmark_coverage.py` (tests only, offline: `observe_stream` always replaced by
a fake that calls the collector synchronously, coroutines driven without an asyncio event loop,
`asyncio.run` replaced by the same driver, wall clock pinned; no sockets, no websocket, no keys, no
orders) covers `momentum/stream_benchmark.py`. The real `alpaca-stream-benchmark.yml` workflow is
never run by these tests.

| Area | Behavior pinned |
|---|---|
| `summarize` | Empty -> `samples: 0` and `None` percentiles; single sample is every percentile; nearest-rank p50/p95/p99 on unsorted input without reordering the caller's list; a negative sample is refused by `percentile`. |
| `benchmark` | Calls the receiver with the market, symbols and `max_messages=frames`; report keys, `frames`/`events` taken from the receiver result; wall clock read in UTC once per event. Source-age buckets: older than 2000 ms -> `stale_events`, more than 1000 ms in the future -> `future_events`, both still add a decode sample; ages in `[-1000, 0)` clamp to 0; exact boundaries -1000 and 2000 are kept. No events -> empty summaries. Receiver errors propagate. Report holds no key/secret/token/order fields. |
| `main` | Sorted JSON on stdout; `--frames` defaults to 50, 1 and 1000 accepted, 0/-1/1001/10000 exit 2 (`frames must be 1 through 1000`) before any benchmark; missing/invalid `--market`, missing/empty `--symbols`, non-integer `--frames` exit 2. End to end with the fake receiver. |
| `python -m momentum.stream_benchmark` | `if __name__ == "__main__": main()` runs via `runpy` with the fake receiver. |

Notes (pinned, not fixed; benchmark helper only, no runtime path uses it):
- `decode_ms` is not clamped, so a negative timing would raise `ValueError: negative duration`
  from `percentile` and lose the whole report (the receiver's monotonic timings are never negative).
- A naive `source_at` would raise `TypeError` (the receiver always yields aware UTC times).
- The CLI does not validate `--symbols` itself; more than 10 symbols or an over-long symbol is
  refused by `observe_stream` with a `ValueError` traceback rather than an argparse exit 2.
- `--frames` counts receiver messages (`max_messages`), not events.

## Paper run logging edge cases

`tests/test_paper_run_logging_coverage.py` (tests only, offline: every logger gets an in-memory
fake transport; the `_http` tests patch `build_opener` so no opener is built or opened; fake
`sb_secret_FAKE_...` and unsigned JWT-shaped keys only; clock pinned; no sockets, no keys, no
orders) covers the defensive branches of `momentum/paper_run_logging.py`. The module never
submits or cancels orders; the tests only check what it would write.

| Area | Behavior pinned |
|---|---|
| Helpers | `_uuid` accepts canonical UUIDs (upper case normalized to lower), refuses `urn:`/odd-hyphen/short/long/non-string forms; `_time` needs an aware timestamp (naive, unparseable, over-64-char strings, numbers refused) and returns UTC; duplicate JSON fields and `NaN`/`Infinity` refused; `_json_bytes` maps unserializable values to `request_invalid`/`response_invalid` and enforces the size code; unknown error codes collapse to `unavailable`. |
| Keys and URLs | Legacy key accepted only with `role: service_role` claims (anon, no role, list claims, duplicate `role`, `NaN`, non-JSON, non-UTF-8, bad base64, wrong shape, >4096 chars, non-string refused) and sent as `apikey` + `Bearer`; modern `sb_secret_` is apikey only; publishable/anon keys refused. Supabase URL must be bare `https://<ref>.supabase.co` (http, port, path, userinfo, query, fragment, other hosts, malformed, non-string refused). Live Alpaca hosts refused in any URL field, including an unparseable URL whose raw text ends in `.alpaca.markets`; paper-api and data hosts allowed. |
| Factory / disabled logger | Missing `OWNER_USER_ID` -> `DisabledPaperRunLogger(reason="missing_owner")` with one warning that holds no secret; every disabled method is a no-op returning `False`/`None`. |
| `_http` | Canonical JSON body, `timeout=10`, no body when no payload; empty reply -> `None`; non-2xx -> `unavailable`; non-JSON content type, bad JSON, duplicate fields, `NaN`, non-UTF-8 -> `response_invalid`; opener errors -> `unavailable` without details or cause; unserializable body refused before open. |
| `request` | Only GET/POST/PATCH `paper_runs` and POST `paper_events`; params (<=10, key 1..64 chars, str/int values <=512 chars) and `Prefer` (<=128, no CR/LF) bounded; list payloads only for 1..250 `signal_evaluated` paper rows; owner and mode checked per row; request/response size limits. All refusals happen before the transport is called. |
| `start_run` | `run_key`/`strategy_version`/`watchlist`/`config_hash` bounds; `watchlist=None` -> `[]`; caller summary cannot set mode, live or execution flags or status; `None`/`[]` reply keeps the deterministic uuid5 id; an existing row id is reused; live-mode/non-dict/non-list replies -> `response_invalid` with no active run and no start event. |
| Events | `append_event` needs an active run; key 1..200 chars, known kind, dict payload, payload `mode: live` -> `mode_rejected`; `place_order`/`submit_order` stripped (caller dict untouched); reply must be `None`, `[]` or one row. Trade events: unknown kind refused, key truncated to 200. Unknown blocker reason -> `other`. |
| `log_candle_decisions` | One owner-bound POST with `return=minimal`, keys `candle:<batch>:<offset+i>`, `occurred_at` from `bar_end`; 1..250 decisions, non-negative int offset (bool/float refused), canonical batch UUID; non-empty reply -> `response_invalid`. |
| `log_scanner_picks` | Needs an active run; `catalyst`/`headline` stripped at top level and from dict picks; mode forced paper; key from `scanned_at`, else the clock, truncated to 200. |
| `close_run` / interrupted runs | Status 1..64 chars, `completed_at` not before start; a failed `session_ended` event still sends the PATCH; `[]` PATCH reply (already closed) is quiet; non-list/multi-row/non-dict/live/other-id replies -> `response_invalid` and the run stays active. `close_interrupted_runs` makes no request without previous instances, refuses a non-list reply, and closes only `paper-*:<previous instance>` rows owned by this owner, paper mode, still open and started before the cutoff, keeping only watchlist/config_hash/runtime/instance_id from the old summary. |

Notes (pinned, not fixed; logging only, no order path):
- `log_scanner_picks` copies the payload shallowly, so the caller's nested pick dicts lose
  `catalyst`/`headline` in place (the top-level dict is untouched).
- `_refuse_live_alpaca` allows any `*.alpaca.markets` host whose name contains `paper-api`
  (e.g. `x-paper-api.alpaca.markets`). No such live host exists today.

## Stream event decoder

`tests/test_stream_events_coverage.py` (tests only, offline: `decode_message` is a pure function
over literal JSON frames; no sockets, no websocket, no keys, no orders) covers
`momentum/stream_events.py`.

| Area | Behavior pinned |
|---|---|
| `_number` | `None` passes through; ints, floats (via `str`, so `0.1` stays `0.1`), numeric strings and Decimals accepted; booleans, non-numeric strings, lists/dicts, `NaN`/`Infinity`, zero and negatives -> `invalid price` with no chained cause. |
| Frame shape | Market must be exactly `stocks` or `crypto` (checked before parsing); bad JSON raises `json.JSONDecodeError` (a `ValueError`); bytes accepted; non-list payload or more than 1000 items -> `invalid frame` (1000 allowed); non-dict item -> `invalid message`; one bad item fails the whole frame. |
| Control frames | Anything whose `T` is not exactly `t` or `q` (success, subscription, error, bars, upper-case `T`, missing `T`) is skipped without validation. |
| Symbol / time | Symbol must be a 1..32 char string (checked before time); missing/non-string time -> `missing source time`; unparseable -> `invalid source time` (no cause); naive -> `timezone required`; offsets normalized to `timezone.utc`; Alpaca nanosecond timestamps truncated to microseconds. |
| Trades / quotes | Trade needs a valid `p` (`trade price missing` when absent/`null`), bid/ask ignored; quote needs both `bp` and `ap` with `bp <= ap` (locked quote allowed), `p` ignored; bad sides -> `invalid price`. Event `market` comes from the caller; order of events kept; `MarketEvent` is frozen and has no order fields. |

Notes (pinned, not fixed; decoder only, no order path):
- Symbols are not normalized (no upper-casing or stripping), so `" aapl "` is passed through as is.
- Duplicate JSON keys are not refused; the last value wins (`json.loads` default).
- A message without `T` is skipped silently like a control frame.
- Numeric strings (`"1.50"`) are accepted as prices.
- The module docstring says IEX stocks, but `crypto` is also accepted (used by the crypto stream).

## Forex risk screen

`tests/test_forex_risk_coverage.py` (tests only, offline: pure Decimal arithmetic over in-memory
intents/states; `compute_usd_metrics` patched only to force the non-finite and empty-message
branches; no sockets, no OANDA calls, no keys, no orders) covers `momentum/forex_risk.py`.

| Area | Behavior pinned |
|---|---|
| `_finite_decimal` | Converts via `str`, returns Decimals unchanged; bool / invalid (cause kept) / non-finite / non-positive refused with the field name; `allow_zero=True` branch (not used by the module) accepts 0 and refuses negatives. |
| `ForexRiskConfig` | Defaults; `config_id` is a stable sha256 that changes with any limit and matches after Decimal normalization; frozen; every `__post_init__` refusal (stop loss mandatory, int bounds for units/positions/feed age with bool/float refused, decimal field checks, leverage <= 5.0, margin utilization (0, 0.50], risk pct (0, 0.05], min < max stop distance, order <= pair <= total notional, per-trade risk <= daily loss, margin rate [0.01, 1.0]) and the accepted bounds. |
| `compute_usd_metrics` | USD-quote, USD-base (risk converted at the stop price) and cross pairs (with or without a quote rate); cross-pair base/quote rates must be finite positive Decimals, else `cross_pair_usd_rate_missing`. |
| `check_forex_leverage_intent` | Every refusal reason in check order with boundaries: invalid config, kill switch / non-bool, pair/id shape (pair stripped and upper-cased), duplicate id and non-set seen ids, stop loss required, non-Decimal/non-finite numbers, zero/negative quantity or price, account margin state, position count type, feed age 0..max (bool/float refused), spread 0..15 bps, daily loss at -50, 3 open positions, 1000 units, stop side for long/short, stop distance 0.05%..5% inclusive, cross rate missing, Decimal overflow and non-finite metrics -> `invalid_numeric_state`, $100 order / $250 pair / $1000 total caps, 2.0 leverage, margin rate validation and the more conservative of default/instrument rate, margin available, 20% utilization, per-trade risk `min($25, 1% NAV)`. |

Notes (pinned, not fixed; practice-only entry screen, never blocks exits):
- Duplicate `client_order_id` matching is exact (`"practice-1 "` is not a duplicate of `"practice-1"`).
- `pair_exposures_usd` is looked up under the upper-cased pair, so a lower-case key in the caller's map is ignored.
- Fractional units (e.g. `0.5`) pass the screen; OANDA would reject them on submit.
- `quote_to_usd_rate` is caller-supplied and not cross-checked against `base_to_usd_rate / entry_price`.
- Float inputs (units, prices, rates, spread) are refused rather than converted; callers must pass Decimals.

## AI advisor watch-only replay

`tests/test_ai_eval_coverage.py` (tests only, offline: in-memory replay documents, the module's
own `StubModel`, `GeminiClient` patched to fail if constructed, temp directories for the feedback
log and output file; no model key, no sockets, no broker, no orders) covers the validation and
fail-closed branches of `momentum/ai_eval.py`.

| Area | Behavior pinned |
|---|---|
| Errors and helpers | Unknown `EvalError` codes collapse to `replay_failed` (no field values or paths in the message); `StubModel` returns scripted text then raises `GeminiError("stub_exhausted")`; `_ImmediateExecutor` runs inline and `shutdown` is a no-op; `_real_number` refuses bool, NaN, +/-Inf and strings. |
| Input loading | Size limit checked before parsing (`input_too_large`); bad UTF-8, truncated, empty and too-deep JSON -> `invalid_json`; `NaN`/`Infinity` -> `nonfinite_json_number`; duplicate keys -> `duplicate_json_key`; a non-object top level -> `input_schema_invalid`. |
| Document and frames | Exact top-level keys, `schema_version` `1.0` and `kind`; provenance only `synthetic`/`recorded`; 1..200 frames; exact frame keys (`outcome` optional); frame id 1..64 chars, alphanumeric first, `[A-Za-z0-9_.-]`, unique; upper-case symbol 1..10 chars, letter first; `rules_accepted` strictly bool; 2..60 valid OHLC bars; bar starts present and unique; one (symbol, last bar) per document; exact stub keys and a stub that passes `parse_signal` (call/pattern enums, 0..1 non-bool confidence); outcome exactly `win` (true/false/null) and `r_multiple` (finite number or null); an outcome on a frame with no decision -> `outcome_without_decision`. |
| Replay guards | Watch-only envelope (`orders_submitted` 0, execution/paper flags false, every decision `submitted: false`); a stub that was not called -> `stub_not_called`; a rejected read -> `stub_read_rejected`; any logged candidate whose `submitted` is not exactly `false` -> `replay_failed`; the advisor is closed even when the replay raises; a fully unknown outcome is logged as null/null, not coerced. |
| File and CLI | `replay_file` writes the public report (no `log_path`) with `O_EXCL` and a trailing newline; missing input -> `input_read_failed`; existing output untouched -> `output_exists`; missing directory or a write error after open -> `output_write_failed`; `main` returns 0 with `ai_eval_complete`, 2 with `ai_eval_error: <code>`, 2 with `invalid_arguments` for bad args, 0 for `--help`. |

Notes (pinned, not fixed; offline research tool, no order path):
- A NaN stub confidence passed straight to `replay()` (Python API) raises a bare `ValueError`
  from `json.dumps(..., allow_nan=False)`, which runs before the `stub_invalid` try block. The
  file/bytes path cannot reach it because `_load` refuses NaN first.
- `normalize_bars` accepts raw Alpaca short keys (`t/o/h/l/c/v`), but `ai_eval` orders bars by
  `row["start"]` only, so short-key bars are refused with the misleading code `duplicate_bar`.
- Bars are ordered by the start string, not the parsed time, so mixed UTC offsets could sort out
  of time order.

## Forex practice quote observation

`tests/test_forex_observation_coverage.py` (tests only, offline: invented pricing dicts, local
stub providers, fixed clock lambdas; no OANDA client, no token, no sockets, no orders) covers the
defensive branches of `momentum/forex_observation.py`.

| Area | Behavior pinned |
|---|---|
| `_price` | Only `str`/`Decimal`; canonical rendering drops trailing zeros; zero and values above `1e18` (and every regex miss: sign, exponent, NaN, >19 integer or >18 fractional digits) collapse to the fixed `Invalid forex quote`. |
| `build_forex_watch` | Freshness bound int 1..120 (bool/float/str refused); pairs 1..10 unique approved; receipt after collection refused; non-dict/oversized responses -> `market_data_unavailable`; malformed entries skipped -> `pair_missing`; duplicates -> `quote_invalid`; `tradeable` not exactly true -> `quote_missing`; bad ladders (empty, >100, non-dict level, float price) and crossed quotes -> `quote_invalid` (locked bid == ask accepted); best bid = max, best ask = min; missing/naive/date-only/future source time -> `quote_timestamp_invalid` with no prices; stale only when strictly older than the bound. |
| `sanitize_forex_watch` | Envelope identity (schema, asset class, source, observation-only, execution disabled, bound, pairs, row count); future collection refused; row pair/status/code allowlists; receipt after collection refused; fresh rows must have no code and stale rows `quote_stale`; crossed or non-exact prices refused; missing receipt or source after receipt refused; a fresh quote becomes stale at publication but never the reverse; missing/error rows need a matching code and cannot carry bid/ask/source. |
| Summary and collector | Summary has pair names and statuses only (non-dict rows -> `error`, non-list rows -> `[]`); collector max age 1..120; `latest_prices` fallback when the provider has no `pricing`; `OandaPracticeDisabled`/`OandaPracticeError` -> `market_data_unavailable`; default clock is aware UTC. |

Notes (pinned, not fixed; observation only, no order path):
- `ForexWatchCollector.collect` absorbs only `OandaPracticeError`/`OandaPracticeDisabled`; any
  other provider exception propagates even though the docstring says equity cycles continue if
  this fails (callers must catch).
- `received_at` and `collected_at` are two separate clock reads; a clock that steps backwards
  between them makes `collect()` raise `ValueError("Receipt is after collection")`.

## Read-only stream receiver

`tests/test_stream_receiver_coverage.py` (tests only, offline: `connect` is always a fake factory
returning an in-memory scripted socket, or a fake `websockets.asyncio.client` module is injected
into `sys.modules`; coroutines are driven without an asyncio event loop because a selector loop
needs `socket.socketpair()`, which `run_kernel_offline.py` blocks; clock is a counter; synthetic
keys only; no sockets, no websocket package, no orders) covers `momentum/stream_receiver.py`.

| Area | Behavior pinned |
|---|---|
| `_safe_connect` | Subclasses the installed `websockets.asyncio.client.connect`; `process_redirect` returns the redirect exception (so it is raised, never followed); a fresh class per call; missing package -> `ImportError`. `connect=None` uses it. |
| Validation | Exact messages, all before any connect: watchlist 1..10, symbol strings 1..32 chars, `max_messages` 1..10000, foreign stocks/crypto endpoint, then both credentials required (empty counts as missing). Explicit approved endpoint accepted. The IEX and `/v2/sip` defense-in-depth checks are unreachable with the frozen `ENDPOINTS` and are forced by patching. |
| Session | Connect options `open_timeout=10`, `close_timeout=5`, `max_size=1_000_000`; auth then subscribe payloads; `wait_for` timeouts 10 (auth) and 15 (frames); auth reply must be a list containing `success`/`authenticated` (anywhere in it), else `RuntimeError` after only the auth send; non-JSON auth reply propagates. |
| Frames | `frames` counts messages (control and empty frames included), `events` only watchlist events; exact-case symbol filter; timings from the injected clock (`decode_ms` in ms); bytes frames accepted; decoder and callback errors propagate and the socket context is exited with them; crypto result `feed: crypto`. |

Notes (pinned, not fixed; opt-in diagnostic, no order path):
- A plain string watchlist (`"AAPL"`) is accepted and treated as characters (`"A"` matches), and
  the string is sent as-is in the subscribe payload. Duplicate symbols are allowed.
- `max_messages` is not type-checked: `True` reads 1 frame, `1.5` reads 2.
- `decode_ms` is reported as-is, so a backwards clock gives a negative value (monotonic in production).
- Without the optional `websockets` package, `connect=None` fails with `ImportError` only after all
  validation and the credential check.

## Forex practice trader

`tests/test_forex_execution_coverage.py` (tests only, offline: `ForexPracticeTrader` always gets an
in-memory `FakeClient` that records calls and returns invented practice-shaped dicts, so no
`OandaPracticeClient`, transport or token exists; clock fixed; `build_forex_watch` patched only to
force otherwise unreachable rows; no sockets, no orders) covers `momentum/forex_execution.py`.

| Area | Behavior pinned |
|---|---|
| `_dec` / `_quantize_price` | `None`/`""` -> default or `Missing decimal value`; Decimal passthrough; floats via `str`; NaN/Infinity refused; JPY pairs 3 dp, others 5 dp, half-up. |
| Construction | Risk config from `forex_risk_overrides`, explicit config wins, paper limits mirror it with the forex practice feed; default clock is UTC. |
| `fetch_live_quote` | Unapproved pair and pair outside a non-empty watchlist refused before any read (empty/missing watchlist = any approved pair); unusable rows -> `forex_live_quote_unusable:<code>` (`quote_unavailable` when no code); a quote fresh by the rounded-up seconds bound but older than `max_feed_age_ms` -> `quote_stale` (boundary kept); future source time clamps age to 0; non-positive mid -> `quote_invalid` (forced). |
| `_account_snapshot` | Summary must be a dict with an `account` dict in USD (case-insensitive); NAV and balance required, other fields default 0; open trades must be a list of dicts. Exposure: quote-USD `units*price`, base-USD `units`, cross `marginUsed / default_pair_margin_rate`; `currentUnits` falls back to `initialUnits`, sign ignored; per-pair sums; leverage 0 when NAV <= 0. |
| `place_order_from_live_price` | `_execution_ready` first; side and units refused before any read; stop price wins over distance, distance quantized per pair; slippage `(0, 50]` (None -> 10); MARKET (any case) gets a quantized price bound, other types none; exact intent, risk/forex state and result (signed units, USD notional, stop risk); submit refusals propagate. |
| `performance_report` | Closed trades read with the given count (default 50); wins/losses/zero P&L, missing `realizedPL` = 0; non-dict/non-list replies -> empty sample. |

Notes (pinned, not fixed; no order path changed):
- `_dec` raises `decimal.InvalidOperation` (not `ValueError`/`OandaPracticeError`) on garbage strings;
  malformed open-trade rows (empty instrument, no units/price) raise bare `ValueError`.
- The stop-loss requirement is checked after the pricing GET, and the slippage bound after the
  account summary and open-trades GETs (refused before any submit either way).
- A cross pair without `marginUsed` falls back to `units * price`, which is in the quote currency, not USD.
- `performance_report` skips non-dict closed trades but still counts them in `closed_trades_sampled`.
- `order_type` is passed through un-normalized (`"market"` gets a price bound but stays lower case).

## AI crypto paper trader edge cases

`tests/test_ai_paper_trader_coverage.py` (tests only, offline: the model is always a `StubModel`, cycle
branches use a scripted `FakeTrader` inside a real `AICryptoPaperLoop` built on the existing in-memory
`Transport`/`ConfirmedBroker` fakes, `_submit`/`_protect`/`_account_state` patched only where a test needs one
branch decision, temp log dirs; no sockets, no Gemini client, no real key, no order reaches any host) covers the
defensive branches of `momentum/ai_paper_trader.py`. The module's only order path is still
`CryptoPaperLoop._submit`; nothing here changes it.

| Area | Behavior pinned |
|---|---|
| Settings / parser | `ExecuteSettings` refuses a non-plain model id; `settings_from_reviewed` returns `None` for non-mappings, other modes, wrong types (`TypeError`) and bad model ids (`ValueError`), and drops unknown keys; fenced ```` ```json ```` replies are unwrapped, a fenced non-object still refused. |
| `LearningBook` | `_restore` skips non-JSON and non-object lines and entries for pairs outside `CRYPTO_PAPER_PAIRS`; `record_exit` returns `None` with no open entry or an unusable one (bad qty / missing entry; the open record is still popped); unparseable or missing open time -> `hold_seconds` `None`; confirmed net with zero basis -> `r_multiple` `None`, basis `confirmed_fills_estimated_fees`; a loss streak whose last outcome has no readable time stays paused (fail-closed). |
| `GeminiCryptoTrader` | Learning-memory construction failure recorded as the exception name (logged, never raised, summary `available: false`); no memory -> `learning_not_enabled`, writes are no-ops; write/summary exceptions absorbed with only the class name logged; ingestion `rejected > 0` sets `learning_evidence_rejected` and a clean ingestion clears it; default pool is one local thread; exploration never re-asks on the same `source_at`; throttle refusal queues nothing; a failed future becomes `internal_<Exception>`; a `rate_limited_429` reply starts a 300 s backoff; missing/garbage/zero decision mid -> `ai_decision_unusable`; exploration ignores decision age and price drift. |
| `_ai_buy` | Accounting review, inventory restriction and non-entry pair refused first; ranked mode needs an advanced quote, refuses on account read failure and on the ranked `decide_crypto` ceiling (called with `ranked=True` and the verified equity / buying power), and without exploration falls through to rule sizing scaled by the AI fraction; exploration refuses unreadable accounts and zero size and builds a GTC limit at the ask. |
| Watchlist `cycle` | Non-dict / unusable rows -> `quote_unusable`, other reviewed pairs -> `not_in_watchlist`; `exits_only` returns before any AI decision is consumed; retry wait skips the pair but still requests; AI exit refused for restricted inventory and below `exit_min_confidence`; exit with nothing held and `hold` -> `ai_<action>` holds; `ai_invalid` without detail carries no `detail` key; entry submit error reported with `broker_error`; request failures logged, never raised. `_sell` refuses stale quotes and reports submit errors. |
| Catalog `cycle` | Unusable and non-broker rows, protective exit submit error (pair then skipped for AI), protective exit leaving an order pending returns early, `exits_only`, `ai_error` detail, restricted AI exit, refused entry, `hold`, AI exit submit error (IOC market sell of the held qty), entries wait while another exit is due, request failures logged. |
| `_closed_learning_net` | Sums partial sells since the last buy (allocated basis or `qty * entry_price`), stops at a previous close, skips other pairs, non-dict payloads and unknown sides; a non-dict fill, unreadable `qty`, missing basis fields, non-finite P&L or zero basis -> `None` (no learning record); no journal uses only the last fill. |

Notes (pinned, not fixed; no order path affected):
- `record_exit` pops the open entry before validating it, so a corrupt entry record is dropped from `open` without an outcome.
- A loss streak whose last outcome has no readable `recorded_at` never times out of the pause.
- `_closed_learning_net` skips a journal fill with an unknown side, but a non-dict fill aborts the whole learning net.
- `settings_from_reviewed` silently ignores unknown keys in the reviewed dict.

## AI cotrade intent guards

`tests/test_ai_cotrade_coverage.py` (tests only, offline: the injected `FakeVenue` DEMO-* snapshot, no transport
call; a read-only `CfgView` over the reviewed `StrategyConfig` overrides one attribute per case) covers the guard
branches of `momentum/ai_cotrade.py` `build_ai_intent` not reached by `test_ai_advisor.py`: gated preset without
opt-in, symbol outside the preset universe (empty universe = no filter), IEX/SIP feed requirements, entry window,
session date mismatch and non-mapping session, price outside the preset range (both ends), invalid stop distance
(huge or negative tick), no signal price (drift check skipped, pattern `None` -> `ai_chart_other`), the
`min_reward_r` floor moving only the target, and a bad signal price reported as `ai_intent_invalid_input_*`. The
intent never carries a quantity and is always `mode: paper`.

## Day-trade equity session edge cases

`tests/test_day_trade_session_coverage.py` (tests only, offline: reuses the in-memory paper-api `Broker` fake and
the fixed-signal `PatternEngine` from `test_day_trade_session.py`, a scripted advisor stub instead of Gemini, temp
SQLite journal; single branch decisions patched on the session instance only; no sockets, no real key, every order
lands in the fake) covers the defensive branches of `momentum/day_trade_session.py`. No runtime code changed.

| Area | Behavior pinned |
|---|---|
| Helpers | `_whole` refuses fractional / NaN / infinite quantities; `latest_equity_buyer` and `day_trade_claims` treat a journal read failure as no owner / no claims; `scanner_picks_payload` accepts a plain string `scanned_at`. |
| Status / scan | `scan_summary` reports `status_unavailable` when the scanner or float provider `status()` raises; `exposure()` counts only the unfilled part of open own buys; a calendar answer with two rows, another date, a non-09:30 open or a close after 16:00 leaves the day unknown (retry throttled, `day_trade_calendar_unavailable`, no orders); scanner and bar failures are reported as `day_trade_scanner_failed` / `day_trade_bars_failed` with no orders; `_bars` returns nothing for no symbols and refuses a recent page with `next_page_token` or a non-dict page; an unavailable candle-decision journal (append returns `None` or raises `sqlite3` error) is an error code, not a crash. |
| Reconcile | Order identity mismatch, unknown `filled_qty`, non-positive fill price and a sell fill larger than the owned position each block reconciliation with their own code; crypto, watchlist and shared-symbol rows are left to the other sessions; a short position and an unowned open order are errors. |
| Fills / exits | A prior-day fill is not replayed into today's engine and its position is flattened as `orphan_flatten` (entries stay blocked); the orphan exit without a quote is refused as `no_quote_for_exit`; a second same-day buy fill scales into the engine position (weighted entry, applied once); a terminal unfilled entry frees the engine slot; a broken excursion tracker never breaks the exit-fill log; a working exit older than `limit_ttl_seconds` is canceled for re-price; mark-quote failures are absorbed. |
| Screen | The unfilled part of an open equity buy counts toward the account exposure cap (`exposure_limit`); non-finite or non-positive-distance stops -> `paper_intent_screen_failed`; planned loss above `$25` -> `per_trade_risk_exceeded`; a malformed quote -> `paper_intent_screen_failed`. |
| Submit guard | Execution service stopping, configuration unapproved at submit time, kill switch set between screen and submit and a symbol rescoped to another session each refuse the entry with no POST and no held slot. |
| Advisor | `note_candidate` and feedback transport failures are absorbed; zero-qty fills are not fed back; exploration with an unreadable paper account blocks reconciliation (`paper_account_budget_unavailable`); `_ai_decisions` skips symbols without series or quote, returns rule decisions unchanged when reads fail, ignores `hold`/`None`/raising signals, tags a matching rule buy as `confluence`, and never adds an AI buy while an entry is pending. Observe-only quote fallback failures return `None`. |

## Journal edge cases

`tests/test_journal_coverage.py` (tests only, offline: temp SQLite files; rows with bad payloads or timestamps
are inserted behind the API, which the append-only triggers allow; `sqlite3.connect` / `_row_count` / `sys.stdout`
patched only where one branch needs it) covers the remaining branches of `momentum/journal.py`:
an unreadable header is not refused (and a non-database still is); `open_readonly` returns `None` for a missing
file or a broken database with a valid header and leaves the bytes; `_verify_gzip_archive` accepts a missing final
newline and refuses a row-count or digest mismatch; a non-JSON payload reads as a quarantine marker, is counted once
per seq and indexed by seq/event type only (no payload bytes), and the index is skipped when read-only, below the
disk floor or unwritable; an unreadable kill-switch latch fails closed (halt + flatten); a read-only journal refuses
`append`, `append_while_halted` and `checkpoint_wal`; a checkpoint failure reports only a class
(`database_or_disk_is_full` / `journal_write_failed`); an `SQLITE_FULL` extended error code is a full volume; archive
refuses a naive clock and a missing destination, skips unparseable and naive timestamps, reports a stdout archive as
not re-read (`verified: false`) and refuses when the source row count changes.

Notes (pinned, not fixed; no order path affected):
- `checkpoint_wal` records only `sqlite3.OperationalError` via `note_write_error`; any other `sqlite3.Error` returns
  `journal_write_failed` without setting `last_write_error` or counting a skipped write.
- `archive_older_than` silently skips rows whose timestamp is unparseable or has no time zone, so those rows are never archived (they stay in the source).
- `_ai_decisions` drops the whole AI pass (rule decisions only) when `start_reads`/`wait` raises; no error code is reported in the cycle status.

## HTTP server edge cases

`tests/test_server_coverage.py` (tests only, offline: the same in-memory fake socket as
`test_worker_server_surface.py`, stub autopilot / paper worker / customer gateway that never reach a broker, temp
SQLite journal or `Journal` patched to fail at open; no sockets, no keys, no orders) covers the remaining branches of
`momentum/server.py`. No runtime code changed.

| Area | Behavior pinned |
|---|---|
| Journal open | An `OperationalError` other than a full volume is `journal_unavailable` with a read-only fallback (or `unavailable` when no readable copy); an `OSError` leaves no journal and does not try read-only; reopening clears `startup_error`; `defer_journal` leaves it unopened. |
| Control latch | No journal, or a `kill_switch()` raising `sqlite3` / OS / value / type errors, reads as halted + flatten (`journal_unreadable_fail_closed`). |
| /health | Autopilot running -> `autopilot_service`, unlocked gate, zero orders, live locked; an autopilot `state()` failure reads as not running; autopilot takes precedence over a paper worker (status not even read); a paper status failure -> `paper_status_unavailable`, locked, zero orders; empty reason / `None` order count normalized; account, reconciliation, day-trade and stock-strategy extras passed through; paper account falls back to a copy of the observation worker's dict (non-dict ignored); a writable journal below the disk floor or with a last write error is `degraded`; no journal -> null disk, fail-closed latch, `crypto_exits_only` false. |
| Readiness / state | serve-paper readiness lists the reason (default `paper_status_unavailable`) as the only blocker until active; autopilot readiness defaults to `initial_reconciliation_pending`; observation readiness adds `launch_blocker_details` only when present; `run()` without a journal is `None`; `state()` for autopilot and serve-paper shapes. |
| Customer routes | A gateway bound to another worker or origin is refused; `/v1/` preflight without a gateway is 503, a refused preflight passes its status through; non-ASCII-digit / negative / 9-digit `Content-Length`, oversized body, short body and `Transfer-Encoding` are refused before the gateway; `GatewayError` keeps its status while any other `ValueError` / `OSError` becomes a generic `invalid_customer_request` (no detail echoed). |
| Operator routes | Private GET without a journal is 503 (`/health` still answers); POST without a writable journal (missing or read-only) is 503 and latches nothing; `/api/autopilot/state` and `/api/autopilot/commands` without an autopilot are 503, command fields are checked before forwarding; unknown `/api/runs/<id>/...` suffixes and an empty run id are 404; a quarantined demo completion is not a run. |

Notes (pinned, not fixed; read-only routes, no order path affected):
- `GET /api/runs` indexes `run_id`/`metrics`/... on every `demo_run_completed` payload; a quarantined (non-JSON)
  completion row raises `KeyError` inside `do_GET`, which has no `try/except`, so the real server drops the
  connection with no HTTP response.
- `readiness()` calls `paper_worker.execution_status()` unguarded (unlike `health()`, which reports
  `paper_status_unavailable`), so `GET /api/readiness` / `GET /api/state` on serve-paper raise inside `do_GET` and get
  no response when the paper status read fails.

## Paper Alpaca adapter edge cases

`tests/test_alpaca_paper_client_edges.py` (tests only, offline: every client gets the in-memory `FakeVenue`
transport or a `Recorder`; synthetic `FAKE-KEY` credentials; clock pinned; no sockets, no keys, no real orders; the
order-path tests assert no POST/PATCH/DELETE except the one fake PATCH answer under test) covers the remaining
branches of `momentum/alpaca.py`, next to `tests/test_alpaca_adapter_coverage.py`. No runtime code changed.

| Area | Behavior pinned |
|---|---|
| `fill_report` | A non-dict order, or a missing / empty / `None` / non-numeric / `NaN` / infinite amount, stays `None` (never zero); finite values are copied as plain decimal strings. |
| Request lock | A trading method outside GET/POST/DELETE/PATCH (e.g. PUT) is refused before the transport; an https trading origin other than `paper-api.alpaca.markets` is `live_broker_url_refused` even with `assert_paper_broker_url` bypassed by patching (defense in depth). |
| Read routes | `stock_asset` validates the symbol before any GET; `historical_crypto_order_page` needs a slash-form `XXX/USD` pair (or `None`), a cursor that excludes `after`/`until` and matches `[A-Za-z0-9-]{1,80}`, and refuses non-list / >500-row / non-dict-row responses; `activity_order_identity` ignores non-UUID-shaped ids, refuses a response for another id, returns a copy from a cache bounded at 10000 (oldest evicted). |
| Equity buy guards | Buy authority refuses after the stock entry cutoff and on a weekend; the budget needs a finite protective stop strictly between 0 and the limit price (`None`, garbage, `NaN`, 0, negative, >= price refused), day-trade allowance path included. |
| Entry slot | Journaled sells and acknowledged buys are skipped without a broker lookup; a journaled buy without side or client id is unverifiable; a non-list order list, non-dict rows, missing/empty/non-string symbols, unknown order sides, unparseable or infinite position qty all fail closed; working sells and zero-qty positions do not occupy the slot. |
| Day-trade scope | Unapproved profile, changed config id or a config bound to another day-trade profile are refused; a large-cap watchlist symbol is "another paper session"; no request is journaled and no order sent. |
| `replace` | Paper blockers, a guard not returning exactly `True`, foreign / malformed / unjournaled orders and an id mismatch are refused before any PATCH; qty / limit / tick / no-change validation; a terminal order is resolved with its fill report; an unknown side is refused; three attempts max; a gate change after the durable attempt records `paper_replace_not_sent`; a PATCH `BrokerError` records `paper_replace_unconfirmed` (fill unknown) and re-raises; an acknowledged replace keeps a missing average price unknown. |

Notes (pinned, not fixed; read-only routes, no order path affected):
- `open_orders()` only `len()`-checks the response: `None` raises a bare `TypeError` (not `BrokerError`) and a
  dict is returned as-is. The entry-slot screen then fails closed on the non-list, so no order is affected.
- `activity_order_identity` uses `[0-9a-fA-F-]{36}`, so 36 dashes pass the shape check and one read-only GET is
  sent; the id echo check then returns `None`.

## Execution learning memory edge cases

`tests/test_trade_learning_coverage.py` (tests only, offline: temp-directory SQLite, in-memory fill / ledger dicts;
no client, no sockets, no keys, no orders) covers the remaining branches of `momentum/trade_learning.py`. The memory
is evidence for paper AI prompts and never an entry gate.

| Area | Behavior pinned |
|---|---|
| Helpers | `_stamp` accepts aware datetimes and refuses naive ones; `_market` aliases (`fx`/`forex`, `us_equity`, `cryptocurrency`, `/` -> crypto); `_symbol` maps `BTCUSD` to `BTC/USD` for crypto, refuses empty / non-string / over-long (32 stocks, 36 crypto) / bad-character symbols; `_safe` drops credential-like keys, maps non-finite `Decimal`/float to `None`, datetimes to UTC ISO, unknown objects to `str`, stops at depth 10; `_prompt_value` stops at depth 6 and keeps 32 keys/items and 1200 chars. |
| Storage | `_db()` rolls back and re-raises on any exception. |
| Decisions | Non-dict and live records refused; a datetime `observed_at` is stored as UTC; an id-less identical payload is idempotent by digest. |
| Confirmed fills | Non-list input refused; per-row rejections (non-dict, fill before creation, fill after the broker update, unknown side, no order identity) are isolated by savepoint; two existing orders matching broker id and client id -> `conflicting_order_identities`; symbol/market/side, broker id and client id must match the stored order; a same-cumulative replay without a snapshot row (legacy shape) is a duplicate, a changed average is refused; a larger cumulative with an older timestamp is `out_of_order_cumulative_fill`. |
| Accounting snapshots | `to_dict()` ledgers accepted; non-dict / non-list `matches` and live snapshots refused; rows without `match_id` rejected per row; a changed quantity for a stored match is refused; an incomplete refresh never erases verified fees. |

Note (pinned, not fixed): the credential filter in `_safe` is a substring match, so harmless evidence keys such as
`next_page_token` or `max_tokens` are dropped from stored context too (fail-safe direction).

## Movers quote fallback edge cases

`tests/test_stock_quote_fallback_coverage.py` (tests only, pure functions over in-memory dicts; no client, no
sockets, no orders) covers the remaining branches of `observe_movers_entry` in `momentum/stock_quote_fallback.py`:
a freshness probe that raises reads as `quote_stale`; an unparseable last-trade price is `fallback_last_trade_missing`;
a spread proxy wider than the price gives a non-positive synthetic bid (`number_must_be_positive`); an unparseable
trade timestamp is `stale_or_invalid_feed` with a null age; a bad `entry_limit` only omits the comparison; any
unexpected error returns `None` and never raises. Every record stays `accepted: false`, `order_path: "none"` and
carries no qty, intent, order or limit price.

## Autopilot guard edge cases

`tests/test_autopilot_coverage.py` (tests only, offline: every runner gets the in-memory `FakeVenue` transport from
`worker_fakes`, a pinned venue clock and synthetic UUIDs; the scheduler wait is replaced so nothing sleeps; no
sockets, no keys, no real orders; every test asserts no POST/PATCH/DELETE) covers the remaining guards of
`momentum/autopilot.py`, next to `tests/test_autopilot.py`. No runtime code changed.

| Area | Behavior pinned |
|---|---|
| `identifier` | 1-80 chars, `[A-Za-z0-9][A-Za-z0-9_-]*`; empty, leading `-`/`_`, spaces, 81 chars, punctuation, `None`, ints and bytes -> `invalid_request_id`. |
| Construction | Demo mode or a missing owner -> `paper_owner_configuration_required`; owner and account must be canonical lower-case hyphenated UUIDs (hex-only, braces, `urn:uuid:`, upper case, garbage, `None`, ints -> `invalid_owner_or_account`) before any broker call; a customer binding without a loader (or the reverse) and a non-`PaperSettingsBinding` binding are refused. |
| Lifecycle | `__enter__` is refused while active and after exit (`runner_cannot_be_reentered`); an observer account binding for another account blocks startup (`observer_account_binding_mismatch`), writes no autopilot binding and releases the session lease. |
| Commands | Unsupported actions (including wrong case), bad request ids, non-bool consent and empty / >128-char / non-string configuration versions are refused before anything is journaled; a 128-char version is accepted for a pause; commands and cycles before start or after exit -> `worker_not_running`. |
| Cycle | A ledger for another environment or account blocks the cycle as the generic `execution_cycle_failed` (no detail leaked); a session result that is not reconciled but reports no errors is still blocked with `execution_reconciliation_incomplete` and runs with `execute=False`, `allow_entries=False`. |
| Scheduler | `run()` waits between cycles but not after the last, with a 1-second floor; a stop during the wait ends the loop; `max_cycles` must be a positive real `int` (0, -1, 1.0, "2", `False` refused). |

## Handbook parser edge cases

`tests/test_handbook_coverage.py` (tests only, pure in-memory copies of `handbook_rules.json` and temp files; no
network) covers the remaining branches of `momentum/handbook.py`, next to `tests/test_handbook.py`: every
`parse_handbook` refusal (non-string / blank text fields, empty or non-object sources, non-object source, `http://`
url, missing source title / kind, empty or non-list rules, non-object rule, no / unknown sources, `enforced_in` not
a list of `file:symbol` strings, `prompt` not a real bool, blank category / title / rule, non-string note, non-text
id); stripping of text fields; a source without url; `Handbook.rule` raising `KeyError` (case sensitive);
`in_code` following status; `load_handbook` errors naming only the exception type; unknown exploration markets
(`forex`, `all`, empty, `None`, wrong case) refused and concepts filtered per market with their sources; prompt
summaries that skip a section with no prompt rules (header only when none), `max_chars` type / floor checks,
unknown markets refused and a generator of markets giving the same text as a tuple.

## SEC float evidence edge cases

`tests/test_sec_float_coverage.py` (tests only, offline: in-memory EDGAR-shaped transport from `tests/test_sec_float.py`,
pinned clock, synthetic contact User-Agent; no network) covers the remaining branches of `momentum/sec_float.py`:
strict ISO `_day` dates; `_shares` rows must be a list of objects; a filing window with missing, uneven or non-list
columns is `sec_filing_window_unverified`; a periodic filing after the cover date is `sec_share_count_superseded`;
the contact User-Agent check (no name, no address, too long, non-ASCII, bytes) refuses construction; non-periodic
fact rows are ignored even with a bad accession; a malformed fact list or a bad accession on a current row is
`sec_invalid_evidence`; two counts (or two accessions) for the same latest filing are `sec_conflicting_share_count`
while an identical repeat is not; a ticker directory that is not an object leaves the ticker unresolved and
malformed directory rows (non-object, non-string ticker, non-int / bool / out-of-range CIK) are invalid evidence after
one request; the per-scan request budget runs out mid-lookup without a further request, caches nothing for that
symbol, keeps cached symbols answering without requests and is restored by `begin_scan`.

## Candle-pattern refusal branches

`tests/test_candle_patterns_coverage.py` (tests only, pure functions over the invented fixtures of
`tests/test_candle_patterns.py`; no network, no orders) covers the remaining branches of `momentum/candle_patterns.py`:
`PatternParams` validation (timeframe, pullback range, `max_retrace` bounds) and `bar_minutes`; `describe()`; a
zero-range bar is never a hammer; the hammer-at-pullback-low confirmation only for an earlier in-range index;
no-volume history gives an unknown surge; and the refusal reasons `flag_impulse_too_small`, `micro_no_run` (red
run), `micro_run_below_vwap`, `micro_run_too_small`, `micro_pause_broke_vwap`, `micro_waiting_close_above_trigger`,
`orb_range_has_gaps`, `orb_after_window`, `orb_below_vwap`, `reclaim_vwap_chop`, `reclaim_no_volume_surge`,
`higher_low_below_vwap`, `higher_low_already_broken` and `higher_low_no_volume_surge`. Lines 320 and 322 are
unreachable (see the table above).

## Observation worker edge cases

`tests/test_observation_worker_coverage.py` (tests only, offline: in-memory `PaperFake` broker from
`test_paper_trading_release`, `StockPaperClient` on that transport, pinned venue clock, `DisabledPaperRunLogger`,
temporary SQLite journals, scheduler waits replaced so nothing sleeps; no sockets, keys or real orders) covers the
remaining branches of `momentum/observation.py`:
`StockPaperClient` reads refuse missing credentials and a stopping process, and its mutations refuse a cleared
`PAPER_TRADING_ENABLED` and any paper blocker (wrong reviewed hash) before the transport is reached;
`auto_opening_baseline` is not proof for another environment or account, falls back to the flat-account proof when
the broker creation time is unreadable, refuses non-list positions, returns `None` without writing when the
temporary file collides (and its cleanup fails), and stays unproven when the written file cannot be read back;
`_strategy_summary` counts only the first rejection reason; `_FailSoftSnapshotBuilder.chart_bars` passes through;
`serve-paper`: a refused paper host is recorded and never arms execution; accounting failures
(`ActivityImportError` code, baseline mismatch, other error) become ledger blockers without failing the cycle; a
failed day-trade cycle is isolated and `/health` tolerates a failing scan summary; a session that did not take the
execute request marks the cycle `paper_cycle_failed`; a stage failure and a command-poll failure after evaluation both
disarm execution; a crypto sanitizer runtime error drops the watch (`crypto_watch_unavailable`); an unreadable order
journal keeps the last order count; crypto exit-only resumes take priority while halted, a resume channel error is
reported without detail, the crypto hook runs exits-only when permitted and fails closed
(`crypto_paper_cycle_failed`); the unbounded scheduler records full-volume / `ObservationError` / other faults and
keeps going, while a bounded run re-raises. Every broker-facing test asserts no POST/DELETE/PATCH.

## Paper session edge cases

`tests/test_session_edge_coverage.py` (tests only, offline: in-memory `FakeVenue`, pinned venue clock, scripted
in-memory advisor instead of Gemini, temporary SQLite journals; no sockets, keys or real orders) covers the remaining
branches of `momentum/session.py`: advisor construction failure, an advisor whose `enabled` raises, a failing chart
read (falls back to snapshot bars), unfilled orders skipped when confirmed fills go to the advisor, an advisor
`record_outcome` failure that does not block the protective exit, cotrade AI candidates without an intent (recorded,
not traded) or over the AI limits (not submitted); blank or missing `filled_qty` is `filled_quantity_unknown`; the
daily loss cutoff pauses new entries; the Momentum V2 trail high initialises lazily, ignores an unusable quote and
keeps the in-memory high when the journal write fails; the entry screen counts held positions, open entry remainders
and seen client order ids and fails closed (`paper_intent_screen_failed`) on an unreadable account; Momentum V2 daily
caps count unconfirmed requests until they are marked not sent and turn an accepted entry into
`entry_candidate_rejected_by_limits`. Lines 433 and 534 are unreachable (see the table above) and are kept as defense
in depth.

## Opening-range guard edge cases

`tests/test_movers_opening_range_guard_coverage.py` (tests only, pure functions over invented 1-minute bars; no I/O,
no broker, no network) covers the remaining branches of `momentum/movers_opening_range_guard.py`: `gap_pct` returns
`None` for unparseable, non-finite or non-positive prior-close / first-open prices; a sub-penny opening-range low (or
min-distance floor) that rounds the stop to 0.00 is refused as `invalid_opening_range_stop` and the caller's stop is
returned unchanged; an unparseable market cap is treated as unknown (so a 10% gapper is still a half-size small cap);
an unparseable prior close means no gap and full size; `scaled_qty` floors. The guard only changes entry decisions;
which movers are scanned or watched is not touched.

## Free-IEX candle profile edge cases

`tests/test_small_cap_candle_patterns_iex_v1_coverage.py` (tests only, offline: synthetic scanner/float/news providers
from `test_small_cap_candle_patterns_iex_v1`, invented bars, no broker, no network; the engine only returns `Decision`
objects) covers the remaining branches of `momentum/small_cap_candle_patterns_iex_v1.py`: params refusals
(non-bool exploration flag, price band, timeframes); the exploration gate still refuses a non-positive or infinite
scanner price; invalid paper account budgets; a blocked engine never calls the scanner; the legacy gate reads a fresh
news catalyst; `on_bar` without a session, with an unknown timeframe, outside regular hours, for a duplicate bar and
for a disabled timeframe; exploration needs a rising close; `admit` refusals after the entry cutoff, at the daily
trade cap, for a stop above entry, a stop too tight for IEX noise, an entry extended past the trigger, a missing paper
account budget in exploration and a spent daily-loss budget (zero quantity); a one-share target exits in full;
exploration `manage` clears the three-loss halt; a full exit past the daily loss halts the day; a failing MFE/MAE
summary returns `{}`.

Notes (pinned, not fixed): a `NaN` scanner `last` raises `decimal.InvalidOperation` at the price-band comparison in
`candidate_gate` (the error propagates out of the gate; the row never becomes a candidate).

## IEX snapshot discovery edge cases

`tests/test_stock_discovery_coverage.py` (tests only, offline: in-memory transport or an in-memory opener in place of
urllib, synthetic FAKE credentials, invented snapshot values; no sockets) covers the remaining branches of
`momentum/stock_discovery.py`: redirects are refused; `_instant` rejects wrong types and oversized text; `_universe`
defaults to the bounded liquid universe; numeric text length and count bounds; a bar without a string time and a
snapshot map over 50 symbols project to `screener_response_invalid`; invalid maximum ages are refused by
`build_stock_discovery` and the collector; an oversized response body and non-object JSON raise
`StockDiscoveryError`; `_get` refuses other paths and feeds, and a tampered `HOST` constant (http, trading host,
look-alike host), before the transport is called. Every transport test asserts GET only (no POST/DELETE/PATCH).

## Account activity import edge cases

`tests/test_activities_coverage.py` (tests only, offline: `PaperClient` on an in-memory transport serving invented
activity pages and `/v2/orders/<id>` identities, synthetic FAKE credentials; no sockets) covers the remaining branches
of `momentum/activities.py`: a crypto-tagged FEE on a reviewed pair is segregated from the equity ledger; a symbol-less
CFEE with an unparseable amount stays an `unattributed_non_equity_fee` blocker; a crypto FILL on an unreviewed symbol
blocks as `unreviewed_non_equity_asset`; in `fetch_activities`, a slashless `...USD` FILL without an asset class reads
the order identity once (cached for the next row): a `us_equity` identity makes it an equity fill, a `crypto`
identity segregates it, and a lookup `BrokerError` or a client without `activity_order_identity` keeps it an
`ambiguous_slashless_fill_requires_order_identity` blocker; the scan deadline is checked after each identity read.
Every transport test asserts GET only (no POST/DELETE/PATCH). Lines 190-191 and 356 are unreachable (table above).

## AI chart advisor edge cases

`tests/test_ai_advisor_coverage.py` (tests only, offline: the in-memory `FakeGemini` client and synchronous executor
from `test_ai_advisor`, FAKE API key, temp log folders, a scripted in-memory learning memory; no Gemini, no sockets,
no broker) covers the remaining branches of `momentum/ai_advisor.py`: a failing `ExecutionLearningMemory` constructor
is recorded as `learning_error` (summary reports unavailable) instead of raising; restore skips unparseable feedback
lines; a read-queue failure is logged and returns what was already queued; a failed read future becomes an
`internal_<Error>` error signal; `save_charts` writes the PNG under the log folder; duplicate and post-submit candidates
are logged once; the candidate and outcome memories are bounded (cleared past 8192 / 4096); a candidate logging error is
swallowed; rejected learning evidence is flagged and later cleared; learning write and summary failures are reported;
`close()` swallows an executor shutdown error and is idempotent.

## Daily research note edge cases

`tests/test_ai_research_coverage.py` (tests only, offline: `GeminiClient` replaced by an in-memory fake class, FAKE
API key, invented bars; no Gemini, no sockets) covers the remaining branches of `momentum/ai_research.py`: a non-text
note is refused (and a non-text reply falls back to rules-only); with no injected client the note builds one from the
config with a 15-second timeout floor; a disabled or keyless config never builds a client; the CLI ignores an invalid
advisor environment (message on stderr, no key echoed) and writes a rules-only note.

## Strategy preset lookup

`tests/test_presets_coverage.py` (tests only, pure functions) covers `get_preset` refusing unknown preset ids and
`default_watchlist_for_preset` (default, `None`/empty id, each preset's own watchlist).

## First-pullback strategy edge cases

`tests/test_strategy_coverage.py` (tests only, pure functions over the invented `valid_snapshot` fixture from
`test_strategy`; the strategy only returns `Decision` objects, no broker) covers the remaining branches of
`momentum/strategy.py`: `StrategyConfig` refuses non-boolean flags, an unknown preset, a float/catalyst flag that does not
match the preset, more than 10 / lowercase / non-tuple / duplicate symbols (exploration lifts only the 10-symbol cap),
`min_green_impulse_bars` outside the impulse window and an unparseable entry window; an empty liquid universe falls back
to the reviewed symbols; Momentum V2 needs every setting, fractions below 0.10, `min_close_position <= 1` and per-symbol
entries within daily entries; `lookup_same_clock_volume_median` feed mismatch, empty or non-mapping medians, `HH:MM`
keys and a missing clock (rejected as `mixed_feed` etc. in `evaluate_setup`); relaxed (non-strict) impulse shape
refusals (small green body, too few green bars, no net rise); pullback close or (strict) high rising; exploration
refusals before 09:30 ET, on a mixed feed, out-of-order history and falling bars with the quote below the last close;
a penny low makes the exploration stop half the observed low.

## Stream latency primitives edge cases

`tests/test_stream_latency_coverage.py` (tests only, offline: pure functions and an injected fake monotonic clock; no
sockets, no credentials, no broker, no order placement) covers the remaining branches of `momentum/stream_latency.py`:
`TradeTrace.mark` refuses a timestamp earlier than any recorded stage (`nonmonotonic timestamp`, line 32) and does not
record it, while equal timestamps are allowed (0 ms duration); an unknown stage is refused before the clock is read;
all nine `STAGES` can be marked in order. `percentile` refuses a fraction outside `[0, 1]` (line 47) and a negative
duration (line 49; already hit elsewhere in the suite, now pinned here too), returns the min/max at fractions 0/1 and the nearest rank in between, and returns `None` for an
empty list before checking the fraction. `latency_summary` counts complete vs missing traces and reports p50/p95/p99;
an empty trace list gives zero samples and `None` percentiles. No unreachable lines. Old draft PR #6 also edits this
module; nothing here depends on it.
