"""Content-addressed, immutable storage for market-data datasets.

The store deliberately separates source bytes, normalized bytes, and the
manifest that connects them.  Artifacts are committed with a hard link from a
fully-written temporary file, so a reader observes either no artifact or the
complete artifact.  Existing paths are never overwritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from os import PathLike
from pathlib import Path
from typing import Any, BinaryIO, Mapping

from fx_autotrade import __version__


DATASET_SCHEMA_VERSION = "1"
_CHUNK_SIZE = 1024 * 1024
_MAX_MANIFEST_BYTES = 256 * 1024
_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")

BinarySource = bytes | bytearray | memoryview | str | PathLike[str]


class DatasetError(Exception):
    """Base exception for dataset-store failures."""


class DatasetValidationError(DatasetError, ValueError):
    """Raised when dataset metadata or a requested path is invalid."""


class DatasetConflictError(DatasetError):
    """Raised when an immutable destination already has different content."""


class DatasetIntegrityError(DatasetError):
    """Raised when stored content no longer matches its manifest or path."""


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    """A content-addressed artifact referenced from a dataset manifest."""

    sha256: str
    path: str
    size_bytes: int

    def to_dict(self) -> dict[str, str | int]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True, slots=True)
class DatasetManifest:
    """Provenance and integrity metadata for one immutable dataset version."""

    dataset_id: str
    broker: str
    server: str
    symbol: str
    timeframe: str
    source: str
    acquired_at: datetime
    raw: ArtifactRef
    normalized: ArtifactRef
    quality: ArtifactRef
    symbol_spec: ArtifactRef
    row_count: int
    start_time: datetime
    end_time: datetime
    tool_version: str = __version__
    schema_version: str = DATASET_SCHEMA_VERSION

    def to_dict(self, *, include_dataset_id: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "acquired_at": _format_utc(self.acquired_at, "acquired_at"),
            "broker": self.broker,
            "end_time": _format_utc(self.end_time, "end_time"),
            "normalized": self.normalized.to_dict(),
            "quality": self.quality.to_dict(),
            "raw": self.raw.to_dict(),
            "row_count": self.row_count,
            "schema_version": self.schema_version,
            "server": self.server,
            "source": self.source,
            "start_time": _format_utc(self.start_time, "start_time"),
            "symbol": self.symbol,
            "symbol_spec": self.symbol_spec.to_dict(),
            "timeframe": self.timeframe,
            "tool_version": self.tool_version,
        }
        if include_dataset_id:
            payload["dataset_id"] = self.dataset_id
        return payload


def canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    """Serialize *value* as stable UTF-8 JSON without insignificant spaces."""

    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


class DatasetStore:
    """Immutable content-addressed dataset repository rooted at *root*.

    The public :meth:`ingest` method is the normal integration point for data
    adapters and the CLI.  :meth:`load_manifest`, :meth:`artifact_path`, and
    :meth:`verify` provide read-side integration without exposing store layout
    implementation details.
    """

    def __init__(self, root: str | PathLike[str]) -> None:
        if not isinstance(root, (str, PathLike)):
            raise TypeError("root must be a path-like value")
        candidate = Path(root).expanduser()
        candidate.mkdir(parents=True, exist_ok=True)
        if not candidate.is_dir():
            raise DatasetValidationError("dataset store root must be a directory")
        self.root = candidate.resolve()

    def ingest(
        self,
        *,
        raw: BinarySource,
        normalized: BinarySource,
        quality: BinarySource,
        symbol_spec: BinarySource,
        broker: str,
        server: str,
        symbol: str,
        timeframe: str,
        source: str,
        acquired_at: datetime,
        row_count: int,
        start_time: datetime,
        end_time: datetime,
        tool_version: str = __version__,
    ) -> DatasetManifest:
        """Store artifacts and return their deterministic immutable manifest.

        Each of the four artifact arguments can be a bytes-like object or a
        path.  File inputs are streamed into a staging file, which ensures the
        digest describes exactly the bytes that are ultimately committed even
        if the source file changes during ingestion.
        """

        metadata = _validate_metadata(
            broker=broker,
            server=server,
            symbol=symbol,
            timeframe=timeframe,
            source=source,
            acquired_at=acquired_at,
            row_count=row_count,
            start_time=start_time,
            end_time=end_time,
            tool_version=tool_version,
        )

        raw_ref = self._store_artifact(
            raw, category="raw", name="payload.bin", require_nonempty=True
        )
        normalized_ref = self._store_artifact(
            normalized,
            category="normalized",
            name="quotes.csv",
            require_nonempty=True,
        )
        quality_ref = self._store_artifact(
            quality,
            category="quality",
            name="report.json",
            require_nonempty=True,
        )
        symbol_spec_ref = self._store_artifact(
            symbol_spec,
            category="specs",
            name="snapshot.csv",
            require_nonempty=True,
        )

        provisional = DatasetManifest(
            dataset_id="",
            raw=raw_ref,
            normalized=normalized_ref,
            quality=quality_ref,
            symbol_spec=symbol_spec_ref,
            schema_version=DATASET_SCHEMA_VERSION,
            **metadata,
        )
        dataset_id = hashlib.sha256(
            canonical_json_bytes(provisional.to_dict(include_dataset_id=False))
        ).hexdigest()
        manifest = DatasetManifest(
            dataset_id=dataset_id,
            raw=raw_ref,
            normalized=normalized_ref,
            quality=quality_ref,
            symbol_spec=symbol_spec_ref,
            schema_version=DATASET_SCHEMA_VERSION,
            **metadata,
        )

        manifest_bytes = canonical_json_bytes(manifest.to_dict()) + b"\n"
        self._store_bytes_at(
            manifest_bytes,
            f"manifests/{dataset_id}.json",
            expected_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        )
        return manifest

    def load_manifest(self, dataset_id: str) -> DatasetManifest:
        """Load and authenticate one canonical manifest by dataset ID."""

        _require_sha256(dataset_id, "dataset_id")
        manifest_path = self.artifact_path(f"manifests/{dataset_id}.json")
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise FileNotFoundError(f"dataset manifest not found: {dataset_id}")
        with manifest_path.open("rb") as handle:
            raw_bytes = handle.read(_MAX_MANIFEST_BYTES + 1)
        if len(raw_bytes) > _MAX_MANIFEST_BYTES:
            raise DatasetIntegrityError("dataset manifest exceeds the safety limit")
        try:
            decoded = json.loads(raw_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DatasetIntegrityError("dataset manifest is not valid UTF-8 JSON") from exc
        if not isinstance(decoded, dict):
            raise DatasetIntegrityError("dataset manifest must be a JSON object")

        try:
            manifest = _manifest_from_mapping(decoded)
        except (DatasetValidationError, KeyError, TypeError) as exc:
            raise DatasetIntegrityError(f"invalid dataset manifest: {exc}") from exc
        if manifest.dataset_id != dataset_id:
            raise DatasetIntegrityError("manifest dataset_id does not match its path")

        expected_id = hashlib.sha256(
            canonical_json_bytes(manifest.to_dict(include_dataset_id=False))
        ).hexdigest()
        if expected_id != manifest.dataset_id:
            raise DatasetIntegrityError("manifest dataset_id does not match its content")
        expected_bytes = canonical_json_bytes(manifest.to_dict()) + b"\n"
        if raw_bytes != expected_bytes:
            raise DatasetIntegrityError("dataset manifest is not canonically serialized")
        return manifest

    def artifact_path(self, relative_path: str) -> Path:
        """Resolve a manifest path safely beneath the repository root."""

        if not isinstance(relative_path, str):
            raise TypeError("relative_path must be a string")
        if "\\" in relative_path:
            raise DatasetValidationError("artifact path must use forward slashes")
        parts = relative_path.split("/")
        if (
            not relative_path
            or relative_path.startswith("/")
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise DatasetValidationError("artifact path must be a safe relative path")
        if parts[0] not in {
            "raw",
            "normalized",
            "quality",
            "specs",
            "manifests",
            ".staging",
        }:
            raise DatasetValidationError("artifact path has an unknown store category")

        candidate = self.root.joinpath(*parts)
        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(self.root):
            raise DatasetValidationError("artifact path escapes the dataset store")
        current = self.root
        for part in candidate.relative_to(self.root).parts:
            current = current / part
            if current.is_symlink():
                raise DatasetValidationError(
                    "artifact path must not contain symbolic-link components"
                )
        return candidate

    def verify(self, manifest_or_id: DatasetManifest | str) -> DatasetManifest:
        """Verify both artifacts and return the authenticated manifest."""

        if isinstance(manifest_or_id, str):
            manifest = self.load_manifest(manifest_or_id)
        elif isinstance(manifest_or_id, DatasetManifest):
            manifest = self.load_manifest(manifest_or_id.dataset_id)
            if manifest != manifest_or_id:
                raise DatasetIntegrityError(
                    "supplied manifest does not match the stored canonical manifest"
                )
        else:
            raise TypeError("manifest_or_id must be a DatasetManifest or dataset ID")
        artifacts = (
            ("raw", manifest.raw),
            ("normalized", manifest.normalized),
            ("quality", manifest.quality),
            ("symbol_spec", manifest.symbol_spec),
        )
        for label, artifact in artifacts:
            path = self.artifact_path(artifact.path)
            if not path.is_file() or path.is_symlink():
                raise DatasetIntegrityError(f"{label} artifact is missing or not a file")
            digest, size = _hash_file(path)
            if digest != artifact.sha256 or size != artifact.size_bytes:
                raise DatasetIntegrityError(f"{label} artifact failed integrity verification")
        return manifest

    def _store_artifact(
        self,
        source: BinarySource,
        *,
        category: str,
        name: str,
        require_nonempty: bool = False,
    ) -> ArtifactRef:
        staging_dir = self.artifact_path(".staging")
        staging_dir.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w+b", dir=staging_dir, prefix="artifact-", delete=False
            ) as handle:
                temporary_path = Path(handle.name)
                digest, size = _copy_and_hash(source, handle)
                handle.flush()
                os.fsync(handle.fileno())

            if require_nonempty and size == 0:
                raise DatasetValidationError(f"{category} artifact must not be empty")

            relative_path = f"{category}/{digest}/{name}"
            self._commit_staged(temporary_path, relative_path, digest, size)
            return ArtifactRef(sha256=digest, path=relative_path, size_bytes=size)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _store_bytes_at(
        self, data: bytes, relative_path: str, *, expected_sha256: str
    ) -> None:
        staging_dir = self.artifact_path(".staging")
        staging_dir.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w+b", dir=staging_dir, prefix="manifest-", delete=False
            ) as handle:
                temporary_path = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            self._commit_staged(
                temporary_path, relative_path, expected_sha256, len(data)
            )
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _commit_staged(
        self,
        temporary_path: Path,
        relative_path: str,
        expected_sha256: str,
        expected_size: int,
    ) -> None:
        target = self.artifact_path(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise DatasetConflictError(f"immutable path is a symbolic link: {relative_path}")
        try:
            # Linking, unlike replacing, atomically fails if another writer won.
            os.link(temporary_path, target)
            return
        except FileExistsError:
            pass
        except OSError as exc:
            raise DatasetError(f"could not atomically commit {relative_path}: {exc}") from exc

        if not target.is_file() or target.is_symlink():
            raise DatasetConflictError(f"immutable path is not a regular file: {relative_path}")
        actual_sha256, actual_size = _hash_file(target)
        if actual_sha256 != expected_sha256 or actual_size != expected_size:
            raise DatasetConflictError(
                f"immutable path contains conflicting content: {relative_path}"
            )


def _validate_metadata(**values: Any) -> dict[str, Any]:
    for field_name in ("broker", "server", "symbol", "timeframe"):
        value = values[field_name]
        if not isinstance(value, str) or _IDENTIFIER_RE.fullmatch(value) is None:
            raise DatasetValidationError(
                f"{field_name} must be a safe ASCII identifier (letters, numbers, ._- )"
            )

    source = values["source"]
    if (
        not isinstance(source, str)
        or not source
        or source != source.strip()
        or len(source) > 2048
        or any(ord(character) < 32 for character in source)
    ):
        raise DatasetValidationError(
            "source must be a non-empty provenance string without control characters"
        )

    tool_version = values["tool_version"]
    if not isinstance(tool_version, str) or _VERSION_RE.fullmatch(tool_version) is None:
        raise DatasetValidationError("tool_version is invalid")

    row_count = values["row_count"]
    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count <= 0:
        raise DatasetValidationError("row_count must be a positive integer")

    acquired_at = _require_utc(values["acquired_at"], "acquired_at")
    start_time = _require_utc(values["start_time"], "start_time")
    end_time = _require_utc(values["end_time"], "end_time")
    if start_time > end_time:
        raise DatasetValidationError("start_time must be <= end_time")
    if acquired_at < end_time:
        raise DatasetValidationError("acquired_at must be >= end_time")

    return {
        "acquired_at": acquired_at,
        "broker": values["broker"],
        "end_time": end_time,
        "row_count": row_count,
        "server": values["server"],
        "source": source,
        "start_time": start_time,
        "symbol": values["symbol"],
        "timeframe": values["timeframe"],
        "tool_version": tool_version,
    }


def _manifest_from_mapping(value: Mapping[str, Any]) -> DatasetManifest:
    required_keys = {
        "acquired_at",
        "broker",
        "dataset_id",
        "end_time",
        "normalized",
        "quality",
        "raw",
        "row_count",
        "schema_version",
        "server",
        "source",
        "start_time",
        "symbol",
        "symbol_spec",
        "timeframe",
        "tool_version",
    }
    if set(value) != required_keys:
        raise DatasetValidationError("manifest fields do not match the schema")
    if value["schema_version"] != DATASET_SCHEMA_VERSION:
        raise DatasetValidationError("unsupported schema_version")
    _require_sha256(value["dataset_id"], "dataset_id")

    def artifact(field_name: str, category: str, name: str) -> ArtifactRef:
        raw_value = value[field_name]
        if not isinstance(raw_value, dict) or set(raw_value) != {
            "path",
            "sha256",
            "size_bytes",
        }:
            raise DatasetValidationError(f"{field_name} artifact fields are invalid")
        digest = raw_value["sha256"]
        _require_sha256(digest, f"{field_name}.sha256")
        size = raw_value["size_bytes"]
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise DatasetValidationError(f"{field_name}.size_bytes is invalid")
        expected_path = f"{category}/{digest}/{name}"
        if raw_value["path"] != expected_path:
            raise DatasetValidationError(f"{field_name}.path is invalid")
        return ArtifactRef(sha256=digest, path=expected_path, size_bytes=size)

    metadata = _validate_metadata(
        broker=value["broker"],
        server=value["server"],
        symbol=value["symbol"],
        timeframe=value["timeframe"],
        source=value["source"],
        acquired_at=_parse_utc(value["acquired_at"], "acquired_at"),
        row_count=value["row_count"],
        start_time=_parse_utc(value["start_time"], "start_time"),
        end_time=_parse_utc(value["end_time"], "end_time"),
        tool_version=value["tool_version"],
    )
    return DatasetManifest(
        dataset_id=value["dataset_id"],
        raw=artifact("raw", "raw", "payload.bin"),
        normalized=artifact("normalized", "normalized", "quotes.csv"),
        quality=artifact("quality", "quality", "report.json"),
        symbol_spec=artifact("symbol_spec", "specs", "snapshot.csv"),
        schema_version=DATASET_SCHEMA_VERSION,
        **metadata,
    )


def _copy_and_hash(source: BinarySource, destination: BinaryIO) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    if isinstance(source, (bytes, bytearray, memoryview)):
        view = memoryview(source)
        for offset in range(0, len(view), _CHUNK_SIZE):
            # ``memoryview`` may be strided; materializing a chunk makes all
            # bytes-like inputs behave consistently with file input.
            chunk = view[offset : offset + _CHUNK_SIZE].tobytes()
            destination.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        return digest.hexdigest(), size

    if not isinstance(source, (str, PathLike)):
        raise TypeError("artifact source must be bytes-like or path-like")
    source_path = Path(source)
    if not source_path.is_file():
        raise DatasetValidationError(f"artifact source is not a file: {source_path}")
    with source_path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            destination.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _require_sha256(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise DatasetValidationError(f"{field_name} must be a lowercase SHA-256 digest")
    return value


def _require_utc(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise DatasetValidationError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise DatasetValidationError(f"{field_name} must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise DatasetValidationError(f"{field_name} must be UTC")
    return value


def _format_utc(value: datetime, field_name: str) -> str:
    value = _require_utc(value, field_name)
    return value.isoformat().replace("+00:00", "Z")


def _parse_utc(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise DatasetValidationError(f"{field_name} must be an ISO 8601 UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise DatasetValidationError(f"{field_name} is not a valid timestamp") from exc
    if _format_utc(parsed, field_name) != value:
        raise DatasetValidationError(f"{field_name} is not canonically formatted")
    return parsed
