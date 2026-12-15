"""Offline tests for momentum/forex_risk.py (OANDA practice leverage/margin entry screen).

Tests only. No sockets, no network, no keys, no orders: forex_risk is pure
Decimal arithmetic over in-memory intents/states, so nothing reaches OANDA.
Odd behavior is pinned, not fixed (see worker/COVERAGE.md "Forex risk screen").
"""
import dataclasses
import unittest
from decimal import Decimal
from unittest.mock import patch

from momentum import forex_risk
from momentum.forex_risk import (
    MAX_CONFIGURABLE_LEVERAGE,
    ForexOrderIntent,
    ForexRiskConfig,
    ForexRiskState,
    _finite_decimal,
    check_forex_leverage_intent,
    compute_usd_metrics,
)

D = Decimal


def intent(**overrides):
    values = dict(
        pair="EUR/USD",
        units=D("50"),
        entry_price=D("1.10"),
        stop_loss_price=D("1.09"),
        client_order_id="practice-1",
    )
    values.update(overrides)
    return ForexOrderIntent(**values)


def state(**overrides):
    values = dict(
        nav_usd=D("1000"),
        margin_used_usd=D("0"),
        margin_available_usd=D("1000"),
        total_open_exposure_usd=D("0"),
        realized_daily_pnl_usd=D("0"),
        open_positions=0,
        feed_age_ms=100,
        kill_switch=False,
    )
    values.update(overrides)
    return ForexRiskState(**values)


def check(i=None, s=None, config=None):
    args = (i or intent(), s or state())
    if config is not None:
        args += (config,)
    return check_forex_leverage_intent(*args)


class FiniteDecimalTests(unittest.TestCase):
    def test_accepts_and_converts(self):
        self.assertEqual(_finite_decimal(2), D("2"))
        self.assertEqual(_finite_decimal("0.5"), D("0.5"))
        self.assertEqual(_finite_decimal(0.1), D("0.1"))
        same = D("3")
        self.assertIs(_finite_decimal(same), same)

    def test_refusals_name_the_field(self):
        cases = [
            (True, "x cannot be a boolean"),
            ("abc", "x must be a valid decimal"),
            ([1], "x must be a valid decimal"),
            ("NaN", "x must be finite"),
            (D("Infinity"), "x must be finite"),
            (0, "x must be positive"),
            (-1, "x must be positive"),
        ]
        for value, message in cases:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "^%s$" % message):
                    _finite_decimal(value, name="x")

    def test_invalid_decimal_keeps_cause(self):
        with self.assertRaises(ValueError) as ctx:
            _finite_decimal("abc")
        self.assertIsNotNone(ctx.exception.__cause__)

    def test_allow_zero_branch(self):
        # Not used by the module itself today; pinned for direct callers.
        self.assertEqual(_finite_decimal(0, allow_zero=True), D("0"))
        self.assertEqual(_finite_decimal("1.5", allow_zero=True), D("1.5"))
        with self.assertRaisesRegex(ValueError, "^value must be non-negative$"):
            _finite_decimal(-0.01, allow_zero=True)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        c = ForexRiskConfig()
        self.assertEqual(c.max_units_per_order, 1000)
        self.assertEqual(c.max_effective_leverage, D("2.0"))
        self.assertLess(c.max_effective_leverage, MAX_CONFIGURABLE_LEVERAGE)
        self.assertEqual(c.max_margin_utilization, D("0.20"))
        self.assertEqual(c.max_risk_per_trade_usd, D("25"))
        self.assertEqual(c.max_daily_loss_usd, D("50"))
        self.assertEqual(c.max_open_positions, 3)
        self.assertEqual(c.max_feed_age_ms, 2000)
        self.assertEqual(c.max_spread_bps, D("15"))
        self.assertIs(c.require_stop_loss, True)

    def test_config_id_stable_and_sensitive(self):
        a = ForexRiskConfig()
        self.assertEqual(a.config_id, ForexRiskConfig().config_id)
        self.assertRegex(a.config_id, r"^[0-9a-f]{64}$")
        # String/float inputs are normalized to Decimal, so the id matches.
        self.assertEqual(ForexRiskConfig(max_spread_bps="15").config_id, a.config_id)
        self.assertNotEqual(ForexRiskConfig(max_spread_bps=D("10")).config_id, a.config_id)
        self.assertNotEqual(ForexRiskConfig(max_open_positions=2).config_id, a.config_id)
        self.assertNotEqual(ForexRiskConfig(max_feed_age_ms=1000).config_id, a.config_id)

    def test_decimal_fields_normalized(self):
        c = ForexRiskConfig(max_order_notional_usd=50, max_margin_utilization="0.1")
        self.assertIsInstance(c.max_order_notional_usd, Decimal)
        self.assertEqual(c.max_margin_utilization, D("0.1"))

    def test_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ForexRiskConfig().max_open_positions = 9

    def test_bounds_accepted(self):
        ForexRiskConfig(max_units_per_order=1, max_open_positions=1, max_feed_age_ms=1)
        ForexRiskConfig(max_units_per_order=10_000, max_open_positions=10, max_feed_age_ms=5000)
        ForexRiskConfig(max_effective_leverage=D("5.0"), max_margin_utilization=D("0.50"),
                        max_risk_per_trade_pct=D("0.05"), default_pair_margin_rate=D("1.0"))
        ForexRiskConfig(default_pair_margin_rate=D("0.01"))

    def test_refusals(self):
        cases = [
            (dict(require_stop_loss=False), "stop loss is mandatory"),
            (dict(require_stop_loss=1), "stop loss is mandatory"),
            (dict(max_units_per_order=0), "max_units_per_order"),
            (dict(max_units_per_order=10_001), "max_units_per_order"),
            (dict(max_units_per_order=True), "max_units_per_order"),
            (dict(max_units_per_order=10.0), "max_units_per_order"),
            (dict(max_open_positions=0), "max_open_positions"),
            (dict(max_open_positions=11), "max_open_positions"),
            (dict(max_open_positions="3"), "max_open_positions"),
            (dict(max_feed_age_ms=0), "max_feed_age_ms"),
            (dict(max_feed_age_ms=5001), "max_feed_age_ms"),
            (dict(max_feed_age_ms=2000.0), "max_feed_age_ms"),
            (dict(max_order_notional_usd=True), "max_order_notional_usd cannot be a boolean"),
            (dict(max_spread_bps="x"), "max_spread_bps must be a valid decimal"),
            (dict(max_daily_loss_usd="Infinity"), "max_daily_loss_usd must be finite"),
            (dict(default_pair_margin_rate=0), "default_pair_margin_rate must be positive"),
            (dict(max_effective_leverage=D("5.01")), "cannot exceed 5.0"),
            (dict(max_margin_utilization=D("0.51")), "max_margin_utilization"),
            (dict(max_risk_per_trade_pct=D("0.051")), "max_risk_per_trade_pct"),
            (dict(min_stop_distance_pct=D("0.05")), "min_stop_distance_pct must be less"),
            (dict(max_order_notional_usd=D("251")), "max_order_notional_usd cannot exceed"),
            (dict(max_notional_per_pair_usd=D("1001")), "max_notional_per_pair_usd cannot exceed"),
            (dict(max_risk_per_trade_usd=D("51")), "max_risk_per_trade_usd cannot exceed"),
            (dict(default_pair_margin_rate=D("0.009")), "default_pair_margin_rate must be in"),
            (dict(default_pair_margin_rate=D("1.01")), "default_pair_margin_rate must be in"),
        ]
        for kwargs, message in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, message):
                    ForexRiskConfig(**kwargs)


class ComputeUsdMetricsTests(unittest.TestCase):
    def test_usd_quote_pair(self):
        per_unit, notional, risk = compute_usd_metrics("EUR/USD", D("50"), D("1.10"), D("1.09"))
        self.assertEqual((per_unit, notional, risk), (D("1.10"), D("55.00"), D("0.50")))

    def test_usd_base_pair_divides_risk_by_stop(self):
        per_unit, notional, risk = compute_usd_metrics("USD/JPY", D("100"), D("150"), D("149"))
        self.assertEqual((per_unit, notional), (D("1"), D("100")))
        self.assertEqual(risk, D("100") / D("149"))  # pinned: converted at the stop price

    def test_cross_pair_with_and_without_quote_rate(self):
        _, notional, risk = compute_usd_metrics(
            "EUR/GBP", D("50"), D("0.85"), D("0.84"), base_to_usd_rate=D("1.10"))
        self.assertEqual(notional, D("55.00"))
        self.assertEqual(risk, D("50") * D("0.01") * (D("1.10") / D("0.85")))
        _, _, risk2 = compute_usd_metrics(
            "EUR/GBP", D("50"), D("0.85"), D("0.84"),
            base_to_usd_rate=D("1.10"), quote_to_usd_rate=D("1.30"))
        self.assertEqual(risk2, D("50") * D("0.01") * D("1.30"))

    def test_cross_pair_rate_refusals(self):
        bad = [
            dict(),
            dict(base_to_usd_rate=D("0")),
            dict(base_to_usd_rate=D("-1")),
            dict(base_to_usd_rate=D("NaN")),
            dict(base_to_usd_rate=1.10),  # float, not Decimal -> refused (pinned)
            dict(base_to_usd_rate=D("1.1"), quote_to_usd_rate=D("0")),
            dict(base_to_usd_rate=D("1.1"), quote_to_usd_rate=D("Infinity")),
            dict(base_to_usd_rate=D("1.1"), quote_to_usd_rate=1.3),
        ]
        for kwargs in bad:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "^cross_pair_usd_rate_missing$"):
                    compute_usd_metrics("EUR/GBP", D("1"), D("0.85"), D("0.84"), **kwargs)


class ScreenOrderTests(unittest.TestCase):
    """Each refusal reason, in the order the screen checks them."""

    def test_baseline_approved(self):
        self.assertEqual(check(), (True, "approved_for_oanda_practice"))

    def test_invalid_config(self):
        self.assertEqual(check(config=object()), (False, "invalid_risk_config"))

    def test_kill_switch_or_non_bool(self):
        for value in (True, 1, None, "false"):
            with self.subTest(value=value):
                self.assertEqual(check(s=state(kill_switch=value)), (False, "kill_switch_or_invalid_state"))

    def test_kill_switch_checked_before_pair(self):
        self.assertEqual(check(intent(pair="bad"), state(kill_switch=True)),
                         (False, "kill_switch_or_invalid_state"))

    def test_pair_and_client_id(self):
        for kwargs in (dict(pair="EURUSD"), dict(pair="EUR/US"), dict(pair=None), dict(pair="EU1/USD"),
                       dict(client_order_id=""), dict(client_order_id="   "), dict(client_order_id=7)):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(check(intent(**kwargs)), (False, "invalid_or_duplicate_order"))

    def test_pair_normalized(self):
        self.assertEqual(check(intent(pair=" eur/usd ")), (True, "approved_for_oanda_practice"))

    def test_duplicate_and_seen_ids_type(self):
        self.assertEqual(check(s=state(seen_order_ids=frozenset({"practice-1"}))),
                         (False, "invalid_or_duplicate_order"))
        self.assertEqual(check(s=state(seen_order_ids={"practice-1"})),
                         (False, "invalid_or_duplicate_order"))
        self.assertEqual(check(s=state(seen_order_ids=["other"])), (False, "invalid_or_duplicate_order"))
        self.assertEqual(check(s=state(seen_order_ids={"other"})), (True, "approved_for_oanda_practice"))

    def test_duplicate_match_is_exact(self):
        # Pinned: ids are not stripped/normalized before the seen-set check.
        self.assertEqual(check(intent(client_order_id="practice-1 "),
                               state(seen_order_ids=frozenset({"practice-1"}))),
                         (True, "approved_for_oanda_practice"))

    def test_stop_loss_required(self):
        self.assertEqual(check(intent(stop_loss_price=None)), (False, "stop_loss_required"))

    def test_invalid_numeric_state(self):
        cases = [
            (dict(units=50), {}),  # int, not Decimal
            (dict(units=D("NaN")), {}),
            (dict(entry_price=1.1), {}),
            (dict(stop_loss_price=D("Infinity")), {}),
            ({}, dict(nav_usd=1000)),
            ({}, dict(margin_used_usd=D("NaN"))),
            ({}, dict(margin_available_usd=None)),
            ({}, dict(total_open_exposure_usd="0")),
            ({}, dict(realized_daily_pnl_usd=0.0)),
        ]
        for ikw, skw in cases:
            with self.subTest(intent=ikw, state=skw):
                self.assertEqual(check(intent(**ikw), state(**skw)), (False, "invalid_numeric_state"))

    def test_invalid_quantity_or_price(self):
        for kwargs in (dict(units=D("0")), dict(entry_price=D("0")), dict(entry_price=D("-1")),
                       dict(stop_loss_price=D("0")), dict(stop_loss_price=D("-1"))):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(check(intent(**kwargs)), (False, "invalid_quantity_or_price"))

    def test_invalid_account_margin_state(self):
        for kwargs in (dict(nav_usd=D("0")), dict(nav_usd=D("-1")), dict(margin_used_usd=D("-1")),
                       dict(margin_available_usd=D("-1")), dict(total_open_exposure_usd=D("-1"))):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(check(s=state(**kwargs)), (False, "invalid_account_margin_state"))

    def test_invalid_position_state(self):
        for value in (-1, True, 1.0, "0"):
            with self.subTest(value=value):
                self.assertEqual(check(s=state(open_positions=value)), (False, "invalid_position_state"))

    def test_feed_age(self):
        self.assertEqual(check(s=state(feed_age_ms=0))[0], True)
        self.assertEqual(check(s=state(feed_age_ms=2000))[0], True)
        for value in (2001, -1, True, 100.0, None):
            with self.subTest(value=value):
                self.assertEqual(check(s=state(feed_age_ms=value)), (False, "stale_or_invalid_feed"))
        self.assertEqual(check(s=state(feed_age_ms=1001), config=ForexRiskConfig(max_feed_age_ms=1000)),
                         (False, "stale_or_invalid_feed"))

    def test_spread(self):
        self.assertEqual(check(s=state(spread_bps=None))[0], True)
        self.assertEqual(check(s=state(spread_bps=D("0")))[0], True)
        self.assertEqual(check(s=state(spread_bps=D("15")))[0], True)
        for value in (D("15.01"), D("-0.1"), D("NaN"), 1.0):
            with self.subTest(value=value):
                self.assertEqual(check(s=state(spread_bps=value)), (False, "spread_limit_exceeded"))

    def test_daily_loss_limit_boundary(self):
        self.assertEqual(check(s=state(realized_daily_pnl_usd=D("-49.99")))[0], True)
        self.assertEqual(check(s=state(realized_daily_pnl_usd=D("-50"))), (False, "daily_loss_limit"))
        self.assertEqual(check(s=state(realized_daily_pnl_usd=D("-80"))), (False, "daily_loss_limit"))

    def test_position_limit(self):
        self.assertEqual(check(s=state(open_positions=2))[0], True)
        self.assertEqual(check(s=state(open_positions=3)), (False, "position_limit"))

    def test_unit_cap(self):
        self.assertEqual(check(intent(units=D("1001"))), (False, "unit_cap_exceeded"))
        self.assertEqual(check(intent(units=D("-1001"), stop_loss_price=D("1.11"))), (False, "unit_cap_exceeded"))

    def test_fractional_units_accepted(self):
        # Pinned: units are not required to be whole (OANDA would reject on submit).
        self.assertEqual(check(intent(units=D("0.5"))), (True, "approved_for_oanda_practice"))

    def test_stop_loss_side(self):
        self.assertEqual(check(intent(stop_loss_price=D("1.10"))), (False, "stop_loss_wrong_side"))
        self.assertEqual(check(intent(stop_loss_price=D("1.11"))), (False, "stop_loss_wrong_side"))
        self.assertEqual(check(intent(units=D("-50"), stop_loss_price=D("1.10"))), (False, "stop_loss_wrong_side"))
        self.assertEqual(check(intent(units=D("-50"), stop_loss_price=D("1.09"))), (False, "stop_loss_wrong_side"))
        self.assertEqual(check(intent(units=D("-50"), stop_loss_price=D("1.11"))), (True, "approved_for_oanda_practice"))

    def test_stop_distance_band(self):
        # 0.05% .. 5% of entry, both ends inclusive.
        self.assertEqual(check(intent(entry_price=D("1"), stop_loss_price=D("0.9996"))),
                         (False, "stop_loss_too_tight"))
        self.assertEqual(check(intent(entry_price=D("1"), stop_loss_price=D("0.9995")))[0], True)
        self.assertEqual(check(intent(entry_price=D("1"), stop_loss_price=D("0.95")))[0], True)
        self.assertEqual(check(intent(entry_price=D("1"), stop_loss_price=D("0.9499"))),
                         (False, "stop_loss_too_wide"))

    def test_cross_pair_rate_missing(self):
        self.assertEqual(check(intent(pair="EUR/GBP", entry_price=D("0.85"), stop_loss_price=D("0.84"))),
                         (False, "cross_pair_usd_rate_missing"))
        self.assertEqual(check(intent(pair="EUR/GBP", entry_price=D("0.85"), stop_loss_price=D("0.84"),
                                      base_to_usd_rate=D("1.10"))),
                         (True, "approved_for_oanda_practice"))

    def test_metrics_value_error_without_message_falls_back(self):
        with patch.object(forex_risk, "compute_usd_metrics", side_effect=ValueError()):
            self.assertEqual(check(), (False, "cross_pair_usd_rate_missing"))
        with patch.object(forex_risk, "compute_usd_metrics", side_effect=ValueError("other_reason")):
            self.assertEqual(check(), (False, "other_reason"))

    def test_decimal_overflow_is_invalid_numeric_state(self):
        huge = D("9E+999998")  # 1000 units * huge overflows Emax 999999
        self.assertEqual(check(intent(units=D("1000"), entry_price=huge, stop_loss_price=huge * D("0.99"))),
                         (False, "invalid_numeric_state"))

    def test_non_finite_metrics_refused(self):
        for metrics in ((D("1"), D("Infinity"), D("1")), (D("1"), D("1"), D("NaN"))):
            with self.subTest(metrics=metrics):
                with patch.object(forex_risk, "compute_usd_metrics", return_value=metrics):
                    self.assertEqual(check(), (False, "invalid_numeric_state"))

    def test_order_notional_cap(self):
        self.assertEqual(check(intent(units=D("90"))), (True, "approved_for_oanda_practice"))  # $99
        self.assertEqual(check(intent(units=D("91"))), (False, "order_notional_cap_exceeded"))  # $100.10
        self.assertEqual(check(intent(pair="USD/JPY", units=D("100"), entry_price=D("150"),
                                      stop_loss_price=D("149")))[0], True)
        self.assertEqual(check(intent(pair="USD/JPY", units=D("101"), entry_price=D("150"),
                                      stop_loss_price=D("149"))), (False, "order_notional_cap_exceeded"))

    def test_pair_exposure_mapping_checks(self):
        self.assertEqual(check(s=state(pair_exposures_usd=[("EUR/USD", D("1"))])), (False, "invalid_numeric_state"))
        self.assertEqual(check(s=state(pair_exposures_usd={"EUR/USD": D("-1")})), (False, "invalid_numeric_state"))
        self.assertEqual(check(s=state(pair_exposures_usd={"EUR/USD": 10})), (False, "invalid_numeric_state"))
        self.assertEqual(check(s=state(pair_exposures_usd={"EUR/USD": D("NaN")})), (False, "invalid_numeric_state"))

    def test_pair_notional_cap(self):
        exp = {"EUR/USD": D("195")}
        self.assertEqual(check(s=state(pair_exposures_usd=exp, total_open_exposure_usd=D("195")))[0], True)  # 250
        exp = {"EUR/USD": D("195.01")}
        self.assertEqual(check(s=state(pair_exposures_usd=exp, total_open_exposure_usd=D("195.01"))),
                         (False, "pair_notional_cap_exceeded"))

    def test_pair_exposure_lookup_uses_normalized_key(self):
        # Pinned: exposure is looked up under the upper-case pair; a lower-case key is not seen.
        exp = {"eur/usd": D("240")}
        self.assertEqual(check(s=state(pair_exposures_usd=exp))[0], True)
        self.assertEqual(check(intent(pair="eur/usd"), state(pair_exposures_usd={"EUR/USD": D("240")})),
                         (False, "pair_notional_cap_exceeded"))

    def test_total_exposure_cap(self):
        self.assertEqual(check(s=state(total_open_exposure_usd=D("945")))[0], True)  # exactly 1000
        self.assertEqual(check(s=state(total_open_exposure_usd=D("945.01"))), (False, "total_exposure_cap_exceeded"))

    def test_effective_leverage_cap(self):
        s_ok = state(nav_usd=D("400"), total_open_exposure_usd=D("745"), margin_available_usd=D("400"))
        self.assertEqual(check(s=s_ok)[0], True)  # 800 / 400 = 2.0
        s_bad = state(nav_usd=D("400"), total_open_exposure_usd=D("750"), margin_available_usd=D("400"))
        self.assertEqual(check(s=s_bad), (False, "effective_leverage_cap_exceeded"))

    def test_invalid_margin_rate(self):
        for rate in (D("0"), D("-0.1"), D("1.01"), D("NaN"), 0.05):
            with self.subTest(rate=rate):
                self.assertEqual(check(intent(pair_margin_rate=rate)), (False, "invalid_margin_rate"))
        self.assertEqual(check(intent(pair_margin_rate=D("1")))[0], True)

    def test_margin_rate_takes_more_conservative(self):
        # $55 notional: default 2% -> $1.10; instrument 5% -> $2.75; instrument 1% -> still $1.10.
        self.assertEqual(check(s=state(margin_available_usd=D("1.10")))[0], True)
        self.assertEqual(check(s=state(margin_available_usd=D("1.09"))), (False, "insufficient_margin_available"))
        self.assertEqual(check(intent(pair_margin_rate=D("0.05")), state(margin_available_usd=D("2"))),
                         (False, "insufficient_margin_available"))
        self.assertEqual(check(intent(pair_margin_rate=D("0.01")), state(margin_available_usd=D("1.09"))),
                         (False, "insufficient_margin_available"))

    def test_margin_utilization_cap(self):
        self.assertEqual(check(s=state(margin_used_usd=D("198.90")))[0], True)  # (198.9 + 1.1) / 1000 = 0.20
        self.assertEqual(check(s=state(margin_used_usd=D("198.91"))), (False, "margin_utilization_cap_exceeded"))

    def test_stop_risk_cap_pct_of_nav(self):
        # NAV 400 -> min($25, 1% NAV) = $4; 90 units * $0.055 = $4.95.
        s = state(nav_usd=D("400"), margin_available_usd=D("400"))
        self.assertEqual(check(intent(units=D("90"), entry_price=D("1.10"), stop_loss_price=D("1.045")), s),
                         (False, "stop_loss_risk_cap_exceeded"))
        self.assertEqual(check(intent(units=D("72"), entry_price=D("1.10"), stop_loss_price=D("1.045")), s)[0],
                         True)  # $3.96

    def test_stop_risk_cap_usd_ceiling_with_caller_quote_rate(self):
        # Pinned: quote_to_usd_rate is caller-supplied and not cross-checked; a large value
        # inflates risk and the $25 ceiling (NAV 10000 -> 1% = $100) refuses it.
        s = state(nav_usd=D("10000"), margin_available_usd=D("10000"))
        base = dict(pair="EUR/GBP", entry_price=D("0.85"), stop_loss_price=D("0.84"), base_to_usd_rate=D("1.10"))
        self.assertEqual(check(intent(quote_to_usd_rate=D("1000"), **base), s), (False, "stop_loss_risk_cap_exceeded"))
        self.assertEqual(check(intent(quote_to_usd_rate=D("50"), **base), s)[0], True)  # $25 exactly

    def test_require_stop_loss_flag_cannot_be_relaxed(self):
        self.assertEqual(check(intent(stop_loss_price=None), config=ForexRiskConfig()),
                         (False, "stop_loss_required"))

    def test_custom_config_applies(self):
        c = ForexRiskConfig(max_open_positions=1)
        self.assertEqual(check(s=state(open_positions=1), config=c), (False, "position_limit"))


if __name__ == "__main__":
    unittest.main()
