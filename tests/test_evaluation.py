from __future__ import annotations

import json
import math
import unittest

from fx_autotrade.evaluation import evaluate_return_matrix
from fx_autotrade.statistics import deflated_sharpe_ratio, sample_sharpe_statistics


_RETURNS = (
    (0.04, 0.01, -0.02),
    (-0.01, -0.02, 0.03),
    (0.03, 0.02, -0.01),
    (-0.02, -0.01, 0.02),
    (0.05, 0.00, -0.03),
    (-0.01, 0.03, 0.01),
    (0.02, -0.02, 0.04),
    (-0.03, 0.01, -0.02),
)


def _evaluate():
    return evaluate_return_matrix(
        ("trend", "carry", "reversion"),
        _RETURNS,
        4,
        (0.5, 0.3, 0.2),
        1_000_000,
        500_000,
        bootstrap_samples=99,
        mean_block_length=2,
        seed=1729,
    )


class IntegratedEvaluationTests(unittest.TestCase):
    def test_known_composite_case_matches_lower_level_formulas(self) -> None:
        result = _evaluate()
        direct_statistics = tuple(
            sample_sharpe_statistics(row[column] for row in _RETURNS)
            for column in range(3)
        )
        sharpes = tuple(statistics.sharpe for statistics in direct_statistics)
        expected_mean = math.fsum(sharpes) / len(sharpes)
        expected_population_variance = (
            math.fsum((sharpe - expected_mean) ** 2 for sharpe in sharpes)
            / len(sharpes)
        )

        self.assertEqual(
            tuple(item.sample_sharpe_statistics for item in result.candidates),
            direct_statistics,
        )
        self.assertEqual(result.trial_sharpe_mean, expected_mean)
        self.assertEqual(result.trial_sharpe_variance, expected_population_variance)
        self.assertEqual(
            result.trial_sharpe_variance_denominator,
            "N (population variance)",
        )
        for item, statistics in zip(result.candidates, direct_statistics):
            self.assertEqual(
                item.deflated_sharpe_ratio,
                deflated_sharpe_ratio(
                    statistics.sharpe,
                    trial_count=3,
                    trial_sharpe_variance=expected_population_variance,
                    observations=statistics.observations,
                    skewness=statistics.skewness,
                    pearson_kurtosis=statistics.pearson_kurtosis,
                    trial_sharpe_mean=0.0,
                ),
            )

        self.assertEqual(result.cscv_pbo.observation_count, len(_RETURNS))
        self.assertEqual(result.cscv_pbo.strategy_count, 3)
        self.assertEqual(result.white_reality_check.bootstrap_samples, 99)
        self.assertEqual(result.white_reality_check.mean_differentials[0], 0.00875)
        self.assertEqual(result.portfolio_bootstrap_risk.path_count, 99)
        self.assertEqual(result.portfolio_bootstrap_risk.horizon, len(_RETURNS))
        self.assertEqual(result.portfolio_weights, (0.5, 0.3, 0.2))
        self.assertEqual(result.dsr_null_trial_sharpe_mean, 0.0)

    def test_fixed_inputs_and_seed_are_exactly_deterministic(self) -> None:
        first = _evaluate()
        second = _evaluate()

        self.assertEqual(first, second)
        self.assertEqual(first.to_dict(), second.to_dict())

    def test_to_dict_is_strict_json_safe_and_self_describing(self) -> None:
        payload = _evaluate().to_dict()
        encoded = json.dumps(payload, allow_nan=False, sort_keys=True)

        self.assertEqual(json.loads(encoded), payload)
        self.assertEqual(
            payload["sharpe_ensemble"]["variance_denominator"],
            "N (population variance)",
        )
        self.assertFalse(payload["scope"]["performs_acceptance_decision"])
        self.assertFalse(payload["scope"]["opens_or_reads_final_holdout"])
        self.assertEqual(
            payload["white_reality_check"]["benchmark"],
            "zero return differential",
        )
        self.assertEqual(payload["schema_version"], "1")
        self.assertEqual(
            payload["sharpe_ensemble"]["dsr_null_trial_sharpe_mean"], 0.0
        )
        self.assertEqual(
            payload["portfolio_bootstrap_risk"]["weights"], [0.5, 0.3, 0.2]
        )
        self.assertEqual(
            len(payload["cscv_pbo"]["selected_strategy_names"]),
            payload["cscv_pbo"]["combination_count"],
        )

    def test_candidate_names_are_strict_and_column_aligned(self) -> None:
        invalid_names = (
            ("trend", "carry"),
            ("trend", "carry", "reversion", "extra"),
            ("trend", "trend", "reversion"),
            ("trend", "", "reversion"),
            (" trend", "carry", "reversion"),
            ("trend", "bad\nname", "reversion"),
            ("trend", 7, "reversion"),
        )
        for names in invalid_names:
            with self.subTest(names=names), self.assertRaises((TypeError, ValueError)):
                evaluate_return_matrix(
                    names,
                    _RETURNS,
                    4,
                    (0.5, 0.3, 0.2),
                    100,
                    50,
                    bootstrap_samples=3,
                    mean_block_length=2,
                    seed=0,
                )

    def test_lower_level_matrix_weight_and_workload_rejections_are_retained(self) -> None:
        cases = (
            {
                "synchronous_returns": ((0.1, 0.2), (0.2,)),
                "candidate_names": ("a", "b"),
                "weights": (0.5, 0.5),
            },
            {
                "synchronous_returns": ((0.1, float("nan")),) * 4,
                "candidate_names": ("a", "b"),
                "weights": (0.5, 0.5),
            },
            {
                "synchronous_returns": _RETURNS,
                "candidate_names": ("trend", "carry", "reversion"),
                "weights": (0.5, 0.5),
            },
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises((TypeError, ValueError)):
                evaluate_return_matrix(
                    case["candidate_names"],
                    case["synchronous_returns"],
                    4,
                    case["weights"],
                    100,
                    50,
                    bootstrap_samples=3,
                    mean_block_length=2,
                    seed=0,
                )

        with self.assertRaisesRegex(ValueError, "workload"):
            evaluate_return_matrix(
                ("trend", "carry", "reversion"),
                _RETURNS,
                4,
                (0.5, 0.3, 0.2),
                100,
                50,
                bootstrap_samples=100_001,
                mean_block_length=2,
                seed=0,
            )


if __name__ == "__main__":
    unittest.main()
