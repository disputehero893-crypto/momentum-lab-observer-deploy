# Stock day-trade profiles (paper only, OFF by default)

Three opt-in profiles hold Derek's stock day-trading rules in code. **None is on.**
The worker keeps trading the default `liquid_large_cap_iex_v2` strategy, and the
reviewed config hash for today's configuration is unchanged.

| Profile | Rules from | Data it needs | State in this release |
| --- | --- | --- | --- |
| `large_cap_day_trade_v1` | The bot's v1 large-cap rules (ChatGPT chat "Day Trading Strategies Comparison", draft PR #14) | Free Alpaca IEX 1-minute bars | Off. Engine + tests only; not wired into the paper loop yet |
| `ross_cameron_small_cap_v1` | Ross Cameron's public small-cap momentum rules (same chat, asked Nov 26 2026) | Share float, news catalysts, full-market gainers, SIP feed | Off **and hard-gated**: refuses to trade, no paid provider exists |
| `small_cap_candle_patterns_iex_v1` | Ross's selection + risk rules, with candle patterns and IEX-relative volume (Derek, Nov 26 2026: no SIP, "watch candles for patterns") | Free IEX bars, Alpaca movers (+ news when available), reviewed public float facts or entitled FMP | Off by default. Available in `serve-paper` |

Source files: `momentum/day_trade_core.py` (session clock, bars, VWAP/ATR,
sizing, counters), `momentum/large_cap_day_trade_v1.py`,
`momentum/ross_cameron_small_cap_v1.py`, `momentum/day_trade_profiles.py`
(selection, blockers, hash block). Tests: `tests/test_day_trade_*.py`,
`tests/test_large_cap_day_trade_v1.py`, `tests/test_ross_cameron_small_cap_v1.py`.

## How a profile is selected (and why nothing happens yet)

`DAY_TRADE_PROFILE` is empty by default. Allowed values: empty/`off`,
`large_cap_day_trade_v1`, `ross_cameron_small_cap_v1`. Anything else fails config
validation.

When a profile is selected:

1. `Config.review_hash()` gains a `day_trade_profile` block (below), so
   `PAPER_REVIEWED_CONFIG_HASH` must be recomputed and approved by Derek.
2. `Config.paper_blockers()` gains `day_trade_profile_runtime_not_wired` until the
   follow-up wiring PR lands. **Because every paper path (stocks, crypto, OANDA)
   requires an empty blocker list, selecting a profile today would pause all paper
   order placement.** Do not set it before the wiring PR.
3. `/ready` → `configuration.day_trade_profile` shows the selection, whether it is
   active, and every blocker. `launch_blockers` lists the same reasons.
4. The unchanged `RiskManager` still rejects intents from both profile ids
   (`unapproved_intent_mode_or_profile`) until the wiring PR adds them to
   `APPROVED_PAPER_PROFILES`.

The wiring PR is kept separate because it touches `observation.py`,
`session.py`, `alpaca.py` and `paper_runtime.py`, which PR #57 owns.

## large_cap_day_trade_v1 (BOT/v1 rules)

- Universe AAPL, MSFT, SPY; long only; regular-session bars and entries only;
  entries carry `extended_hours=false`.
- Indicators: completed 1-minute bars, 15-bar warmup, ATR = SMA of 14 true
  ranges (first bar = high-low), session VWAP from each bar's VWAP (IEX proxy),
  reset daily, no forward fill (a missing minute drops any setup in progress).
- Regime: D10 efficiency >= 0.30, VWAP up >= 0.10 ATR over 5 bars, close above
  VWAP, 8 of the last 10 closes above VWAP = UP (DOWN mirrors; else CHOP;
  zero path = CHOP; short history = NOT_READY). Only UP qualifies a setup; DOWN
  cancels. AAPL/MSFT also need a fresh same-minute SPY close above SPY VWAP and SPY
  VWAP not lower than 5 minutes earlier (feed SPY's bar before AAPL/MSFT each minute).
- ORB retest: 15-bar opening range (09:30-09:44); breakout = close > ORH + b with
  the previous close at or below (b = max($0.02, 0.10 x A0), A0 frozen at the
  breakout); retest within 5 bars with a low in [ORH - b, ORH + 0.25 A0]; a close
  below ORH - 0.5 A0 cancels; a separate confirmation bar must close above ORH + b,
  the prior bar's high + b and VWAP + b by the 6th bar; stop = lowest low after
  the breakout through confirmation - b; max one filled ORB per symbol per day.
- VWAP pullback: bar before the pullback is UP (A0 frozen there); at least one
  of the prior 10 closes >= VWAP + 1.0 A0; the first lower close starts it; 2-5
  pullback bars, one touching VWAP +/- 0.25 A0; a close below VWAP - 0.5 A0
  cancels; confirmation closes above VWAP + b and both prior highs + b; entry
  limit must be <= VWAP + 1.25 A0; stop = lowest low of the pullback through
  confirmation - b; max lifetime 6 bars; re-arming needs a fresh UP bar.
- Windows (ET): 09:45-09:50 ORB; 09:50-10:45 ORB or VWAP; 10:45-11:30 VWAP;
  11:30-13:30 nothing; 13:30-15:00 VWAP; nothing after 15:00. ORB wins a tie.
- Entry: buy limit = signal close + 0.20 A0, cancelled after 60 s, at the entry
  cutoff, on a close at the stop, or when the day halts. Skipped unless
  0.75 A0 <= entry - stop <= 2.5 A0 (the stop is never moved).
- Exits: target entry + 2R on the full position; structural stop; no-progress
  exit at 10 min if price never reached +0.5R; max hold 45 min; daily-loss and
  session flatten override. Partials, breakeven, trailing and scale-ins are off
  and cannot be switched on in v1.
- Sizing: E_ref = min(session-start equity, $100k); per campaign 0.025% ($25),
  per symbol 2.5% ($2,500), gross 5% ($5,000), committed risk 0.05% ($50), daily
  loss 0.075% ($75), 2 campaigns. **Each cap is the stricter of the spec and the
  global `RiskConfig`**, so with today's `RiskConfig` it trades at most $25 risk,
  $1,000 notional, $75 a day and one position at a time. Shares =
  floor(min(risk/(P-S+c), open-risk/(P-S+c), symbol $/P, gross $/P)), whole
  shares, c = max($0.02, 0.0002 x P, RiskConfig allowance); skip under 1 share.
  Admission also needs round-trip cost (0.5 bp a side) <= 20% of the stop distance.
- Caps and cooldowns: one active or pending campaign per symbol; 3 campaigns per
  symbol and 6 per day; a symbol is off after 2 losing campaigns; 10-minute
  cooldown after a win or breakeven, 15 after a loss. Counters, positions and
  pending orders survive a restart (`to_state()` / `state=`).
- Session: no new buys after 15:30 ET, flatten from 15:50 ET. Early closes use
  close - 30 / close - 10 (13:00 close -> 12:30 / 12:50); the broker calendar's
  close should be passed in, with Nov 27 and Dec 24 2026 built in as a fallback.
  Prior-day positions are liquidated at the first check.
- Data: a completed bar can only produce an entry if it was first received
  within 10 s of its end; stale bars block entries. RVOL is logged only.

## ross_cameron_small_cap_v1 (Ross Cameron rules)

- Five-factor gate: price $2-$20, float < 20M, RVOL >= 5x, up >= 10%, news
  catalyst published in the last 24 h. Top-5 gainer is logged as a preference.
- Gap and Go (09:30-10:00 ET, gap > 4%): close through the premarket high, or a
  1-minute opening-range breakout with the stop at the first candle's low.
- Bull flag (09:30-11:30 ET): >= 2 green impulse bars moving >= 2%, then 2-3 red
  candles (4+ rejected), retrace <= 50%, no pullback low under VWAP (a 9-EMA break
  is a logged warning); entry on a bar that breaks and closes over the last red
  high; stop at the pullback low - 1 cent; stops wider than $0.20/share skipped
  (Ross's example); no chasing more than 0.5R past the trigger.
- Exits: sell half at +2R and move the stop to entry; the first red 1-minute
  candle close exits (before or after the partial); session flatten.
- Discipline: stop for the day after 3 losing trades in a row or at the daily
  max loss; at most 5 trades a day (BOT safety cap; Ross aims for 3-5).
- Risk: $25 per trade, $75 a day, $1,000 notional, one position. Ross's own
  numbers can only be lowered by `RiskConfig`, never raised.
- **Hard gate.** `FloatProvider`, `CatalystProvider` and `GainersScanner` are
  interfaces only. With any of them missing, or with a non-SIP feed, the engine
  returns `profile_blocked` for every bar and the config lists
  `float_provider_missing`, `catalyst_provider_missing`,
  `gainers_scanner_missing`, `requires_sip_or_full_tape_feed`.

## Data the Ross profile would need (public prices, checked Nov 26 2026)

Nothing here is bought or wired. Each line needs Derek's explicit yes.

| Need | Option | Public price | Notes |
| --- | --- | --- | --- |
| Full tape (SIP) for RVOL, premarket highs, small-cap bars | Alpaca Algo Trader Plus | $99 / month | Same Alpaca account; adds SIP websocket and unlimited symbols |
| Full-market gainers | Alpaca screener `movers` endpoint | Included with Alpaca data (computed from SIP) | Top 1-50 gainers; plan coverage on Basic not verified |
| News catalyst | Alpaca News API (Benzinga) | Included with Alpaca data; real-time may need the paid plan | Alpaca said pricing could change after its beta |
| Share float | Massive (ex-Polygon) `/stocks/vX/float` | $0 Basic (5 calls/min, latest float only); Starter $29 / month | No point-in-time history |
| Share float (alt.) | Financial Modeling Prep shares-float | Starter $29 / month ($19 billed yearly) | US exchanges |

Cheapest complete set on paper: about **$99 / month** (Algo Trader Plus + free
float endpoint), before testing whether the free pieces are good enough.
Switching to SIP would also trip the current preset's `liquid_preset_requires_iex`
check, so the wiring PR has to handle the feed per strategy.

## What enabling changes in the reviewed hash

Selecting a profile adds this block to `review_hash()` (nothing else changes):

```json
"day_trade_profile": {
  "profile": "large_cap_day_trade_v1",
  "profile_config_id": "<sha256 of every LargeCapV1Params value>",
  "effective_caps": {"per_campaign_risk": "25.00000", "symbol_notional": "1000",
                     "gross_notional": "1000", "committed_risk": "25",
                     "daily_loss": "75.00000", "max_simultaneous": 1, ...},
  "universe": ["AAPL", "MSFT", "SPY"], "feed": "iex",
  "entry_extended_hours": false, "limit_ttl_seconds": 60,
  "risk_config_id": "<RiskConfig fingerprint>"
}
```

For the Ross profile the block names `ross_cameron_small_cap_v1`, its own
`profile_config_id`, `universe: ["full_market_scanner"]` and feed `sip` (and the
top-level `feed` would change to `sip` as well). Any change to a profile
parameter or to `RiskConfig` changes the block and therefore the hash. Tests pin
the current hashes so an accidental change fails CI.

## Data adapters for ross_cameron_small_cap_v1 (`momentum/day_trade_data.py`)

Real implementations of the three provider interfaces, **off by default** and not yet
wired into the paper loop (the wiring PR follows #57). They only exist as objects when
`build_provider_set(env)` is called, and that returns an empty `ProviderSet` unless
`DAY_TRADE_DATA_PROVIDERS_ENABLED` is true. They never read `DAY_TRADE_PROFILE`, are not
inputs to `PAPER_REVIEWED_CONFIG_HASH` (pinned by tests), and the profile still refuses to
trade on `ALPACA_DATA_FEED=iex` (`requires_sip_or_full_tape_feed`).

| Adapter | Interface | Source | Notes |
|---|---|---|---|
| `FmpFloatProvider` | `FloatProvider` | FMP `/stable/shares-float` (Starter plan, `FMP_API_KEY`) | Float cached per symbol per New York day; unknowns retried after 5 min; 200 calls/min budget (plan allows 300); 429/5xx start a 60 s cooldown. FMP returns the current float, so use it for live/paper scans only. |
| `AlpacaMoversScanner` | `GainersScanner` | Alpaca screener movers + snapshots + daily bars | Pre-filters to the $2-$20 / +10% window, then adds RVOL = today's daily volume / mean of the previous 20 daily volumes, both from the configured `ALPACA_DATA_FEED`. Missing history gives RVOL 0 (gate rejects). `premarket_high` is None. |
| `AlpacaNewsCatalystProvider` | `CatalystProvider` | Alpaca news (`/v1beta1/news`, sourced from fiscal.ai) | Newest item tagged to the symbol in the last 24 h and not after `as_of`; roundups tagged to more than 3 tickers are ignored; 5 min cache. |

All adapters: read-only GETs to two fixed hosts (`financialmodelingprep.com`,
`data.alpaca.markets`), no redirects, 5 s timeout, 2 MB body cap, request budgets, and any
failure means "unknown" (`None` / `[]`) so the five-factor gate rejects. Keys are never in
errors, `repr()` or `status()` (counters only).

Known gaps: the free movers list resets at 09:30 ET and shows the previous session until
then, so **premarket gappers are invisible** (a stale list returns no rows); RVOL on the
IEX feed is a same-feed proxy and reads low early in the day; free IEX bars are not the
full tape, so a SIP feed is still required before the profile can trade.

Env names a future deployment would set (names only): `DAY_TRADE_DATA_PROVIDERS_ENABLED`,
`FMP_API_KEY`, plus the existing `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` / `ALPACA_DATA_FEED`.

## small_cap_candle_patterns_iex_v1 (IEX, movers, news, and verified float)

Derek did not approve the $99/mo SIP feed and asked to "see what we can do with
what we have and by watching candles for patterns". Research and sources:
`docs/handbook/11-candle-patterns-on-free-data.md`.

* Files: `momentum/candle_patterns.py` (pure detectors, 1m and 5m, plus 5m bar
  builder and IEX-relative volume helpers), `momentum/small_cap_candle_patterns_iex_v1.py`
  (engine), `momentum/candle_replay.py` (offline replay). Tests:
  `tests/test_candle_patterns.py`, `tests/test_small_cap_candle_patterns_iex_v1.py`,
  `tests/test_candle_replay.py`.
* Gate: price $2-$20, verified share float < 20M, up >= 10%, and IEX pace RVOL >= 2x.
  Pace RVOL is the scanner's same-feed RVOL divided by the share of a normal day
  already traded. News is preferred (`catalyst_policy="require"` makes it mandatory).
* Entry: one of bull flag, first pullback, micro pullback (1m), 5-minute
  opening-range breakout, VWAP reclaim or higher-low breakout; the trigger bar must
  close over the level with a strong close or bullish engulfing (or a hammer at
  the pullback low) and an in-session IEX volume surge (>= 1.25x on 1m or 1.10x
  on 5m versus its own recent bars). Bull flags require a 2.5% impulse on 1m
  or 4% on 5m and allow a 55% retracement. Entries start at 09:35 ET and end
  30 minutes before the exchange close. At least half of the expected bars must
  have printed within the recent 10-minute coverage window.
* Exits and risk: stop one tick under the pattern low (3 cents to 4% of price, 8% on 5m);
  half at 2R then stop to entry; runner exits on a close under the 9-EMA; session
  flatten begins 10 minutes before the exchange close; three losses in a row
  ends the day; global caps ($25/trade, $75/day,
  $1,000 notional, one position, 5 trades/day).
* Blockers when selected: `float_provider_missing`, `gainers_scanner_missing`,
  or unavailable exchange calendar. News is optional and `ALPACA_DATA_FEED=iex`
  is allowed (so is `sip`).
* The selected profile's effective parameters contribute to the reviewed
  paper configuration hash. Reapprove the paper configuration after changing
  the entry window or thresholds.

### Offline replay

```
cd worker
FMP_API_KEY=... python -m momentum.candle_replay --start 2026-10-13 --end 2026-11-25 \
    --bars fmp-5m --out /tmp/candle-replay.json
# with Alpaca keys, the 1-minute IEX bars the live profile would see:
FMP_API_KEY=... ALPACA_API_KEY=... ALPACA_SECRET_KEY=... python -m momentum.candle_replay \
    --start ... --end ... --bars alpaca-iex
```

Keys come only from the environment and are never printed or written; the cache
holds market data only.

### Replay results (Nov 26 2026; honest, small, NOT evidence of an edge)

Window 2026-10-13 to 2026-11-25 (32 sessions). Bars: FMP 5-minute (the box has
no Alpaca keys, so the 1-minute IEX replay was not run). Universe: 2,224 current
listings ($1.5-$25, cap < $2B) -> 1,293 had a day whose high reached +10% -> 660
with current FMP float < 20M -> 2,628 symbol-days. 221 symbol-days passed the
gate at some bar between 09:35 and 11:30 ET; patterns fired 28 times.

| Run | Change | Trades | Win rate | Avg R | Total R | P&L at $25 risk |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | as first written (4% stop cap on every timeframe) | 2 | 50% | -0.23 | -0.46 | -$17.41 |
| 2 | 5-minute stop cap 4% -> 8% (21 of 28 signals had been rejected for stop width) | 7 | 14% | -0.72 | -5.05 | -$94.55 |

Run 2 by pattern: higher-low breakout 3 trades (1 win, -0.17R avg), VWAP reclaim
2 (0 wins), bull flag 1 (loss), ORB 1 (loss). After run 2 no more tuning was done
on purpose: with 7 trades, tuning would only fit noise ([S17]).

Caveats: 5-minute consolidated bars, not 1-minute IEX (micro pullback and all
1-minute patterns untested, IEX gaps/noise not reproduced); survivorship (today's
listings only); current float, not point-in-time; the live scanner only sees
Alpaca's top movers from 09:30 ET while the replay sees every qualifying stock;
no news filter; modelled fills (no halts, partial fills or SSR). Read this as
"the profile trades rarely and lost money in a short sample", not as a verdict.

## Runtime: the separate day-trade equity session (`momentum/day_trade_session.py`)

`small_cap_candle_patterns_iex_v1` is wired into `serve-paper` as its own session. The other two profiles are still not wired and still block stock entries when selected.

- **Where it runs.** It runs inside the same `ObservationWorker` cycle, after the large-cap session. It uses the same paper client (paper-api only), journal, kill switch and session ledger. It is built only when the command is `serve-paper` and `DAY_TRADE_PROFILE=small_cap_candle_patterns_iex_v1`. `serve-observe` never builds it.
- **Scope.** It works the same way #65 segregates crypto.
  - It trades only symbols outside `WATCHLIST`, never crypto, and regular-session limit orders only (`extended_hours=false`).
  - Its orders use their own journal events (`day_trade_order_*`). Its own checks cover only its own symbols: owned positions against broker positions, and unowned open orders.
  - The large-cap session now leaves crypto rows and day-trade-owned rows out of its own position and open-order check. A truly unknown equity position still blocks it.
- **Data.** The adapters supply reviewed public float facts or entitled FMP float, Alpaca movers, and Alpaca news. Bars are IEX 1-minute bars from the paper client, with a backfill from 09:30 ET for a new symbol and a bounded recent window afterwards.
- **Missing providers.** The provider flag, Alpaca credentials, and at least one verified float source are required for this session. `/health` reports `float_provider_missing` or `gainers_scanner_missing` when appropriate. A candidate missing a usable share-float count is rejected as `float_unknown`. These provider gates apply only to the candle session.
- **Risk.**
  - Engine caps are clamped to `RiskConfig`: $25 per trade, $75 per day, $1,000 notional, one position, 3-loss halt and 5 trades a day.
  - Every entry also goes through #8 `check_paper_intent`, with account-wide stock exposure and position count (large-cap included) and the shared realized-P&L ledger.
  - The large-cap entry screen also counts the day-trade session's exposure.
- **Exits.** Protective exits are never screened. They are limit-at-bid sells and are repriced after 60 s. They run even when entries are halted.
- **Stop watch.** Between bars the stop is also watched on the live bid.
- **Approved profiles.** `small_cap_candle_patterns_iex_v1` is in `APPROVED_PAPER_PROFILES`. The large-cap submit path still requires the large-cap strategy config id and watchlist, so it cannot place candle orders.

### Arming (together with serve-paper; needs Derek's yes)

These env keys are in addition to the serve-paper/accounting ones:

| Key | Value |
| --- | --- |
| `DAY_TRADE_PROFILE` | `small_cap_candle_patterns_iex_v1` |
| `DAY_TRADE_DATA_PROVIDERS_ENABLED` | `true` |
| `DAY_TRADE_FLOAT_FACTS_JSON` | Optional JSON array of reviewed public float facts. Supplies float without an FMP subscription. |
| `FMP_API_KEY` | Optional existing entitled key for FMP float (never logged). Leave unset for the public-facts-only setup. |
| `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` | already set (movers + news use the same paper keys) |
| `PAPER_REVIEWED_CONFIG_HASH` | recompute with `Config.from_env().review_hash()` on the FINAL env |

Each public fact needs `symbol` (uppercase stock ticker), `float_shares` (positive whole-share count), `as_of` (timestamp with timezone for the point-in-time fact), and `source` (public HTTPS document URL without query parameters, credentials, or fragment). Supply the share count confirmed from the cited source and check corporate actions before review. Dollar public-float figures and total shares outstanding measure different things. The worker stores at most 100 facts, uses them for seven days from the evidence date, and rejects missing or future facts unless an entitled FMP adapter supplies a value. The worker never fetches the supplied source URL. Readiness exposes the fact count and scan status codes without exposing source URLs.

Selecting the profile or editing its float facts changes the reviewed hash. Recompute against the final environment after verifying the facts. Provider credentials stay out of the review hash. For public-fact definitions, see the [SEC glossary](https://www.sec.gov/resources-small-businesses/glossary).

## `DAY_TRADE_WATCH_POLICY=market_movers` (2026-12-08)

Derek: "There should not be any guard rails on what it's watching. It should be
looking for movers." With `market_movers`, `small_cap_candle_patterns_iex_v1`
watches the whole market's movers from Alpaca's free screener: top gainers and
losers (`/v1beta1/screener/stocks/movers?top=50`) and most-actives by trades and
by volume (`/v1beta1/screener/stocks/most-actives?top=100`), merged and
interleaved (up to 200 symbols). No price band, float, % gain, RVOL or news
requirement decides what is watched; missing data never excludes a symbol. Only
an explicit Alpaca "not tradable / inactive" asset answer drops a symbol. No FMP
float or per-symbol news lookups run in this mode. IEX feed only.

The top 27 ranked movers get 1-minute IEX bars each cycle; entries still need a
candle pattern, and every order control is unchanged (stop placement and width,
chase limit, $25 risk/trade, $75 daily loss, $1,000 notional, one stock position
at a time, regular session only, paper host only). `scanner_picks` paper_events
carry up to 200 rows in rank order with `sources`, `pct_change` and `tradable`.
The policy is part of the reviewed config hash; the default (`small_cap_gates`)
keeps the legacy gates and the legacy hash.
