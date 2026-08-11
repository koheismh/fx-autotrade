"""Strict parsing and validation for Phase 2 MT5 symbol snapshots."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import StringIO
from os import PathLike
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping


SPEC_CSV_COLUMNS = ("key", "type", "value", "status", "error_code")

SPEC_FIELD_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "schema_version": "string",
        "exporter_version": "string",
        "export_id": "string",
        "captured_at_utc": "datetime",
        "broker_company": "string",
        "server": "string",
        "symbol": "string",
        "digits": "integer",
        "point": "double",
        "tick_size": "double",
        "tick_value": "double",
        "tick_value_profit": "double",
        "tick_value_loss": "double",
        "contract_size": "double",
        "volume_min": "double",
        "volume_step": "double",
        "volume_max": "double",
        "margin_initial": "double",
        "margin_maintenance": "double",
        "currency_base": "string",
        "currency_profit": "string",
        "currency_margin": "string",
        "swap_mode": "integer",
        "swap_long": "double",
        "swap_short": "double",
        "swap_rollover3days": "integer",
        "trade_mode": "integer",
        "filling_mode": "integer",
        "expiration_mode": "integer",
        "stops_level": "integer",
        "freeze_level": "integer",
        "requested_from_utc": "datetime",
        "requested_to_exclusive_utc": "datetime",
        "tick_count": "integer",
        "invalid_bid_ask_count": "integer",
        "inverted_spread_count": "integer",
        "duplicate_millisecond_count": "integer",
        "first_tick_utc": "datetime",
        "last_tick_utc": "datetime",
        "terminal_build": "integer",
    }
)

SPEC_KEYS = tuple(SPEC_FIELD_TYPES)
_CANONICAL_DOUBLE_RE = re.compile(r"-?(?:0|[1-9][0-9]*)\.[0-9]{16}\Z")
_EXPORT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_MAX_SPEC_CSV_LINE_CHARS = 4_096


class SymbolSpecError(ValueError):
    """Raised when an MT5 symbol snapshot is incomplete or inconsistent."""


SpecValue = str | int | Decimal | datetime | None


@dataclass(frozen=True, slots=True)
class SymbolSpecEntry:
    key: str
    value_type: str
    value: SpecValue
    status: str
    error_code: int


@dataclass(frozen=True, slots=True)
class SymbolSpecSnapshot:
    """One ordered, immutable MT5 symbol/export snapshot."""

    entries: tuple[SymbolSpecEntry, ...]

    def __post_init__(self) -> None:
        if tuple(entry.key for entry in self.entries) != SPEC_KEYS:
            raise SymbolSpecError("symbol-spec keys or row order do not match schema")

    def entry(self, key: str) -> SymbolSpecEntry:
        try:
            index = SPEC_KEYS.index(key)
        except ValueError as error:
            raise KeyError(key) from error
        return self.entries[index]

    def _required(self, key: str, expected_type: type[SpecValue]) -> SpecValue:
        entry = self.entry(key)
        if entry.status != "ok" or entry.value is None:
            raise SymbolSpecError(
                f"required symbol-spec field {key!r} is unavailable "
                f"(error_code={entry.error_code})"
            )
        if not isinstance(entry.value, expected_type):
            raise SymbolSpecError(f"symbol-spec field {key!r} has the wrong type")
        return entry.value

    def string(self, key: str) -> str:
        return self._required(key, str)  # type: ignore[return-value]

    def integer(self, key: str) -> int:
        value = self._required(key, int)
        if isinstance(value, bool):  # Defensive: bool is an int subclass.
            raise SymbolSpecError(f"symbol-spec field {key!r} has the wrong type")
        return value  # type: ignore[return-value]

    def decimal(self, key: str) -> Decimal:
        return self._required(key, Decimal)  # type: ignore[return-value]

    def timestamp(self, key: str) -> datetime:
        return self._required(key, datetime)  # type: ignore[return-value]

    @property
    def broker(self) -> str:
        return self.string("broker_company")

    @property
    def server(self) -> str:
        return self.string("server")

    @property
    def symbol(self) -> str:
        return self.string("symbol")

    @property
    def captured_at(self) -> datetime:
        return self.timestamp("captured_at_utc")

    @property
    def export_id(self) -> str:
        return self.string("export_id")

    @property
    def requested_from(self) -> datetime:
        return self.timestamp("requested_from_utc")

    @property
    def requested_to_exclusive(self) -> datetime:
        return self.timestamp("requested_to_exclusive_utc")

    def require_usable(self) -> None:
        """Reject incomplete snapshots or exports unsafe for research use."""

        failed = [entry.key for entry in self.entries if entry.status != "ok"]
        if failed:
            raise SymbolSpecError(
                "symbol-spec contains unavailable fields: " + ", ".join(failed)
            )
        if self.string("schema_version") != "2":
            raise SymbolSpecError("unsupported symbol-spec schema_version")
        for key in (
            "broker_company",
            "server",
            "symbol",
            "currency_base",
            "currency_profit",
            "currency_margin",
            "exporter_version",
            "export_id",
        ):
            value = self.string(key)
            if (
                not value
                or value != value.strip()
                or any(ord(character) < 32 for character in value)
            ):
                raise SymbolSpecError(f"symbol-spec field {key!r} must be non-empty")
        if _EXPORT_ID_RE.fullmatch(self.export_id) is None:
            raise SymbolSpecError("export_id must be a safe canonical identifier")

        digits = self.integer("digits")
        if not 0 <= digits <= 18:
            raise SymbolSpecError("digits must be between 0 and 18")
        for key in (
            "point",
            "tick_size",
            "contract_size",
            "volume_min",
            "volume_step",
            "volume_max",
        ):
            if self.decimal(key) <= 0:
                raise SymbolSpecError(f"{key} must be positive")
        for key in (
            "tick_value",
            "tick_value_profit",
            "tick_value_loss",
            "margin_initial",
            "margin_maintenance",
        ):
            if self.decimal(key) < 0:
                raise SymbolSpecError(f"{key} must be non-negative")
        if self.decimal("volume_min") > self.decimal("volume_max"):
            raise SymbolSpecError("volume_min must not exceed volume_max")

        for key in (
            "swap_mode",
            "trade_mode",
            "filling_mode",
            "expiration_mode",
            "stops_level",
            "freeze_level",
            "invalid_bid_ask_count",
            "inverted_spread_count",
            "duplicate_millisecond_count",
        ):
            if self.integer(key) < 0:
                raise SymbolSpecError(f"{key} must be non-negative")
        if not 0 <= self.integer("swap_rollover3days") <= 6:
            raise SymbolSpecError("swap_rollover3days must be between 0 and 6")
        if self.integer("terminal_build") <= 0:
            raise SymbolSpecError("terminal_build must be positive")
        if self.integer("tick_count") <= 0:
            raise SymbolSpecError("tick_count must be positive")
        if self.integer("invalid_bid_ask_count") != 0:
            raise SymbolSpecError("export contains invalid Bid/Ask ticks")
        if self.integer("inverted_spread_count") != 0:
            raise SymbolSpecError("export contains inverted spreads")

        requested_from = self.requested_from
        requested_to = self.requested_to_exclusive
        first_tick = self.timestamp("first_tick_utc")
        last_tick = self.timestamp("last_tick_utc")
        if requested_from >= requested_to:
            raise SymbolSpecError("requested tick range must be non-empty")
        if not requested_from <= first_tick <= last_tick < requested_to:
            raise SymbolSpecError("tick bounds are outside the requested range")
        if self.captured_at < last_tick:
            raise SymbolSpecError("captured_at_utc must not precede the last tick")

    def validate_tick_bounds(
        self,
        *,
        tick_count: int,
        first_tick: datetime,
        last_tick: datetime,
        duplicate_millisecond_count: int,
    ) -> None:
        """Cross-check parsed tick facts against exporter-reported facts."""

        self.require_usable()
        observed = {
            "tick_count": tick_count,
            "first_tick_utc": first_tick,
            "last_tick_utc": last_tick,
            "duplicate_millisecond_count": duplicate_millisecond_count,
        }
        expected = {
            "tick_count": self.integer("tick_count"),
            "first_tick_utc": self.timestamp("first_tick_utc"),
            "last_tick_utc": self.timestamp("last_tick_utc"),
            "duplicate_millisecond_count": self.integer(
                "duplicate_millisecond_count"
            ),
        }
        if observed != expected:
            raise SymbolSpecError(
                "tick CSV facts do not match the bound symbol-spec snapshot"
            )

    def to_json_safe(self) -> dict[str, object]:
        values: dict[str, object] = {}
        errors: dict[str, int] = {}
        for entry in self.entries:
            if entry.status == "error":
                values[entry.key] = None
                errors[entry.key] = entry.error_code
            elif isinstance(entry.value, Decimal):
                values[entry.key] = format(entry.value, "f")
            elif isinstance(entry.value, datetime):
                values[entry.key] = _format_utc(entry.value)
            else:
                values[entry.key] = entry.value
        return {"values": values, "errors": errors}


def _format_utc(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise SymbolSpecError("datetime values must be timezone-aware UTC")
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_datetime(value: str) -> datetime:
    if not value.endswith("Z"):
        raise SymbolSpecError("datetime value must use canonical UTC Z format")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise SymbolSpecError("invalid datetime value") from error
    if _format_utc(parsed) != value:
        raise SymbolSpecError("datetime value must have millisecond precision")
    return parsed


def _parse_value(value_type: str, raw_value: str) -> SpecValue:
    if value_type == "string":
        return raw_value
    if value_type == "datetime":
        return _parse_datetime(raw_value)
    if value_type == "integer":
        try:
            value = int(raw_value)
        except ValueError as error:
            raise SymbolSpecError("invalid integer value") from error
        if str(value) != raw_value:
            raise SymbolSpecError("integer value must use canonical decimal format")
        return value
    if value_type == "double":
        if _CANONICAL_DOUBLE_RE.fullmatch(raw_value) is None:
            raise SymbolSpecError(
                "double value must use fixed 16-decimal canonical format"
            )
        try:
            value = Decimal(raw_value)
        except InvalidOperation as error:
            raise SymbolSpecError("invalid double value") from error
        if not value.is_finite():
            raise SymbolSpecError("double value must be finite")
        return value
    raise SymbolSpecError(f"unsupported symbol-spec type: {value_type}")


def parse_symbol_spec_csv_text(text: str) -> SymbolSpecSnapshot:
    if not isinstance(text, str):
        raise TypeError("symbol-spec text must be a string")
    for line in text.splitlines():
        if len(line) > _MAX_SPEC_CSV_LINE_CHARS:
            raise SymbolSpecError("symbol-spec CSV physical line exceeds safety limit")
        if line.count('"') % 2:
            raise SymbolSpecError(
                "symbol-spec CSV quoted fields must not span physical lines"
            )
    reader = csv.reader(StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration as error:
        raise SymbolSpecError("symbol-spec CSV must not be empty") from error
    if tuple(header) != SPEC_CSV_COLUMNS:
        raise SymbolSpecError(
            "symbol-spec columns must exactly be: " + ",".join(SPEC_CSV_COLUMNS)
        )

    entries: list[SymbolSpecEntry] = []
    for row_number, row in enumerate(reader, start=2):
        if len(row) != len(SPEC_CSV_COLUMNS):
            raise SymbolSpecError(
                f"row {row_number}: expected {len(SPEC_CSV_COLUMNS)} columns"
            )
        key, value_type, raw_value, status, raw_error_code = row
        if key != key.strip() or value_type != value_type.strip():
            raise SymbolSpecError(f"row {row_number}: key/type whitespace is invalid")
        if status not in {"ok", "error"}:
            raise SymbolSpecError(f"row {row_number}: invalid status")
        try:
            error_code = int(raw_error_code)
        except ValueError as error:
            raise SymbolSpecError(f"row {row_number}: invalid error_code") from error
        if error_code < 0 or str(error_code) != raw_error_code:
            raise SymbolSpecError(f"row {row_number}: invalid error_code")
        expected_type = SPEC_FIELD_TYPES.get(key)
        if expected_type is None or expected_type != value_type:
            raise SymbolSpecError(f"row {row_number}: unexpected key or type")
        if status == "ok":
            if error_code != 0 or raw_value == "":
                raise SymbolSpecError(
                    f"row {row_number}: ok fields require a value and error_code 0"
                )
            try:
                parsed_value = _parse_value(value_type, raw_value)
            except SymbolSpecError as error:
                raise SymbolSpecError(f"row {row_number}: {error}") from error
        else:
            if raw_value != "":
                raise SymbolSpecError(f"row {row_number}: error fields must be empty")
            parsed_value = None
        entries.append(
            SymbolSpecEntry(key, value_type, parsed_value, status, error_code)
        )

    snapshot = SymbolSpecSnapshot(tuple(entries))
    return snapshot


def load_symbol_spec_csv_bytes(data: bytes) -> SymbolSpecSnapshot:
    if not isinstance(data, bytes):
        raise TypeError("symbol-spec data must be bytes")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise SymbolSpecError("symbol-spec CSV must be valid UTF-8") from error
    return parse_symbol_spec_csv_text(text)


def load_symbol_spec_csv(path: str | PathLike[str]) -> SymbolSpecSnapshot:
    return load_symbol_spec_csv_bytes(Path(path).read_bytes())
