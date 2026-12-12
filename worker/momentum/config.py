"""Validated configuration. There is deliberately no live execution mode."""
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re

PAPER_API_HOST = "https://paper-api.alpaca.markets"
DATA_API_HOST = "https://data.alpaca.markets"
DAY_TRADE_WATCH_POLICIES = ("small_cap_gates", "market_movers")
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.-]{0,9}$")

def _strategy(overrides):
    from .strategy import load_strategy
    return load_strategy(overrides)

def _watchlist(raw):
    """Empty or omitted WATCHLIST agrees with the liquid IEX preset universe."""
    from .presets import LIQUID_IEX_UNIVERSE
    symbols = tuple(dict.fromkeys(part.strip().upper() for part in str(raw).split(",") if part.strip()))
    return symbols or LIQUID_IEX_UNIVERSE

class ConfigError(ValueError):
    pass

def _ai_cotrade(env):
    """Trading-relevant AI settings, only when AI-only paper entries are switched on."""
    from .ai_advisor import AdvisorConfig, AdvisorConfigError
    try:
        ai = AdvisorConfig.from_env(env)
    except AdvisorConfigError:
        return {}  # the advisor turns itself off on invalid settings
    if not (ai.active and ai.mode == "cotrade"):
        return {}
    return {"mode": ai.mode, "model": ai.model, "min_confidence": ai.min_confidence,
            "confluence_min_confidence": ai.confluence_min_confidence,
            "max_trades_per_day": ai.max_trades_per_day, "signal_max_age_seconds": ai.signal_max_age_seconds}

def _ai_paper_execute(env):
    """Reviewed Gemini paper-execution settings, only when paper_execute is switched on."""
    from .ai_paper_trader import reviewed_execute_settings
    return reviewed_execute_settings(env)

def _optional_float(raw):
    """Unset or blank env stays None; otherwise a finite float."""
    if raw is None or str(raw).strip() == "":
        return None
    return float(raw)

# IEX-only last-trade freshness for the large-cap stock strategy. Evidence
# (paper_events, Nov 30 - Dec 8 2026, AAPL/MSFT/SPY in-window evaluations):
# 2 s rejected 23.6% as stale_trade, 15 s still 2.6% (SPY 4.4%). IEX 1-minute
# bars Oct 2025 - Oct 2026 show median 1.3k-2.4k shares/min and 0.4-0.7% of
# 09:35-15:45 minutes with no IEX print at all, so 30 s leaves the residual
# to genuinely quiet tape. Bid/ask freshness is unchanged (2 s).
DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS = 30.0
MAX_STOCK_MAX_TRADE_AGE_SECONDS = 60.0

def _stock_max_trade_age(raw):
    """Unset or blank env uses the IEX default; otherwise a float (validated later)."""
    value = _optional_float(raw)
    return DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS if value is None else value

def _crypto_entry_max_spread(raw):
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return Decimal(raw)
    except (ArithmeticError, TypeError, ValueError):
        raise ConfigError("CRYPTO_ENTRY_MAX_SPREAD_BPS must be greater than 0 and at most 25") from None

def _practice_notional(raw):
    if raw is None or str(raw).strip() == "":
        return Decimal("1000")
    try:
        return Decimal(str(raw).strip())
    except (ArithmeticError, TypeError, ValueError):
        raise ConfigError("PAPER_PRACTICE_TRADE_NOTIONAL_USD must be greater than 0 and at most 100000") from None


CRYPTO_MAX_HOLD_MAX_MINUTES = 1440
CRYPTO_MINUTES_MAX = 1440


def _minutes(raw, name, maximum):
    """Blank stays 0 (off). Digits only, so '15.0' cannot boot as 15."""
    if raw is None or str(raw).strip() == "":
        return 0
    text = str(raw).strip()
    if not re.fullmatch(r"\d+", text):
        raise ConfigError(f"{name} must be an integer from 0 to {maximum}")
    value = int(text)
    if value > maximum:
        raise ConfigError(f"{name} must be an integer from 0 to {maximum}")
    return value


def _decimal_or_zero(raw, name):
    """Blank stays 0 (off). Range is enforced in Config.__post_init__."""
    if raw is None or str(raw).strip() == "":
        return Decimal("0")
    try:
        value = Decimal(str(raw).strip())
    except (ArithmeticError, ValueError):
        raise ConfigError(f"{name} must be a number") from None
    return value


def _default_true(raw, name):
    """Blank keeps the default (True); otherwise the usual true/false flag."""
    if raw is None or str(raw).strip() == "":
        return True
    return flag(raw, name)


def flag(value, name):
    if value is None or value == "":
        return False
    if str(value).lower() not in {"true", "false", "1", "0"}:
        raise ConfigError(f"{name} must be true or false")
    return str(value).lower() in {"true", "1"}

def _baseline_auto(raw):
    value = str(raw or "").strip().lower()
    if value in {"", "false", "0", "no", "off"}:
        return False
    if value in {"true", "1", "yes", "on"}:
        return True
    raise ConfigError("ACCOUNTING_BASELINE_AUTO must be true or false")


def _day_trade_profile(raw):
    from .day_trade_profiles import normalize
    try:
        return normalize(raw)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

@dataclass(frozen=True)
class Config:
    mode: str = "demo"
    paper_enabled: bool = False
    # Owner-authorized paper experiments: strategy restrictions become optional;
    # execution remains on the fixed paper broker with real order accounting.
    paper_exploration_enabled: bool = False
    paper_order_equity_fraction: float = 0.05
    paper_reviewed_config_hash: str = ""
    api_key: str = field(default="", repr=False)
    api_secret: str = field(default="", repr=False)
    control_token: str = field(default="", repr=False)
    data_feed: str = "iex"
    watchlist: tuple = ()
    crypto_watchlist: tuple = ()  # optional read-only spot crypto, never stock strategy inputs
    # Separate from observation. Default false leaves crypto watch-only.
    crypto_paper_execution_enabled: bool = False
    crypto_universe_mode: str = "static"
    # Crypto-only quote freshness for the crypto paper loop (rule + AI paths).
    # Stocks and the candle session keep RiskConfig.max_quote_age_seconds.
    crypto_max_quote_age_seconds: float = 2.0
    crypto_entry_max_spread_bps: Decimal | None = None
    # Paper-only continuous practice: automatic entry blocks become no-ops.
    # "off" keeps every gate. Refused outside MOMENTUM_MODE=paper.
    paper_practice_mode: str = "off"
    # Sizing target per practice entry (USD). Sizes trades; never blocks one.
    paper_practice_trade_notional: Decimal = Decimal("1000")
    # crypto_spot_momentum_v1 minimum rise across 4 quotes, as a percent
    # (0.5 means 0.50%). Crypto-only; default keeps today's 0.50% bar.
    crypto_momentum_min_rise_pct: float = 0.5
    # PAPER-ONLY crypto entry and exit policy. Every value below defaults to
    # "off / legacy" except stacking, which is off (one buy per symbol) so a
    # pending or just-filled buy counts as an open position.
    crypto_stacked_entries_enabled: bool = False
    # Minimum minutes between filled entries on the same symbol. 0 = no spacing.
    crypto_min_entry_spacing_minutes: int = 0
    # Per-symbol notional cap in USD (open cost basis plus pending buys plus the
    # new order). 0 = no per-symbol cap.
    crypto_max_symbol_notional_usd: Decimal = Decimal("0")
    # Minutes a symbol cannot be bought after a stop_hit exit. 0 = no cooldown.
    crypto_stop_cooldown_minutes: int = 0
    # Price stop and target as fractions of the entry price (0.02 = 2%). 0 keeps
    # the legacy net stop (about 0.5% of price) and net take-profit.
    crypto_stop_pct: Decimal = Decimal("0")
    crypto_target_pct: Decimal = Decimal("0")
    # Risk-based sizing: net USD lost if the stop is hit, fees included. 0 = off.
    crypto_risk_per_trade_usd: Decimal = Decimal("0")
    # Maximum hold in minutes (cap 1440). 0 keeps the ranked 900-second hard exit.
    crypto_max_hold_minutes: int = 0
    # Execution & Safety Foundation V2 (paper only). Defaults keep today's
    # behavior and stay out of the reviewed hash.
    # Ranked 5-minute break-even exit (time_exit_net_nonnegative). False = off.
    crypto_break_even_exit_enabled: bool = True
    # Ranked legacy 900 s hard exit, used only when CRYPTO_MAX_HOLD_MINUTES is 0.
    crypto_legacy_hard_exit_enabled: bool = True
    # Stop NEW crypto entries once today's realized net crypto P&L (fees in)
    # is at or below minus this many USD. 0 = off. Exits are never blocked.
    crypto_daily_loss_cutoff_usd: Decimal = Decimal("0")
    # Stop NEW stock entries once today's realized net stock P&L is at or
    # below minus this many USD. 0 = off. Exits are never blocked.
    stock_daily_loss_cutoff_usd: Decimal = Decimal("0")
    # Crypto Confirmed Breakout V2 (paper only). Defaults keep today's
    # crypto_spot_momentum_v1 rule and stay out of the reviewed hash.
    # "momentum_v1" (default) or "confirmed_breakout_v2".
    crypto_strategy: str = "momentum_v1"
    # Central-time weekday entry windows, e.g. "09:15-11:30,14:00-17:00".
    # Blank = no window limit. Outside the windows: no new entries; exits run.
    crypto_entry_windows_ct: str = ""
    # Max open crypto positions (held + pending buys) across all pairs. 0 = off.
    crypto_max_open_positions: int = 0
    # Trailing stop: activates once the bid is this fraction above the entry,
    # then trails this fraction below the highest bid; never lowered. 0 = off.
    crypto_trail_activate_pct: Decimal = Decimal("0")
    crypto_trail_pct: Decimal = Decimal("0")
    # Protective exits as a marketable limit IOC this fraction under the bid
    # (remainder retried at market). 0 = legacy market IOC.
    crypto_exit_limit_band_pct: Decimal = Decimal("0")
    # Last-trade age for the large-cap stock strategy only (stale_trade).
    # Defaults to DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS because IEX prints are
    # sparse: the old inherited 2 s quote limit rejected ~24% of in-window
    # evaluations. Env STOCK_MAX_TRADE_AGE_SECONDS overrides it (0 < x <= 60).
    # Quotes stay on their own 2 s limit.
    stock_max_trade_age_seconds: float = 30.0
    # OBSERVE-ONLY stock IEX quote fallback: "off" (default) or "observe".
    # observe re-evaluates setups on a synthetic quote built from the IEX last
    # trade plus a 1-minute-bar spread proxy and logs the tagged result. It
    # never feeds risk or order submission. Paper only.
    stock_quote_fallback_mode: str = "off"
    # Operational pause for the reviewed stock watchlist lane, excluding the
    # separately scoped day-trade scanner and crypto.
    large_cap_entries_enabled: bool = True
    oanda_practice_api_token: str = field(default="", repr=False)
    oanda_practice_account_id: str = field(default="", repr=False)
    oanda_environment: str = ""
    oanda_practice_orders_enabled: bool = False
    forex_watchlist: tuple = ()  # optional read-only practice forex, never stock strategy inputs
    forex_risk_overrides: dict = field(default_factory=dict)
    # Opt-in stock day-trade profile (DAY_TRADE_PROFILES.md). Empty = off: the
    # default strategy runs and the reviewed hash is unchanged.
    day_trade_profile: str = ""
    day_trade_float_facts: tuple = field(default=(), repr=False)
    day_trade_float_mode: str = "legacy"
    # DAY_TRADE_WATCH_POLICY (Derek, 2026-12-08: "no guard rails on what it's
    # watching ... looking for movers"). small_cap_gates = legacy float/price/
    # gain/RVOL scanner gates; market_movers = whole-market Alpaca movers and
    # most-actives with no watch-side filters. Order risk controls are unchanged.
    day_trade_watch_policy: str = "small_cap_gates"
    # DAY_TRADE_OPENING_RANGE_GUARD_ENABLED (Strategist draft af8e0f6a "Stocks
    # Movers Opening-Range Guard V1"). Off by default and absent from the hash.
    # market_movers path only, entry decisions only: no entries before 09:45 ET
    # (08:45 CT), stop at the 15-minute opening-range low (min 1%), small-cap
    # gappers half size and a new-high requirement after 10:00 ET. Never limits
    # which movers are scanned or watched.
    day_trade_opening_range_guard_enabled: bool = False
    # DAY_TRADE_EXCLUDED_SYMBOLS: symbols the day-trade (movers) session never
    # trades. None (default) = the large-cap WATCHLIST, exactly as before. When
    # set, WATCHLIST symbols outside it are shared: both sessions may trade
    # them, and an open position belongs to whichever session placed the latest
    # equity buy (one account-wide equity slot makes that unambiguous).
    day_trade_excluded_symbols: tuple | None = None
    sec_edgar_user_agent: str = field(default="", repr=False)
    db_path: str = "./data/momentum.sqlite3"
    export_dir: str = "./exports"
    metadata_path: str = "./symbol_metadata.json"
    host: str = "127.0.0.1"
    port: int = 8787
    poll_seconds: float = 5.0
    journal_sample_seconds: float = 60.0
    journal_min_free_mb: int = 64
    quote_max_age_seconds: float = 2.0
    order_ttl_seconds: float = 15.0
    demo_equity: str = "10000"
    cors_origin: str = ""
    strategy_overrides: dict = field(default_factory=dict)
    risk_overrides: dict = field(default_factory=dict)
    supabase_url: str = ""
    supabase_service_role_key: str = field(default="", repr=False)
    owner_user_id: str = ""
    accounting_history_start: str = ""
    accounting_baseline_path: str = ""
    # ACCOUNTING_BASELINE_AUTO=true: prove an EMPTY opening inventory from the
    # broker (zero positions, zero open orders, zero fills since the start) and
    # persist it once next to the journal. Never used with a baseline path.
    accounting_baseline_auto: bool = False
    accounting_cost_policy: str = "actual"
    # Non-empty only when the optional AI advisor runs in cotrade mode; then it is
    # part of review_hash(), so AI-only paper entries need an explicit re-review.
    ai_cotrade: dict = field(default_factory=dict)
    # AI_ADVISOR_MODE=paper_execute only (AI_PAPER_TRADING.md). Empty means the
    # rule loop decides; absent from the hash until armed.
    ai_paper_execute: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.day_trade_float_mode not in ("legacy", "sec_outstanding"):
            raise ConfigError("DAY_TRADE_FLOAT_MODE must be legacy or sec_outstanding")
        if self.day_trade_watch_policy not in DAY_TRADE_WATCH_POLICIES:
            raise ConfigError("DAY_TRADE_WATCH_POLICY must be small_cap_gates or market_movers")
        if self.day_trade_excluded_symbols is not None:
            excluded = tuple(self.day_trade_excluded_symbols)
            if any(not isinstance(x, str) or not SYMBOL.fullmatch(x) for x in excluded) or len(set(excluded)) != len(excluded):
                raise ConfigError("DAY_TRADE_EXCLUDED_SYMBOLS must be unique uppercase stock symbols")
            object.__setattr__(self, "day_trade_excluded_symbols", excluded)
        if self.day_trade_float_mode == "sec_outstanding":
            from .sec_float import valid_sec_user_agent
            if not valid_sec_user_agent(self.sec_edgar_user_agent):
                raise ConfigError("SEC_EDGAR_USER_AGENT must identify the organization and email contact")
            if self.day_trade_float_facts:
                raise ConfigError("SEC shares policy and operator float facts cannot be combined")
        if self.mode not in {"demo", "paper"}:
            raise ConfigError("MOMENTUM_MODE must be demo or paper; live execution is not implemented")
        if type(self.paper_exploration_enabled) is not bool:
            raise ConfigError("PAPER_EXPLORATION_ENABLED must be true or false")
        try:
            allocation = Decimal(str(self.paper_order_equity_fraction))
            if isinstance(self.paper_order_equity_fraction, bool) or not allocation.is_finite() or allocation <= 0:
                raise ValueError
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise ConfigError("PAPER_ORDER_EQUITY_FRACTION must be positive and finite") from exc
        if self.paper_exploration_enabled:
            object.__setattr__(self, "strategy_overrides", {
                **self.strategy_overrides, "paper_exploration_enabled": True})
            object.__setattr__(self, "risk_overrides", {
                **self.risk_overrides, "paper_exploration_enabled": True,
                "paper_order_equity_fraction": str(allocation)})
        if self.day_trade_float_facts != ():
            from .day_trade_data import MAX_VERIFIED_FLOAT_FACTS, VerifiedFloatFact
            facts = self.day_trade_float_facts
            if (not isinstance(facts, tuple) or len(facts) > MAX_VERIFIED_FLOAT_FACTS
                    or any(type(fact) is not VerifiedFloatFact for fact in facts)
                    or len({fact.symbol for fact in facts}) != len(facts)):
                raise ConfigError("DAY_TRADE_FLOAT_FACTS_JSON has invalid verified float facts")
        if type(self.large_cap_entries_enabled) is not bool:
            raise ConfigError("LARGE_CAP_ENTRIES_ENABLED must be true or false")
        if type(self.crypto_paper_execution_enabled) is not bool:
            raise ConfigError("CRYPTO_PAPER_EXECUTION_ENABLED must be true or false")
        if self.crypto_universe_mode not in {"static", "dynamic"}:
            raise ConfigError("CRYPTO_UNIVERSE_MODE must be static or dynamic")
        if self.paper_practice_mode not in {"off", "continuous"}:
            raise ConfigError("PAPER_PRACTICE_MODE must be off or continuous")
        if self.paper_practice_mode != "off" and (self.mode != "paper" or self.paper_enabled is not True):
            raise ConfigError("PAPER_PRACTICE_MODE requires MOMENTUM_MODE=paper and PAPER_TRADING_ENABLED=true")
        notional = self.paper_practice_trade_notional
        if not isinstance(notional, Decimal) or not notional.is_finite() or not 0 < notional <= 100000:
            raise ConfigError("PAPER_PRACTICE_TRADE_NOTIONAL_USD must be greater than 0 and at most 100000")
        if self.data_feed not in {"iex", "sip"}:
            raise ConfigError("ALPACA_DATA_FEED must be iex or sip")
        if (not self.paper_exploration_enabled and len(self.watchlist) > 10) or any(not SYMBOL.fullmatch(s) for s in self.watchlist):
            raise ConfigError("WATCHLIST must contain at most 10 valid uppercase equity symbols")
        if self.crypto_watchlist:
            try:
                from .crypto_observation import _pairs
                from .paper_risk import CRYPTO_PAPER_PAIRS
                if self.crypto_uses_catalog:
                    from .crypto_discovery import is_usd_crypto_pair
                    if (len(set(self.crypto_watchlist)) != len(self.crypto_watchlist)
                            or any(not is_usd_crypto_pair(p) for p in self.crypto_watchlist)):
                        raise ValueError
                else:
                    _pairs(self.crypto_watchlist)
                    if any(p not in CRYPTO_PAPER_PAIRS for p in self.crypto_watchlist):
                        raise ValueError
            except (TypeError, ValueError) as exc:
                scope = "unique uppercase USD crypto pairs" if self.crypto_uses_catalog else "reviewed BTC/USD, ETH/USD or SOL/USD pairs"
                raise ConfigError(f"CRYPTO_WATCHLIST must contain {scope}") from exc
        try:
            from .forex_risk import ForexRiskConfig
            from .oanda import parse_forex_watchlist, validate_account_id, validate_token
            if self.oanda_environment not in {"", "practice"}:
                raise ValueError("OANDA_ENVIRONMENT must be practice; live fxTrade is not implemented")
            if self.forex_watchlist:
                if parse_forex_watchlist(",".join(self.forex_watchlist)) != tuple(self.forex_watchlist):
                    raise ValueError
            if self.oanda_practice_api_token:
                validate_token(self.oanda_practice_api_token)
            if self.oanda_practice_account_id:
                validate_account_id(self.oanda_practice_account_id)
            if not isinstance(self.forex_risk_overrides, dict):
                raise ValueError("OANDA_FOREX_RISK_CONFIG_JSON must be a JSON object")
            ForexRiskConfig(**self.forex_risk_overrides)
        except (TypeError, ValueError, ArithmeticError) as exc:
            raise ConfigError("OANDA practice forex settings are invalid") from exc
        try:
            from .day_trade_profiles import normalize
            if normalize(self.day_trade_profile) != self.day_trade_profile:
                raise ValueError
        except ValueError as exc:
            raise ConfigError("DAY_TRADE_PROFILE must be empty, large_cap_day_trade_v1, ross_cameron_small_cap_v1 "
                              "or small_cap_candle_patterns_iex_v1") from exc
        if not 1 <= self.port <= 65535:
            raise ConfigError("PORT must be between 1 and 65535")
        if not 0 <= self.journal_sample_seconds <= 3600:
            raise ConfigError("JOURNAL_SAMPLE_SECONDS must be between 0 and 3600")
        if not 0 <= self.journal_min_free_mb <= 10240:
            raise ConfigError("JOURNAL_MIN_FREE_MB must be between 0 and 10240")
        if not 1 <= self.poll_seconds <= 300:
            raise ConfigError("POLL_SECONDS must be between 1 and 300")
        if (type(self.crypto_max_quote_age_seconds) not in (int, float)
                or not 0 < self.crypto_max_quote_age_seconds <= 30):
            raise ConfigError("CRYPTO_MAX_QUOTE_AGE_SECONDS must be greater than 0 and at most 30")
        cap = self.crypto_entry_max_spread_bps
        if cap is not None and (not isinstance(cap, Decimal) or not cap.is_finite() or not 0 < cap <= 25):
            raise ConfigError("CRYPTO_ENTRY_MAX_SPREAD_BPS must be greater than 0 and at most 25")
        if (type(self.crypto_momentum_min_rise_pct) not in (int, float)
                or not 0 < self.crypto_momentum_min_rise_pct <= 2):
            raise ConfigError("CRYPTO_MOMENTUM_MIN_RISE_PCT must be greater than 0 and at most 2")
        if type(self.crypto_stacked_entries_enabled) is not bool:
            raise ConfigError("CRYPTO_STACKED_ENTRIES_ENABLED must be true or false")
        if self.crypto_strategy not in {"momentum_v1", "confirmed_breakout_v2"}:
            raise ConfigError("CRYPTO_STRATEGY must be momentum_v1 or confirmed_breakout_v2")
        if self.crypto_strategy == "confirmed_breakout_v2" and self.crypto_universe_mode != "static":
            raise ConfigError("CRYPTO_STRATEGY=confirmed_breakout_v2 requires CRYPTO_UNIVERSE_MODE=static")
        try:
            from .crypto_breakout_v2 import parse_windows
            parse_windows(self.crypto_entry_windows_ct)
        except (ValueError, TypeError) as exc:
            raise ConfigError("CRYPTO_ENTRY_WINDOWS_CT must look like 09:15-11:30,14:00-17:00") from exc
        if type(self.crypto_max_open_positions) is not int or not 0 <= self.crypto_max_open_positions <= 10:
            raise ConfigError("CRYPTO_MAX_OPEN_POSITIONS must be an integer from 0 to 10")
        if bool(self.crypto_trail_activate_pct) != bool(self.crypto_trail_pct):
            raise ConfigError("CRYPTO_TRAIL_ACTIVATE_PCT and CRYPTO_TRAIL_PCT must be set together")
        for name, value in (("CRYPTO_BREAK_EVEN_EXIT_ENABLED", self.crypto_break_even_exit_enabled),
                            ("CRYPTO_LEGACY_HARD_EXIT_ENABLED", self.crypto_legacy_hard_exit_enabled)):
            if type(value) is not bool:
                raise ConfigError(f"{name} must be true or false")
        for name, value, maximum in (
                ("CRYPTO_MIN_ENTRY_SPACING_MINUTES", self.crypto_min_entry_spacing_minutes, CRYPTO_MINUTES_MAX),
                ("CRYPTO_STOP_COOLDOWN_MINUTES", self.crypto_stop_cooldown_minutes, CRYPTO_MINUTES_MAX),
                ("CRYPTO_MAX_HOLD_MINUTES", self.crypto_max_hold_minutes, CRYPTO_MAX_HOLD_MAX_MINUTES)):
            if type(value) is not int or not 0 <= value <= maximum:
                raise ConfigError(f"{name} must be an integer from 0 to {maximum}")
        for name, value, maximum in (
                ("CRYPTO_MAX_SYMBOL_NOTIONAL_USD", self.crypto_max_symbol_notional_usd, Decimal("1000")),
                ("CRYPTO_STOP_PCT", self.crypto_stop_pct, Decimal("0.1")),
                ("CRYPTO_TARGET_PCT", self.crypto_target_pct, Decimal("0.25")),
                ("CRYPTO_RISK_PER_TRADE_USD", self.crypto_risk_per_trade_usd, Decimal("25")),
                ("CRYPTO_DAILY_LOSS_CUTOFF_USD", self.crypto_daily_loss_cutoff_usd, Decimal("500")),
                ("STOCK_DAILY_LOSS_CUTOFF_USD", self.stock_daily_loss_cutoff_usd, Decimal("500")),
                ("CRYPTO_TRAIL_ACTIVATE_PCT", self.crypto_trail_activate_pct, Decimal("0.25")),
                ("CRYPTO_TRAIL_PCT", self.crypto_trail_pct, Decimal("0.1")),
                ("CRYPTO_EXIT_LIMIT_BAND_PCT", self.crypto_exit_limit_band_pct, Decimal("0.02"))):
            if (not isinstance(value, Decimal) or not value.is_finite()
                    or not 0 <= value <= maximum):
                raise ConfigError(f"{name} must be 0 (off) or greater than 0 and at most {maximum}")
        if self.crypto_stop_pct and self.crypto_stop_pct < Decimal("0.003"):
            raise ConfigError("CRYPTO_STOP_PCT must be 0 (off) or at least 0.003")
        if self.crypto_target_pct and self.crypto_target_pct <= Decimal("0.006"):
            raise ConfigError("CRYPTO_TARGET_PCT must be 0 (off) or greater than the 0.5% round-trip fee")
        if (type(self.stock_max_trade_age_seconds) not in (int, float)
                or not math.isfinite(self.stock_max_trade_age_seconds)
                or not 0 < self.stock_max_trade_age_seconds <= MAX_STOCK_MAX_TRADE_AGE_SECONDS):
            raise ConfigError("STOCK_MAX_TRADE_AGE_SECONDS must be greater than 0 and at most 60")
        if self.stock_quote_fallback_mode not in {"off", "observe"}:
            raise ConfigError("STOCK_QUOTE_FALLBACK_MODE must be off or observe")
        if self.stock_quote_fallback_mode != "off" and self.mode != "paper":
            raise ConfigError("STOCK_QUOTE_FALLBACK_MODE requires MOMENTUM_MODE=paper")
        if not 0 < self.quote_max_age_seconds <= 5:
            raise ConfigError("QUOTE_MAX_AGE_SECONDS must be greater than 0 and at most 5")
        if not 1 <= self.order_ttl_seconds <= 300:
            raise ConfigError("ORDER_TTL_SECONDS must be between 1 and 300")
        if not Decimal(self.demo_equity).is_finite() or Decimal(self.demo_equity) <= 0:
            raise ConfigError("DEMO_EQUITY must be a positive finite number")
        if self.cors_origin == "*":
            raise ConfigError("CORS_ORIGIN must be one exact origin, not a wildcard")
        if self.accounting_cost_policy not in {"actual", "paper_zero_fee_simulation"}:
            raise ConfigError("ACCOUNTING_COST_POLICY must be actual or paper_zero_fee_simulation")
        if self.accounting_history_start:
            try:
                start = datetime.fromisoformat(self.accounting_history_start.replace("Z", "+00:00"))
                if start.tzinfo is None:
                    raise ValueError
            except (ValueError, TypeError, AttributeError) as exc:
                raise ConfigError("ACCOUNTING_HISTORY_START must be a timezone-qualified timestamp") from exc
        if self.accounting_baseline_path and not self.accounting_history_start:
            raise ConfigError("An accounting baseline requires ACCOUNTING_HISTORY_START")
        if type(self.accounting_baseline_auto) is not bool:
            raise ConfigError("ACCOUNTING_BASELINE_AUTO must be true or false")
        if self.accounting_baseline_auto and not self.accounting_history_start:
            raise ConfigError("ACCOUNTING_BASELINE_AUTO requires ACCOUNTING_HISTORY_START")
        if self.accounting_baseline_auto and self.accounting_baseline_path:
            raise ConfigError("Use ACCOUNTING_BASELINE_PATH or ACCOUNTING_BASELINE_AUTO, not both")
        try:
            from .risk import RiskConfig
            _strategy(self.strategy_overrides)
            RiskConfig(**self.risk_overrides)
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise ConfigError("Invalid or unsupported strategy/risk configuration") from exc

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        for name in ("APCA_API_BASE_URL", "ALPACA_API_BASE_URL", "ALPACA_BASE_URL"):
            if env.get(name) and env[name].rstrip("/") != PAPER_API_HOST:
                raise ConfigError(f"{name} cannot override the fixed paper API host")
        if env.get("ALPACA_PAPER_TRADE", "true").lower() not in {"true", "1", "yes"}:
            raise ConfigError("ALPACA_PAPER_TRADE cannot enable another execution environment")
        try:
            from .oanda import parse_forex_watchlist, refuse_host_overrides, refuse_public_oanda_secrets
            refuse_host_overrides(env)
            refuse_public_oanda_secrets(env)
            forex_watchlist = parse_forex_watchlist(env.get("OANDA_FOREX_WATCHLIST", ""))
        except ValueError as exc:
            raise ConfigError(str(exc) or "Invalid OANDA practice configuration") from exc
        def obj(name):
            try:
                value = json.loads(env.get(name, "{}"))
            except json.JSONDecodeError as exc:
                raise ConfigError(f"{name} must be a JSON object") from exc
            if not isinstance(value, dict):
                raise ConfigError(f"{name} must be a JSON object")
            return value
        from .day_trade_data import parse_verified_float_facts
        try:
            float_facts = parse_verified_float_facts(env.get("DAY_TRADE_FLOAT_FACTS_JSON", ""))
        except (ValueError, ArithmeticError, RecursionError):
            raise ConfigError("DAY_TRADE_FLOAT_FACTS_JSON has invalid verified float facts") from None
        try:
            return cls(
                mode=env.get("MOMENTUM_MODE", "demo").lower(),
                paper_enabled=flag(env.get("PAPER_TRADING_ENABLED"), "PAPER_TRADING_ENABLED"),
                paper_exploration_enabled=flag(env.get("PAPER_EXPLORATION_ENABLED"), "PAPER_EXPLORATION_ENABLED"),
                paper_order_equity_fraction=float(env.get("PAPER_ORDER_EQUITY_FRACTION", "0.05")),
                paper_reviewed_config_hash=env.get("PAPER_REVIEWED_CONFIG_HASH", ""),
                api_key=env.get("ALPACA_API_KEY", ""), api_secret=env.get("ALPACA_SECRET_KEY", ""),
                control_token=env.get("WORKER_CONTROL_TOKEN", ""),
                data_feed=env.get("ALPACA_DATA_FEED", "iex"),
                watchlist=_watchlist(env.get("WATCHLIST", "")),
                crypto_watchlist=tuple(s.strip().upper() for s in env.get("CRYPTO_WATCHLIST", "").split(",") if s.strip()),
                crypto_paper_execution_enabled=flag(env.get("CRYPTO_PAPER_EXECUTION_ENABLED"), "CRYPTO_PAPER_EXECUTION_ENABLED"),
                crypto_universe_mode=env.get("CRYPTO_UNIVERSE_MODE", "static").strip().lower(),
                crypto_max_quote_age_seconds=float(env.get("CRYPTO_MAX_QUOTE_AGE_SECONDS", "2")),
                crypto_entry_max_spread_bps=_crypto_entry_max_spread(env.get("CRYPTO_ENTRY_MAX_SPREAD_BPS")),
                paper_practice_mode=(env.get("PAPER_PRACTICE_MODE") or "off").strip().lower(),
                paper_practice_trade_notional=_practice_notional(env.get("PAPER_PRACTICE_TRADE_NOTIONAL_USD")),
                crypto_momentum_min_rise_pct=float(env.get("CRYPTO_MOMENTUM_MIN_RISE_PCT", "0.5")),
                crypto_stacked_entries_enabled=flag(env.get("CRYPTO_STACKED_ENTRIES_ENABLED"), "CRYPTO_STACKED_ENTRIES_ENABLED"),
                crypto_min_entry_spacing_minutes=_minutes(env.get("CRYPTO_MIN_ENTRY_SPACING_MINUTES"),
                                                          "CRYPTO_MIN_ENTRY_SPACING_MINUTES", CRYPTO_MINUTES_MAX),
                crypto_max_symbol_notional_usd=_decimal_or_zero(env.get("CRYPTO_MAX_SYMBOL_NOTIONAL_USD"),
                                                                "CRYPTO_MAX_SYMBOL_NOTIONAL_USD"),
                crypto_stop_cooldown_minutes=_minutes(env.get("CRYPTO_STOP_COOLDOWN_MINUTES"),
                                                      "CRYPTO_STOP_COOLDOWN_MINUTES", CRYPTO_MINUTES_MAX),
                crypto_stop_pct=_decimal_or_zero(env.get("CRYPTO_STOP_PCT"), "CRYPTO_STOP_PCT"),
                crypto_target_pct=_decimal_or_zero(env.get("CRYPTO_TARGET_PCT"), "CRYPTO_TARGET_PCT"),
                crypto_risk_per_trade_usd=_decimal_or_zero(env.get("CRYPTO_RISK_PER_TRADE_USD"),
                                                           "CRYPTO_RISK_PER_TRADE_USD"),
                crypto_max_hold_minutes=_minutes(env.get("CRYPTO_MAX_HOLD_MINUTES"), "CRYPTO_MAX_HOLD_MINUTES",
                                                 CRYPTO_MAX_HOLD_MAX_MINUTES),
                crypto_break_even_exit_enabled=_default_true(env.get("CRYPTO_BREAK_EVEN_EXIT_ENABLED"),
                                                             "CRYPTO_BREAK_EVEN_EXIT_ENABLED"),
                crypto_legacy_hard_exit_enabled=_default_true(env.get("CRYPTO_LEGACY_HARD_EXIT_ENABLED"),
                                                              "CRYPTO_LEGACY_HARD_EXIT_ENABLED"),
                crypto_daily_loss_cutoff_usd=_decimal_or_zero(env.get("CRYPTO_DAILY_LOSS_CUTOFF_USD"),
                                                              "CRYPTO_DAILY_LOSS_CUTOFF_USD"),
                stock_daily_loss_cutoff_usd=_decimal_or_zero(env.get("STOCK_DAILY_LOSS_CUTOFF_USD"),
                                                             "STOCK_DAILY_LOSS_CUTOFF_USD"),
                crypto_strategy=(env.get("CRYPTO_STRATEGY") or "momentum_v1").strip().lower(),
                crypto_entry_windows_ct=(env.get("CRYPTO_ENTRY_WINDOWS_CT") or "").strip(),
                crypto_max_open_positions=_minutes(env.get("CRYPTO_MAX_OPEN_POSITIONS"),
                                                   "CRYPTO_MAX_OPEN_POSITIONS", 10),
                crypto_trail_activate_pct=_decimal_or_zero(env.get("CRYPTO_TRAIL_ACTIVATE_PCT"),
                                                           "CRYPTO_TRAIL_ACTIVATE_PCT"),
                crypto_trail_pct=_decimal_or_zero(env.get("CRYPTO_TRAIL_PCT"), "CRYPTO_TRAIL_PCT"),
                crypto_exit_limit_band_pct=_decimal_or_zero(env.get("CRYPTO_EXIT_LIMIT_BAND_PCT"),
                                                            "CRYPTO_EXIT_LIMIT_BAND_PCT"),
                stock_max_trade_age_seconds=_stock_max_trade_age(env.get("STOCK_MAX_TRADE_AGE_SECONDS")),
                stock_quote_fallback_mode=(env.get("STOCK_QUOTE_FALLBACK_MODE") or "off").strip().lower(),
                large_cap_entries_enabled=(True if env.get("LARGE_CAP_ENTRIES_ENABLED") in (None, "") else
                                           flag(env.get("LARGE_CAP_ENTRIES_ENABLED"), "LARGE_CAP_ENTRIES_ENABLED")),
                oanda_practice_api_token=env.get("OANDA_PRACTICE_API_TOKEN", ""),
                oanda_practice_account_id=env.get("OANDA_PRACTICE_ACCOUNT_ID", ""),
                oanda_environment=env.get("OANDA_ENVIRONMENT", "").strip().lower(),
                oanda_practice_orders_enabled=flag(env.get("OANDA_PRACTICE_ORDERS_ENABLED"), "OANDA_PRACTICE_ORDERS_ENABLED"),
                forex_watchlist=forex_watchlist,
                forex_risk_overrides=obj("OANDA_FOREX_RISK_CONFIG_JSON"),
                day_trade_profile=_day_trade_profile(env.get("DAY_TRADE_PROFILE", "")),
                day_trade_float_facts=float_facts,
                day_trade_float_mode=env.get("DAY_TRADE_FLOAT_MODE", "legacy").strip().lower(),
                day_trade_watch_policy=env.get("DAY_TRADE_WATCH_POLICY", "small_cap_gates").strip().lower(),
                day_trade_opening_range_guard_enabled=flag(env.get("DAY_TRADE_OPENING_RANGE_GUARD_ENABLED"),
                                                           "DAY_TRADE_OPENING_RANGE_GUARD_ENABLED"),
                day_trade_excluded_symbols=(None if env.get("DAY_TRADE_EXCLUDED_SYMBOLS") in (None, "") else tuple(
                    dict.fromkeys(x.strip().upper() for x in env["DAY_TRADE_EXCLUDED_SYMBOLS"].split(",") if x.strip()))),
                sec_edgar_user_agent=env.get("SEC_EDGAR_USER_AGENT", "").strip(),
                db_path=env.get("JOURNAL_PATH", "./data/momentum.sqlite3"),
                export_dir=env.get("EXPORT_DIR", "./exports"),
                metadata_path=env.get("SYMBOL_METADATA_PATH", "./symbol_metadata.json"),
                host=env.get("HOST", "127.0.0.1"), port=int(env.get("PORT", "8787")),
                poll_seconds=float(env.get("POLL_SECONDS", "5")),
                journal_sample_seconds=float(env.get("JOURNAL_SAMPLE_SECONDS", "60")),
                journal_min_free_mb=int(env.get("JOURNAL_MIN_FREE_MB", "64")),
                quote_max_age_seconds=float(env.get("QUOTE_MAX_AGE_SECONDS", "2")),
                order_ttl_seconds=float(env.get("ORDER_TTL_SECONDS", "15")),
                demo_equity=env.get("DEMO_EQUITY", "10000"),
                cors_origin=env.get("CORS_ORIGIN", ""),
                strategy_overrides=obj("STRATEGY_CONFIG_JSON"), risk_overrides=obj("RISK_CONFIG_JSON"),
                supabase_url=env.get("SUPABASE_URL", ""),
                supabase_service_role_key=env.get("SUPABASE_SERVICE_ROLE_KEY", ""),
                owner_user_id=env.get("OWNER_USER_ID", ""),
                accounting_history_start=env.get("ACCOUNTING_HISTORY_START", ""),
                accounting_baseline_path=env.get("ACCOUNTING_BASELINE_PATH", ""),
                accounting_baseline_auto=_baseline_auto(env.get("ACCOUNTING_BASELINE_AUTO", "")),
                accounting_cost_policy=env.get("ACCOUNTING_COST_POLICY", "actual"),
                ai_cotrade=_ai_cotrade(env),
                ai_paper_execute=_ai_paper_execute(env),
            )
        except (ValueError, ArithmeticError) as exc:
            if isinstance(exc, ConfigError):
                raise
            raise ConfigError("Invalid numeric worker configuration") from exc

    def _day_trade_report(self):
        from .day_trade_profiles import report
        return report(self.day_trade_profile, watchlist=self.watchlist, data_feed=self.data_feed,
                      risk_overrides=self.risk_overrides)

    @property
    def paper_practice(self):
        """True only for paper mode with continuous practice. Live never qualifies."""
        return (self.paper_practice_mode == "continuous" and self.mode == "paper"
                and self.paper_enabled is True)

    @property
    def crypto_ranked(self):
        return self.crypto_universe_mode == "dynamic"

    @property
    def crypto_uses_catalog(self):
        return self.crypto_ranked or self.paper_exploration_enabled

    @property
    def crypto_universe_policy(self):
        if self.crypto_ranked:
            return "ranked_broker_tradable_usd_spot"
        return "all_broker_tradable_usd_spot" if self.paper_exploration_enabled else "configured_watchlist"

    def paper_blockers(self):
        reasons = []
        if self.mode != "paper":
            reasons.append("demo_mode")
        if not self.paper_enabled:
            reasons.append("paper_execution_not_enabled")
        if not self.api_key or not self.api_secret:
            reasons.append("paper_credentials_missing")
        if not self.watchlist and not self.paper_exploration_enabled:
            reasons.append("watchlist_missing")
        strategy = _strategy(self.strategy_overrides)
        if not self.paper_exploration_enabled and strategy.allowed_symbols and any(symbol not in strategy.allowed_symbols for symbol in self.watchlist):
            reasons.append("watchlist_outside_strategy_universe")
        if not self.paper_exploration_enabled and strategy.requires_float_catalyst and not Path(self.metadata_path).is_file():
            reasons.append("point_in_time_symbol_metadata_missing")
        if not self.paper_exploration_enabled and strategy.preset_spec.gated and not strategy.enable_gated_presets:
            reasons.append("gated_preset_disabled")
        if strategy.preset_spec.required_feed == "sip" and self.data_feed != "sip":
            reasons.append("small_cap_requires_sip_feed")
        if strategy.preset_spec.required_feed == "iex" and self.data_feed != "iex":
            reasons.append("liquid_preset_requires_iex")
        if self.oanda_practice_orders_enabled:
            if self.oanda_environment != "practice":
                reasons.append("oanda_environment_not_practice")
            if not self.oanda_practice_api_token or not self.oanda_practice_account_id:
                reasons.append("oanda_practice_credentials_missing")
        if self.crypto_paper_execution_enabled and not self.crypto_watchlist and not self.crypto_uses_catalog:
            reasons.append("crypto_watchlist_missing")
        if self.day_trade_profile:
            from .day_trade_profiles import global_blockers
            reasons.extend(global_blockers(self.day_trade_profile, watchlist=self.watchlist, data_feed=self.data_feed))
        if self.paper_reviewed_config_hash != self.review_hash():
            reasons.append("exact_paper_configuration_not_reviewed")
        return reasons

    def crypto_entry_exit_policy(self):
        """Reviewed crypto entry/exit keys, or None when all are at legacy defaults."""
        def text(value):
            return format(value.normalize(), "f") if value else "0"
        policy = {
            "CRYPTO_STACKED_ENTRIES_ENABLED": bool(self.crypto_stacked_entries_enabled),
            "CRYPTO_MIN_ENTRY_SPACING_MINUTES": self.crypto_min_entry_spacing_minutes,
            "CRYPTO_MAX_SYMBOL_NOTIONAL_USD": text(self.crypto_max_symbol_notional_usd),
            "CRYPTO_STOP_COOLDOWN_MINUTES": self.crypto_stop_cooldown_minutes,
            "CRYPTO_STOP_PCT": text(self.crypto_stop_pct),
            "CRYPTO_TARGET_PCT": text(self.crypto_target_pct),
            "CRYPTO_RISK_PER_TRADE_USD": text(self.crypto_risk_per_trade_usd),
            "CRYPTO_MAX_HOLD_MINUTES": self.crypto_max_hold_minutes,
        }
        legacy = {"CRYPTO_STACKED_ENTRIES_ENABLED": False, "CRYPTO_MIN_ENTRY_SPACING_MINUTES": 0,
                  "CRYPTO_MAX_SYMBOL_NOTIONAL_USD": "0", "CRYPTO_STOP_COOLDOWN_MINUTES": 0,
                  "CRYPTO_STOP_PCT": "0", "CRYPTO_TARGET_PCT": "0", "CRYPTO_RISK_PER_TRADE_USD": "0",
                  "CRYPTO_MAX_HOLD_MINUTES": 0}
        return None if policy == legacy else policy

    def crypto_breakout_policy(self):
        """Non-default Crypto Confirmed Breakout V2 keys, or None."""
        policy = {}
        if self.crypto_strategy != "momentum_v1":
            from .crypto_breakout_v2 import PARAMS, RULE_NAME
            policy["strategy"] = self.crypto_strategy
            policy["rule"] = RULE_NAME
            policy["params"] = PARAMS.review()
            policy["entry_order"] = "limit_at_best_bid_gtc_cancel_20s_one_reprice"
        if self.crypto_entry_windows_ct:
            policy["entry_windows_ct"] = self.crypto_entry_windows_ct
        if self.crypto_max_open_positions:
            policy["max_open_positions"] = self.crypto_max_open_positions
        if self.crypto_trail_activate_pct:
            policy["trail_activate_pct"] = format(self.crypto_trail_activate_pct.normalize(), "f")
            policy["trail_pct"] = format(self.crypto_trail_pct.normalize(), "f")
        if self.crypto_exit_limit_band_pct:
            policy["exit_limit_band_pct"] = format(self.crypto_exit_limit_band_pct.normalize(), "f")
        return policy or None

    def execution_safety_policy(self):
        """Non-default Execution & Safety Foundation V2 keys, or None."""
        policy = {}
        if not self.crypto_break_even_exit_enabled:
            policy["crypto_break_even_exit_enabled"] = False
        if not self.crypto_legacy_hard_exit_enabled:
            policy["crypto_legacy_hard_exit_enabled"] = False
        if self.crypto_daily_loss_cutoff_usd:
            policy["crypto_daily_loss_cutoff_usd"] = format(self.crypto_daily_loss_cutoff_usd.normalize(), "f")
        if self.stock_daily_loss_cutoff_usd:
            policy["stock_daily_loss_cutoff_usd"] = format(self.stock_daily_loss_cutoff_usd.normalize(), "f")
        return policy or None

    @property
    def day_trade_scope_excluded(self) -> frozenset:
        return frozenset(self.watchlist if self.day_trade_excluded_symbols is None else self.day_trade_excluded_symbols)

    @property
    def shared_stock_symbols(self) -> frozenset:
        """WATCHLIST symbols both stock sessions may trade (empty by default)."""
        return frozenset(self.watchlist) - self.day_trade_scope_excluded

    def review_hash(self):
        from .risk import RiskConfig
        strategy = _strategy(self.strategy_overrides)
        settings = {"strategy_config_id": strategy.config_id,
                    "strategy_preset": strategy.preset,
                    "risk_config_id": RiskConfig.for_stock_strategy(strategy, self.risk_overrides).config_id,
                    "watchlist": list(self.watchlist), "feed": self.data_feed,
                    "quote_max_age_seconds": self.quote_max_age_seconds,
                    "order_ttl_seconds": self.order_ttl_seconds,
                    "accounting_cost_policy": self.accounting_cost_policy,
                    "accounting_history_start": self.accounting_history_start,
                    "order_type": "limit", "time_in_force": "day", "extended_hours": True,
                    "execution_host": PAPER_API_HOST}
        if self.paper_exploration_enabled:
            from .handbook import EXPLORATION_KNOWLEDGE_VERSION
            settings["paper_exploration"] = {
                "enabled": True, "crypto_universe": self.crypto_universe_policy,
                "order_equity_fraction": str(Decimal(str(self.paper_order_equity_fraction)).normalize()),
                "learning_policy": EXPLORATION_KNOWLEDGE_VERSION,
                "risk_policy": "paper_hard_caps_v1",
                "live_execution_supported": False}
        if self.ai_cotrade:
            settings["ai_cotrade"] = dict(self.ai_cotrade)
        if self.ai_paper_execute:
            settings["ai_paper_execute"] = dict(self.ai_paper_execute)
        if self.oanda_practice_orders_enabled:
            from .forex_risk import ForexRiskConfig
            settings["oanda_practice_orders"] = {
                "enabled": True,
                "environment": self.oanda_environment,
                "rest_host": "api-fxpractice.oanda.com",
                "forex_risk_config_id": ForexRiskConfig(**self.forex_risk_overrides).config_id,
            }
        # Off by default, and absent from the hash until armed, so a crypto
        # watchlist alone still matches today's reviewed equity configuration.
        if self.crypto_paper_execution_enabled:
            from .crypto_costs import crypto_entry_spread_limit, reviewed_cost_policy
            from .crypto_pnl import MIN_UNKNOWN_PNL_DEBIT
            spread_cap = crypto_entry_spread_limit(self)
            settings["crypto_paper_orders"] = {
                "enabled": True,
                "execution_host": PAPER_API_HOST,
                "pairs": self.crypto_universe_policy if self.crypto_uses_catalog else list(self.crypto_watchlist),
                "time_in_force": ["ioc"] if self.crypto_ranked else ["gtc", "ioc"],
                "risk_policy": {"max_risk": "25", "max_daily_loss": "75", "max_notional": "1000",
                                "max_exposure": "1000", "max_open_positions": 3},
                "cost_policy": reviewed_cost_policy(),
                "recovery_policy": {"inventory": "per_pair_reserved_broker_excess_v1",
                                    "unknown_pnl": "attested_utc_debit_v1",
                                    "minimum_loss_debit_usd": str(MIN_UNKNOWN_PNL_DEBIT)},
            }
            if spread_cap is not None:
                settings["crypto_paper_orders"]["entry_quote_max_spread_bps"] = format(spread_cap.normalize(), "f")
            if self.crypto_ranked:
                from .crypto_discovery import review_settings
                settings["crypto_paper_orders"]["universe"] = review_settings(max_spread_bps=spread_cap)
            settings["crypto_paper_orders"]["max_quote_age_seconds"] = str(
                Decimal(str(self.crypto_max_quote_age_seconds)).normalize())
            settings["crypto_paper_orders"]["momentum_min_rise_pct"] = str(
                Decimal(str(self.crypto_momentum_min_rise_pct)).normalize())
            # Absent while every key is at its legacy default, so existing
            # reviewed hashes are unchanged. Once any key is active, all are hashed.
            entry_exit = self.crypto_entry_exit_policy()
            if entry_exit is not None:
                settings["crypto_paper_orders"]["entry_exit_policy"] = entry_exit
            # Crypto Confirmed Breakout V2: absent at defaults.
            v2 = self.crypto_breakout_policy()
            if v2 is not None:
                settings["crypto_paper_orders"]["breakout_v2_policy"] = v2
        # Absent unless enabled, so existing reviewed hashes are unchanged.
        if self.accounting_baseline_auto:
            settings["accounting_baseline_auto"] = "empty_inventory_proven_by_broker_v1"
        # Off by default and absent from the hash, so today's reviewed hash is unchanged.
        if self.day_trade_profile:
            from .day_trade_profiles import hash_settings
            settings["day_trade_profile"] = hash_settings(self.day_trade_profile, self.risk_overrides, self.data_feed)
            if self.day_trade_float_mode == "sec_outstanding":
                from .sec_float import SEC_FLOAT_POLICY, SEC_SHARE_MAX_AGE_DAYS
                settings["day_trade_profile"]["float_provider_policy"] = {
                    "source": SEC_FLOAT_POLICY, "max_report_age_days": SEC_SHARE_MAX_AGE_DAYS}
            if self.day_trade_watch_policy != "small_cap_gates":
                from .day_trade_data import MARKET_MOVERS_POLICY
                settings["day_trade_profile"]["watch_policy"] = MARKET_MOVERS_POLICY
            if self.day_trade_opening_range_guard_enabled:
                from .movers_opening_range_guard import DEFAULT_GUARD
                settings["day_trade_profile"]["opening_range_guard"] = DEFAULT_GUARD.public()
            if self.day_trade_excluded_symbols is not None:
                settings["day_trade_profile"]["excluded_symbols"] = sorted(self.day_trade_excluded_symbols)
            if self.day_trade_float_facts:
                settings["day_trade_profile"]["verified_float_facts"] = sorted(
                    fact.review_value() for fact in self.day_trade_float_facts)
        # Always present: the effective stale_trade cutoff is reviewed. An
        # explicit STOCK_MAX_TRADE_AGE_SECONDS equal to the default hashes the
        # same as leaving it unset.
        settings["stock_max_trade_age_seconds"] = str(
            Decimal(str(self.stock_max_trade_age_seconds)).normalize())
        # Execution & Safety Foundation V2. Absent while every key is at its
        # default so existing reviewed hashes are unchanged.
        safety = self.execution_safety_policy()
        if safety is not None:
            settings["execution_safety_v2"] = safety
        # Absent at default so existing reviewed hashes are unchanged.
        if self.paper_practice_mode != "off":
            settings["paper_practice_mode"] = self.paper_practice_mode
            settings["paper_practice_trade_notional"] = format(self.paper_practice_trade_notional.normalize(), "f")
        # Absent at default so existing reviewed hashes are unchanged.
        if self.stock_quote_fallback_mode != "off":
            settings["stock_quote_fallback"] = {"mode": self.stock_quote_fallback_mode,
                                                "policy": "observe_only_last_trade_1m_bar_spread_proxy_v1"}
        # The watchlist-entry pause only restricts the approved configuration.
        # Clearing it restores that same reviewed stock scope and risk policy.
        return sha256(json.dumps(settings, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def public(self):
        return {
            "mode": self.mode, "paper_enabled": self.paper_enabled,
            "paper_exploration_enabled": self.paper_exploration_enabled,
            "paper_order_equity_fraction": self.paper_order_equity_fraction,
            "crypto_universe": self.crypto_universe_policy,
            "paper_host": PAPER_API_HOST, "data_host": DATA_API_HOST, "data_feed": self.data_feed,
            "paper_credentials_present": bool(self.api_key and self.api_secret),
            "watchlist": list(self.watchlist), "crypto_watchlist": list(self.crypto_watchlist),
            "crypto_universe_mode": self.crypto_universe_mode,
            "paper_practice_mode": self.paper_practice_mode,
            "paper_practice_trade_notional": format(self.paper_practice_trade_notional, "f"),
            "crypto_paper_execution_enabled": bool(self.crypto_paper_execution_enabled),
            "crypto_paper_order_host": PAPER_API_HOST,
            "crypto_max_quote_age_seconds": self.crypto_max_quote_age_seconds,
            "crypto_momentum_min_rise_pct": self.crypto_momentum_min_rise_pct,
            "crypto_entry_exit_policy": self.crypto_entry_exit_policy(),
            "execution_safety_policy": self.execution_safety_policy(),
            "crypto_breakout_policy": self.crypto_breakout_policy(),
            "stock_max_trade_age_seconds": self.stock_max_trade_age_seconds,
            "stock_quote_fallback_mode": self.stock_quote_fallback_mode,
            "large_cap_entries_enabled": self.large_cap_entries_enabled,
            "forex_watchlist": list(self.forex_watchlist),
            "oanda_practice_configured": bool(self.oanda_practice_api_token and self.oanda_practice_account_id),
            "oanda_environment": self.oanda_environment or None,
            "oanda_practice_orders_enabled": bool(self.oanda_practice_orders_enabled),
            "forex_risk_overrides": dict(self.forex_risk_overrides),
            "oanda_practice_rest_host": "api-fxpractice.oanda.com",
            "oanda_practice_stream_host": "stream-fxpractice.oanda.com",
            "strategy_preset": _strategy(self.strategy_overrides).preset,
            "day_trade_profile": self._day_trade_report(),
            "day_trade_verified_float_fact_count": len(self.day_trade_float_facts),
            "day_trade_float_mode": self.day_trade_float_mode,
            "day_trade_watch_policy": self.day_trade_watch_policy,
            "day_trade_opening_range_guard_enabled": bool(self.day_trade_opening_range_guard_enabled),
            "day_trade_excluded_symbols": (list(self.day_trade_excluded_symbols)
                                           if self.day_trade_excluded_symbols is not None else None),
            "quote_max_age_seconds": self.quote_max_age_seconds,
            "order_ttl_seconds": self.order_ttl_seconds,
            "strategy_overrides": self.strategy_overrides, "risk_overrides": self.risk_overrides,
            "demo_equity": self.demo_equity,
            "control_auth_configured": bool(self.control_token),
            "paper_configuration_hash": self.review_hash(),
            "paper_configuration_reviewed": self.paper_reviewed_config_hash == self.review_hash(),
            "supabase_publisher_configured": bool(self.supabase_url and self.supabase_service_role_key and self.owner_user_id),
            "accounting_history_start": self.accounting_history_start or None,
            "accounting_baseline_configured": bool(self.accounting_baseline_path),
            "accounting_baseline_auto": bool(self.accounting_baseline_auto),
            "accounting_cost_policy": self.accounting_cost_policy,
            "ai_cotrade_reviewed_settings": dict(self.ai_cotrade) or None,
            "ai_paper_execute_reviewed_settings": dict(self.ai_paper_execute) or None,
            "paper_blockers": self.paper_blockers(), "live_execution_supported": False,
        }

