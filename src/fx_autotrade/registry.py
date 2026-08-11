"""Immutable preregistration and result records for Phase 3 research trials.

The registry is intentionally a local, single-writer evidence store.  A staged
file is committed with a hard link, so an existing trial or result is never
overwritten.  Hashes and canonical JSON detect accidental corruption; they are
not signatures and do not defend against an attacker who can rewrite records
and recompute their hashes.  A process or operating-system failure can leave a
staging file, and deletion of the entire registry cannot be distinguished from
a legitimately empty registry without an external inventory or backup.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from os import PathLike
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Sequence


TRIAL_SCHEMA_VERSION = "1"
RESULT_SCHEMA_VERSION = "1"

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_MAX_RECORD_BYTES = 4 * 1024 * 1024
_MAX_STORED_RECORD_BYTES = _MAX_RECORD_BYTES + 1  # Canonical JSON plus newline.
_MAX_JSON_DEPTH = 64
_MAX_INTEGER_BITS = 4096
_TRIAL_KEYS = frozenset(
    {
        "created_at",
        "dataset_ids",
        "evaluation_protocol",
        "hypothesis",
        "parameters",
        "schema_version",
        "strategy",
        "trial_id",
    }
)
_RESULT_KEYS = frozenset(
    {
        "recorded_at",
        "result",
        "result_id",
        "schema_version",
        "status",
        "trial_id",
    }
)
_RESULT_STATUSES = frozenset({"completed", "failed"})


class RegistryError(Exception):
    """Base exception for trial-registry failures."""


class RegistryValidationError(RegistryError, ValueError):
    """Raised when a proposed trial or result is not strictly valid."""


class RegistryConflictError(RegistryError):
    """Raised when an immutable path is already occupied."""


class RegistryIntegrityError(RegistryError):
    """Raised when stored records, names, hashes, or bindings are inconsistent."""


@dataclass(frozen=True, slots=True)
class TrialRecord:
    """One authenticated, deeply immutable trial preregistration."""

    trial_id: str
    hypothesis: str
    strategy: str
    dataset_ids: tuple[str, ...]
    parameters: Mapping[str, Any]
    evaluation_protocol: Mapping[str, Any]
    created_at: datetime
    schema_version: str = TRIAL_SCHEMA_VERSION

    def to_dict(self, *, include_trial_id: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "created_at": _format_utc(self.created_at, "created_at"),
            "dataset_ids": list(self.dataset_ids),
            "evaluation_protocol": _thaw_json(self.evaluation_protocol),
            "hypothesis": self.hypothesis,
            "parameters": _thaw_json(self.parameters),
            "schema_version": self.schema_version,
            "strategy": self.strategy,
        }
        if include_trial_id:
            payload["trial_id"] = self.trial_id
        return payload


@dataclass(frozen=True, slots=True)
class TrialResult:
    """One authenticated terminal result bound to a preregistered trial."""

    result_id: str
    trial_id: str
    status: str
    result: Mapping[str, Any]
    recorded_at: datetime
    schema_version: str = RESULT_SCHEMA_VERSION

    def to_dict(self, *, include_result_id: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "recorded_at": _format_utc(self.recorded_at, "recorded_at"),
            "result": _thaw_json(self.result),
            "schema_version": self.schema_version,
            "status": self.status,
            "trial_id": self.trial_id,
        }
        if include_result_id:
            payload["result_id"] = self.result_id
        return payload


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    """Authenticated registry contents returned by :meth:`verify_all`."""

    trials: tuple[TrialRecord, ...]
    results: tuple[TrialResult, ...]


def canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    """Return strict, deterministic UTF-8 JSON bytes without a trailing newline."""

    if not isinstance(value, Mapping):
        raise RegistryValidationError("canonical JSON root must be a mapping")
    frozen = _freeze_json(value, "value")
    try:
        encoded = json.dumps(
            _thaw_json(frozen),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise RegistryValidationError("value cannot be canonically serialized") from exc
    if len(encoded) > _MAX_RECORD_BYTES:
        raise RegistryValidationError("canonical JSON exceeds the record size limit")
    return encoded


class TrialRegistry:
    """Local single-writer registry rooted at *root*.

    Hard-link commits provide atomic no-overwrite publication on the local
    filesystem, but this is not a transactional database.  Process or machine
    failure may leave harmless staging files.  Hash verification cannot detect
    malicious deletion of every record, and hashes do not authenticate an
    attacker who can replace content and recompute its self-hash.
    """

    def __init__(self, root: str | PathLike[str]) -> None:
        if not isinstance(root, (str, PathLike)):
            raise TypeError("root must be a path-like value")
        candidate = Path(root).expanduser()
        if candidate.is_symlink():
            raise RegistryValidationError("registry root must not be a symbolic link")
        candidate.mkdir(parents=True, exist_ok=True)
        if not candidate.is_dir():
            raise RegistryValidationError("registry root must be a directory")
        self.root = candidate.resolve()
        for category in ("trials", "results", ".staging"):
            path = self.root / category
            if path.is_symlink():
                raise RegistryValidationError(
                    f"registry category must not be a symbolic link: {category}"
                )
            path.mkdir(parents=False, exist_ok=True)
            if not path.is_dir():
                raise RegistryValidationError(
                    f"registry category must be a directory: {category}"
                )

    def register_trial(
        self,
        *,
        hypothesis: str,
        strategy: str,
        dataset_ids: Sequence[str],
        parameters: Mapping[str, Any],
        evaluation_protocol: Mapping[str, Any],
        created_at: datetime,
    ) -> TrialRecord:
        """Validate and atomically preregister a deterministic trial.

        Repeating an identical preregistration is idempotent and does not touch
        the existing file.  A different or corrupt occupant at the derived ID
        is a conflict and is never overwritten.
        """

        record = _build_trial(
            hypothesis=hypothesis,
            strategy=strategy,
            dataset_ids=dataset_ids,
            parameters=parameters,
            evaluation_protocol=evaluation_protocol,
            created_at=created_at,
        )
        data = canonical_json_bytes(record.to_dict()) + b"\n"
        self._commit(data, "trials", record.trial_id, allow_identical=True)
        return record

    def register(self, **values: Any) -> TrialRecord:
        """Alias for :meth:`register_trial`."""

        return self.register_trial(**values)

    def load_trial(self, trial_id: str) -> TrialRecord:
        """Load and authenticate one canonical trial record."""

        trial_id = _require_sha256(trial_id, "trial_id")
        path = self._record_path("trials", trial_id)
        data = self._read_record(path, f"trial {trial_id}")
        decoded = _decode_json_object(data, f"trial {trial_id}")
        try:
            record = _trial_from_mapping(decoded)
            expected = canonical_json_bytes(record.to_dict()) + b"\n"
        except RegistryValidationError as exc:
            raise RegistryIntegrityError(f"invalid trial record: {exc}") from exc
        if record.trial_id != trial_id:
            raise RegistryIntegrityError("trial_id does not match its path")
        if data != expected:
            raise RegistryIntegrityError("trial record is not canonically serialized")
        return record

    def load(self, trial_id: str) -> TrialRecord:
        """Alias for :meth:`load_trial`."""

        return self.load_trial(trial_id)

    def record_result(
        self,
        trial_id: str,
        *,
        status: str,
        result: Mapping[str, Any],
        recorded_at: datetime,
    ) -> TrialResult:
        """Record exactly one ``completed`` or ``failed`` result for a trial."""

        trial = self.load_trial(trial_id)
        result_record = _build_result(
            trial_id=trial.trial_id,
            status=status,
            result=result,
            recorded_at=recorded_at,
        )
        if result_record.recorded_at < trial.created_at:
            raise RegistryValidationError("recorded_at must not precede created_at")
        data = canonical_json_bytes(result_record.to_dict()) + b"\n"
        self._commit(data, "results", trial.trial_id, allow_identical=False)
        return result_record

    def load_result(self, trial_id: str) -> TrialResult:
        """Load and authenticate the one terminal result for *trial_id*."""

        trial = self.load_trial(trial_id)
        result = self._load_result_file(trial.trial_id)
        if result.recorded_at < trial.created_at:
            raise RegistryIntegrityError("result recorded_at precedes trial created_at")
        return result

    def verify_all(self) -> RegistrySnapshot:
        """Authenticate every record and reject malformed paths and orphan results."""

        trial_ids = self._scan_category("trials")
        trials = {trial_id: self.load_trial(trial_id) for trial_id in trial_ids}

        results: dict[str, TrialResult] = {}
        for trial_id in self._scan_category("results"):
            if trial_id not in trials:
                raise RegistryIntegrityError(
                    f"orphan result has no registered trial: {trial_id}"
                )
            result = self._load_result_file(trial_id)
            if result.recorded_at < trials[trial_id].created_at:
                raise RegistryIntegrityError(
                    f"result recorded_at precedes trial created_at: {trial_id}"
                )
            results[trial_id] = result

        return RegistrySnapshot(
            trials=tuple(trials[key] for key in sorted(trials)),
            results=tuple(results[key] for key in sorted(results)),
        )

    def _load_result_file(self, trial_id: str) -> TrialResult:
        path = self._record_path("results", trial_id)
        data = self._read_record(path, f"result {trial_id}")
        decoded = _decode_json_object(data, f"result {trial_id}")
        try:
            result = _result_from_mapping(decoded)
            expected = canonical_json_bytes(result.to_dict()) + b"\n"
        except RegistryValidationError as exc:
            raise RegistryIntegrityError(f"invalid result record: {exc}") from exc
        if result.trial_id != trial_id:
            raise RegistryIntegrityError("result trial_id does not match its path")
        if data != expected:
            raise RegistryIntegrityError("result record is not canonically serialized")
        return result

    def _record_path(self, category: str, record_id: str) -> Path:
        if category not in {"trials", "results"}:
            raise RegistryValidationError("unknown registry category")
        _require_sha256(record_id, "record_id")
        directory = self.root / category
        if directory.is_symlink() or not directory.is_dir():
            raise RegistryIntegrityError(f"registry category is missing or unsafe: {category}")
        path = directory / f"{record_id}.json"
        if path.is_symlink():
            raise RegistryIntegrityError("registry record must not be a symbolic link")
        return path

    def _read_record(self, path: Path, label: str) -> bytes:
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"{label} not found")
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise RegistryIntegrityError(f"could not stat {label}: {exc}") from exc
        if size <= 0 or size > _MAX_STORED_RECORD_BYTES:
            raise RegistryIntegrityError(f"{label} has an invalid size")
        try:
            with path.open("rb") as handle:
                data = handle.read(_MAX_STORED_RECORD_BYTES + 1)
        except OSError as exc:
            raise RegistryIntegrityError(f"could not read {label}: {exc}") from exc
        if len(data) != size or not data or len(data) > _MAX_STORED_RECORD_BYTES:
            raise RegistryIntegrityError(f"{label} changed while it was being read")
        return data

    def _scan_category(self, category: str) -> tuple[str, ...]:
        directory = self.root / category
        if directory.is_symlink() or not directory.is_dir():
            raise RegistryIntegrityError(f"registry category is missing or unsafe: {category}")
        record_ids: list[str] = []
        for entry in directory.iterdir():
            if entry.is_symlink() or not entry.is_file():
                raise RegistryIntegrityError(
                    f"unexpected non-file entry in {category}: {entry.name}"
                )
            if not entry.name.endswith(".json"):
                raise RegistryIntegrityError(
                    f"unexpected record filename in {category}: {entry.name}"
                )
            record_id = entry.name[:-5]
            try:
                _require_sha256(record_id, "record filename")
            except RegistryValidationError as exc:
                raise RegistryIntegrityError(
                    f"invalid record filename in {category}: {entry.name}"
                ) from exc
            record_ids.append(record_id)
        return tuple(sorted(record_ids))

    def _commit(
        self,
        data: bytes,
        category: str,
        record_id: str,
        *,
        allow_identical: bool,
    ) -> None:
        target = self._record_path(category, record_id)
        staging = self.root / ".staging"
        if staging.is_symlink() or not staging.is_dir():
            raise RegistryIntegrityError("registry staging directory is missing or unsafe")
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w+b", dir=staging, prefix=f"{category}-", delete=False
            ) as handle:
                temporary_path = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary_path, target)
                return
            except FileExistsError:
                pass
            except OSError as exc:
                raise RegistryError(
                    f"could not atomically commit {category}/{record_id}.json: {exc}"
                ) from exc

            if target.is_symlink() or not target.is_file():
                raise RegistryConflictError(
                    f"immutable {category} path is not a regular file: {record_id}"
                )
            if allow_identical:
                try:
                    occupied_size = target.stat().st_size
                    if occupied_size == len(data):
                        with target.open("rb") as handle:
                            occupied = handle.read(len(data) + 1)
                        if occupied == data:
                            return
                except OSError as exc:
                    raise RegistryConflictError(
                        f"could not inspect occupied {category} path: {record_id}"
                    ) from exc
            raise RegistryConflictError(
                f"immutable {category} path is already occupied: {record_id}"
            )
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def _build_trial(
    *,
    hypothesis: Any,
    strategy: Any,
    dataset_ids: Any,
    parameters: Any,
    evaluation_protocol: Any,
    created_at: Any,
) -> TrialRecord:
    validated_hypothesis = _require_text(hypothesis, "hypothesis", maximum=10_000)
    validated_strategy = _require_text(strategy, "strategy", maximum=256)
    validated_dataset_ids = _validate_dataset_ids(dataset_ids)
    validated_parameters = _require_json_mapping(parameters, "parameters")
    validated_protocol = _require_json_mapping(
        evaluation_protocol, "evaluation_protocol"
    )
    validated_created_at = _require_utc(created_at, "created_at")

    provisional = {
        "created_at": _format_utc(validated_created_at, "created_at"),
        "dataset_ids": list(validated_dataset_ids),
        "evaluation_protocol": _thaw_json(validated_protocol),
        "hypothesis": validated_hypothesis,
        "parameters": _thaw_json(validated_parameters),
        "schema_version": TRIAL_SCHEMA_VERSION,
        "strategy": validated_strategy,
    }
    trial_id = hashlib.sha256(canonical_json_bytes(provisional)).hexdigest()
    return TrialRecord(
        trial_id=trial_id,
        hypothesis=validated_hypothesis,
        strategy=validated_strategy,
        dataset_ids=validated_dataset_ids,
        parameters=validated_parameters,
        evaluation_protocol=validated_protocol,
        created_at=validated_created_at,
    )


def _trial_from_mapping(value: Mapping[str, Any]) -> TrialRecord:
    if set(value) != _TRIAL_KEYS:
        raise RegistryValidationError("trial record keys do not match the schema")
    if value["schema_version"] != TRIAL_SCHEMA_VERSION:
        raise RegistryValidationError("unsupported trial schema_version")
    stored_id = _require_sha256(value["trial_id"], "trial_id")
    record = _build_trial(
        hypothesis=value["hypothesis"],
        strategy=value["strategy"],
        dataset_ids=value["dataset_ids"],
        parameters=value["parameters"],
        evaluation_protocol=value["evaluation_protocol"],
        created_at=_parse_utc(value["created_at"], "created_at"),
    )
    if record.trial_id != stored_id:
        raise RegistryValidationError("trial_id does not match record content")
    return record


def _build_result(
    *, trial_id: Any, status: Any, result: Any, recorded_at: Any
) -> TrialResult:
    validated_trial_id = _require_sha256(trial_id, "trial_id")
    if not isinstance(status, str) or status not in _RESULT_STATUSES:
        raise RegistryValidationError("status must be 'completed' or 'failed'")
    validated_result = _require_json_mapping(result, "result")
    validated_recorded_at = _require_utc(recorded_at, "recorded_at")
    provisional = {
        "recorded_at": _format_utc(validated_recorded_at, "recorded_at"),
        "result": _thaw_json(validated_result),
        "schema_version": RESULT_SCHEMA_VERSION,
        "status": status,
        "trial_id": validated_trial_id,
    }
    result_id = hashlib.sha256(canonical_json_bytes(provisional)).hexdigest()
    return TrialResult(
        result_id=result_id,
        trial_id=validated_trial_id,
        status=status,
        result=validated_result,
        recorded_at=validated_recorded_at,
    )


def _result_from_mapping(value: Mapping[str, Any]) -> TrialResult:
    if set(value) != _RESULT_KEYS:
        raise RegistryValidationError("result record keys do not match the schema")
    if value["schema_version"] != RESULT_SCHEMA_VERSION:
        raise RegistryValidationError("unsupported result schema_version")
    stored_id = _require_sha256(value["result_id"], "result_id")
    result = _build_result(
        trial_id=value["trial_id"],
        status=value["status"],
        result=value["result"],
        recorded_at=_parse_utc(value["recorded_at"], "recorded_at"),
    )
    if result.result_id != stored_id:
        raise RegistryValidationError("result_id does not match record content")
    return result


def _validate_dataset_ids(value: Any) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(
        value, (list, tuple)
    ):
        raise RegistryValidationError("dataset_ids must be a list or tuple")
    if not value:
        raise RegistryValidationError("dataset_ids must not be empty")
    validated = tuple(_require_sha256(item, "dataset_id") for item in value)
    if len(set(validated)) != len(validated):
        raise RegistryValidationError("dataset_ids must not contain duplicates")
    return validated


def _require_json_mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise RegistryValidationError(f"{field_name} must be a JSON object")
    frozen = _freeze_json(value, field_name)
    if not isinstance(frozen, Mapping):  # Defensive; root was checked above.
        raise RegistryValidationError(f"{field_name} must be a JSON object")
    return frozen


def _freeze_json(
    value: Any,
    field_path: str,
    *,
    depth: int = 0,
    ancestors: set[int] | None = None,
) -> Any:
    if depth > _MAX_JSON_DEPTH:
        raise RegistryValidationError(f"{field_path} exceeds maximum JSON depth")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        _reject_surrogates(value, field_path)
        return str(value)
    if isinstance(value, int):
        if value.bit_length() > _MAX_INTEGER_BITS:
            raise RegistryValidationError(
                f"{field_path} integer exceeds the size limit"
            )
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RegistryValidationError(f"{field_path} must contain finite numbers")
        return float(value)

    if ancestors is None:
        ancestors = set()
    if isinstance(value, Mapping):
        object_id = id(value)
        if object_id in ancestors:
            raise RegistryValidationError(f"{field_path} contains a reference cycle")
        ancestors.add(object_id)
        try:
            copied: dict[str, Any] = {}
            for key, child in value.items():
                if not isinstance(key, str):
                    raise RegistryValidationError(
                        f"{field_path} contains a non-string object key"
                    )
                canonical_key = str(key)
                _reject_surrogates(canonical_key, f"{field_path} key")
                if canonical_key in copied:
                    raise RegistryValidationError(
                        f"{field_path} contains duplicate canonical keys"
                    )
                copied[canonical_key] = _freeze_json(
                    child,
                    f"{field_path}.{canonical_key}",
                    depth=depth + 1,
                    ancestors=ancestors,
                )
            return MappingProxyType(copied)
        finally:
            ancestors.remove(object_id)

    if isinstance(value, (list, tuple)):
        object_id = id(value)
        if object_id in ancestors:
            raise RegistryValidationError(f"{field_path} contains a reference cycle")
        ancestors.add(object_id)
        try:
            return tuple(
                _freeze_json(
                    child,
                    f"{field_path}[{index}]",
                    depth=depth + 1,
                    ancestors=ancestors,
                )
                for index, child in enumerate(value)
            )
        finally:
            ancestors.remove(object_id)

    raise RegistryValidationError(
        f"{field_path} contains a non-JSON value of type {type(value).__name__}"
    )


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(child) for key, child in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(child) for child in value]
    return value


def _require_text(value: Any, field_name: str, *, maximum: int) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 for character in value)
    ):
        raise RegistryValidationError(
            f"{field_name} must be non-empty, trimmed text without control characters"
        )
    _reject_surrogates(value, field_name)
    return str(value)


def _reject_surrogates(value: str, field_name: str) -> None:
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise RegistryValidationError(f"{field_name} contains invalid Unicode surrogates")


def _require_sha256(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise RegistryValidationError(
            f"{field_name} must be a lowercase SHA-256 digest"
        )
    return value


def _require_utc(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise RegistryValidationError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise RegistryValidationError(f"{field_name} must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise RegistryValidationError(f"{field_name} must be UTC")
    return value.astimezone(timezone.utc)


def _format_utc(value: datetime, field_name: str) -> str:
    return _require_utc(value, field_name).isoformat().replace("+00:00", "Z")


def _parse_utc(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise RegistryValidationError(
            f"{field_name} must be a canonical ISO 8601 UTC timestamp"
        )
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise RegistryValidationError(f"{field_name} is not a valid timestamp") from exc
    if _format_utc(parsed, field_name) != value:
        raise RegistryValidationError(f"{field_name} is not canonically formatted")
    return parsed


def _decode_json_object(data: bytes, label: str) -> dict[str, Any]:
    def reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    try:
        text = data.decode("utf-8")
        decoded = json.loads(
            text,
            object_pairs_hook=reject_duplicate_pairs,
            parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise RegistryIntegrityError(f"{label} is not strict UTF-8 JSON") from exc
    if not isinstance(decoded, dict):
        raise RegistryIntegrityError(f"{label} must be a JSON object")
    return decoded
