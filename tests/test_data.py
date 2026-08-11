from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from fx_autotrade.data import (
    CSV_COLUMNS,
    QuoteBar,
    load_quote_bars_csv,
    validate_quote_bars,
)


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "usdjpy_bid_ask.csv"


def make_bar(**overrides: object) -> QuoteBar:
    values: dict[str, object] = {
        "timestamp": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "bid_open": Decimal("150.00"),
        "bid_high": Decimal("150.10"),
        "bid_low": Decimal("149.90"),
        "bid_close": Decimal("150.05"),
        "ask_open": Decimal("150.02"),
        "ask_high": Decimal("150.12"),
        "ask_low": Decimal("149.92"),
        "ask_close": Decimal("150.07"),
    }
    values.update(overrides)
    return QuoteBar(**values)  # type: ignore[arg-type]


class QuoteBarTests(unittest.TestCase):
    def test_fixture_loads_and_contains_sma_cross(self) -> None:
        bars = load_quote_bars_csv(FIXTURE_PATH)

        self.assertGreaterEqual(len(bars), 20)
        self.assertTrue(all(isinstance(bar.bid_close, Decimal) for bar in bars))
        self.assertEqual(bars[0].bid_open, Decimal("150.00"))
        self.assertTrue(all(bar.timestamp.utcoffset().total_seconds() == 0 for bar in bars))
        self.assertTrue(
            all(left.timestamp < right.timestamp for left, right in zip(bars, bars[1:]))
        )

        closes = [bar.bid_close for bar in bars]
        short = [sum(closes[index - 2 : index + 1]) / 3 for index in range(4, len(closes))]
        long = [sum(closes[index - 4 : index + 1]) / 5 for index in range(4, len(closes))]
        signs = [short_value > long_value for short_value, long_value in zip(short, long)]
        self.assertTrue(any(not before and after for before, after in zip(signs, signs[1:])))

    def test_naive_timestamp_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "timezone-aware UTC"):
            make_bar(timestamp=datetime(2024, 1, 1))

    def test_invalid_ohlc_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "bid_high"):
            make_bar(bid_high=Decimal("149.99"))

    def test_ask_below_bid_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "ask_close"):
            make_bar(ask_close=Decimal("150.04"))

    def test_non_finite_prices_are_rejected(self) -> None:
        for value in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "finite and positive"):
                    make_bar(bid_open=value)

    def test_non_decimal_price_is_rejected(self) -> None:
        with self.assertRaisesRegex(TypeError, "must be a Decimal"):
            make_bar(bid_open=150.00)


class CsvLoaderTests(unittest.TestCase):
    def load_text(self, text: str) -> list[QuoteBar]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quotes.csv"
            path.write_text(text, encoding="utf-8")
            return load_quote_bars_csv(path)

    def row(self, timestamp: str, close: str = "150.05") -> str:
        return f"{timestamp},150.00,150.10,149.90,{close},150.02,150.12,149.92,150.07"

    @property
    def header(self) -> str:
        return ",".join(CSV_COLUMNS)

    def test_z_timestamp_is_accepted(self) -> None:
        bars = self.load_text(self.header + "\n" + self.row("2024-01-01T00:00:00Z") + "\n")
        self.assertEqual(bars[0].timestamp, datetime(2024, 1, 1, tzinfo=timezone.utc))

    def test_duplicate_timestamps_are_rejected(self) -> None:
        row = self.row("2024-01-01T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "duplicate timestamp"):
            self.load_text(self.header + "\n" + row + "\n" + row + "\n")

    def test_reverse_chronology_is_rejected(self) -> None:
        text = "\n".join(
            (
                self.header,
                self.row("2024-01-01T01:00:00Z"),
                self.row("2024-01-01T00:00:00Z"),
            )
        )
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            self.load_text(text)

    def test_non_numeric_price_is_rejected(self) -> None:
        text = self.header + "\n" + self.row("2024-01-01T00:00:00Z").replace("150.10", "not-a-number", 1)
        with self.assertRaisesRegex(ValueError, "row 2"):
            self.load_text(text)

    def test_non_finite_csv_prices_are_rejected(self) -> None:
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value=value):
                row = self.row("2024-01-01T00:00:00Z").replace("150.10", value, 1)
                with self.assertRaisesRegex(ValueError, "finite and positive"):
                    self.load_text(self.header + "\n" + row)

    def test_naive_csv_timestamp_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "timezone-aware UTC"):
            self.load_text(self.header + "\n" + self.row("2024-01-01T00:00:00"))

    def test_empty_file_and_header_only_file_are_rejected(self) -> None:
        for text in ("", self.header + "\n"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ValueError, "must not be empty"):
                    self.load_text(text)

    def test_columns_are_strict(self) -> None:
        incorrect_header = ",".join(reversed(CSV_COLUMNS))
        with self.assertRaisesRegex(ValueError, "columns must exactly"):
            self.load_text(incorrect_header + "\n")

    def test_public_validator_rejects_an_empty_series(self) -> None:
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            validate_quote_bars([])


if __name__ == "__main__":
    unittest.main()
