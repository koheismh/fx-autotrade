"""End-to-end Phase 2 ingestion for MT5 Bid/Ask tick exports."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from os import PathLike
from pathlib import Path
from typing import Any

from fx_autotrade import __version__
from fx_autotrade.data import CSV_COLUMNS, QuoteBar, validate_quote_bars
from fx_autotrade.decimal_context import (
    fixed_decimal_context,
    with_fixed_decimal_context,
)
from fx_autotrade.datasets import (
    ArtifactRef,
    DatasetIntegrityError,
    DatasetManifest,
    DatasetStore,
    canonical_json_bytes,
)
from fx_autotrade.marketdata import (
    MT5Tick,
    WeekendWindow,
    aggregate_ticks_to_bars,
    analyze_tick_quality,
    load_mt5_tick_export_csv_bytes,
)
from fx_autotrade.symbol_specs import (
    SymbolSpecError,
    SymbolSpecSnapshot,
    load_symbol_spec_csv_bytes,
)


PHASE2_QUALITY_SCHEMA_VERSION = "1"
_SAFE_RUN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CANONICAL_CONFIG_DECIMAL_RE = re.compile(
    r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,18})?\Z"
)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
DEFAULT_MAX_TICK_INPUT_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_TICK_COUNT = 250_000
DEFAULT_MAX_RANGE_DAYS = 31
DEFAULT_MAX_QUALITY_BARS = 500_000
DEFAULT_MAX_SPREAD_POINTS = Decimal("100")
_MAX_TICK_INPUT_BYTES = 128 * 1024 * 1024
_MAX_TICK_COUNT = 500_000
_MAX_RANGE_DAYS = 366
_MAX_QUALITY_BARS = 2_000_000
_MAX_TIMEFRAME_SECONDS = 7 * 86_400
_MAX_MAD_MULTIPLIER = Decimal("1000")
_MAX_SPREAD_POINTS = Decimal("1000000")
_MAX_SYMBOL_SPEC_BYTES = 1024 * 1024
_MAX_QUALITY_DETAIL_ITEMS = 1_000
_MAX_QUALITY_REPORT_BYTES = 16 * 1024 * 1024
_MAX_CONFIG_DECIMAL_DIGITS = 32
_MIN_CONFIG_DECIMAL_EXPONENT = -18
_MAX_CONFIG_DECIMAL_EXPONENT = 6

ByteSource = bytes | str | PathLike[str]


@dataclass(frozen=True, slots=True)
class Phase2IngestionResult:
    manifest: DatasetManifest
    quality_report: dict[str, object]
    bars: tuple[QuoteBar, ...]


@dataclass(frozen=True, slots=True)
class Phase2VerificationResult:
    manifest: DatasetManifest
    quality_report: dict[str, object]
    bars: tuple[QuoteBar, ...]


def _bounded_positive_integer(value: object, name: str, hard_maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0 or value > hard_maximum:
        raise ValueError(f"{name} must be between 1 and {hard_maximum}")
    return value


def _bounded_decimal_setting(
    value: object, name: str, maximum: Decimal
) -> Decimal:
    """Validate a small, human-authored Decimal without expanding it to text."""

    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    _, digits, exponent = value.as_tuple()
    if (
        len(digits) > _MAX_CONFIG_DECIMAL_DIGITS
        or exponent < _MIN_CONFIG_DECIMAL_EXPONENT
        or exponent > _MAX_CONFIG_DECIMAL_EXPONENT
    ):
        raise ValueError(f"{name} has an unsafe decimal representation")
    if value < Decimal("0") or value > maximum:
        raise ValueError(f"{name} must be between 0 and {maximum}")
    return value


def _valid_source_label(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and len(value) <= 1024
        and not any(ord(character) < 32 for character in value)
    )


def _read_exact_bytes(source: ByteSource, name: str, max_bytes: int) -> bytes:
    if isinstance(source, bytes):
        data = source
    elif isinstance(source, (str, PathLike)):
        path = Path(source)
        size = path.stat().st_size
        if size > max_bytes:
            raise ValueError(f"{name} exceeds the {max_bytes}-byte safety limit")
        data = path.read_bytes()
    else:
        raise TypeError(f"{name} must be bytes or path-like")
    if not data:
        raise ValueError(f"{name} must not be empty")
    if len(data) > max_bytes:
        raise ValueError(f"{name} exceeds the {max_bytes}-byte safety limit")
    return data


def safe_dataset_identifier(value: str, field_name: str) -> str:
    """Return a deterministic ASCII identifier accepted by DatasetStore."""

    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} does not contain an identifier")
    normalized = _SAFE_RUN_RE.sub("_", stripped).strip("._-")
    digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:12]
    if not normalized:
        normalized = f"id-{digest}"
    elif normalized != stripped:
        normalized = normalized[:115].rstrip("._-") + "-" + digest
    if len(normalized) > 128:
        normalized = normalized[:115].rstrip("._-") + "-" + digest
    return normalized


def timeframe_label(timeframe_seconds: int) -> str:
    if isinstance(timeframe_seconds, bool) or not isinstance(timeframe_seconds, int):
        raise TypeError("timeframe_seconds must be an integer")
    if timeframe_seconds <= 0 or timeframe_seconds > _MAX_TIMEFRAME_SECONDS:
        raise ValueError(
            f"timeframe_seconds must be between 1 and {_MAX_TIMEFRAME_SECONDS}"
        )
    common = {
        60: "M1",
        300: "M5",
        900: "M15",
        1_800: "M30",
        3_600: "H1",
        14_400: "H4",
        86_400: "D1",
    }
    return common.get(timeframe_seconds, f"S{timeframe_seconds}")


def timeframe_seconds_from_label(value: str) -> int:
    if not isinstance(value, str):
        raise TypeError("timeframe label must be a string")
    common = {
        "M1": 60,
        "M5": 300,
        "M15": 900,
        "M30": 1_800,
        "H1": 3_600,
        "H4": 14_400,
        "D1": 86_400,
    }
    if value in common:
        return common[value]
    if not value.startswith("S") or not value[1:].isdigit():
        raise ValueError("unsupported timeframe label")
    seconds = int(value[1:])
    if f"S{seconds}" != value or timeframe_label(seconds) != value:
        raise ValueError("timeframe label is not canonical")
    return seconds


def serialize_quote_bars_csv(bars: tuple[QuoteBar, ...] | list[QuoteBar]) -> bytes:
    ordered = tuple(bars)
    validate_quote_bars(ordered)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for bar in ordered:
        writer.writerow(
            (
                bar.timestamp.isoformat(timespec="milliseconds").replace(
                    "+00:00", "Z"
                ),
                format(bar.bid_open, "f"),
                format(bar.bid_high, "f"),
                format(bar.bid_low, "f"),
                format(bar.bid_close, "f"),
                format(bar.ask_open, "f"),
                format(bar.ask_high, "f"),
                format(bar.ask_low, "f"),
                format(bar.ask_close, "f"),
            )
        )
    return output.getvalue().encode("utf-8")


def _duplicate_millisecond_count(ticks: tuple[MT5Tick, ...]) -> int:
    return sum(
        current.timestamp_msc == previous.timestamp_msc
        for previous, current in zip(ticks, ticks[1:])
    )


def _validate_symbol_price_grid(spec: SymbolSpecSnapshot) -> None:
    """Require point/tick-size metadata to describe the exported price grid."""

    with fixed_decimal_context():
        digits = spec.integer("digits")
        point = spec.decimal("point")
        tick_size = spec.decimal("tick_size")
        expected_point = Decimal(1).scaleb(-digits)
        if point != expected_point:
            raise SymbolSpecError("point does not match the symbol digits")
        tick_size_in_points = tick_size / point
        if (
            tick_size < point
            or tick_size_in_points != tick_size_in_points.to_integral_value()
        ):
            raise SymbolSpecError(
                "tick_size must be a positive whole-number multiple of point"
            )


def _validate_tick_price_grid(
    ticks: tuple[MT5Tick, ...], spec: SymbolSpecSnapshot
) -> None:
    """Reject quotes that cannot be represented by the bound tick size."""

    tick_size = spec.decimal("tick_size")
    with fixed_decimal_context():
        for index, tick in enumerate(ticks):
            if tick.bid % tick_size != 0 or tick.ask % tick_size != 0:
                raise SymbolSpecError(
                    f"tick row {index + 3} is not aligned to symbol tick_size"
                )


def _quality_gate(report: dict[str, object]) -> tuple[str, list[str]]:
    reasons: list[str] = []
    gaps = report["gaps"]
    boundary = report["requested_range_coverage"]
    spread = report["spread"]
    if (
        not isinstance(gaps, dict)
        or not isinstance(boundary, dict)
        or not isinstance(spread, dict)
    ):
        raise TypeError("quality report shape is invalid")
    if (
        gaps["unexpected_missing_bar_count"]
        or boundary["unexpected_missing_bar_count"]
    ):
        reasons.append("unexpected_bar_gaps")
    if spread["abnormal_tick_count"] or spread["absolute_exceedance_count"]:
        reasons.append("abnormal_spreads")
    if "unexpected_bar_gaps" in reasons:
        return "fail", reasons
    if reasons:
        return "review", reasons
    return "pass", reasons


def _epoch_milliseconds(value: datetime) -> int:
    delta = value - _EPOCH_UTC
    return (
        (delta.days * 86_400 + delta.seconds) * 1_000
        + delta.microseconds // 1_000
    )


def _requested_range_coverage(
    *,
    ticks: tuple[MT5Tick, ...],
    spec: SymbolSpecSnapshot,
    timeframe_seconds: int,
    weekend_window: WeekendWindow | None,
) -> dict[str, object]:
    """Describe populated-bar coverage at both requested-range boundaries."""

    timeframe_msc = timeframe_seconds * 1_000
    requested_from_msc = _epoch_milliseconds(spec.requested_from)
    requested_to_exclusive_msc = _epoch_milliseconds(
        spec.requested_to_exclusive
    )
    requested_first_bar_msc = (
        requested_from_msc // timeframe_msc
    ) * timeframe_msc
    requested_last_bar_msc = (
        (requested_to_exclusive_msc - 1) // timeframe_msc
    ) * timeframe_msc
    observed_first_bar_msc = (
        ticks[0].timestamp_msc // timeframe_msc
    ) * timeframe_msc
    observed_last_bar_msc = (
        ticks[-1].timestamp_msc // timeframe_msc
    ) * timeframe_msc

    leading_count = max(
        0, (observed_first_bar_msc - requested_first_bar_msc) // timeframe_msc
    )
    trailing_count = max(
        0, (requested_last_bar_msc - observed_last_bar_msc) // timeframe_msc
    )
    weekend_count = 0
    unexpected_count = 0
    boundary_items: list[dict[str, object]] = []
    for side, start_msc, count in (
        ("leading", requested_first_bar_msc, leading_count),
        (
            "trailing",
            observed_last_bar_msc + timeframe_msc,
            trailing_count,
        ),
    ):
        side_weekend = 0
        side_unexpected = 0
        for offset in range(count):
            bar_start = _EPOCH_UTC + timedelta(
                milliseconds=start_msc + offset * timeframe_msc
            )
            if (
                weekend_window is not None
                and weekend_window.contains_bar(bar_start, timeframe_seconds)
            ):
                side_weekend += 1
            else:
                side_unexpected += 1
        weekend_count += side_weekend
        unexpected_count += side_unexpected
        if count:
            boundary_items.append(
                {
                    "side": side,
                    "missing_bar_count": count,
                    "weekend_missing_bar_count": side_weekend,
                    "unexpected_missing_bar_count": side_unexpected,
                }
            )

    return {
        "requested_from_utc": spec.requested_from.isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z"),
        "requested_to_exclusive_utc": spec.requested_to_exclusive.isoformat(
            timespec="milliseconds"
        ).replace("+00:00", "Z"),
        "leading_uncovered_milliseconds": max(
            0, ticks[0].timestamp_msc - requested_from_msc
        ),
        "trailing_uncovered_milliseconds": max(
            0, requested_to_exclusive_msc - ticks[-1].timestamp_msc - 1
        ),
        "leading_missing_bar_count": leading_count,
        "trailing_missing_bar_count": trailing_count,
        "missing_bar_count": leading_count + trailing_count,
        "weekend_missing_bar_count": weekend_count,
        "unexpected_missing_bar_count": unexpected_count,
        "items": boundary_items,
    }


@with_fixed_decimal_context
def _add_absolute_spread_quality(
    *,
    report: dict[str, object],
    ticks: tuple[MT5Tick, ...],
    spec: SymbolSpecSnapshot,
    max_spread_points: Decimal,
) -> None:
    spread = report.get("spread")
    if not isinstance(spread, dict):
        raise TypeError("quality report spread shape is invalid")
    point = spec.decimal("point")
    tick_size = spec.decimal("tick_size")
    threshold = point * max_spread_points
    items: list[dict[str, object]] = []
    count = 0
    for index, tick in enumerate(ticks):
        tick_spread = tick.spread
        if tick_spread <= threshold:
            continue
        count += 1
        if len(items) < _MAX_QUALITY_DETAIL_ITEMS:
            items.append(
                {
                    "tick_index": index,
                    "timestamp_msc": tick.timestamp_msc,
                    "timestamp_utc": tick.timestamp.isoformat(
                        timespec="milliseconds"
                    ).replace("+00:00", "Z"),
                    "spread": format(tick_spread, "f"),
                    "spread_points": format(tick_spread / point, "f"),
                    "spread_tick_sizes": format(tick_spread / tick_size, "f"),
                }
            )
    spread.update(
        {
            "absolute_limit_points": format(max_spread_points, "f"),
            "absolute_limit_price": format(threshold, "f"),
            "absolute_limit_tick_sizes": format(threshold / tick_size, "f"),
            "absolute_exceedance_count": count,
            "reported_absolute_exceedance_count": len(items),
            "absolute_exceedances_truncated": count > len(items),
            "absolute_exceedances": items,
        }
    )


def _build_quality_report(
    *,
    ticks: tuple[MT5Tick, ...],
    bars: tuple[QuoteBar, ...],
    spec: SymbolSpecSnapshot,
    timeframe_seconds: int,
    weekend_window: WeekendWindow | None,
    abnormal_spread_mad_multiplier: Decimal,
    max_spread_points: Decimal,
    raw_sha256: str,
    normalized_sha256: str,
    spec_sha256: str,
    tool_version: str = __version__,
) -> dict[str, object]:
    report = analyze_tick_quality(
        ticks,
        timeframe_seconds,
        weekend_window=weekend_window,
        abnormal_spread_mad_multiplier=abnormal_spread_mad_multiplier,
    )
    _add_absolute_spread_quality(
        report=report,
        ticks=ticks,
        spec=spec,
        max_spread_points=max_spread_points,
    )
    report["requested_range_coverage"] = _requested_range_coverage(
        ticks=ticks,
        spec=spec,
        timeframe_seconds=timeframe_seconds,
        weekend_window=weekend_window,
    )
    gate, reasons = _quality_gate(report)
    return {
        "schema_version": PHASE2_QUALITY_SCHEMA_VERSION,
        "tool_version": tool_version,
        "quality_gate": gate,
        "quality_gate_reasons": reasons,
        "provenance": {
            "broker_company": spec.broker,
            "server": spec.server,
            "symbol": spec.symbol,
            "captured_at_utc": spec.captured_at.isoformat(
                timespec="milliseconds"
            ).replace("+00:00", "Z"),
            "exporter_version": spec.string("exporter_version"),
            "export_id": spec.export_id,
            "terminal_build": spec.integer("terminal_build"),
            "timeframe": timeframe_label(timeframe_seconds),
            "raw_sha256": raw_sha256,
            "normalized_sha256": normalized_sha256,
            "symbol_spec_sha256": spec_sha256,
        },
        "normalized_bar_count": len(bars),
        "analysis": report,
    }


def ingest_mt5_dataset(
    *,
    tick_csv: ByteSource,
    symbol_spec_csv: ByteSource,
    store_root: str | PathLike[str],
    timeframe_seconds: int,
    weekend_window: WeekendWindow | None = None,
    abnormal_spread_mad_multiplier: Decimal = Decimal("6"),
    max_spread_points: Decimal = DEFAULT_MAX_SPREAD_POINTS,
    source_label: str = "MT5 CopyTicksRange export",
    max_tick_input_bytes: int = DEFAULT_MAX_TICK_INPUT_BYTES,
    max_tick_count: int = DEFAULT_MAX_TICK_COUNT,
    max_range_days: int = DEFAULT_MAX_RANGE_DAYS,
    max_quality_bars: int = DEFAULT_MAX_QUALITY_BARS,
) -> Phase2IngestionResult:
    """Validate, normalize, quality-check, and immutably store an MT5 export."""

    max_input = _bounded_positive_integer(
        max_tick_input_bytes, "max_tick_input_bytes", _MAX_TICK_INPUT_BYTES
    )
    tick_limit = _bounded_positive_integer(
        max_tick_count, "max_tick_count", _MAX_TICK_COUNT
    )
    range_limit = _bounded_positive_integer(
        max_range_days, "max_range_days", _MAX_RANGE_DAYS
    )
    bar_limit = _bounded_positive_integer(
        max_quality_bars, "max_quality_bars", _MAX_QUALITY_BARS
    )
    timeframe_label(timeframe_seconds)
    abnormal_spread_mad_multiplier = _bounded_decimal_setting(
        abnormal_spread_mad_multiplier,
        "abnormal_spread_mad_multiplier",
        _MAX_MAD_MULTIPLIER,
    )
    max_spread_points = _bounded_decimal_setting(
        max_spread_points, "max_spread_points", _MAX_SPREAD_POINTS
    )
    if not _valid_source_label(source_label):
        raise ValueError(
            "source_label must be a non-empty trimmed string without control characters"
        )

    spec_bytes = _read_exact_bytes(
        symbol_spec_csv, "symbol_spec_csv", _MAX_SYMBOL_SPEC_BYTES
    )
    spec = load_symbol_spec_csv_bytes(spec_bytes)
    spec.require_usable()
    _validate_symbol_price_grid(spec)
    requested_duration = spec.requested_to_exclusive - spec.requested_from
    if requested_duration > timedelta(days=range_limit):
        raise ValueError(
            f"requested range exceeds the {range_limit}-day safety limit"
        )
    if spec.integer("tick_count") > tick_limit:
        raise ValueError(f"tick_count exceeds the {tick_limit}-tick safety limit")
    timeframe_msc = timeframe_seconds * 1_000
    first_slot = _epoch_milliseconds(spec.requested_from) // timeframe_msc
    last_slot = (
        _epoch_milliseconds(spec.requested_to_exclusive) - 1
    ) // timeframe_msc
    requested_slots = last_slot - first_slot + 1
    if requested_slots > bar_limit:
        raise ValueError(
            f"requested range contains {requested_slots} bar slots, above the "
            f"{bar_limit}-bar safety limit"
        )

    raw_bytes = _read_exact_bytes(tick_csv, "tick_csv", max_input)
    tick_export = load_mt5_tick_export_csv_bytes(
        raw_bytes, max_tick_count=tick_limit
    )
    if tick_export.export_id != spec.export_id:
        raise SymbolSpecError(
            "tick CSV export_id does not match the symbol-spec snapshot"
        )
    ticks = tick_export.ticks
    if len(ticks) > tick_limit:
        raise ValueError(f"tick_count exceeds the {tick_limit}-tick safety limit")
    _validate_tick_price_grid(ticks, spec)

    duplicate_count = _duplicate_millisecond_count(ticks)
    spec.validate_tick_bounds(
        tick_count=len(ticks),
        first_tick=ticks[0].timestamp,
        last_tick=ticks[-1].timestamp,
        duplicate_millisecond_count=duplicate_count,
    )

    bars = tuple(aggregate_ticks_to_bars(ticks, timeframe_seconds))
    normalized_bytes = serialize_quote_bars_csv(bars)
    if len(normalized_bytes) > _MAX_TICK_INPUT_BYTES:
        raise ValueError("normalized artifact exceeds the hard size safety limit")
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    normalized_sha256 = hashlib.sha256(normalized_bytes).hexdigest()
    spec_sha256 = hashlib.sha256(spec_bytes).hexdigest()
    quality_report = _build_quality_report(
        ticks=ticks,
        bars=bars,
        spec=spec,
        timeframe_seconds=timeframe_seconds,
        weekend_window=weekend_window,
        abnormal_spread_mad_multiplier=abnormal_spread_mad_multiplier,
        max_spread_points=max_spread_points,
        raw_sha256=raw_sha256,
        normalized_sha256=normalized_sha256,
        spec_sha256=spec_sha256,
    )
    quality_bytes = canonical_json_bytes(quality_report) + b"\n"
    if len(quality_bytes) > _MAX_QUALITY_REPORT_BYTES:
        raise ValueError("quality artifact exceeds the hard size safety limit")

    broker_id = safe_dataset_identifier(spec.broker, "broker_company")
    server_id = safe_dataset_identifier(spec.server, "server")
    symbol_id = safe_dataset_identifier(spec.symbol, "symbol")
    source = canonical_json_bytes(
        {
            "exporter_version": spec.string("exporter_version"),
            "label": source_label,
            "platform": "MT5",
            "terminal_build": spec.integer("terminal_build"),
        }
    ).decode("utf-8")
    manifest = DatasetStore(store_root).ingest(
        raw=raw_bytes,
        normalized=normalized_bytes,
        quality=quality_bytes,
        symbol_spec=spec_bytes,
        broker=broker_id,
        server=server_id,
        symbol=symbol_id,
        timeframe=timeframe_label(timeframe_seconds),
        source=source,
        acquired_at=spec.captured_at,
        row_count=len(bars),
        start_time=bars[0].timestamp,
        end_time=bars[-1].timestamp,
    )
    return Phase2IngestionResult(manifest, quality_report, bars)


def _weekend_window_from_quality(report: dict[str, object]) -> WeekendWindow | None:
    analysis = report.get("analysis")
    if not isinstance(analysis, dict):
        raise DatasetIntegrityError("quality analysis must be an object")
    assumptions = analysis.get("assumptions")
    if not isinstance(assumptions, dict):
        raise DatasetIntegrityError("quality assumptions must be an object")
    raw_window = assumptions.get("weekend_window")
    if raw_window is None:
        return None
    expected = {
        "start_weekday",
        "start_second_utc",
        "end_weekday",
        "end_second_utc",
    }
    if not isinstance(raw_window, dict) or set(raw_window) != expected:
        raise DatasetIntegrityError("quality weekend_window is invalid")
    try:
        return WeekendWindow(
            raw_window["start_weekday"],
            raw_window["start_second_utc"],
            raw_window["end_weekday"],
            raw_window["end_second_utc"],
        )
    except (TypeError, ValueError) as exc:
        raise DatasetIntegrityError("quality weekend_window is invalid") from exc


def _quality_decimal(
    container: dict[str, object], key: str, *, maximum: Decimal
) -> Decimal:
    raw = container.get(key)
    if (
        not isinstance(raw, str)
        or _CANONICAL_CONFIG_DECIMAL_RE.fullmatch(raw) is None
    ):
        raise DatasetIntegrityError(f"quality {key} must be decimal text")
    try:
        value = Decimal(raw)
    except Exception as exc:
        raise DatasetIntegrityError(f"quality {key} is invalid") from exc
    if (
        not value.is_finite()
        or value < Decimal("0")
        or value > maximum
        or format(value, "f") != raw
    ):
        raise DatasetIntegrityError(f"quality {key} is invalid")
    return value


def _read_verified_artifact_bytes(
    store: DatasetStore,
    artifact: ArtifactRef,
    label: str,
    *,
    max_bytes: int,
) -> bytes:
    """Bounded-read one artifact and authenticate the exact returned bytes."""

    if artifact.size_bytes > max_bytes:
        raise DatasetIntegrityError(
            f"{label} artifact exceeds semantic-verify safety limit"
        )
    path = store.artifact_path(artifact.path)
    if not path.is_file() or path.is_symlink():
        raise DatasetIntegrityError(f"{label} artifact is missing or not a file")
    digest = hashlib.sha256()
    data = bytearray()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            if len(data) + len(chunk) > artifact.size_bytes:
                raise DatasetIntegrityError(
                    f"{label} artifact changed during integrity verification"
                )
            digest.update(chunk)
            data.extend(chunk)
    immutable = bytes(data)
    if len(immutable) != artifact.size_bytes or digest.hexdigest() != artifact.sha256:
        raise DatasetIntegrityError(
            f"{label} artifact changed after integrity verification"
        )
    return immutable


def verify_phase2_dataset(
    store_or_root: DatasetStore | str | PathLike[str],
    manifest_or_id: DatasetManifest | str,
) -> Phase2VerificationResult:
    """Verify artifact hashes and recompute the Phase 2 semantic contract."""

    store = (
        store_or_root
        if isinstance(store_or_root, DatasetStore)
        else DatasetStore(store_or_root)
    )
    if isinstance(manifest_or_id, str):
        manifest = store.load_manifest(manifest_or_id)
    elif isinstance(manifest_or_id, DatasetManifest):
        manifest = store.load_manifest(manifest_or_id.dataset_id)
        if manifest != manifest_or_id:
            raise DatasetIntegrityError(
                "supplied manifest does not match the stored canonical manifest"
            )
    else:
        raise TypeError("manifest_or_id must be a DatasetManifest or dataset ID")
    if manifest.raw.size_bytes > _MAX_TICK_INPUT_BYTES:
        raise DatasetIntegrityError("raw artifact exceeds semantic-verify safety limit")
    if manifest.normalized.size_bytes > _MAX_TICK_INPUT_BYTES:
        raise DatasetIntegrityError(
            "normalized artifact exceeds semantic-verify safety limit"
        )
    if manifest.quality.size_bytes > _MAX_QUALITY_REPORT_BYTES:
        raise DatasetIntegrityError(
            "quality artifact exceeds semantic-verify safety limit"
        )
    if manifest.symbol_spec.size_bytes > _MAX_SYMBOL_SPEC_BYTES:
        raise DatasetIntegrityError(
            "symbol-spec artifact exceeds semantic-verify safety limit"
        )
    spec_bytes = _read_verified_artifact_bytes(
        store,
        manifest.symbol_spec,
        "symbol-spec",
        max_bytes=_MAX_SYMBOL_SPEC_BYTES,
    )
    spec = load_symbol_spec_csv_bytes(spec_bytes)
    spec.require_usable()
    _validate_symbol_price_grid(spec)
    if spec.integer("tick_count") > _MAX_TICK_COUNT:
        raise DatasetIntegrityError("tick_count exceeds semantic-verify safety limit")
    raw_bytes = _read_verified_artifact_bytes(
        store, manifest.raw, "raw", max_bytes=_MAX_TICK_INPUT_BYTES
    )
    tick_export = load_mt5_tick_export_csv_bytes(
        raw_bytes, max_tick_count=_MAX_TICK_COUNT
    )
    del raw_bytes
    if tick_export.export_id != spec.export_id:
        raise DatasetIntegrityError(
            "tick CSV export_id does not match the symbol-spec snapshot"
        )
    ticks = tick_export.ticks
    _validate_tick_price_grid(ticks, spec)
    spec.validate_tick_bounds(
        tick_count=len(ticks),
        first_tick=ticks[0].timestamp,
        last_tick=ticks[-1].timestamp,
        duplicate_millisecond_count=_duplicate_millisecond_count(ticks),
    )
    timeframe_seconds = timeframe_seconds_from_label(manifest.timeframe)
    if (
        spec.requested_to_exclusive - spec.requested_from
        > timedelta(days=_MAX_RANGE_DAYS)
    ):
        raise DatasetIntegrityError(
            "requested range exceeds semantic-verify safety limit"
        )
    timeframe_msc = timeframe_seconds * 1_000
    requested_slots = (
        (_epoch_milliseconds(spec.requested_to_exclusive) - 1)
        // timeframe_msc
        - _epoch_milliseconds(spec.requested_from) // timeframe_msc
        + 1
    )
    if requested_slots > _MAX_QUALITY_BARS:
        raise DatasetIntegrityError(
            "requested bar slots exceed semantic-verify safety limit"
        )
    bars = tuple(aggregate_ticks_to_bars(ticks, timeframe_seconds))
    normalized_bytes = _read_verified_artifact_bytes(
        store,
        manifest.normalized,
        "normalized",
        max_bytes=_MAX_TICK_INPUT_BYTES,
    )
    if serialize_quote_bars_csv(bars) != normalized_bytes:
        raise DatasetIntegrityError(
            "normalized artifact does not match raw tick aggregation"
        )
    del normalized_bytes
    if (
        manifest.row_count != len(bars)
        or manifest.start_time != bars[0].timestamp
        or manifest.end_time != bars[-1].timestamp
        or manifest.acquired_at != spec.captured_at
    ):
        raise DatasetIntegrityError("manifest row/time metadata is inconsistent")
    expected_ids = (
        safe_dataset_identifier(spec.broker, "broker_company"),
        safe_dataset_identifier(spec.server, "server"),
        safe_dataset_identifier(spec.symbol, "symbol"),
    )
    if (manifest.broker, manifest.server, manifest.symbol) != expected_ids:
        raise DatasetIntegrityError("manifest broker/server/symbol is inconsistent")

    quality_bytes = _read_verified_artifact_bytes(
        store,
        manifest.quality,
        "quality",
        max_bytes=_MAX_QUALITY_REPORT_BYTES,
    )
    try:
        source = json.loads(
            manifest.source,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError(f"invalid JSON constant: {value}")
            ),
        )
    except (ValueError, json.JSONDecodeError) as exc:
        raise DatasetIntegrityError("manifest source is not canonical JSON") from exc
    if (
        not isinstance(source, dict)
        or set(source)
        != {"exporter_version", "label", "platform", "terminal_build"}
        or canonical_json_bytes(source).decode("utf-8") != manifest.source
        or source["platform"] != "MT5"
        or source["exporter_version"] != spec.string("exporter_version")
        or source["terminal_build"] != spec.integer("terminal_build")
        or not _valid_source_label(source["label"])
    ):
        raise DatasetIntegrityError("manifest source provenance is inconsistent")

    try:
        decoded = json.loads(
            quality_bytes,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError(f"invalid JSON constant: {value}")
            ),
        )
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise DatasetIntegrityError("quality artifact is not strict JSON") from exc
    if not isinstance(decoded, dict):
        raise DatasetIntegrityError("quality artifact must be a JSON object")
    quality_report: dict[str, object] = decoded
    analysis = quality_report.get("analysis")
    if not isinstance(analysis, dict):
        raise DatasetIntegrityError("quality analysis must be an object")
    assumptions = analysis.get("assumptions")
    spread = analysis.get("spread")
    if not isinstance(assumptions, dict) or not isinstance(spread, dict):
        raise DatasetIntegrityError("quality assumptions/spread shape is invalid")
    mad_multiplier = _quality_decimal(
        assumptions,
        "abnormal_spread_mad_multiplier",
        maximum=_MAX_MAD_MULTIPLIER,
    )
    max_spread_points = _quality_decimal(
        spread,
        "absolute_limit_points",
        maximum=_MAX_SPREAD_POINTS,
    )
    expected_quality = _build_quality_report(
        ticks=ticks,
        bars=bars,
        spec=spec,
        timeframe_seconds=timeframe_seconds,
        weekend_window=_weekend_window_from_quality(quality_report),
        abnormal_spread_mad_multiplier=mad_multiplier,
        max_spread_points=max_spread_points,
        raw_sha256=manifest.raw.sha256,
        normalized_sha256=manifest.normalized.sha256,
        spec_sha256=manifest.symbol_spec.sha256,
        tool_version=manifest.tool_version,
    )
    if quality_report != expected_quality:
        raise DatasetIntegrityError(
            "quality artifact does not match recomputed Phase 2 semantics"
        )
    if quality_bytes != canonical_json_bytes(expected_quality) + b"\n":
        raise DatasetIntegrityError("quality artifact is not canonically serialized")
    return Phase2VerificationResult(manifest, quality_report, bars)
