from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from fx_autotrade.cli import main
from fx_autotrade.registry import TrialRegistry


DATASET_A = "a" * 64
DATASET_B = "b" * 64


def _protocol(**overrides: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "schema_version": "1",
        "scope": "development-oos",
        "partitions": 4,
        "bootstrap_samples": 10_000,
        "mean_block_length": 2,
        "seed": 1729,
        "initial_equity": "1000000",
        "distress_floor": "500000",
        "portfolio_weighting": "equal",
    }
    settings.update(overrides)
    return {"phase3_evaluation": settings}


class EvaluateRegistryCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)

    def _registry(
        self,
        *,
        protocols: tuple[dict[str, object], dict[str, object]] | None = None,
        datasets: tuple[str, str] = (DATASET_A, DATASET_A),
    ) -> tuple[Path, tuple[str, str]]:
        root = self.root / f"registry-{len(list(self.root.iterdir()))}"
        registry = TrialRegistry(root)
        protocol_values = protocols or (_protocol(), _protocol())
        created_at = datetime(2026, 8, 10, tzinfo=timezone.utc)
        for index in range(2):
            registry.register_trial(
                hypothesis="Registered candidates are evaluated together.",
                strategy=f"candidate-{index}",
                dataset_ids=[datasets[index]],
                parameters={"lookback": 10 + index},
                evaluation_protocol=protocol_values[index],
                created_at=created_at,
            )
        ids = tuple(trial.trial_id for trial in registry.verify_all().trials)
        return root, ids  # type: ignore[return-value]

    def _returns(self, candidate_ids: tuple[str, ...], name: str = "returns.csv") -> Path:
        rows = (
            ("0.04", "0.01"),
            ("-0.01", "-0.02"),
            ("0.03", "0.02"),
            ("-0.02", "-0.01"),
            ("0.05", "0"),
            ("-0.01", "0.03"),
            ("0.02", "-0.02"),
            ("-0.03", "0.01"),
        )
        lines = ["timestamp," + ",".join(candidate_ids)]
        for index, row in enumerate(rows):
            lines.append(f"2026-01-01T00:0{index}:00Z," + ",".join(row))
        path = self.root / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def _run(self, *arguments: str) -> tuple[int, str, str]:
        output = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            status = main(["research", "evaluate-registry", *arguments])
        return status, output.getvalue(), errors.getvalue()

    def test_evaluates_every_registered_trial_deterministically(self) -> None:
        registry, ids = self._registry()
        returns = self._returns(ids)
        first_path = self.root / "first.json"
        second_path = self.root / "second.json"

        first_status, first_stdout, first_errors = self._run(
            "--registry", str(registry), "--returns", str(returns), "--output", str(first_path)
        )
        second_status, second_stdout, second_errors = self._run(
            "--registry", str(registry), "--returns", str(returns), "--output", str(second_path)
        )

        self.assertEqual(first_status, 0, first_errors)
        self.assertEqual(second_status, 0, second_errors)
        self.assertEqual(first_stdout, second_stdout)
        self.assertEqual(first_path.read_bytes(), first_stdout.encode("utf-8"))
        self.assertEqual(second_path.read_bytes(), first_path.read_bytes())

        report = json.loads(first_stdout)
        self.assertFalse(report["performs_acceptance_decision"])
        self.assertFalse(report["opens_or_reads_final_holdout"])
        self.assertEqual(report["declared_scope"], "development-oos")
        self.assertEqual(
            report["return_matrix"]["candidate_trial_ids_in_column_order"], list(ids)
        )
        self.assertEqual(
            report["return_matrix"]["sha256"],
            hashlib.sha256(returns.read_bytes()).hexdigest(),
        )
        self.assertEqual(report["registry"]["all_trial_ids"], list(ids))
        self.assertTrue(report["registry"]["all_registry_trials_included"])
        self.assertEqual(report["registry"]["common_dataset_ids"], [DATASET_A])
        self.assertEqual(
            report["diagnostics"]["portfolio_bootstrap_risk"]["path_count"],
            10_000,
        )
        json.dumps(report, allow_nan=False, sort_keys=True)

    def test_rejects_missing_or_unknown_trial_columns_and_preserves_output(self) -> None:
        registry, ids = self._registry()
        missing = self._returns((ids[0], "b" * 64), "missing.csv")
        status, _, errors = self._run("--registry", str(registry), "--returns", str(missing))
        self.assertEqual(status, 1)
        self.assertIn("match all registry trial IDs", errors)

        output = self.root / "occupied.json"
        output.write_bytes(b"original evidence\n")
        valid = self._returns(ids, "valid.csv")
        status, _, errors = self._run(
            "--registry", str(registry), "--returns", str(valid), "--output", str(output)
        )
        self.assertEqual(status, 1)
        self.assertIn("already occupied", errors)
        self.assertEqual(output.read_bytes(), b"original evidence\n")

    def test_rejects_mixed_dataset_or_evaluation_protocol(self) -> None:
        dataset_registry, dataset_ids = self._registry(datasets=(DATASET_A, DATASET_B))
        dataset_returns = self._returns(dataset_ids, "dataset-mismatch.csv")
        status, _, errors = self._run(
            "--registry", str(dataset_registry), "--returns", str(dataset_returns)
        )
        self.assertEqual(status, 1)
        self.assertIn("identical dataset_ids", errors)

        protocol_registry, protocol_ids = self._registry(
            protocols=(_protocol(), _protocol(seed=1730))
        )
        protocol_returns = self._returns(protocol_ids, "protocol-mismatch.csv")
        status, _, errors = self._run(
            "--registry", str(protocol_registry), "--returns", str(protocol_returns)
        )
        self.assertEqual(status, 1)
        self.assertIn("identical evaluation_protocol", errors)

    def test_rejects_invalid_or_holdout_protocol_settings(self) -> None:
        missing_key = _protocol()
        del missing_key["phase3_evaluation"]["seed"]  # type: ignore[index]
        cases = (
            ("final-holdout", _protocol(scope="final-holdout"), "scope"),
            ("too-few-paths", _protocol(bootstrap_samples=9_999), "bootstrap_samples"),
            ("unknown-key", _protocol(extra="forbidden"), "keys do not match"),
            ("missing-key", missing_key, "keys do not match"),
        )
        for name, protocol, expected in cases:
            with self.subTest(name=name):
                registry, ids = self._registry(protocols=(protocol, protocol))
                returns = self._returns(ids, f"{name}.csv")
                status, _, errors = self._run(
                    "--registry", str(registry), "--returns", str(returns)
                )
                self.assertEqual(status, 1)
                self.assertIn(expected, errors)


if __name__ == "__main__":
    unittest.main()
