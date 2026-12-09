"""Selected-watchlist snapshots. Missing or insufficient evidence stays missing."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from .alpaca import parse_time, BrokerError
from .journal import utc_now

NY = ZoneInfo("America/New_York")

class SnapshotBuilder:
    def __init__(self, client, config, *, clock=None):
        self.client = client
        self.config = config
        self.exploration = getattr(config, "paper_exploration_enabled", False)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._calendar_cache = None
        self._history_cache = {}
        # Completed bars from the 30 prior sessions do not change during a
        # session day, so they are fetched once per New York day per symbol.
        # Only today's bars are re-read each minute (same data, fewer pages).
        self._prior_cache = {}

    def _metadata(self):
        """Point-in-time float/catalyst facts.

        A strategy that requires float/catalyst facts still needs the file
        (``Config.paper_blockers`` reports ``point_in_time_symbol_metadata_missing``
        and this raises). A strategy that never reads those facts (the liquid
        large-cap presets) gets an empty mapping instead of a hard failure, so a
        missing optional file cannot silently disable every snapshot.
        """
        path = Path(self.config.metadata_path)
        try:
            metadata = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            if self._requires_float_catalyst():
                raise BrokerError("Cannot read point-in-time symbol metadata") from exc
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise BrokerError("Cannot read point-in-time symbol metadata") from exc
        if not isinstance(metadata, dict):
            raise BrokerError("Symbol metadata must be an object keyed by symbol")
        return metadata

    def _momentum_v2(self):
        try:
            from .strategy import load_strategy
            return bool(load_strategy(self.config.strategy_overrides).is_momentum_v2)
        except Exception:
            return False

    @staticmethod
    def _momentum_fields(history, at, completed_until):
        """Stocks Liquid Momentum V2 only: completed regular-session 5-minute bars
        (prior sessions + today, from the same cached IEX minute history) and
        today's session VWAP. Other presets never get these keys."""
        from .stock_momentum_v2 import five_minute_bars, session_vwap
        return {"bars_5m": five_minute_bars(history, completed_until),
                "session_vwap": session_vwap(history, at.astimezone(NY).date(), completed_until)}

    def _requires_float_catalyst(self):
        try:
            from .strategy import load_strategy
            return bool(load_strategy(self.config.strategy_overrides).requires_float_catalyst)
        except Exception:
            return True  # unknown strategy: keep the old fail-closed behaviour

    def _history(self, symbol, at, completed_until, first_utc):
        """Minute bars from the first prior session through the last completed minute."""
        key = (symbol, self.config.data_feed, completed_until.isoformat())
        if key in self._history_cache:
            return self._history_cache[key]
        today = at.astimezone(NY).date()
        midnight_utc = datetime.combine(today, datetime.min.time(), tzinfo=NY).astimezone(timezone.utc)
        prior_key = (symbol, self.config.data_feed, today.isoformat(), first_utc)
        if prior_key not in self._prior_cache:
            prior = self.client.bars(symbol, first_utc, (midnight_utc - timedelta(microseconds=1)).isoformat())
            self._prior_cache = {k: v for k, v in self._prior_cache.items() if k[0] != symbol}
            # Keep only rows inside the requested range (never double-count).
            self._prior_cache[prior_key] = [bar for bar in prior if parse_time(bar["t"]) < midnight_utc]
        end_utc = (completed_until - timedelta(microseconds=1)).isoformat()
        todays = [bar for bar in self.client.bars(symbol, midnight_utc.isoformat(), end_utc)
                  if parse_time(bar["t"]) >= midnight_utc]
        history = [*self._prior_cache[prior_key], *todays]
        self._history_cache = {k: v for k, v in self._history_cache.items() if k[0] != symbol}
        self._history_cache[key] = (history, self.clock().isoformat())
        return self._history_cache[key]

    def prepare(self):
        """Warm the calendar and this minute's history without reading quotes.

        serve-paper calls this early in a cycle so the session's own
        ``build_watchlist`` (after broker reconciliation) usually only needs
        one fresh quote request.
        """
        at = self.clock()
        completed_until = at.replace(second=0, microsecond=0)
        if self.exploration:
            self._exploration_calendar(at)
            for symbol in self.config.watchlist:
                try:
                    self._exploration_history(symbol, at, completed_until)
                except (BrokerError, ValueError, TypeError, KeyError, ArithmeticError):
                    # One unavailable symbol cannot suppress all other prices.
                    # build_watchlist retries and returns explicit per-symbol evidence.
                    continue
            return completed_until
        prior_sessions = self._prior_sessions(at)
        self._metadata()
        first_date = datetime.fromisoformat(prior_sessions[0]).replace(hour=4, tzinfo=NY)
        first_utc = first_date.astimezone(timezone.utc).isoformat()
        for symbol in self.config.watchlist:
            self._history(symbol, at, completed_until, first_utc)
        return completed_until

    def _prior_sessions(self, now):
        date = now.astimezone(NY).date()
        if self._calendar_cache and self._calendar_cache[0] == date:
            return self._calendar_cache[1]
        records = self.client.calendar((date - timedelta(days=65)).isoformat(), date.isoformat())
        sessions = sorted({record["date"] for record in records if record["date"] < date.isoformat()})[-30:]
        if len(sessions) != 30:
            raise BrokerError("A full 30-session trading calendar was not returned")
        self._calendar_cache = (date, sessions, any(record["date"] == date.isoformat() for record in records))
        return sessions

    def chart_bars(self, symbol, limit=60):
        """Recent completed minute bars from the cached history, for AI charts only.

        Never makes a network request and never feeds the rule strategy.
        """
        entries = [(key, value) for key, value in self._history_cache.items() if key[0] == symbol]
        if not entries:
            return []
        (key, (history, _received)) = max(entries, key=lambda item: item[0][2])
        completed_until = parse_time(key[2])
        rows = []
        for bar in history or ():
            start = parse_time(bar["t"])
            if start + timedelta(seconds=60) > completed_until:
                continue
            rows.append({"start": start.isoformat(), "open": str(bar["o"]), "high": str(bar["h"]),
                         "low": str(bar["l"]), "close": str(bar["c"]), "volume": str(bar["v"])})
        rows.sort(key=lambda b: b["start"])
        return rows[-int(limit):]

    def build_watchlist(self):
        if self.exploration:
            return self._build_exploration_watchlist()
        at = self.clock()
        completed_until = at.replace(second=0, microsecond=0)
        prior_sessions = self._prior_sessions(at)
        metadata = self._metadata()
        first_date = datetime.fromisoformat(prior_sessions[0]).replace(hour=4, tzinfo=NY)
        first_utc = first_date.astimezone(timezone.utc).isoformat()
        # Historical calls occur before fresh quotes. A slow history request cannot make a quote appear fresh.
        for symbol in self.config.watchlist:
            self._history(symbol, at, completed_until, first_utc)
        result = []
        for symbol in self.config.watchlist:
            history, history_received = self._history_cache[(symbol, self.config.data_feed, completed_until.isoformat())]
            by_session = {}
            volumes_at_clock = {}
            today = at.astimezone(NY).date().isoformat()
            cutoff_clock = completed_until.astimezone(NY).time().replace(tzinfo=None)
            todays_bars = []
            for bar in history:
                start = parse_time(bar["t"])
                local = start.astimezone(NY)
                if start + timedelta(seconds=60) > completed_until:
                    continue
                bar_clock = local.time().replace(tzinfo=None)
                if local.hour < 4 or bar_clock >= cutoff_clock:
                    continue
                session = local.date().isoformat()
                volume = Decimal(str(bar["v"]))
                by_session[session] = by_session.get(session, Decimal(0)) + volume
                if session == today:
                    todays_bars.append({
                        "start": start.isoformat(), "open": str(bar["o"]), "high": str(bar["h"]),
                        "low": str(bar["l"]), "close": str(bar["c"]), "volume": str(bar["v"]),
                        "feed": self.config.data_feed, "complete": True,
                        "available_at": history_received,
                        "bar_end": (start + timedelta(seconds=60)).isoformat(),
                        "observed_received_at": history_received,
                    })
                elif session in prior_sessions:
                    volumes_at_clock.setdefault(bar_clock.isoformat(), {})[session] = volume
            recent_bars = sorted(todays_bars, key=lambda b: b["start"])[-12:]
            recent_clocks = {parse_time(bar["start"]).astimezone(NY).time().isoformat() for bar in recent_bars}
            same_clock_medians = {clock: str(median(volumes_at_clock[clock].values()))
                                  for clock in recent_clocks if clock in volumes_at_clock}
            baseline = [
                {"session": session, "clock": cutoff_clock.isoformat(), "volume": str(by_session[session]),
                 "feed": self.config.data_feed, "known_at": history_received}
                for session in prior_sessions if session in by_session
            ]
            result.append({
                "symbol": symbol, "feed": self.config.data_feed,
                "session": {"date": today, "is_trading_day": self._calendar_cache[2],
                            "source": "Alpaca exchange calendar"},
                "bars": recent_bars,
                "facts": dict(metadata.get(symbol, {})),
                "rvol": {"current_volume": str(by_session[today]) if today in by_session else None,
                         "as_of": completed_until.isoformat(), "feed": self.config.data_feed,
                         "prior_sessions": prior_sessions, "history": baseline},
                "same_clock_volume_median": {"feed": self.config.data_feed, "medians": same_clock_medians},
                **(self._momentum_fields(history, at, completed_until) if self._momentum_v2() else {}),
                "provenance": {"mode": "paper", "market_data": "Alpaca " + self.config.data_feed,
                               "metadata": "operator-supplied point-in-time facts",
                               "historical_adjustment": "raw", "synthetic": False},
            })
        raw_snapshots = self.client.snapshots(self.config.watchlist)
        stamp = self.clock().isoformat().replace("+00:00", "Z")
        for row in result:
            raw = raw_snapshots.get(row["symbol"], {})
            quote = raw.get("latestQuote") or {}
            trade = raw.get("latestTrade") or {}
            previous = raw.get("prevDailyBar") or {}
            row["now"] = stamp
            row["quote"] = {"bid": str(quote["bp"]) if "bp" in quote else None,
                            "ask": str(quote["ap"]) if "ap" in quote else None,
                            "timestamp": quote.get("t"), "received_at": stamp, "feed": self.config.data_feed}
            row["last_trade"] = {"symbol": row["symbol"], "price": str(trade["p"]) if "p" in trade else None,
                                 "timestamp": trade.get("t"), "received_at": stamp, "feed": self.config.data_feed}
            if previous.get("c") is not None:
                row["facts"]["previous_close"] = str(previous["c"])
        return result

    def _exploration_calendar(self, now):
        """Only today's broker calendar is needed for the exploration signals."""
        day = now.astimezone(NY).date()
        if self._calendar_cache and self._calendar_cache[0] == day:
            return self._calendar_cache[2]
        records = self.client.calendar(day.isoformat(), day.isoformat())
        if not isinstance(records, list):
            raise BrokerError("Invalid current-session calendar")
        trading = any(isinstance(row, dict) and row.get("date") == day.isoformat() for row in records)
        self._calendar_cache = (day, [], trading)
        return trading

    def _exploration_history(self, symbol, at, completed_until):
        key = (symbol, self.config.data_feed, completed_until.isoformat())
        if key in self._history_cache:
            return self._history_cache[key]
        day = at.astimezone(NY).date()
        begin = datetime.combine(day, datetime.min.time().replace(hour=9, minute=30), tzinfo=NY).astimezone(timezone.utc)
        if completed_until <= begin:
            history = []
        else:
            history = self.client.bars(symbol, begin.isoformat(),
                                       (completed_until - timedelta(microseconds=1)).isoformat())
            if not isinstance(history, list):
                raise BrokerError("Invalid current-session bar response")
            history = [bar for bar in history if begin <= parse_time(bar["t"])
                       and parse_time(bar["t"]) + timedelta(minutes=1) <= completed_until]
        self._history_cache = {k: v for k, v in self._history_cache.items() if k[0] != symbol}
        self._history_cache[key] = (history, self.clock().isoformat())
        return self._history_cache[key]

    def _build_exploration_watchlist(self):
        """Build real price/bar observations without unused historic prerequisites.

        No prior-session RVOL, float file or same-clock median is required by
        the exploration strategy or Gemini. Failed intraday histories remain
        visibly missing for that symbol; current quotes still support exits.
        """
        from .models import Bar
        at = self.clock()
        completed_until = at.replace(second=0, microsecond=0)
        trading = self._exploration_calendar(at)
        today = at.astimezone(NY).date().isoformat()
        result = []
        for symbol in self.config.watchlist:
            errors, bars = [], []
            try:
                history, received = self._exploration_history(symbol, at, completed_until)
                for raw in history:
                    start = parse_time(raw["t"])
                    row = {"start": start.isoformat(), "open": str(raw["o"]), "high": str(raw["h"]),
                           "low": str(raw["l"]), "close": str(raw["c"]), "volume": str(raw["v"]),
                           "feed": self.config.data_feed, "complete": True, "available_at": received,
                           "bar_end": (start + timedelta(minutes=1)).isoformat(),
                           "observed_received_at": received}
                    Bar.from_dict(row, self.config.data_feed)
                    bars.append(row)
            except (BrokerError, ValueError, TypeError, KeyError, ArithmeticError):
                bars = []
                errors.append("intraday_bars_unavailable_or_invalid")
            result.append({"symbol": symbol, "mode": "paper", "feed": self.config.data_feed,
                           "session": {"date": today, "is_trading_day": trading,
                                       "source": "Alpaca exchange calendar"},
                           "bars": sorted(bars, key=lambda row: row["start"]), "facts": {},
                           "observation_errors": errors,
                           "provenance": {"mode": "paper", "market_data": "Alpaca " + self.config.data_feed,
                                          "historical_adjustment": "raw", "synthetic": False}})
        if not result:
            return []
        raw_snapshots = self.client.snapshots(self.config.watchlist)
        if not isinstance(raw_snapshots, dict):
            raise BrokerError("Invalid current equity snapshot response")
        stamp = self.clock().isoformat()
        for row in result:
            raw = raw_snapshots.get(row["symbol"]) or {}
            if not isinstance(raw, dict):
                raw = {}
            quote, trade = raw.get("latestQuote") or {}, raw.get("latestTrade") or {}
            quote = quote if isinstance(quote, dict) else {}
            trade = trade if isinstance(trade, dict) else {}
            if not quote:
                row["observation_errors"].append("current_quote_unavailable")
            row["now"] = stamp
            row["quote"] = {"symbol": row["symbol"], "bid": str(quote["bp"]) if "bp" in quote else None,
                            "ask": str(quote["ap"]) if "ap" in quote else None,
                            "timestamp": quote.get("t"), "received_at": stamp, "feed": self.config.data_feed}
            row["last_trade"] = {"symbol": row["symbol"], "price": str(trade["p"]) if "p" in trade else None,
                                 "timestamp": trade.get("t"), "received_at": stamp, "feed": self.config.data_feed}
        return result

