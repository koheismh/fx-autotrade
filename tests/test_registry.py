from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fx_autotrade.registry import (
    RegistryConflictError,
    RegistryIntegrityError,
    RegistryValidationError,
    TrialRegistry,
    canonical_json_bytes,
)


DATASET_A = "a" * 64
DATASET_B = "b" * 64


class TrialRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name) / "registry"
        self.registry = TrialRegistry(self.root)
        self.created_at = datetime(2026, 8, 5, 1, 2, 3, tzinfo=timezone.utc)
        self.recorded_at = self.created_at + timedelta(days=1)

    def register(self, **overrides: object):
        values: dict[str, object] = {
            "hypothesis": "Breakout retains positive expectancy after spread stress.",
            "strategy": "breakout-v1",
            "dataset_ids": [DATASET_A, DATASET_B],
            "parameters": {
                "lookback": 20,
                "risk_fraction": 0.005,
                "filters": ["session", {"minimum_atr": 0.25}],
            },
            "evaluation_protocol": {
                "walk_forward": {"train_months": 36, "test_months": 6},
                "holdout_fraction": 0.2,
            },
            "created_at": self.created_at,
        }
        values.update(overrides)
        return self.registry.register_trial(**values)  # type: ignore[arg-type]

    def test_register_load_and_verify_canonical_content_hash(self) -> None:
        trial = self.register()
        expected_id = hashlib.sha256(
            canonical_json_bytes(trial.to_dict(include_trial_id=False))
        ).hexdigest()
        path = self.root / "trials" / f"{trial.trial_id}.json"

        self.assertEqual(trial.trial_id, expected_id)
        self.assertEqual(
            path.read_bytes(), canonical_json_bytes(trial.to_dict()) + b"\n"
        )
        self.assertEqual(self.registry.load(trial.trial_id), trial)
        snapshot = self.registry.verify_all()
        self.assertEqual(snapshot.trials, (trial,))
        self.assertEqual(snapshot.results, ())

    def test_trial_id_is_deterministic_and_repeat_is_noop(self) -> None:
        first = self.register()
        path = self.root / "trials" / f"{first.trial_id}.json"
        first_mtime = path.stat().st_mtime_ns

        second_registry = TrialRegistry(self.root)
        second = second_registry.register_trial(
            hypothesis=first.hypothesis,
            strategy=first.strategy,
            dataset_ids=list(first.dataset_ids),
            parameters={
                "risk_fraction": 0.005,
                "filters": ["session", {"minimum_atr": 0.25}],
                "lookback": 20,
            },
            evaluation_protocol={
                "holdout_fraction": 0.2,
                "walk_forward": {"test_months": 6, "train_months": 36},
            },
            created_at=self.created_at,
        )

        self.assertEqual(second, first)
        self.assertEqual(path.stat().st_mtime_ns, first_mtime)

    def test_registry_reads_are_bounded_and_do_not_use_path_read_bytes(self) -> None:
        trial = self.register()

        with patch.object(Path, "read_bytes", side_effect=AssertionError):
            self.assertEqual(self.registry.load_trial(trial.trial_id), trial)
            self.assertEqual(self.register(), trial)

        path = self.root / "trials" / f"{trial.trial_id}.json"
        path.write_bytes(b"x" * (4 * 1024 * 1024 + 2))
        with self.assertRaisesRegex(RegistryIntegrityError, "invalid size"):
            self.registry.load_trial(trial.trial_id)

    def test_inputs_and_returned_json_are_deeply_detached(self) -> None:
        parameters = {"nested": [{"threshold": 1.5}]}
        protocol = {"splits": [1, 2, 3]}
        trial = self.register(parameters=parameters, evaluation_protocol=protocol)

        parameters["nested"][0]["threshold"] = 99  # type: ignore[index]
        protocol["splits"].append(4)  # type: ignore[union-attr]
        exported = trial.to_dict()
        exported["parameters"]["nested"][0]["threshold"] = -1

        self.assertEqual(trial.parameters["nested"][0]["threshold"], 1.5)
        self.assertEqual(trial.evaluation_protocol["splits"], (1, 2, 3))
        with self.assertRaises(TypeError):
            trial.parameters["new"] = 1  # type: ignore[index]
        self.assertEqual(self.registry.load_trial(trial.trial_id), trial)

    def test_trial_validation_rejects_bad_fields_and_non_json_values(self) -> None:
        cycle: list[object] = []
        cycle.append(cycle)
        cases = (
            ("hypothesis", ""),
            ("hypothesis", " leading"),
            ("strategy", "bad\nstrategy"),
            ("dataset_ids", []),
            ("dataset_ids", [DATASET_A, DATASET_A]),
            ("dataset_ids", ["A" * 64]),
            ("parameters", {1: "not a string key"}),
            ("parameters", {"nan": float("nan")}),
            ("parameters", {"inf": float("inf")}),
            ("parameters", {"huge_integer": 1 << 4096}),
            ("parameters", {"set": {1, 2}}),
            ("parameters", {"cycle": cycle}),
            ("evaluation_protocol", "not an object"),
            ("created_at", datetime(2026, 8, 5)),
            (
                "created_at",
                datetime(2026, 8, 5, tzinfo=timezone(timedelta(hours=9))),
            ),
        )
        for field_name, value in cases:
            with self.subTest(field_name=field_name, value=repr(value)):
                with self.assertRaises(RegistryValidationError):
                    self.register(**{field_name: value})

    def test_existing_conflicting_trial_is_never_overwritten(self) -> None:
        trial = self.register()
        path = self.root / "trials" / f"{trial.trial_id}.json"
        path.write_bytes(b"{}\n")

        with self.assertRaises(RegistryConflictError):
            self.register()
        self.assertEqual(path.read_bytes(), b"{}\n")

    def test_completed_result_is_canonical_bound_and_deeply_fixed(self) -> None:
        trial = self.register()
        result_input = {"metrics": {"profit_factor": 1.2}, "accepted": True}
        result = self.registry.record_result(
            trial.trial_id,
            status="completed",
            result=result_input,
            recorded_at=self.recorded_at,
        )
        result_input["metrics"]["profit_factor"] = 999  # type: ignore[index]
        path = self.root / "results" / f"{trial.trial_id}.json"

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.result["metrics"]["profit_factor"], 1.2)
        self.assertEqual(
            result.result_id,
            hashlib.sha256(
                canonical_json_bytes(result.to_dict(include_result_id=False))
            ).hexdigest(),
        )
        self.assertEqual(
            path.read_bytes(), canonical_json_bytes(result.to_dict()) + b"\n"
        )
        self.assertEqual(self.registry.load_result(trial.trial_id), result)
        self.assertEqual(self.registry.verify_all().results, (result,))

    def test_failed_result_is_preserved_and_is_terminal(self) -> None:
        trial = self.register()
        failed = self.registry.record_result(
            trial.trial_id,
            status="failed",
            result={"error_type": "DataQualityError", "message": "gap gate failed"},
            recorded_at=self.recorded_at,
        )

        self.assertEqual(failed.status, "failed")
        self.assertEqual(
            self.registry.load_result(trial.trial_id).result["error_type"],
            "DataQualityError",
        )
        with self.assertRaises(RegistryConflictError):
            self.registry.record_result(
                trial.trial_id,
                status="completed",
                result={"attempt": 2},
                recorded_at=self.recorded_at + timedelta(seconds=1),
            )

    def test_result_can_be_recorded_only_once_even_if_identical(self) -> None:
        trial = self.register()
        values = {
            "status": "completed",
            "result": {"score": 1},
            "recorded_at": self.recorded_at,
        }
        first_registry = TrialRegistry(self.root)
        second_registry = TrialRegistry(self.root)
        first_registry.record_result(trial.trial_id, **values)  # type: ignore[arg-type]

        with self.assertRaises(RegistryConflictError):
            second_registry.record_result(trial.trial_id, **values)  # type: ignore[arg-type]

    def test_result_requires_registered_trial_valid_status_and_time(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.registry.record_result(
                "f" * 64,
                status="failed",
                result={"message": "missing"},
                recorded_at=self.recorded_at,
            )

        trial = self.register()
        with self.assertRaises(RegistryValidationError):
            self.registry.record_result(
                trial.trial_id,
                status="pending",
                result={},
                recorded_at=self.recorded_at,
            )
        with self.assertRaises(RegistryValidationError):
            self.registry.record_result(
                trial.trial_id,
                status="failed",
                result={"value": float("nan")},
                recorded_at=self.recorded_at,
            )
        with self.assertRaises(RegistryValidationError):
            self.registry.record_result(
                trial.trial_id,
                status="failed",
                result={},
                recorded_at=self.created_at - timedelta(microseconds=1),
            )

    def test_load_detects_noncanonical_and_content_hash_corruption(self) -> None:
        first = self.register(strategy="first")
        first_path = self.root / "trials" / f"{first.trial_id}.json"
        decoded = json.loads(first_path.read_bytes())
        first_path.write_text(json.dumps(decoded, indent=2), encoding="utf-8")
        with self.assertRaisesRegex(RegistryIntegrityError, "canonical"):
            self.registry.load_trial(first.trial_id)

        second = self.register(strategy="second")
        second_path = self.root / "trials" / f"{second.trial_id}.json"
        tampered = json.loads(second_path.read_bytes())
        tampered["hypothesis"] = "Tampered but canonically serialized."
        second_path.write_bytes(canonical_json_bytes(tampered) + b"\n")
        with self.assertRaisesRegex(RegistryIntegrityError, "trial_id"):
            self.registry.load_trial(second.trial_id)

    def test_result_content_hash_and_path_binding_are_verified(self) -> None:
        trial = self.register()
        result = self.registry.record_result(
            trial.trial_id,
            status="completed",
            result={"score": 1},
            recorded_at=self.recorded_at,
        )
        path = self.root / "results" / f"{trial.trial_id}.json"
        tampered = json.loads(path.read_bytes())
        tampered["result"] = {"score": 2}
        path.write_bytes(canonical_json_bytes(tampered) + b"\n")
        with self.assertRaisesRegex(RegistryIntegrityError, "result_id"):
            self.registry.load_result(trial.trial_id)

        # Recompute the result self-hash but bind it to another trial.  The path
        # binding must still reject it.
        tampered["trial_id"] = "c" * 64
        tampered.pop("result_id")
        tampered["result_id"] = hashlib.sha256(
            canonical_json_bytes(tampered)
        ).hexdigest()
        path.write_bytes(canonical_json_bytes(tampered) + b"\n")
        with self.assertRaisesRegex(RegistryIntegrityError, "path"):
            self.registry.load_result(trial.trial_id)
        self.assertNotEqual(result.trial_id, tampered["trial_id"])

    def test_verify_all_detects_orphan_and_unexpected_paths(self) -> None:
        trial = self.register()
        self.registry.record_result(
            trial.trial_id,
            status="failed",
            result={"message": "failed"},
            recorded_at=self.recorded_at,
        )
        (self.root / "trials" / f"{trial.trial_id}.json").unlink()

        with self.assertRaisesRegex(RegistryIntegrityError, "orphan"):
            self.registry.verify_all()

        orphan_root = Path(self.temporary_directory.name) / "unexpected"
        orphan_registry = TrialRegistry(orphan_root)
        (orphan_root / "trials" / "notes.txt").write_text("unexpected", encoding="utf-8")
        with self.assertRaisesRegex(RegistryIntegrityError, "filename"):
            orphan_registry.verify_all()

    def test_duplicate_json_keys_and_wrong_path_hash_are_rejected(self) -> None:
        trial = self.register()
        path = self.root / "trials" / f"{trial.trial_id}.json"
        path.write_bytes(b'{"trial_id":"x","trial_id":"y"}\n')
        with self.assertRaisesRegex(RegistryIntegrityError, "strict"):
            self.registry.load_trial(trial.trial_id)

        second = self.register(strategy="path-hash")
        wrong_id = "d" * 64
        wrong_path = self.root / "trials" / f"{wrong_id}.json"
        wrong_path.write_bytes(
            (self.root / "trials" / f"{second.trial_id}.json").read_bytes()
        )
        with self.assertRaisesRegex(RegistryIntegrityError, "path"):
            self.registry.load_trial(wrong_id)

    def test_deep_stored_json_is_normalized_to_an_integrity_error(self) -> None:
        trial = self.register()
        path = self.root / "trials" / f"{trial.trial_id}.json"
        path.write_bytes(
            (
                b'{"created_at":"2026-08-05T01:02:03Z",'
                + b'"dataset_ids":["'
                + DATASET_A.encode("ascii")
                + b'"],"evaluation_protocol":{},"hypothesis":"h","parameters":{"x":'
                + (b"[" * 80)
                + b"0"
                + (b"]" * 80)
                + b'},"schema_version":"1","strategy":"s","trial_id":"'
                + trial.trial_id.encode("ascii")
                + b'"}\n'
            )
        )

        with self.assertRaisesRegex(RegistryIntegrityError, "maximum JSON depth"):
            self.registry.load_trial(trial.trial_id)


if __name__ == "__main__":
    unittest.main()
