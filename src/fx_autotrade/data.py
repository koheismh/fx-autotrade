"""Validated bid/ask OHLC market data for deterministic backtests."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from os import PathLike
from pathlib import Path
from typing import Iterable


CSV_COLUMNS = (
    "timestamp",
    "bid_open",
    "bid_high",
    "bid_low",
    "bid_close",
    "ask_open",
    "ask_high",
    "ask_low",
    "ask_close",
)

_PRICE_FIELDS = CSV_COLUMNS[1:]


@dataclass(frozen=True, slots=True)
class QuoteBar:
    """One UTC bid/ask OHLC bar.

    Validation happens at construction so an invalid bar cannot enter the
    backtest through either the CSV loader or direct Python use.
    """

    timestamp: datetime
    bid_open: Decimal
    bid_high: Decimal
    bid_low: Decimal
    bid_close: Decimal
    ask_open: Decimal
    ask_high: Decimal
    ask_low: Decimal
    ask_close: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.timestamp, datetime):
            raise TypeError("timestamp must be a datetime")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware UTC")
        if self.timestamp.utcoffset() != timedelta(0):
            raise ValueError("timestamp must be UTC")

        for field_name in _PRICE_FIELDS:
            value = getattr(self, field_name)
            if not isinstance(value, Decimal):
                raise TypeError(f"{field_name} must be a Decimal")
            if not value.is_finite() or value <= 0:
                raise ValueError(f"{field_name} must be finite and positive")

        self._validate_ohlc("bid")
        self._validate_ohlc("ask")

        for component in ("open", "high", "low", "close"):
            bid = getattr(self, f"bid_{component}")
            ask = getattr(self, f"ask_{component}")
            if ask < bid:
                raise ValueError(f"ask_{component} must be >= bid_{component}")

    def _validate_ohlc(self, side: str) -> None:
        open_price = getattr(self, f"{side}_open")
        high_price = getattr(self, f"{side}_high")
        low_price = getattr(self, f"{side}_low")
        close_price = getattr(self, f"{side}_close")
        if low_price > min(open_price, close_price):
            raise ValueError(f"{side}_low must be <= {side}_open and {side}_close")
        if high_price < max(open_price, close_price):
            raise ValueError(f"{side}_high must be >= {side}_open and {side}_close")


def validate_quote_bars(bars: Iterable[QuoteBar]) -> None:
    """Validate that *bars* is non-empty, unique, and strictly increasing."""

    previous_timestamp: datetime | None = None
    seen_timestamps: set[datetime] = set()
    count = 0

    for index, bar in enumerate(bars):
        if not isinstance(bar, QuoteBar):
            raise TypeError(f"bars[{index}] must be a QuoteBar")

        timestamp = bar.timestamp
        if timestamp in seen_timestamps:
            raise ValueError(f"duplicate timestamp: {timestamp.isoformat()}")
        if previous_timestamp is not None and timestamp < previous_timestamp:
            raise ValueError("timestamps must be strictly increasing")

        seen_timestamps.add(timestamp)
        previous_timestamp = timestamp
        count += 1

    if count == 0:
        raise ValueError("quote bar data must not be empty")


def load_quote_bars_csv(path: str | PathLike[str]) -> list[QuoteBar]:
    """Load a strict UTF-8 CSV containing UTC bid/ask OHLC bars.

    ``Z`` and explicit zero-offset ISO 8601 timestamps are accepted. Columns
    must exactly match :data:`CSV_COLUMNS`, including their order.
    """

    csv_path = Path(path)
    bars: list[QuoteBar] = []

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise ValueError("quote bar CSV must not be empty") from exc

        if tuple(header) != CSV_COLUMNS:
            raise ValueError(
                "CSV columns must exactly be: " + ",".join(CSV_COLUMNS)
            )

        for row_number, row in enumerate(reader, start=2):
            if len(row) != len(CSV_COLUMNS):
                raise ValueError(
                    f"row {row_number}: expected {len(CSV_COLUMNS)} columns, "
                    f"got {len(row)}"
                )
            if any(not cell.strip() for cell in row):
                raise ValueError(f"row {row_number}: fields must not be empty")

            try:
                timestamp = _parse_timestamp(row[0])
                prices = {
                    field_name: Decimal(raw_value)
                    for field_name, raw_value in zip(_PRICE_FIELDS, row[1:])
                }
                bars.append(QuoteBar(timestamp=timestamp, **prices))
            except (TypeError, ValueError, InvalidOperation) as exc:
                raise ValueError(f"row {row_number}: {exc}") from exc

    validate_quote_bars(bars)
    return bars


def _parse_timestamp(raw_timestamp: str) -> datetime:
    value = raw_timestamp.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid ISO 8601 timestamp: {raw_timestamp!r}") from exc

    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware UTC")
    if timestamp.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be UTC")
    return timestamp
