from __future__ import annotations

from decimal import Decimal
import math
import unittest

from fx_autotrade.statistics import (
    cscv_pbo,
    deflated_sharpe_ratio,
    expected_maximum_sharpe,
    normal_cdf,
    normal_inverse_cdf,
    probabilistic_sharpe_ratio,
    sample_sharpe_statistics,
)


class NormalDistributionTests(unittest.TestCase):
    def test_known_cdf_and_inverse_values(self) -> None:
        self.assertEqual(normal_cdf(0), 0.5)
        self.assertAlmostEqual(normal_cdf(1.959963984540054), 0.975, places=14)
        self.assertAlmostEqual(
            normal_inverse_cdf(Decimal("0.975")),
            1.9599639845400536,
            places=14,
        )

    def test_normal_functions_reject_invalid_inputs(self) -> None:
        for value in (
            float("nan"),
            float("inf"),
            Decimal("-Infinity"),
            10**10_000,
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normal_cdf(value)
        for probability in (0, 1, -0.1, 1.1, float("nan")):
            with self.subTest(probability=probability), self.assertRaises(ValueError):
                normal_inverse_cdf(probability)
        with self.assertRaises(TypeError):
            normal_cdf(True)


class SharpeProbabilityTests(unittest.TestCase):
    def test_sample_statistics_are_nonannualized_and_self_consistent(self) -> None:
        result = sample_sharpe_statistics((-0.02, -0.01, 0.01, 0.02))

        self.assertEqual(result.observations, 4)
        self.assertEqual(result.mean_return, 0.0)
        self.assertEqual(result.sharpe, 0.0)
        self.assertEqual(result.skewness, 0.0)
        self.assertAlmostEqual(result.pearson_kurtosis, 1.36)
        self.assertEqual(
            probabilistic_sharpe_ratio(
                result.sharpe,
                0,
                result.observations,
                result.skewness,
                result.pearson_kurtosis,
            ),
            0.5,
        )

    def test_sample_statistics_reject_short_constant_or_nonfinite_series(self) -> None:
        for values in ((1, 2, 3), (1, 1, 1, 1), (1, 2, 3, float("nan"))):
            with self.subTest(values=values), self.assertRaises(ValueError):
                sample_sharpe_statistics(values)

    def test_psr_matches_known_normal_moment_value(self) -> None:
        result = probabilistic_sharpe_ratio(
            Decimal("0.2"),
            0,
            25,
            skewness=0,
            pearson_kurtosis=3,
        )
        self.assertAlmostEqual(result, 0.8340122664586315, places=15)
        self.assertEqual(probabilistic_sharpe_ratio(0, 0, 2), 0.5)

    def test_expected_maximum_and_dsr_match_known_values(self) -> None:
        expected = expected_maximum_sharpe(10, Decimal("0.04"))
        self.assertAlmostEqual(expected, 0.31491966026915, places=15)

        dsr = deflated_sharpe_ratio(
            Decimal("0.5"),
            trial_count=10,
            trial_sharpe_variance=Decimal("0.04"),
            observations=100,
            skewness=0,
            pearson_kurtosis=3,
        )
        self.assertAlmostEqual(dsr, 0.9587364228302591, places=15)

    def test_expected_maximum_degenerate_cases_are_explicit(self) -> None:
        self.assertEqual(expected_maximum_sharpe(1, 9, 0.25), 0.25)
        self.assertEqual(expected_maximum_sharpe(100, 0, -0.5), -0.5)
        self.assertEqual(
            deflated_sharpe_ratio(
                0.2,
                trial_count=1,
                trial_sharpe_variance=9,
                observations=25,
            ),
            probabilistic_sharpe_ratio(0.2, 0, 25),
        )

    def test_sharpe_probability_validation(self) -> None:
        invalid_psr = (
            {"observed_sharpe": float("nan")},
            {"observations": 1},
            {"skewness": 2, "pearson_kurtosis": 3},
            {"pearson_kurtosis": 0.5},
        )
        defaults: dict[str, object] = {
            "observed_sharpe": 0.2,
            "benchmark_sharpe": 0,
            "observations": 25,
        }
        for override in invalid_psr:
            with self.subTest(override=override), self.assertRaises(ValueError):
                probabilistic_sharpe_ratio(**(defaults | override))  # type: ignore[arg-type]

        for arguments in ((0, -1), (0, float("inf"))):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                expected_maximum_sharpe(*arguments)
        with self.assertRaises(TypeError):
            expected_maximum_sharpe(True, 0)
        with self.assertRaisesRegex(ValueError, "floating-point resolution"):
            expected_maximum_sharpe(10**10_000, 1)


class CSCVPBOTests(unittest.TestCase):
    def test_stable_strategy_order_has_zero_pbo(self) -> None:
        pair = ((2.0, 1.0, 0.0), (0.0, -1.0, -2.0))
        matrix = pair * 4

        first = cscv_pbo(matrix, 4)
        second = cscv_pbo(matrix, 4)

        self.assertEqual(first, second)
        self.assertEqual(first.combination_count, math.comb(4, 2))
        self.assertEqual(first.pbo, 0.0)
        self.assertEqual(first.selected_strategy_indices, (0,) * 6)
        self.assertEqual(first.oos_ranks, (3.0,) * 6)
        for logit in first.logits:
            self.assertAlmostEqual(logit, math.log(3), places=15)

    def test_reversing_is_winner_has_unit_pbo(self) -> None:
        matrix = (
            (3.0, -1.0),
            (1.0, -3.0),
            (-1.0, 3.0),
            (-3.0, 1.0),
        )
        result = cscv_pbo(matrix, 2)

        self.assertEqual(result.pbo, 1.0)
        self.assertEqual(result.selected_strategy_indices, (0, 1))
        self.assertEqual(result.oos_ranks, (1.0, 1.0))
        for logit in result.logits:
            self.assertAlmostEqual(logit, -math.log(2), places=15)

    def test_symmetric_ties_use_midrank_and_lambda_zero_is_overfit(self) -> None:
        matrix = (
            (1.0, 1.0),
            (-1.0, -1.0),
            (2.0, 2.0),
            (-2.0, -2.0),
        )
        result = cscv_pbo(matrix, 2)

        self.assertEqual(result.selected_strategy_indices, (0, 0))
        self.assertEqual(result.oos_ranks, (1.5, 1.5))
        self.assertEqual(result.logits, (0.0, 0.0))
        self.assertEqual(result.pbo, 1.0)

    def test_matrix_and_partition_validation(self) -> None:
        valid = ((1.0, 2.0), (-1.0, -2.0), (2.0, 1.0), (-2.0, -1.0))
        cases = (
            ((), 2),
            (((1.0,), (2.0,)), 2),
            (((1.0, 2.0), (3.0,)), 2),
            (((1.0, 2.0), (float("nan"), 3.0)), 2),
            (valid, 3),
            (valid, 6),
        )
        for matrix, partitions in cases:
            with self.subTest(matrix=matrix, partitions=partitions):
                with self.assertRaises((TypeError, ValueError)):
                    cscv_pbo(matrix, partitions)
        with self.assertRaises(TypeError):
            cscv_pbo(valid, True)

    def test_invalid_partition_or_unbounded_row_fails_before_unbounded_work(self) -> None:
        def must_not_be_consumed():
            raise AssertionError("invalid partitions must be checked first")
            yield ()

        with self.assertRaisesRegex(ValueError, "even"):
            cscv_pbo(must_not_be_consumed(), 3)
        with self.assertRaisesRegex(ValueError, "partition count"):
            cscv_pbo(must_not_be_consumed(), 1 << 1_000_000)

        def unbounded_row():
            while True:
                yield 1.0

        with self.assertRaisesRegex(ValueError, "strategy count"):
            cscv_pbo((unbounded_row(),), 2)

    def test_zero_variance_in_any_split_is_rejected(self) -> None:
        matrix = (
            (1.0, 1.0),
            (1.0, -1.0),
            (2.0, 2.0),
            (2.0, -2.0),
        )
        with self.assertRaisesRegex(ValueError, "zero sample variance"):
            cscv_pbo(matrix, 2)


if __name__ == "__main__":
    unittest.main()
