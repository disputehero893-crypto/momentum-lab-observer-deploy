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

## Unreachable lines (documented, not tested)

| Module:line | Guard | Why it cannot fire |
|---|---|---|
| `activities.py:145-146` | `except InvalidOperation` around `Decimal(raw)` | `raw` already passed `_DECIMAL` (`[+-]?(\d+(\.\d*)?\|\.\d+)`), and every string that regex admits (including Unicode `\d` digits) is a valid `Decimal` literal. |
| `ledger.py:107-108` | `except InvalidOperation` around `Decimal(encoded)` | Same reasoning: `_NUMBER` only admits ASCII decimal literals that `Decimal` always parses. |
| `crypto_observation.py:79` | `PRICE.fullmatch` failure after formatting | Earlier checks bound the value to `0 < n <= 1e18` with exponent in `[-18, 18]`, so the fixed rendering has at most 19 integer and 18 fractional digits, which `PRICE` always matches. |
| `crypto_observation.py:213` | missing/error row `receipt_ns > now_ns` ("Future receipt") | Every row already enforces `receipt_ns <= collected_ns`, and the envelope enforces `collected_ns <= now_ns`. |
| `market_observation.py:83` | fixed price string longer than 64 chars | Same bounds as above cap the rendering at 38 characters. |
| `strategy_review.py:78` | `whole_digits > 10` in `_nanoseconds_floor` | The preceding guard requires `0 < seconds <= 5`, so the value has at most one integer digit and `len(digits) + exponent + 9 <= 10`. |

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
