from __future__ import annotations

from decimal import Decimal
import math
import unittest

from fx_autotrade.validation import (
    bootstrap_portfolio_risk,
    final_holdout_split,
    stationary_bootstrap_indices,
    walk_forward_splits,
    white_reality_check,
)


class FinalHoldoutTests(unittest.TestCase):
    def test_final_twenty_percent_is_rounded_up_and_contiguous(self) -> None:
        split = final_holdout_split(11)

        self.assertEqual(split.development.to_dict(), {"start": 0, "stop": 8})
        self.assertEqual(split.purged.to_dict(), {"start": 8, "stop": 8})
        self.assertEqual(split.holdout.to_dict(), {"start": 8, "stop": 11})
        self.assertEqual(split.requested_fraction, "0.20")

    def test_holdout_rejects_unsafe_or_impossible_configuration(self) -> None:
        with self.assertRaises(ValueError):
            final_holdout_split(2, minimum_development=2)
        with self.assertRaises(ValueError):
            final_holdout_split(10, holdout_fraction=Decimal("0E-1000000"))
        with self.assertRaises(TypeError):
            final_holdout_split(True)  # type: ignore[arg-type]

    def test_holdout_purge_removes_labels_that_can_cross_the_boundary(self) -> None:
        split = final_holdout_split(100, purge_size=5)

        self.assertEqual(split.development.to_dict(), {"start": 0, "stop": 75})
        self.assertEqual(split.purged.to_dict(), {"start": 75, "stop": 80})
        self.assertEqual(split.holdout.to_dict(), {"start": 80, "stop": 100})


class WalkForwardTests(unittest.TestCase):
    def test_rolling_folds_have_explicit_purge_and_embargo(self) -> None:
        folds = walk_forward_splits(
            30,
            train_size=10,
            test_size=4,
            purge_size=2,
            embargo_size=1,
        )

        self.assertEqual(len(folds), 3)
        first = folds[0]
        self.assertEqual(first.train.to_dict(), {"start": 0, "stop": 10})
        self.assertEqual(first.purged.to_dict(), {"start": 10, "stop": 12})
        self.assertEqual(first.test.to_dict(), {"start": 12, "stop": 16})
        self.assertEqual(first.embargoed.to_dict(), {"start": 16, "stop": 17})
        self.assertEqual(folds[1].test.start, 17)
        self.assertEqual(len(folds[1].train), 10)

    def test_anchored_training_expands_without_oos_overlap(self) -> None:
        folds = walk_forward_splits(
            25,
            train_size=8,
            test_size=4,
            purge_size=1,
            embargo_size=2,
            anchored=True,
        )

        self.assertEqual(folds[0].train.start, 0)
        self.assertEqual(folds[1].train.start, 0)
        self.assertGreater(len(folds[1].train), len(folds[0].train))
        self.assertGreaterEqual(
            folds[1].test.start, folds[0].test.stop + len(folds[0].embargoed)
        )

    def test_invalid_overlap_and_incomplete_series_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "cover"):
            walk_forward_splits(
                30, train_size=10, test_size=5, embargo_size=2, step_size=6
            )
        with self.assertRaisesRegex(ValueError, "complete"):
            walk_forward_splits(10, train_size=10, test_size=1)
        with self.assertRaisesRegex(ValueError, "fold count"):
            walk_forward_splits(100_002, train_size=1, test_size=1, step_size=1)


class BootstrapValidationTests(unittest.TestCase):
    def test_stationary_bootstrap_is_seeded_and_bounded(self) -> None:
        first = tuple(
            stationary_bootstrap_indices(
                8, path_count=4, mean_block_length=3, seed=1729
            )
        )
        second = tuple(
            stationary_bootstrap_indices(
                8, path_count=4, mean_block_length=3, seed=1729
            )
        )

        self.assertEqual(first, second)
        self.assertEqual(len(first), 4)
        self.assertTrue(all(len(path) == 8 for path in first))
        self.assertTrue(all(0 <= index < 8 for path in first for index in path))

    def test_reality_check_detects_constant_positive_differential(self) -> None:
        result = white_reality_check(
            [[0.02, -0.01]] * 40,
            bootstrap_samples=199,
            mean_block_length=5,
            seed=7,
        )

        self.assertEqual(result.best_strategy_index, 0)
        self.assertAlmostEqual(result.observed_statistic, math.sqrt(40) * 0.02)
        self.assertEqual(result.p_value, 1 / 200)

    def test_reality_check_is_deterministic_and_keeps_null_conservative(self) -> None:
        matrix = [
            [0.01, -0.01],
            [-0.01, 0.01],
        ] * 10
        first = white_reality_check(
            matrix, bootstrap_samples=99, mean_block_length=2, seed=11
        )
        second = white_reality_check(
            matrix, bootstrap_samples=99, mean_block_length=2, seed=11
        )

        self.assertEqual(first, second)
        self.assertEqual(first.observed_statistic, 0.0)
        self.assertEqual(first.p_value, 1.0)

    def test_bootstrap_inputs_are_strict(self) -> None:
        with self.assertRaises(ValueError):
            tuple(
                stationary_bootstrap_indices(
                    3, path_count=1, mean_block_length=4, seed=0
                )
            )
        with self.assertRaises(ValueError):
            white_reality_check([[0.1], [float("nan")]])
        with self.assertRaises(ValueError):
            white_reality_check([[0.1], [0.2, 0.3]])

        def unbounded_row():
            while True:
                yield 0.0

        with self.assertRaisesRegex(ValueError, "column count"):
            white_reality_check((unbounded_row(), (0.0,)))

    def test_portfolio_bootstrap_preserves_synchronous_cross_section(self) -> None:
        result = bootstrap_portfolio_risk(
            [[0.10, -0.10], [-0.20, 0.20]],
            weights=[0.5, 0.5],
            initial_equity=1_000_000,
            distress_floor=500_000,
            path_count=100,
            horizon=20,
            mean_block_length=2,
            seed=19,
        )

        self.assertEqual(result.final_equity_quantiles["p01"], 1_000_000)
        self.assertEqual(result.final_equity_quantiles["p99"], 1_000_000)
        self.assertEqual(result.worst_max_drawdown, 0.0)
        self.assertEqual(result.distress_probability, 0.0)

    def test_portfolio_bootstrap_stops_at_the_distress_rule(self) -> None:
        first = bootstrap_portfolio_risk(
            [[-0.10], [-0.10]],
            weights=[1],
            initial_equity=100,
            distress_floor=80,
            path_count=10,
            horizon=20,
            mean_block_length=1,
            seed=3,
        )
        second = bootstrap_portfolio_risk(
            [[-0.10], [-0.10]],
            weights=[1],
            initial_equity=100,
            distress_floor=80,
            path_count=10,
            horizon=20,
            mean_block_length=1,
            seed=3,
        )

        self.assertEqual(first, second)
        self.assertEqual(first.distress_probability, 1.0)
        self.assertAlmostEqual(first.worst_final_equity, 72.9)
        self.assertAlmostEqual(first.worst_max_drawdown, 0.271)

    def test_portfolio_validates_every_derived_return_before_sampling(self) -> None:
        with self.assertRaisesRegex(ValueError, "row 0 is not finite"):
            bootstrap_portfolio_risk(
                [[1e308], [0.0]],
                weights=[10.0],
                initial_equity=100,
                distress_floor=0,
                path_count=1,
                horizon=1,
                mean_block_length=1,
                seed=0,
            )

        def unbounded_weights():
            while True:
                yield 1.0

        with self.assertRaisesRegex(ValueError, "weights must match"):
            bootstrap_portfolio_risk(
                [[0.0], [0.0]],
                weights=unbounded_weights(),
                initial_equity=100,
                distress_floor=0,
                path_count=1,
                horizon=1,
                mean_block_length=1,
                seed=0,
            )


if __name__ == "__main__":
    unittest.main()
