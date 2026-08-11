from __future__ import annotations

import json
from decimal import Decimal, localcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fx_autotrade.phase2_pipeline as phase2_pipeline
from fx_autotrade.data import load_quote_bars_csv
from fx_autotrade.datasets import (
    DatasetIntegrityError,
    DatasetStore,
    canonical_json_bytes,
)
from fx_autotrade.phase2_pipeline import (
    ingest_mt5_dataset,
    safe_dataset_identifier,
    timeframe_label,
    verify_phase2_dataset,
)
from fx_autotrade.symbol_specs import SymbolSpecError


ROOT = Path(__file__).resolve().parents[1]
TICKS = ROOT / "tests" / "fixtures" / "mt5_ticks.csv"
SPEC = ROOT / "tests" / "fixtures" / "mt5_symbol_spec.csv"


class Phase2PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.store_root = Path(self.temporary_directory.name) / "datasets"

    def ingest(self, **overrides: object):
        arguments: dict[str, object] = {
            "tick_csv": TICKS,
            "symbol_spec_csv": SPEC,
            "store_root": self.store_root,
            "timeframe_seconds": 60,
        }
        arguments.update(overrides)
        return ingest_mt5_dataset(**arguments)  # type: ignore[arg-type]

    def test_ingests_valid_export_and_verifies_all_bound_artifacts(self) -> None:
        result = self.ingest()
        manifest = result.manifest
        store = DatasetStore(self.store_root)

        self.assertEqual(store.verify(manifest.dataset_id), manifest)
        self.assertEqual(
            manifest.broker,
            safe_dataset_identifier("OANDA Japan Inc.", "broker_company"),
        )
        self.assertEqual(
            manifest.server,
            safe_dataset_identifier("OANDA-Japan MT5 Demo", "server"),
        )
        self.assertEqual(manifest.symbol, "USDJPY")
        self.assertEqual(manifest.timeframe, "M1")
        self.assertEqual(manifest.row_count, 2)
        self.assertEqual(len(result.bars), 2)

        normalized_path = store.artifact_path(manifest.normalized.path)
        self.assertEqual(load_quote_bars_csv(normalized_path), list(result.bars))
        self.assertEqual(
            store.artifact_path(manifest.raw.path).read_bytes(), TICKS.read_bytes()
        )
        self.assertEqual(
            store.artifact_path(manifest.symbol_spec.path).read_bytes(),
            SPEC.read_bytes(),
        )

        report_bytes = store.artifact_path(manifest.quality.path).read_bytes()
        report = json.loads(report_bytes)
        self.assertTrue(report_bytes.endswith(b"\n"))
        self.assertEqual(report, result.quality_report)
        self.assertEqual(report["quality_gate"], "pass")
        self.assertEqual(report["normalized_bar_count"], 2)
        self.assertEqual(report["analysis"]["tick_count"], 6)
        self.assertEqual(
            report["analysis"]["requested_range_coverage"][
                "unexpected_missing_bar_count"
            ],
            0,
        )
        self.assertEqual(
            report["provenance"]["raw_sha256"], manifest.raw.sha256
        )
        self.assertEqual(
            report["provenance"]["normalized_sha256"],
            manifest.normalized.sha256,
        )
        self.assertEqual(
            report["provenance"]["symbol_spec_sha256"],
            manifest.symbol_spec.sha256,
        )
        self.assertEqual(json.loads(manifest.source)["platform"], "MT5")

    def test_repeat_ingestion_is_deterministic_for_paths_and_bytes(self) -> None:
        first = self.ingest()
        second = self.ingest(
            tick_csv=TICKS.read_bytes(),
            symbol_spec_csv=SPEC.read_bytes(),
        )

        self.assertEqual(first, second)
        manifests = list((self.store_root / "manifests").glob("*.json"))
        self.assertEqual(len(manifests), 1)

    def test_semantic_verify_reauthenticates_the_exact_bytes_it_parses(self) -> None:
        result = self.ingest()

        class SwapRawAfterManifestLoadStore(DatasetStore):
            def load_manifest(self, dataset_id):  # type: ignore[no-untyped-def]
                manifest = super().load_manifest(dataset_id)
                raw_path = self.artifact_path(manifest.raw.path)
                original = raw_path.read_bytes()
                replacement = original.replace(b",6\n", b",4\n", 1)
                if replacement == original or len(replacement) != len(original):
                    raise AssertionError("test fixture did not permit a same-size swap")
                raw_path.write_bytes(replacement)
                return manifest

        with self.assertRaisesRegex(
            DatasetIntegrityError, "raw artifact changed after integrity verification"
        ):
            verify_phase2_dataset(
                SwapRawAfterManifestLoadStore(self.store_root), result.manifest
            )

    def test_rejects_mismatched_snapshot_before_creating_store(self) -> None:
        spec = SPEC.read_text(encoding="utf-8").replace(
            "tick_count,integer,6,ok,0", "tick_count,integer,5,ok,0"
        )

        with self.assertRaisesRegex(SymbolSpecError, "do not match"):
            self.ingest(symbol_spec_csv=spec.encode("utf-8"))

        self.assertFalse(self.store_root.exists())

    def test_rejects_same_shape_export_from_a_different_binding(self) -> None:
        spec = SPEC.read_text(encoding="utf-8").replace(
            "export_id,string,mt5-fixture-20240101-0001,ok,0",
            "export_id,string,mt5-fixture-other-symbol,ok,0",
        )

        with self.assertRaisesRegex(SymbolSpecError, "export_id"):
            self.ingest(symbol_spec_csv=spec.encode("utf-8"))

        self.assertFalse(self.store_root.exists())

    def test_abnormal_spread_is_stored_for_review(self) -> None:
        ticks = TICKS.read_text(encoding="utf-8").replace(
            "1.1004,1.1006,6", "1.1004,1.1106,6"
        )

        result = self.ingest(tick_csv=ticks.encode("utf-8"))

        self.assertEqual(result.quality_report["quality_gate"], "review")
        self.assertEqual(
            result.quality_report["quality_gate_reasons"], ["abnormal_spreads"]
        )
        spread = result.quality_report["analysis"]["spread"]
        self.assertEqual(spread["abnormal_tick_count"], 1)

    def test_constant_huge_spread_is_caught_by_absolute_limit(self) -> None:
        lines = TICKS.read_text(encoding="utf-8").splitlines()
        changed = lines[:2]
        for line in lines[2:]:
            fields = line.split(",")
            fields[3] = format(Decimal(fields[2]) + Decimal("1"), "f")
            changed.append(",".join(fields))

        result = self.ingest(tick_csv=("\n".join(changed) + "\n").encode())

        spread = result.quality_report["analysis"]["spread"]
        self.assertEqual(spread["abnormal_tick_count"], 0)
        self.assertEqual(spread["absolute_exceedance_count"], 6)
        self.assertEqual(result.quality_report["quality_gate"], "review")

    def test_unexpected_bar_gap_is_stored_but_fails_quality_gate(self) -> None:
        ticks = TICKS.read_text(encoding="utf-8")
        ticks = ticks.replace(
            "1704067260000,2024-01-01T00:01:00.000Z",
            "1704067320000,2024-01-01T00:02:00.000Z",
        ).replace(
            "1704067319999,2024-01-01T00:01:59.999Z",
            "1704067379999,2024-01-01T00:02:59.999Z",
        )
        spec = SPEC.read_text(encoding="utf-8").replace(
            "requested_to_exclusive_utc,datetime,2024-01-01T00:02:00.000Z",
            "requested_to_exclusive_utc,datetime,2024-01-01T00:03:00.000Z",
        ).replace(
            "last_tick_utc,datetime,2024-01-01T00:01:59.999Z",
            "last_tick_utc,datetime,2024-01-01T00:02:59.999Z",
        )

        result = self.ingest(
            tick_csv=ticks.encode("utf-8"),
            symbol_spec_csv=spec.encode("utf-8"),
        )

        self.assertEqual(result.quality_report["quality_gate"], "fail")
        self.assertEqual(
            result.quality_report["quality_gate_reasons"],
            ["unexpected_bar_gaps"],
        )
        gaps = result.quality_report["analysis"]["gaps"]
        self.assertEqual(gaps["unexpected_missing_bar_count"], 1)
        DatasetStore(self.store_root).verify(result.manifest)

    def test_missing_requested_range_boundary_fails_quality_gate(self) -> None:
        tick_lines = TICKS.read_text(encoding="utf-8").splitlines()
        ticks = "\n".join([*tick_lines[:2], *tick_lines[-2:]]) + "\n"
        spec = SPEC.read_text(encoding="utf-8").replace(
            "tick_count,integer,6,ok,0", "tick_count,integer,2,ok,0"
        ).replace(
            "duplicate_millisecond_count,integer,1,ok,0",
            "duplicate_millisecond_count,integer,0,ok,0",
        ).replace(
            "first_tick_utc,datetime,2024-01-01T00:00:00.000Z",
            "first_tick_utc,datetime,2024-01-01T00:01:00.000Z",
        )

        result = self.ingest(
            tick_csv=ticks.encode("utf-8"),
            symbol_spec_csv=spec.encode("utf-8"),
        )

        self.assertEqual(result.quality_report["quality_gate"], "fail")
        coverage = result.quality_report["analysis"]["requested_range_coverage"]
        self.assertEqual(coverage["leading_missing_bar_count"], 1)
        self.assertEqual(coverage["unexpected_missing_bar_count"], 1)

    def test_mad_multiplier_changes_quality_artifact_and_dataset_id(self) -> None:
        first = self.ingest()
        second = self.ingest(abnormal_spread_mad_multiplier=Decimal("3"))

        self.assertNotEqual(first.manifest.dataset_id, second.manifest.dataset_id)
        self.assertNotEqual(first.manifest.quality, second.manifest.quality)
        self.assertEqual(first.manifest.raw, second.manifest.raw)
        self.assertEqual(first.manifest.normalized, second.manifest.normalized)

    def test_source_validation_and_empty_inputs_happen_safely(self) -> None:
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            self.ingest(tick_csv=b"")
        with self.assertRaisesRegex(TypeError, "bytes or path-like"):
            self.ingest(tick_csv=object())
        self.assertFalse(self.store_root.exists())

    def test_resource_limits_reject_before_artifact_storage(self) -> None:
        cases: tuple[dict[str, object], ...] = (
            {"max_tick_input_bytes": 10},
            {"max_tick_count": 5},
            {"abnormal_spread_mad_multiplier": Decimal("1001")},
            {"max_spread_points": Decimal("1000001")},
            {"timeframe_seconds": 700_000},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises((TypeError, ValueError)):
                    self.ingest(**overrides)
        self.assertFalse(self.store_root.exists())

    def test_decimal_settings_reject_extreme_exponents_without_expansion(self) -> None:
        for overrides in (
            {"abnormal_spread_mad_multiplier": Decimal("0E-100000000")},
            {"max_spread_points": Decimal("0E-100000000")},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaisesRegex(ValueError, "unsafe decimal"):
                    self.ingest(**overrides)
        self.assertFalse(self.store_root.exists())

        with self.assertRaises(DatasetIntegrityError):
            phase2_pipeline._quality_decimal(  # type: ignore[attr-defined]
                {"setting": "1E-999999999"},
                "setting",
                maximum=Decimal("1000"),
            )

    def test_absolute_spread_report_ignores_ambient_decimal_context(self) -> None:
        lines = TICKS.read_text(encoding="utf-8").splitlines()
        aligned_quotes = (
            ("1.1001", "1.1004"),
            ("1.1004", "1.1007"),
            ("1.0998", "1.1001"),
            ("1.1001", "1.1004"),
            ("1.1004", "1.1007"),
            ("1.1007", "1.1010"),
        )
        for index, (bid, ask) in enumerate(aligned_quotes, start=2):
            fields = lines[index].split(",")
            fields[2:4] = [bid, ask]
            lines[index] = ",".join(fields)
        ticks = ("\n".join(lines) + "\n").encode("utf-8")
        spec = SPEC.read_text(encoding="utf-8").replace(
            "tick_size,double,0.0001000000000000,ok,0",
            "tick_size,double,0.0003000000000000,ok,0",
        ).encode("utf-8")

        with localcontext() as context:
            context.prec = 6
            first = self.ingest(
                tick_csv=ticks,
                symbol_spec_csv=spec,
                max_spread_points=Decimal("1"),
            )
        with localcontext() as context:
            context.prec = 17
            second = self.ingest(
                tick_csv=ticks,
                symbol_spec_csv=spec,
                max_spread_points=Decimal("1"),
            )

        self.assertEqual(first.manifest, second.manifest)
        self.assertEqual(first.quality_report, second.quality_report)

    def test_tick_prices_must_match_the_bound_symbol_grid(self) -> None:
        ticks = TICKS.read_text(encoding="utf-8").replace(
            "1.1000,1.1002,6", "1.10005,1.1002,6", 1
        )

        with self.assertRaisesRegex(SymbolSpecError, "tick_size"):
            self.ingest(tick_csv=ticks.encode("utf-8"))

        self.assertFalse(self.store_root.exists())

    def test_semantic_verify_uses_hard_limits_not_ingest_defaults(self) -> None:
        result = self.ingest()

        with patch.multiple(
            phase2_pipeline,
            DEFAULT_MAX_TICK_INPUT_BYTES=1,
            DEFAULT_MAX_TICK_COUNT=1,
            DEFAULT_MAX_RANGE_DAYS=0,
            DEFAULT_MAX_QUALITY_BARS=1,
        ):
            verified = verify_phase2_dataset(self.store_root, result.manifest)

        self.assertEqual(verified.manifest, result.manifest)

    def test_source_label_is_unambiguous_canonical_json(self) -> None:
        result = self.ingest(source_label="label; exporter=fake")

        source = json.loads(result.manifest.source)
        self.assertEqual(source["label"], "label; exporter=fake")
        self.assertEqual(source["exporter_version"], "1.0.0")

    def test_semantic_verify_rejects_control_characters_hidden_in_source_json(self) -> None:
        result = self.ingest()
        manifest = result.manifest
        store = DatasetStore(self.store_root)
        source = json.loads(manifest.source)
        source["label"] = "forged\nlabel"
        forged = store.ingest(
            raw=store.artifact_path(manifest.raw.path),
            normalized=store.artifact_path(manifest.normalized.path),
            quality=store.artifact_path(manifest.quality.path),
            symbol_spec=store.artifact_path(manifest.symbol_spec.path),
            broker=manifest.broker,
            server=manifest.server,
            symbol=manifest.symbol,
            timeframe=manifest.timeframe,
            source=canonical_json_bytes(source).decode("utf-8"),
            acquired_at=manifest.acquired_at,
            row_count=manifest.row_count,
            start_time=manifest.start_time,
            end_time=manifest.end_time,
        )

        with self.assertRaisesRegex(DatasetIntegrityError, "source provenance"):
            verify_phase2_dataset(store, forged)


class Phase2IdentifierTests(unittest.TestCase):
    def test_known_and_custom_timeframe_labels(self) -> None:
        self.assertEqual(timeframe_label(60), "M1")
        self.assertEqual(timeframe_label(14_400), "H4")
        self.assertEqual(timeframe_label(90), "S90")
        with self.assertRaises(ValueError):
            timeframe_label(0)
        with self.assertRaises(TypeError):
            timeframe_label(True)

    def test_identifier_normalization_is_safe_and_bounded(self) -> None:
        normalized = safe_dataset_identifier(" OANDA Japan Inc. ", "broker")
        self.assertTrue(normalized.startswith("OANDA_Japan_Inc-"))
        first = safe_dataset_identifier("日本" * 100, "broker")
        second = safe_dataset_identifier("日本" * 100, "broker")
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("id-"))
        self.assertLessEqual(len(first), 128)
        self.assertNotEqual(
            safe_dataset_identifier("A/B", "broker"),
            safe_dataset_identifier("A?B", "broker"),
        )
        with self.assertRaises(ValueError):
            safe_dataset_identifier("   ", "broker")


if __name__ == "__main__":
    unittest.main()
