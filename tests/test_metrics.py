import json
import math
import unittest
from dataclasses import dataclass
from statistics import stdev

from fx_autotrade.metrics import compute_metrics


@dataclass(frozen=True)
class EquityPoint:
    equity: float


@dataclass(frozen=True)
class TradePoint:
    pnl: float


class MetricsTests(unittest.TestCase):
    def test_computes_metrics_from_plain_numbers(self) -> None:
        equities = [100.0, 110.0, 99.0, 108.0]
        result = compute_metrics(100, equities, [10.0, -4.0, 2.0, 0.0], 252)

        returns = [0.10, -0.10, 9.0 / 99.0]
        expected_sharpe = (sum(returns) / len(returns)) / stdev(returns) * math.sqrt(252)
        self.assertAlmostEqual(result["total_return"], 0.08)
        self.assertAlmostEqual(result["max_drawdown"], 0.10)
        self.assertAlmostEqual(result["annualized_sharpe"], expected_sharpe)
        self.assertAlmostEqual(result["profit_factor"], 3.0)
        self.assertEqual(result["win_rate"], 0.5)
        self.assertEqual(result["trade_count"], 4)
        self.assertEqual(result["net_profit"], 8.0)

    def test_anchors_equity_stream_that_omits_initial_observation(self) -> None:
        result = compute_metrics(100, [110, 121], [], 4)
        # Returns are 10% and 10%; sample deviation is zero.
        self.assertEqual(result["annualized_sharpe"], 0.0)
        self.assertAlmostEqual(result["total_return"], 0.21)

    def test_accepts_mappings_and_protocol_shaped_objects(self) -> None:
        result = compute_metrics(
            100,
            [EquityPoint(105), {"equity": 100}],
            [TradePoint(5), {"net_pnl": -2, "pnl": 999}],
            12,
        )
        self.assertAlmostEqual(result["max_drawdown"], 5 / 105)
        self.assertAlmostEqual(result["profit_factor"], 2.5)
        self.assertEqual(result["net_profit"], 3.0)

    def test_empty_inputs_return_finite_neutral_metrics(self) -> None:
        result = compute_metrics(100, [], [], 252)
        self.assertEqual(
            result,
            {
                "total_return": 0.0,
                "max_drawdown": 0.0,
                "annualized_sharpe": 0.0,
                "profit_factor": 0.0,
                "win_rate": 0.0,
                "trade_count": 0,
                "net_profit": 0.0,
            },
        )

    def test_profit_factor_without_losses_is_none_not_infinity(self) -> None:
        result = compute_metrics(100, [101, 102], [1, 2], 252)
        self.assertIsNone(result["profit_factor"])
        encoded = json.dumps(result, allow_nan=False)
        self.assertNotIn("Infinity", encoded)
        self.assertNotIn("NaN", encoded)

    def test_only_losses_have_zero_profit_factor_and_zero_wins(self) -> None:
        result = compute_metrics(100, [90], [-4, -6, 0], 252)
        self.assertEqual(result["profit_factor"], 0.0)
        self.assertEqual(result["win_rate"], 0.0)
        self.assertEqual(result["net_profit"], -10.0)

    def test_constant_returns_and_short_series_have_zero_sharpe(self) -> None:
        self.assertEqual(
            compute_metrics(100, [100, 100, 100], [], 252)["annualized_sharpe"],
            0.0,
        )
        self.assertEqual(
            compute_metrics(100, [110], [], 252)["annualized_sharpe"],
            0.0,
        )

    def test_zero_equity_does_not_create_nonfinite_metrics(self) -> None:
        result = compute_metrics(100, [0, 0], [-100], 252)
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["total_return"], -1.0)
        self.assertEqual(result["max_drawdown"], 1.0)

    def test_rejects_nonfinite_or_invalid_inputs(self) -> None:
        invalid_calls = (
            lambda: compute_metrics(0, [], [], 252),
            lambda: compute_metrics(100, [], [], 0),
            lambda: compute_metrics(100, [math.nan], [], 252),
            lambda: compute_metrics(100, [], [math.inf], 252),
            lambda: compute_metrics(100, [{"wrong": 1}], [], 252),
            lambda: compute_metrics(100, [], [{"wrong": 1}], 252),
        )
        for call in invalid_calls:
            with self.subTest(call=call), self.assertRaises(
                (TypeError, ValueError, KeyError)
            ):
                call()


if __name__ == "__main__":
    unittest.main()
