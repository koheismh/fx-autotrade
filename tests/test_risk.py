import math
import unittest
from decimal import Decimal, ROUND_DOWN, ROUND_UP, localcontext

from fx_autotrade.risk import (
    drawdown_fraction,
    floor_units,
    required_margin,
    size_for_risk,
)


class FloorUnitsTests(unittest.TestCase):
    def test_floors_to_step_without_ever_rounding_up(self) -> None:
        self.assertEqual(floor_units(2_999.999, 1_000, 1_000), 2_000)
        self.assertEqual(floor_units(3_000, 1_000, 1_000), 3_000)

    def test_accepts_decimal_raw_units_without_binary_float_rounding(self) -> None:
        self.assertEqual(
            floor_units(Decimal("2999.999999999999999999"), 1_000, 1_000),
            2_000,
        )

    def test_decimal_context_cannot_round_size_up_at_step_boundary(self) -> None:
        raw = Decimal("999.99999999999999999999999999")
        self.assertEqual(floor_units(raw, 1_000, 1_000), 0)

    def test_returns_zero_when_floored_size_is_below_minimum(self) -> None:
        self.assertEqual(floor_units(1_999, 1_500, 1_000), 0)
        self.assertEqual(floor_units(999, 1_000, 1_000), 0)

    def test_validates_inputs(self) -> None:
        invalid_calls = (
            lambda: floor_units(-1, 1_000, 1_000),
            lambda: floor_units(math.nan, 1_000, 1_000),
            lambda: floor_units(math.inf, 1_000, 1_000),
            lambda: floor_units(1_000, -1, 1_000),
            lambda: floor_units(1_000, 1_000.5, 1_000),
            lambda: floor_units(1_000, 1_000, 0),
            lambda: floor_units(1_000, 1_000, 0.5),
        )
        for call in invalid_calls:
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()
        with self.assertRaises(TypeError):
            floor_units("1000", 1_000, 1_000)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            floor_units(True, 1_000, 1_000)


class PositionSizeTests(unittest.TestCase):
    def test_sizes_from_stop_loss_and_floors_result(self) -> None:
        self.assertEqual(
            size_for_risk(
                risk_budget=100,
                stop_distance=0.009,
                quote_to_account=1,
                min_units=1_000,
                unit_step=1_000,
            ),
            11_000,
        )

    def test_includes_round_trip_slippage_and_commission(self) -> None:
        # Loss per unit = (0.008 + 2*0.001)*1 + 2*0.001 = 0.012.
        # 120 / 0.012 = 10,000 units exactly.
        self.assertEqual(
            size_for_risk(120, 0.008, 1, 0.001, 0.001),
            10_000,
        )

    def test_decimal_sizing_is_exact_and_returns_integer_units(self) -> None:
        result = size_for_risk(
            Decimal("120"),
            Decimal("0.008"),
            Decimal("1"),
            Decimal("0.001"),
            Decimal("0.001"),
        )
        self.assertEqual(result, 10_000)
        self.assertIsInstance(result, int)

    def test_complete_risk_ratio_is_floored_without_context_rounding(self) -> None:
        result = size_for_risk(
            risk_budget=Decimal("999.99999999999999999999999999"),
            stop_distance=Decimal("1"),
            quote_to_account=Decimal("1"),
            min_units=1,
            unit_step=1,
        )
        self.assertEqual(result, 999)

    def test_costs_can_push_result_below_minimum_without_rounding_up(self) -> None:
        self.assertEqual(
            size_for_risk(9, 0.008, 1, 0.001, 0, 1_000, 1_000),
            0,
        )

    def test_zero_budget_returns_zero_but_still_validates_constraints(self) -> None:
        self.assertEqual(size_for_risk(0, 0.01, 1), 0)
        with self.assertRaises(ValueError):
            size_for_risk(0, 0.01, 1, unit_step=0)

    def test_rejects_invalid_market_and_cost_inputs(self) -> None:
        invalid_calls = (
            lambda: size_for_risk(-1, 0.01, 1),
            lambda: size_for_risk(100, 0, 1),
            lambda: size_for_risk(100, 0.01, 0),
            lambda: size_for_risk(100, 0.01, 1, -0.001),
            lambda: size_for_risk(100, 0.01, 1, 0, -0.001),
            lambda: size_for_risk(math.inf, 0.01, 1),
        )
        for call in invalid_calls:
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()


class MarginAndDrawdownTests(unittest.TestCase):
    def test_required_margin_converts_notional_and_accepts_signed_units(self) -> None:
        expected = Decimal("360.000000")
        result = required_margin(-10_000, 1.2, 0.75, 0.04)
        self.assertEqual(result, expected)
        self.assertIsInstance(result, Decimal)
        self.assertEqual(required_margin(0, 1.2, 0.75, 0.04), Decimal(0))

    def test_required_margin_preserves_decimal_arithmetic(self) -> None:
        result = required_margin(
            Decimal("10000"),
            Decimal("1.23456"),
            Decimal("0.91"),
            Decimal("0.04"),
        )
        self.assertEqual(result, Decimal("449.3798400"))

    def test_required_margin_validates_price_conversion_and_rate(self) -> None:
        for call in (
            lambda: required_margin(1_000, 0, 1, 0.04),
            lambda: required_margin(1_000, 1, 0, 0.04),
            lambda: required_margin(1_000, 1, 1, -0.01),
            lambda: required_margin(math.inf, 1, 1, 0.04),
        ):
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()

    def test_drawdown_is_fraction_and_never_negative(self) -> None:
        self.assertEqual(drawdown_fraction(80, 100), Decimal("0.2"))
        self.assertEqual(drawdown_fraction(110, 100), Decimal(0))
        self.assertEqual(drawdown_fraction(100, 100), Decimal(0))
        self.assertEqual(drawdown_fraction(-10, 100), Decimal("1.1"))
        self.assertIsInstance(drawdown_fraction(80.0, 100.0), Decimal)

    def test_drawdown_requires_a_positive_peak(self) -> None:
        with self.assertRaises(ValueError):
            drawdown_fraction(0, 0)
        with self.assertRaises(ValueError):
            drawdown_fraction(100, math.nan)

    def test_results_do_not_depend_on_ambient_decimal_context(self) -> None:
        arguments = (
            Decimal("123456789"),
            Decimal("1.234567890123456789"),
            Decimal("0.9876543210987654321"),
            Decimal("0.0375"),
        )
        with localcontext() as ambient:
            ambient.prec = 6
            ambient.rounding = ROUND_DOWN
            low_precision_margin = required_margin(*arguments)
            low_precision_drawdown = drawdown_fraction(
                Decimal("99.999999999999999999"), Decimal("123.4567890123456789")
            )

        with localcontext() as ambient:
            ambient.prec = 18
            ambient.rounding = ROUND_UP
            high_precision_margin = required_margin(*arguments)
            high_precision_drawdown = drawdown_fraction(
                Decimal("99.999999999999999999"), Decimal("123.4567890123456789")
            )

        self.assertEqual(low_precision_margin, high_precision_margin)
        self.assertEqual(low_precision_drawdown, high_precision_drawdown)


if __name__ == "__main__":
    unittest.main()
