"""Strict MT5 Bid/Ask tick ingestion, UTC bars, and quality analysis.

The module is deliberately broker-schedule agnostic.  Gaps are classified as
weekend gaps only when the caller supplies an explicit weekly closed window;
without one, every missing populated-bar interval is conservatively reported
as unexpected.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import StringIO
from math import ceil
from os import PathLike
from pathlib import Path
import re
from typing import Iterable

from fx_autotrade.data import QuoteBar
from fx_autotrade.decimal_context import fixed_decimal_context


MT5_TICK_CSV_COLUMNS = (
    "timestamp_msc",
    "timestamp_utc",
    "bid",
    "ask",
    "flags",
)
MT5_EXPORT_ID_ROW_KEY = "fx_autotrade_export_id"

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SECONDS_PER_DAY = 86_400
_SECONDS_PER_WEEK = 7 * _SECONDS_PER_DAY
_MAX_WEEKEND_WINDOW_SECONDS = 3 * _SECONDS_PER_DAY
_ZERO = Decimal("0")
_MAX_DETAIL_ITEMS = 1_000
_CANONICAL_UNSIGNED_INTEGER_RE = re.compile(r"(?:0|[1-9][0-9]{0,18})\Z")
_CANONICAL_PRICE_RE = re.compile(
    r"(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,18})?\Z"
)
_EXPORT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_MAX_TICK_CSV_LINE_CHARS = 512


def _datetime_from_msc(timestamp_msc: int) -> datetime:
    try:
        return _EPOCH_UTC + timedelta(milliseconds=timestamp_msc)
    except OverflowError as error:
        raise ValueError("timestamp_msc is outside the supported UTC range") from error


def _utc_text(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_timestamp_utc(raw_value: str) -> datetime:
    value = raw_value[:-1] + "+00:00" if raw_value.endswith("Z") else raw_value
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"invalid ISO timestamp_utc: {raw_value!r}") from error
    if timestamp.tzinfo is None or timestamp.utcoffset() != timedelta(0):
        raise ValueError("timestamp_utc must be timezone-aware UTC")
    return timestamp


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def _positive_timeframe_seconds(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("timeframe_seconds must be a whole number of seconds")
    if value <= 0:
        raise ValueError("timeframe_seconds must be positive")
    return value


@dataclass(frozen=True, slots=True)
class MT5Tick:
    """One MT5 informational tick in original source order."""

    timestamp_msc: int
    bid: Decimal
    ask: Decimal
    flags: int

    def __post_init__(self) -> None:
        if isinstance(self.timestamp_msc, bool) or not isinstance(
            self.timestamp_msc, int
        ):
            raise TypeError("timestamp_msc must be an integer")
        if self.timestamp_msc < 0:
            raise ValueError("timestamp_msc must be non-negative")
        _datetime_from_msc(self.timestamp_msc)

        if isinstance(self.flags, bool) or not isinstance(self.flags, int):
            raise TypeError("flags must be an integer")
        if self.flags < 0:
            raise ValueError("flags must be non-negative")

        for name in ("bid", "ask"):
            value = getattr(self, name)
            if not isinstance(value, Decimal):
                raise TypeError(f"{name} must be a Decimal")
            if not value.is_finite() or value <= _ZERO:
                raise ValueError(f"{name} must be finite and positive")
        if self.ask < self.bid:
            raise ValueError("ask must be greater than or equal to bid")

    @property
    def timestamp(self) -> datetime:
        """Return the tick timestamp as a timezone-aware UTC datetime."""

        return _datetime_from_msc(self.timestamp_msc)

    @property
    def timestamp_utc(self) -> datetime:
        """Alias matching the exporter column name."""

        return self.timestamp

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid


@dataclass(frozen=True, slots=True)
class MT5TickExport:
    """A bound MT5 tick export envelope and its source-ordered ticks."""

    export_id: str
    ticks: tuple[MT5Tick, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.export_id, str) or _EXPORT_ID_RE.fullmatch(
            self.export_id
        ) is None:
            raise ValueError("export_id must be a safe canonical identifier")
        validate_mt5_ticks(self.ticks)


@dataclass(frozen=True, slots=True)
class WeekendWindow:
    """Explicit recurring UTC closed interval used for gap classification.

    Weekdays follow :meth:`datetime.weekday` (Monday is 0, Sunday is 6).
    Seconds are offsets from 00:00:00 UTC in the range 0 through 86,399.  The
    interval is half-open and may wrap across the end of the week.  For
    example, Saturday 00:00 through Monday 00:00 is represented as
    ``WeekendWindow(5, 0, 0, 0)``.
    """

    start_weekday: int
    start_second_utc: int
    end_weekday: int
    end_second_utc: int

    def __post_init__(self) -> None:
        for name in ("start_weekday", "end_weekday"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if not 0 <= value <= 6:
                raise ValueError(f"{name} must be between 0 and 6")
        for name in ("start_second_utc", "end_second_utc"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if not 0 <= value < _SECONDS_PER_DAY:
                raise ValueError(f"{name} must be between 0 and 86399")
        if self._start_position == self._end_position:
            raise ValueError("weekend window start and end must differ")
        if self.duration_seconds > _MAX_WEEKEND_WINDOW_SECONDS:
            raise ValueError("weekend window must not exceed 72 hours")

    @property
    def _start_position(self) -> int:
        return self.start_weekday * _SECONDS_PER_DAY + self.start_second_utc

    @property
    def _end_position(self) -> int:
        return self.end_weekday * _SECONDS_PER_DAY + self.end_second_utc

    @property
    def duration_seconds(self) -> int:
        return (self._end_position - self._start_position) % _SECONDS_PER_WEEK

    def contains_bar(self, start: datetime, duration_seconds: int) -> bool:
        """Return whether the complete half-open bar lies in the closed window."""

        if start.tzinfo is None or start.utcoffset() != timedelta(0):
            raise ValueError("bar start must be timezone-aware UTC")
        position = (
            start.weekday() * _SECONDS_PER_DAY
            + start.hour * 3_600
            + start.minute * 60
            + start.second
        )
        offset = (position - self._start_position) % _SECONDS_PER_WEEK
        return offset < self.duration_seconds and duration_seconds <= (
            self.duration_seconds - offset
        )

    def to_json(self) -> dict[str, int]:
        return {
            "start_weekday": self.start_weekday,
            "start_second_utc": self.start_second_utc,
            "end_weekday": self.end_weekday,
            "end_second_utc": self.end_second_utc,
        }


def validate_mt5_ticks(
    ticks: Iterable[MT5Tick], *, require_nonempty: bool = True
) -> tuple[MT5Tick, ...]:
    """Validate source order, allowing equal millisecond timestamps."""

    ordered = tuple(ticks)
    previous_timestamp: int | None = None
    for index, tick in enumerate(ordered):
        if not isinstance(tick, MT5Tick):
            raise TypeError(f"ticks[{index}] must be an MT5Tick")
        if previous_timestamp is not None and tick.timestamp_msc < previous_timestamp:
            raise ValueError("tick timestamps must be non-decreasing")
        previous_timestamp = tick.timestamp_msc
    if require_nonempty and not ordered:
        raise ValueError("MT5 tick data must not be empty")
    return ordered


def _parse_mt5_ticks_csv_text(
    text: str, *, max_tick_count: int | None = None
) -> MT5TickExport:
    """Parse already-decoded CSV text using the single strict MT5 parser."""

    if max_tick_count is not None:
        if isinstance(max_tick_count, bool) or not isinstance(max_tick_count, int):
            raise TypeError("max_tick_count must be an integer or None")
        if max_tick_count <= 0:
            raise ValueError("max_tick_count must be positive")

    if '"' in text:
        raise ValueError("MT5 tick CSV must not contain quoted fields")
    physical_line_length = 0
    for character in text:
        if character in "\r\n":
            physical_line_length = 0
            continue
        physical_line_length += 1
        if physical_line_length > _MAX_TICK_CSV_LINE_CHARS:
            raise ValueError("MT5 tick CSV physical line exceeds safety limit")

    ticks: list[MT5Tick] = []
    with StringIO(text, newline="") as handle:
        reader = csv.reader(handle)
        try:
            export_id_row = next(reader)
            header = next(reader)
        except StopIteration as error:
            raise ValueError("MT5 tick CSV must not be empty") from error
        if (
            len(export_id_row) != 2
            or export_id_row[0] != MT5_EXPORT_ID_ROW_KEY
            or _EXPORT_ID_RE.fullmatch(export_id_row[1]) is None
        ):
            raise ValueError(
                "MT5 tick CSV must start with a canonical export_id binding row"
            )
        if tuple(header) != MT5_TICK_CSV_COLUMNS:
            raise ValueError(
                "CSV columns must exactly be: " + ",".join(MT5_TICK_CSV_COLUMNS)
            )

        previous_timestamp: int | None = None
        for row_number, row in enumerate(reader, start=3):
            if max_tick_count is not None and len(ticks) >= max_tick_count:
                raise ValueError(
                    f"tick_count exceeds the {max_tick_count}-tick safety limit"
                )
            if len(row) != len(MT5_TICK_CSV_COLUMNS):
                raise ValueError(
                    f"row {row_number}: expected {len(MT5_TICK_CSV_COLUMNS)} "
                    f"columns, got {len(row)}"
                )
            if any(cell != cell.strip() for cell in row):
                raise ValueError(
                    f"row {row_number}: surrounding whitespace is not canonical"
                )
            values = row
            if any(not value for value in values):
                raise ValueError(f"row {row_number}: fields must not be empty")
            if (
                _CANONICAL_UNSIGNED_INTEGER_RE.fullmatch(values[0]) is None
                or _CANONICAL_PRICE_RE.fullmatch(values[2]) is None
                or _CANONICAL_PRICE_RE.fullmatch(values[3]) is None
                or _CANONICAL_UNSIGNED_INTEGER_RE.fullmatch(values[4]) is None
            ):
                raise ValueError(
                    f"row {row_number}: numeric fields must use canonical decimal text"
                )
            try:
                tick = MT5Tick(
                    timestamp_msc=int(values[0]),
                    bid=Decimal(values[2]),
                    ask=Decimal(values[3]),
                    flags=int(values[4]),
                )
                timestamp_utc = _parse_timestamp_utc(values[1])
            except (TypeError, ValueError, InvalidOperation) as error:
                raise ValueError(f"row {row_number}: {error}") from error
            if timestamp_utc != tick.timestamp or values[1] != _utc_text(tick.timestamp):
                raise ValueError(
                    f"row {row_number}: timestamp_utc must canonically match timestamp_msc"
                )
            if (
                previous_timestamp is not None
                and tick.timestamp_msc < previous_timestamp
            ):
                raise ValueError(
                    f"row {row_number}: tick timestamps must be non-decreasing"
                )
            ticks.append(tick)
            previous_timestamp = tick.timestamp_msc

    return MT5TickExport(export_id_row[1], tuple(ticks))


def load_mt5_tick_export_csv_bytes(
    data: bytes, *, max_tick_count: int | None = None
) -> MT5TickExport:
    """Load the strict export envelope and ticks from exact source bytes."""

    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("MT5 tick CSV data must be valid UTF-8") from error
    return _parse_mt5_ticks_csv_text(text, max_tick_count=max_tick_count)


def load_mt5_ticks_csv_bytes(
    data: bytes, *, max_tick_count: int | None = None
) -> list[MT5Tick]:
    """Load strict MT5 tick CSV bytes without sorting or deduplicating them.

    Callers that hash or archive an input can pass those exact same bytes here,
    avoiding a second path read between provenance capture and parsing.  UTF-8
    with or without an initial byte-order mark is accepted.
    """

    return list(
        load_mt5_tick_export_csv_bytes(
            data, max_tick_count=max_tick_count
        ).ticks
    )


def load_mt5_ticks_csv(
    path: str | PathLike[str], *, max_tick_count: int | None = None
) -> list[MT5Tick]:
    """Load a strict UTF-8 MT5 tick CSV without sorting or deduplicating it."""

    return load_mt5_ticks_csv_bytes(
        Path(path).read_bytes(), max_tick_count=max_tick_count
    )


@dataclass(slots=True)
class _BarAccumulator:
    timestamp_msc: int
    bid_open: Decimal
    bid_high: Decimal
    bid_low: Decimal
    bid_close: Decimal
    ask_open: Decimal
    ask_high: Decimal
    ask_low: Decimal
    ask_close: Decimal

    @classmethod
    def from_tick(cls, timestamp_msc: int, tick: MT5Tick) -> _BarAccumulator:
        return cls(
            timestamp_msc=timestamp_msc,
            bid_open=tick.bid,
            bid_high=tick.bid,
            bid_low=tick.bid,
            bid_close=tick.bid,
            ask_open=tick.ask,
            ask_high=tick.ask,
            ask_low=tick.ask,
            ask_close=tick.ask,
        )

    def update(self, tick: MT5Tick) -> None:
        self.bid_high = max(self.bid_high, tick.bid)
        self.bid_low = min(self.bid_low, tick.bid)
        self.bid_close = tick.bid
        self.ask_high = max(self.ask_high, tick.ask)
        self.ask_low = min(self.ask_low, tick.ask)
        self.ask_close = tick.ask

    def to_bar(self) -> QuoteBar:
        return QuoteBar(
            timestamp=_datetime_from_msc(self.timestamp_msc),
            bid_open=self.bid_open,
            bid_high=self.bid_high,
            bid_low=self.bid_low,
            bid_close=self.bid_close,
            ask_open=self.ask_open,
            ask_high=self.ask_high,
            ask_low=self.ask_low,
            ask_close=self.ask_close,
        )


def aggregate_ticks_to_bars(
    ticks: Iterable[MT5Tick], timeframe_seconds: int
) -> list[QuoteBar]:
    """Aggregate source-ordered ticks into populated epoch-aligned UTC bars."""

    timeframe = _positive_timeframe_seconds(timeframe_seconds)
    ordered = validate_mt5_ticks(ticks)
    timeframe_msc = timeframe * 1_000

    bars: list[QuoteBar] = []
    current: _BarAccumulator | None = None
    for tick in ordered:
        bucket_msc = (tick.timestamp_msc // timeframe_msc) * timeframe_msc
        if current is None or current.timestamp_msc != bucket_msc:
            if current is not None:
                bars.append(current.to_bar())
            current = _BarAccumulator.from_tick(bucket_msc, tick)
        else:
            current.update(tick)
    if current is not None:
        bars.append(current.to_bar())
    return bars


def _median_decimal(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / Decimal(2)


def _p95_nearest_rank(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    return ordered[ceil(Decimal("0.95") * len(ordered)) - 1]


def _timedelta_whole_seconds(value: timedelta) -> int:
    return value.days * _SECONDS_PER_DAY + value.seconds


def analyze_tick_quality(
    ticks: Iterable[MT5Tick],
    timeframe_seconds: int,
    *,
    weekend_window: WeekendWindow | None = None,
    abnormal_spread_mad_multiplier: Decimal = Decimal("6"),
) -> dict[str, object]:
    """Return a deterministic, strict-JSON-safe tick and bar quality report.

    Abnormally wide spreads are values strictly above
    ``median + multiplier * median_absolute_deviation``.  The p95 statistic is
    the nearest-rank sample percentile.  If no ``weekend_window`` is supplied,
    no broker session is guessed and all bar gaps are classified unexpected.
    """

    timeframe = _positive_timeframe_seconds(timeframe_seconds)
    if not isinstance(abnormal_spread_mad_multiplier, Decimal):
        raise TypeError("abnormal_spread_mad_multiplier must be a Decimal")
    if (
        not abnormal_spread_mad_multiplier.is_finite()
        or abnormal_spread_mad_multiplier < _ZERO
    ):
        raise ValueError(
            "abnormal_spread_mad_multiplier must be finite and non-negative"
        )
    if weekend_window is not None and not isinstance(weekend_window, WeekendWindow):
        raise TypeError("weekend_window must be a WeekendWindow or None")

    ordered = validate_mt5_ticks(ticks)
    bars = aggregate_ticks_to_bars(ordered, timeframe)

    duplicate_items: list[dict[str, int]] = []
    duplicate_timestamp_count = 0
    duplicate_tick_count = 0
    run_timestamp = ordered[0].timestamp_msc
    run_count = 0
    for tick in ordered:
        if tick.timestamp_msc == run_timestamp:
            run_count += 1
            continue
        if run_count > 1:
            duplicate_timestamp_count += 1
            duplicate_tick_count += run_count - 1
            if len(duplicate_items) < _MAX_DETAIL_ITEMS:
                duplicate_items.append(
                    {"timestamp_msc": run_timestamp, "occurrences": run_count}
                )
        run_timestamp = tick.timestamp_msc
        run_count = 1
    if run_count > 1:
        duplicate_timestamp_count += 1
        duplicate_tick_count += run_count - 1
        if len(duplicate_items) < _MAX_DETAIL_ITEMS:
            duplicate_items.append(
                {"timestamp_msc": run_timestamp, "occurrences": run_count}
            )

    gap_items: list[dict[str, object]] = []
    gap_count = 0
    weekend_missing_total = 0
    unexpected_missing_total = 0
    for previous, current in zip(bars, bars[1:]):
        difference_seconds = _timedelta_whole_seconds(
            current.timestamp - previous.timestamp
        )
        missing_count = difference_seconds // timeframe - 1
        if missing_count <= 0:
            continue

        weekend_missing = 0
        unexpected_missing = 0
        first_missing = previous.timestamp + timedelta(seconds=timeframe)
        for offset in range(missing_count):
            missing_start = first_missing + timedelta(seconds=offset * timeframe)
            is_weekend = (
                weekend_window is not None
                and weekend_window.contains_bar(missing_start, timeframe)
            )
            if is_weekend:
                weekend_missing += 1
            else:
                unexpected_missing += 1
        classification = "weekend" if unexpected_missing == 0 else "unexpected"
        gap_count += 1
        weekend_missing_total += weekend_missing
        unexpected_missing_total += unexpected_missing
        if len(gap_items) < _MAX_DETAIL_ITEMS:
            gap_items.append(
                {
                    "previous_bar_utc": _utc_text(previous.timestamp),
                    "next_bar_utc": _utc_text(current.timestamp),
                    "first_missing_bar_utc": _utc_text(first_missing),
                    "missing_bar_count": missing_count,
                    "weekend_missing_bar_count": weekend_missing,
                    "unexpected_missing_bar_count": unexpected_missing,
                    "classification": classification,
                }
            )

    with fixed_decimal_context():
        spreads = [tick.ask - tick.bid for tick in ordered]
        median = _median_decimal(spreads)
        deviations = [abs(spread - median) for spread in spreads]
        mad = _median_decimal(deviations)
        abnormal_threshold = (
            median + abnormal_spread_mad_multiplier * mad
        )
        abnormal_items: list[dict[str, object]] = []
        abnormal_tick_count = 0
        for index, (tick, spread) in enumerate(zip(ordered, spreads)):
            if spread <= abnormal_threshold:
                continue
            abnormal_tick_count += 1
            if len(abnormal_items) < _MAX_DETAIL_ITEMS:
                abnormal_items.append(
                    {
                        "tick_index": index,
                        "timestamp_msc": tick.timestamp_msc,
                        "timestamp_utc": _utc_text(tick.timestamp),
                        "spread": _decimal_text(spread),
                    }
                )
        spread_report: dict[str, object] = {
            "min": _decimal_text(min(spreads)),
            "median": _decimal_text(median),
            "p95": _decimal_text(_p95_nearest_rank(spreads)),
            "max": _decimal_text(max(spreads)),
            "median_absolute_deviation": _decimal_text(mad),
            "abnormal_threshold": _decimal_text(abnormal_threshold),
            "abnormal_tick_count": abnormal_tick_count,
            "reported_abnormal_tick_count": len(abnormal_items),
            "abnormal_ticks_truncated": abnormal_tick_count > len(abnormal_items),
            "abnormal_ticks": abnormal_items,
            "method": "spread > median + multiplier * MAD; p95 nearest-rank",
        }

    return {
        "row_count": len(ordered),
        "tick_count": len(ordered),
        "populated_bar_count": len(bars),
        "time_bounds": {
            "first_timestamp_msc": ordered[0].timestamp_msc,
            "last_timestamp_msc": ordered[-1].timestamp_msc,
            "first_utc": _utc_text(ordered[0].timestamp),
            "last_utc": _utc_text(ordered[-1].timestamp),
        },
        "duplicate_timestamps": {
            "duplicate_timestamp_count": duplicate_timestamp_count,
            "duplicate_row_count": duplicate_tick_count,
            "timestamp_count": duplicate_timestamp_count,
            "duplicate_tick_count": duplicate_tick_count,
            "reported_item_count": len(duplicate_items),
            "items_truncated": duplicate_timestamp_count > len(duplicate_items),
            "items": duplicate_items,
        },
        "gaps": {
            "gap_count": gap_count,
            "missing_bar_count": weekend_missing_total + unexpected_missing_total,
            "weekend_missing_bar_count": weekend_missing_total,
            "unexpected_missing_bar_count": unexpected_missing_total,
            "reported_item_count": len(gap_items),
            "items_truncated": gap_count > len(gap_items),
            "items": gap_items,
        },
        "spread": spread_report,
        "assumptions": {
            "timeframe_seconds": timeframe,
            "bar_alignment": "Unix epoch UTC",
            "weekend_window": (
                weekend_window.to_json() if weekend_window is not None else None
            ),
            "without_weekend_window": "all gaps are unexpected",
            "abnormal_spread_mad_multiplier": _decimal_text(
                abnormal_spread_mad_multiplier
            ),
        },
    }


# Concise aliases for callers that already know the input is MT5 tick data.
load_ticks_csv = load_mt5_ticks_csv
aggregate_ticks = aggregate_ticks_to_bars
quality_report = analyze_tick_quality
