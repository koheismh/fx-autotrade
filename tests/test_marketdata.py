from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from fx_autotrade.marketdata import (
    MT5Tick,
    WeekendWindow,
    aggregate_ticks_to_bars,
    analyze_tick_quality,
    load_mt5_ticks_csv,
    load_mt5_ticks_csv_bytes,
)


ROOT = Path(__file__).resolve().parents[1]
D = Decimal
UTC = timezone.utc


def timestamp_msc(value: datetime) -> int:
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    delta = value - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000 + delta.microseconds // 1_000


def tick(
    value: datetime,
    bid: str = "1.1000",
    ask: str = "1.1002",
    flags: int = 6,
) -> MT5Tick:
    return MT5Tick(timestamp_msc(value), D(bid), D(ask), flags)


class MT5TickIngestionTests(unittest.TestCase):
    def test_load_preserves_same_millisecond_source_order(self) -> None:
        ticks = load_mt5_ticks_csv(ROOT / "tests" / "fixtures" / "mt5_ticks.csv")

        self.assertEqual(len(ticks), 6)
        self.assertEqual(ticks[1].timestamp_msc, ticks[2].timestamp_msc)
        self.assertEqual(ticks[1].bid, D("1.1003"))
        self.assertEqual(ticks[2].bid, D("1.0998"))
        self.assertEqual(ticks[0].timestamp.tzinfo, UTC)

    def test_path_and_exact_bytes_use_the_same_parser(self) -> None:
        path = ROOT / "tests" / "fixtures" / "mt5_ticks.csv"
        data = path.read_bytes()

        self.assertEqual(load_mt5_ticks_csv(path), load_mt5_ticks_csv_bytes(data))

    def test_bytes_loader_rejects_wrong_type_and_invalid_utf8(self) -> None:
        with self.assertRaisesRegex(TypeError, "must be bytes"):
            load_mt5_ticks_csv_bytes("not bytes")  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "valid UTF-8"):
            load_mt5_ticks_csv_bytes(b"\xff")

    def test_parser_tick_limit_is_independent_of_line_endings(self) -> None:
        source = (
            ROOT / "tests" / "fixtures" / "mt5_ticks.csv"
        ).read_bytes().replace(b"\r\n", b"\n")

        for line_ending in (b"\n", b"\r\n", b"\r"):
            with self.subTest(line_ending=line_ending):
                data = source.replace(b"\n", line_ending)
                with self.assertRaisesRegex(ValueError, "5-tick safety limit"):
                    load_mt5_ticks_csv_bytes(data, max_tick_count=5)
                self.assertEqual(
                    len(load_mt5_ticks_csv_bytes(data, max_tick_count=6)), 6
                )

        for invalid in (0, -1):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                load_mt5_ticks_csv_bytes(source, max_tick_count=invalid)
        for invalid in (True, 1.5):
            with self.subTest(invalid=invalid), self.assertRaises(TypeError):
                load_mt5_ticks_csv_bytes(  # type: ignore[arg-type]
                    source, max_tick_count=invalid
                )

    def test_rejects_reverse_time_and_invalid_quotes(self) -> None:
        invalid_rows = {
            "reverse time": (
                "1704067200001,2024-01-01T00:00:00.001Z,1.1,1.2,6\n"
                "1704067200000,2024-01-01T00:00:00.000Z,1.1,1.2,6\n",
                "non-decreasing",
            ),
            "nan bid": (
                "1704067200000,2024-01-01T00:00:00.000Z,NaN,1.2,6\n",
                "canonical decimal",
            ),
            "zero bid": (
                "1704067200000,2024-01-01T00:00:00.000Z,0,1.2,6\n",
                "finite and positive",
            ),
            "crossed quote": (
                "1704067200000,2024-01-01T00:00:00.000Z,1.2,1.1,6\n",
                "ask must",
            ),
            "negative flags": (
                "1704067200000,2024-01-01T00:00:00.000Z,1.1,1.2,-1\n",
                "canonical decimal",
            ),
            "timestamp mismatch": (
                "1704067200000,2024-01-01T00:00:00.001Z,1.1,1.2,6\n",
                "match timestamp_msc",
            ),
            "non-Z UTC": (
                "1704067200000,2024-01-01T00:00:00.000+00:00,1.1,1.2,6\n",
                "canonically",
            ),
            "leading integer zero": (
                "01704067200000,2024-01-01T00:00:00.000Z,1.1,1.2,6\n",
                "canonical decimal",
            ),
            "exponent price": (
                "1704067200000,2024-01-01T00:00:00.000Z,1.1e0,1.2,6\n",
                "canonical decimal",
            ),
            "oversized price": (
                "1704067200000,2024-01-01T00:00:00.000Z," + "1" * 65
                + "," + "1" * 65 + ",6\n",
                "canonical decimal",
            ),
            "surrounding whitespace": (
                "1704067200000,2024-01-01T00:00:00.000Z, 1.1,1.2,6\n",
                "whitespace",
            ),
        }
        header = (
            "fx_autotrade_export_id,test-invalid-cases\n"
            "timestamp_msc,timestamp_utc,bid,ask,flags\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            for name, (rows, message) in invalid_rows.items():
                with self.subTest(name=name):
                    path = Path(temp) / f"{name.replace(' ', '_')}.csv"
                    path.write_text(header + rows, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, message):
                        load_mt5_ticks_csv(path)

    def test_rejects_non_strict_schema_and_empty_body(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            wrong = Path(temp) / "wrong.csv"
            wrong.write_text(
                "fx_autotrade_export_id,test-wrong-schema\n"
                "timestamp_msc,timestamp_utc,ask,bid,flags\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "exactly"):
                load_mt5_ticks_csv(wrong)

            empty = Path(temp) / "empty.csv"
            empty.write_text(
                "fx_autotrade_export_id,test-empty-body\n"
                "timestamp_msc,timestamp_utc,bid,ask,flags\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "must not be empty"):
                load_mt5_ticks_csv(empty)


class TickAggregationTests(unittest.TestCase):
    def test_aggregates_bid_and_ask_ohlc_on_utc_epoch_boundaries(self) -> None:
        ticks = load_mt5_ticks_csv(ROOT / "tests" / "fixtures" / "mt5_ticks.csv")
        bars = aggregate_ticks_to_bars(ticks, 60)

        self.assertEqual(len(bars), 2)
        first = bars[0]
        self.assertEqual(first.timestamp, datetime(2024, 1, 1, tzinfo=UTC))
        self.assertEqual(
            (
                first.bid_open,
                first.bid_high,
                first.bid_low,
                first.bid_close,
            ),
            (D("1.1000"), D("1.1003"), D("1.0998"), D("1.1001")),
        )
        self.assertEqual(
            (
                first.ask_open,
                first.ask_high,
                first.ask_low,
                first.ask_close,
            ),
            (D("1.1002"), D("1.1005"), D("1.1000"), D("1.1003")),
        )
        self.assertEqual(bars[1].timestamp, datetime(2024, 1, 1, 0, 1, tzinfo=UTC))

    def test_timeframe_must_be_positive_whole_seconds(self) -> None:
        sample = [tick(datetime(2024, 1, 1, tzinfo=UTC))]
        for value in (0, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                aggregate_ticks_to_bars(sample, value)
        for value in (True, 1.5):
            with self.subTest(value=value), self.assertRaises(TypeError):
                aggregate_ticks_to_bars(sample, value)  # type: ignore[arg-type]


class QualityReportTests(unittest.TestCase):
    def test_reports_duplicates_and_is_strict_json_deterministic(self) -> None:
        ticks = load_mt5_ticks_csv(ROOT / "tests" / "fixtures" / "mt5_ticks.csv")
        first = analyze_tick_quality(ticks, 60)
        second = analyze_tick_quality(ticks, 60)

        self.assertEqual(first, second)
        self.assertEqual(first["row_count"], 6)
        self.assertEqual(first["tick_count"], 6)
        self.assertEqual(first["populated_bar_count"], 2)
        duplicates = first["duplicate_timestamps"]
        self.assertEqual(duplicates["timestamp_count"], 1)  # type: ignore[index]
        self.assertEqual(duplicates["duplicate_tick_count"], 1)  # type: ignore[index]
        self.assertFalse(duplicates["items_truncated"])  # type: ignore[index]
        json.dumps(first, allow_nan=False, sort_keys=True)

    def test_duplicate_detail_is_bounded_without_losing_exact_counts(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        ticks: list[MT5Tick] = []
        for index in range(1_002):
            value = start + timedelta(seconds=index)
            ticks.extend((tick(value), tick(value)))

        report = analyze_tick_quality(ticks, 1)
        duplicates = report["duplicate_timestamps"]
        self.assertEqual(duplicates["duplicate_timestamp_count"], 1_002)  # type: ignore[index]
        self.assertEqual(duplicates["duplicate_tick_count"], 1_002)  # type: ignore[index]
        self.assertEqual(duplicates["reported_item_count"], 1_000)  # type: ignore[index]
        self.assertTrue(duplicates["items_truncated"])  # type: ignore[index]

    def test_classifies_only_explicit_closed_window_as_weekend(self) -> None:
        friday = datetime(2024, 1, 5, 23, tzinfo=UTC)
        monday = datetime(2024, 1, 8, 0, tzinfo=UTC)
        ticks = [tick(friday), tick(monday), tick(monday + timedelta(hours=2))]
        weekend = WeekendWindow(5, 0, 0, 0)

        report = analyze_tick_quality(ticks, 3_600, weekend_window=weekend)
        gaps = report["gaps"]
        self.assertEqual(gaps["gap_count"], 2)  # type: ignore[index]
        self.assertEqual(gaps["missing_bar_count"], 49)  # type: ignore[index]
        self.assertEqual(gaps["weekend_missing_bar_count"], 48)  # type: ignore[index]
        self.assertEqual(gaps["unexpected_missing_bar_count"], 1)  # type: ignore[index]
        self.assertEqual(
            [item["classification"] for item in gaps["items"]],  # type: ignore[index]
            ["weekend", "unexpected"],
        )
        self.assertEqual(report["assumptions"]["weekend_window"], weekend.to_json())  # type: ignore[index]

        no_assumption = analyze_tick_quality(ticks[:2], 3_600)
        self.assertEqual(no_assumption["gaps"]["weekend_missing_bar_count"], 0)  # type: ignore[index]
        self.assertEqual(no_assumption["gaps"]["unexpected_missing_bar_count"], 48)  # type: ignore[index]

    def test_weekend_window_cannot_mask_most_of_the_trading_week(self) -> None:
        with self.assertRaisesRegex(ValueError, "72 hours"):
            WeekendWindow(0, 0, 6, 0)

    def test_robust_spread_flags_and_nearest_rank_p95(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        ticks = [
            tick(start + timedelta(seconds=index), ask="1.1002")
            for index in range(19)
        ]
        ticks.append(tick(start + timedelta(seconds=19), ask="1.1100"))

        report = analyze_tick_quality(ticks, 60)
        spread = report["spread"]
        self.assertEqual(spread["min"], "0.0002")  # type: ignore[index]
        self.assertEqual(spread["median"], "0.0002")  # type: ignore[index]
        self.assertEqual(spread["p95"], "0.0002")  # type: ignore[index]
        self.assertEqual(spread["max"], "0.0100")  # type: ignore[index]
        self.assertEqual(spread["abnormal_tick_count"], 1)  # type: ignore[index]
        self.assertEqual(spread["abnormal_ticks"][0]["tick_index"], 19)  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
