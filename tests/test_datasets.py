from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fx_autotrade.datasets import (
    DATASET_SCHEMA_VERSION,
    DatasetConflictError,
    DatasetIntegrityError,
    DatasetStore,
    DatasetValidationError,
    canonical_json_bytes,
)


RAW_BYTES = b'{"instrument":"USD_JPY","candles":[]}\r\n'
NORMALIZED_BYTES = b"timestamp,bid_open\n2024-01-01T00:00:00Z,150.0\n"
QUALITY_BYTES = b'{"errors":[],"row_count":2,"schema_version":"1"}\n'
SYMBOL_SPEC_BYTES = b"symbol,digits,point\nUSD_JPY,3,0.001\n"


class DatasetStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name) / "datasets"
        self.store = DatasetStore(self.root)
        self.start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        self.end = datetime(2024, 1, 1, 1, tzinfo=timezone.utc)
        self.acquired = datetime(2024, 1, 2, tzinfo=timezone.utc)

    def ingest(self, **overrides: object):
        values: dict[str, object] = {
            "raw": RAW_BYTES,
            "normalized": NORMALIZED_BYTES,
            "quality": QUALITY_BYTES,
            "symbol_spec": SYMBOL_SPEC_BYTES,
            "broker": "OANDA",
            "server": "practice-v20",
            "symbol": "USD_JPY",
            "timeframe": "M1",
            "source": "https://api-fxpractice.oanda.com/v3/instruments/USD_JPY/candles",
            "acquired_at": self.acquired,
            "row_count": 2,
            "start_time": self.start,
            "end_time": self.end,
        }
        values.update(overrides)
        return self.store.ingest(**values)  # type: ignore[arg-type]

    def test_ingest_preserves_exact_bytes_and_hash_paths(self) -> None:
        manifest = self.ingest()
        raw_digest = hashlib.sha256(RAW_BYTES).hexdigest()
        normalized_digest = hashlib.sha256(NORMALIZED_BYTES).hexdigest()
        quality_digest = hashlib.sha256(QUALITY_BYTES).hexdigest()
        symbol_spec_digest = hashlib.sha256(SYMBOL_SPEC_BYTES).hexdigest()

        self.assertEqual(manifest.raw.sha256, raw_digest)
        self.assertEqual(manifest.raw.path, f"raw/{raw_digest}/payload.bin")
        self.assertEqual(manifest.normalized.sha256, normalized_digest)
        self.assertEqual(
            manifest.normalized.path,
            f"normalized/{normalized_digest}/quotes.csv",
        )
        self.assertEqual(manifest.quality.sha256, quality_digest)
        self.assertEqual(manifest.quality.path, f"quality/{quality_digest}/report.json")
        self.assertEqual(manifest.symbol_spec.sha256, symbol_spec_digest)
        self.assertEqual(
            manifest.symbol_spec.path, f"specs/{symbol_spec_digest}/snapshot.csv"
        )
        self.assertEqual(self.store.artifact_path(manifest.raw.path).read_bytes(), RAW_BYTES)
        self.assertEqual(
            self.store.artifact_path(manifest.normalized.path).read_bytes(),
            NORMALIZED_BYTES,
        )
        self.assertEqual(
            self.store.artifact_path(manifest.quality.path).read_bytes(), QUALITY_BYTES
        )
        self.assertEqual(
            self.store.artifact_path(manifest.symbol_spec.path).read_bytes(),
            SYMBOL_SPEC_BYTES,
        )
        self.assertEqual(manifest.schema_version, DATASET_SCHEMA_VERSION)
        self.assertEqual(self.store.verify(manifest.dataset_id), manifest)

    def test_path_inputs_are_streamed_exactly(self) -> None:
        source = Path(self.temporary_directory.name) / "source.dat"
        normalized = Path(self.temporary_directory.name) / "normalized.csv"
        quality = Path(self.temporary_directory.name) / "quality.json"
        symbol_spec = Path(self.temporary_directory.name) / "symbol-spec.csv"
        source.write_bytes(b"\x00\xff\r\nsource")
        normalized.write_bytes(b"a,b\r\n1,2\r\n")
        quality.write_bytes(b'{"ok":true}\r\n')
        symbol_spec.write_bytes(b"symbol,digits\r\nUSD_JPY,3\r\n")

        manifest = self.ingest(
            raw=source,
            normalized=normalized,
            quality=quality,
            symbol_spec=symbol_spec,
        )

        self.assertEqual(
            self.store.artifact_path(manifest.raw.path).read_bytes(), source.read_bytes()
        )
        self.assertEqual(
            self.store.artifact_path(manifest.normalized.path).read_bytes(),
            normalized.read_bytes(),
        )
        self.assertEqual(
            self.store.artifact_path(manifest.quality.path).read_bytes(),
            quality.read_bytes(),
        )
        self.assertEqual(
            self.store.artifact_path(manifest.symbol_spec.path).read_bytes(),
            symbol_spec.read_bytes(),
        )

    def test_repeat_ingestion_is_deterministic_and_does_not_rewrite(self) -> None:
        first = self.ingest()
        raw_path = self.store.artifact_path(first.raw.path)
        manifest_path = self.root / "manifests" / f"{first.dataset_id}.json"
        raw_mtime = raw_path.stat().st_mtime_ns
        manifest_mtime = manifest_path.stat().st_mtime_ns

        second = self.ingest()

        self.assertEqual(second, first)
        self.assertEqual(raw_path.stat().st_mtime_ns, raw_mtime)
        self.assertEqual(manifest_path.stat().st_mtime_ns, manifest_mtime)

    def test_manifest_is_canonical_json_with_required_provenance(self) -> None:
        manifest = self.ingest()
        manifest_path = self.root / "manifests" / f"{manifest.dataset_id}.json"
        stored = manifest_path.read_bytes()
        decoded = json.loads(stored)

        self.assertEqual(stored, canonical_json_bytes(decoded) + b"\n")
        self.assertEqual(decoded["dataset_id"], manifest.dataset_id)
        self.assertEqual(decoded["broker"], "OANDA")
        self.assertEqual(decoded["server"], "practice-v20")
        self.assertEqual(decoded["symbol"], "USD_JPY")
        self.assertEqual(decoded["timeframe"], "M1")
        self.assertEqual(decoded["acquired_at"], "2024-01-02T00:00:00Z")
        self.assertEqual(decoded["start_time"], "2024-01-01T00:00:00Z")
        self.assertEqual(decoded["end_time"], "2024-01-01T01:00:00Z")
        self.assertEqual(decoded["row_count"], 2)
        self.assertEqual(decoded["quality"], manifest.quality.to_dict())
        self.assertEqual(decoded["symbol_spec"], manifest.symbol_spec.to_dict())
        self.assertIn("tool_version", decoded)
        self.assertEqual(decoded["schema_version"], DATASET_SCHEMA_VERSION)

    def test_metadata_change_produces_new_manifest_but_reuses_artifacts(self) -> None:
        first = self.ingest()
        second = self.ingest(source="manual-export:ticket-42")

        self.assertNotEqual(first.dataset_id, second.dataset_id)
        self.assertEqual(first.raw, second.raw)
        self.assertEqual(first.normalized, second.normalized)
        self.assertEqual(first.quality, second.quality)
        self.assertEqual(first.symbol_spec, second.symbol_spec)

    def test_quality_and_symbol_spec_are_bound_into_dataset_id(self) -> None:
        first = self.ingest()
        changed_quality = self.ingest(
            quality=b'{"errors":[],"row_count":2,"schema_version":"2"}\n'
        )
        changed_spec = self.ingest(
            symbol_spec=b"symbol,digits,point\nUSD_JPY,5,0.00001\n"
        )

        self.assertNotEqual(first.dataset_id, changed_quality.dataset_id)
        self.assertNotEqual(first.dataset_id, changed_spec.dataset_id)
        self.assertNotEqual(first.quality, changed_quality.quality)
        self.assertEqual(first.symbol_spec, changed_quality.symbol_spec)
        self.assertEqual(first.quality, changed_spec.quality)
        self.assertNotEqual(first.symbol_spec, changed_spec.symbol_spec)

    def test_conflicting_content_at_hash_path_is_rejected(self) -> None:
        manifest = self.ingest()
        self.store.artifact_path(manifest.raw.path).write_bytes(b"corrupt")

        with self.assertRaisesRegex(DatasetConflictError, "conflicting content"):
            self.ingest()

    def test_conflicting_manifest_is_rejected_without_overwrite(self) -> None:
        manifest = self.ingest()
        path = self.root / "manifests" / f"{manifest.dataset_id}.json"
        path.write_bytes(b"{}\n")

        with self.assertRaisesRegex(DatasetConflictError, "conflicting content"):
            self.ingest()
        self.assertEqual(path.read_bytes(), b"{}\n")

    def test_verify_detects_corrupt_bound_artifacts(self) -> None:
        for field_name in ("normalized", "quality", "symbol_spec"):
            with self.subTest(field_name=field_name):
                nested_root = Path(self.temporary_directory.name) / field_name
                nested_store = DatasetStore(nested_root)
                original_store = self.store
                self.store = nested_store
                try:
                    manifest = self.ingest()
                    artifact = getattr(manifest, field_name)
                    self.store.artifact_path(artifact.path).write_bytes(b"corrupt")
                    with self.assertRaisesRegex(DatasetIntegrityError, field_name):
                        self.store.verify(manifest)
                finally:
                    self.store = original_store

    def test_verify_rejects_a_forged_manifest_object(self) -> None:
        manifest = self.ingest()
        forged = replace(manifest, source="forged-source")

        with self.assertRaisesRegex(DatasetIntegrityError, "canonical manifest"):
            self.store.verify(forged)

    def test_load_rejects_noncanonical_or_tampered_manifest(self) -> None:
        manifest = self.ingest()
        path = self.root / "manifests" / f"{manifest.dataset_id}.json"
        decoded = json.loads(path.read_bytes())
        path.write_text(json.dumps(decoded, indent=2), encoding="utf-8")

        with self.assertRaisesRegex(DatasetIntegrityError, "canonically"):
                self.store.load_manifest(manifest.dataset_id)

    def test_manifest_read_is_bounded_before_json_parsing(self) -> None:
        manifest = self.ingest()
        path = self.store.artifact_path(f"manifests/{manifest.dataset_id}.json")
        path.write_bytes(b" " * (256 * 1024 + 1))

        with self.assertRaisesRegex(DatasetIntegrityError, "safety limit"):
            self.store.load_manifest(manifest.dataset_id)

    def test_load_rejects_manifest_that_declares_an_empty_artifact(self) -> None:
        manifest = self.ingest()
        path = self.root / "manifests" / f"{manifest.dataset_id}.json"
        decoded = json.loads(path.read_bytes())
        decoded["quality"]["size_bytes"] = 0
        path.write_bytes(canonical_json_bytes(decoded) + b"\n")

        with self.assertRaisesRegex(DatasetIntegrityError, "size_bytes"):
            self.store.load_manifest(manifest.dataset_id)

    def test_path_traversal_and_absolute_paths_are_rejected(self) -> None:
        for path in (
            "../outside",
            "raw/../../outside",
            "/absolute/path",
            r"raw\..\outside",
            "unknown/value",
        ):
            with self.subTest(path=path):
                with self.assertRaises(DatasetValidationError):
                    self.store.artifact_path(path)

        with self.assertRaises(DatasetValidationError):
            self.store.load_manifest("../outside")

    def test_symlinked_store_component_is_rejected_even_when_target_is_inside(self) -> None:
        target = self.root / "real-raw"
        target.mkdir(parents=True)
        link = self.root / "raw"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlinks are unavailable: {exc}")

        with self.assertRaisesRegex(DatasetValidationError, "symbolic-link"):
            self.store.artifact_path("raw/digest/payload.bin")

    def test_naive_and_non_utc_timestamps_are_rejected_before_writes(self) -> None:
        invalid = (
            datetime(2024, 1, 1),
            datetime(2024, 1, 1, tzinfo=timezone(timedelta(hours=9))),
        )
        for field_name in ("acquired_at", "start_time", "end_time"):
            for value in invalid:
                with self.subTest(field_name=field_name, value=value):
                    with self.assertRaises(DatasetValidationError):
                        self.ingest(**{field_name: value})
        self.assertFalse((self.root / "raw").exists())

    def test_invalid_metadata_is_rejected_before_writes(self) -> None:
        cases = (
            {"broker": "../OANDA"},
            {"server": "practice/v20"},
            {"symbol": ""},
            {"timeframe": "M 1"},
            {"source": "  source"},
            {"source": "source\nother"},
            {"row_count": 0},
            {"row_count": True},
            {"start_time": self.end, "end_time": self.start},
            {"acquired_at": self.start - timedelta(seconds=1)},
            {"tool_version": "version with spaces"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(DatasetValidationError):
                    self.ingest(**overrides)
        self.assertFalse((self.root / "raw").exists())

    def test_invalid_artifact_source_is_rejected(self) -> None:
        with self.assertRaises(DatasetValidationError):
            self.ingest(raw=Path(self.temporary_directory.name) / "missing")

    def test_empty_required_artifacts_are_rejected(self) -> None:
        for field_name in ("raw", "normalized", "quality", "symbol_spec"):
            with self.subTest(field_name=field_name):
                with self.assertRaisesRegex(DatasetValidationError, "must not be empty"):
                    self.ingest(**{field_name: b""})


if __name__ == "__main__":
    unittest.main()
