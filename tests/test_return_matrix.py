from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fx_autotrade.return_matrix import ReturnMatrixError, load_return_matrix_csv


VALID = (
    b"timestamp,trend,mean-reversion\n"
    b"2026-01-01T00:00:00Z,0.001,-0.002\n"
    b"2026-01-01T00:01:00.123000Z,-1,2.500000\n"
)


class ReturnMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)

    def write(self, data: bytes, name: str = "returns.csv") -> Path:
        path = self.root / name
        path.write_bytes(data)
        return path

    def assert_invalid(self, data: bytes, message: str = "") -> None:
        context = (
            self.assertRaisesRegex(ReturnMatrixError, message)
            if message
            else self.assertRaises(ReturnMatrixError)
        )
        with context:
            load_return_matrix_csv(self.write(data))

    def test_loads_an_immutable_exactly_hashed_matrix(self) -> None:
        result = load_return_matrix_csv(self.write(VALID))

        self.assertEqual(result.candidate_names, ("trend", "mean-reversion"))
        self.assertEqual(
            result.timestamps,
            (
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 1, 0, 1, 0, 123000, tzinfo=timezone.utc),
            ),
        )
        self.assertEqual(
            result.returns,
            (
                (Decimal("0.001"), Decimal("-0.002")),
                (Decimal("-1"), Decimal("2.500000")),
            ),
        )
        self.assertEqual(result.row_count, 2)
        self.assertEqual(result.sha256, hashlib.sha256(VALID).hexdigest())
        with self.assertRaises(FrozenInstanceError):
            result.row_count = 3  # type: ignore[misc]

    def test_same_bytes_are_deterministic_and_line_endings_are_hashed(self) -> None:
        first = load_return_matrix_csv(self.write(VALID, "first.csv"))
        second = load_return_matrix_csv(self.write(VALID, "second.csv"))
        crlf = VALID.replace(b"\n", b"\r\n")
        third = load_return_matrix_csv(self.write(crlf, "third.csv"))

        self.assertEqual(first, second)
        self.assertEqual(first.candidate_names, third.candidate_names)
        self.assertEqual(first.timestamps, third.timestamps)
        self.assertEqual(first.returns, third.returns)
        self.assertEqual(third.sha256, hashlib.sha256(crlf).hexdigest())
        self.assertNotEqual(first.sha256, third.sha256)

    def test_rejects_invalid_headers_and_candidate_names(self) -> None:
        cases = (
            (b"time,a,b\n2026-01-01T00:00:00Z,0,0\n", "begin exactly"),
            (b"timestamp,only\n2026-01-01T00:00:00Z,0\n", "at least two"),
            (b"timestamp,a,a\n2026-01-01T00:00:00Z,0,0\n", "unique"),
            (b"timestamp,a,\n2026-01-01T00:00:00Z,0,0\n", "non-empty"),
            (b"timestamp, a,b\n2026-01-01T00:00:00Z,0,0\n", "trimmed"),
            (
                "timestamp,a\u200b,b\n2026-01-01T00:00:00Z,0,0\n".encode(),
                "control or format",
            ),
            (b"timestamp,timestamp,b\n2026-01-01T00:00:00Z,0,0\n", "reserved"),
        )
        for data, message in cases:
            with self.subTest(data=data):
                self.assert_invalid(data, message)

    def test_rejects_noncanonical_or_nonincreasing_timestamps(self) -> None:
        invalid_timestamps = (
            "2026-01-01T00:00:00+00:00",
            "2026-01-01t00:00:00Z",
            "2026-01-01T00:00:00.000Z",
            "2026-02-30T00:00:00Z",
            " 2026-01-01T00:00:00Z",
        )
        for value in invalid_timestamps:
            with self.subTest(value=value):
                self.assert_invalid(
                    f"timestamp,a,b\n{value},0,0\n".encode(), "timestamp"
                )

        for second in (
            "2026-01-01T00:00:00Z",
            "2025-12-31T23:59:59Z",
        ):
            with self.subTest(second=second):
                self.assert_invalid(
                    (
                        "timestamp,a,b\n"
                        "2026-01-01T00:00:00Z,0,0\n"
                        f"{second},0,0\n"
                    ).encode(),
                    "strictly increasing",
                )

    def test_rejects_non_plain_nonfinite_or_oversized_returns(self) -> None:
        invalid_values = (
            "1e-3",
            " 0.1",
            "0.1 ",
            "NaN",
            "Inf",
            "+0.1",
            ".1",
            "1.",
            "00.1",
            "1" * 25,
            "0." + "1" * 19,
        )
        for value in invalid_values:
            with self.subTest(value=value):
                self.assert_invalid(
                    f"timestamp,a,b\n2026-01-01T00:00:00Z,{value},0\n".encode(),
                    "plain decimal",
                )

    def test_rejects_ambiguous_csv_bytes_and_wrong_row_shapes(self) -> None:
        cases = (
            (b'"timestamp",a,b\n2026-01-01T00:00:00Z,0,0\n', "quotes"),
            (b"\xef\xbb\xbftimestamp,a,b\n2026-01-01T00:00:00Z,0,0\n", "byte-order"),
            (b"timestamp,a,b\n2026-01-01T00:00:00Z,\xff,0\n", "UTF-8"),
            (b"timestamp,a,b\n\n2026-01-01T00:00:00Z,0,0\n", "blank"),
            (b"timestamp,a,b\r2026-01-01T00:00:00Z,0,0\r", "carriage"),
            (b"timestamp,a,b\n2026-01-01T00:00:00Z,0\n", "expected 3"),
            (b"timestamp,a,b\n2026-01-01T00:00:00Z,0,0,0\n", "expected 3"),
            (b"", "empty"),
            (b"timestamp,a,b\n", "data row"),
        )
        for data, message in cases:
            with self.subTest(data=data):
                self.assert_invalid(data, message)

    def test_all_resource_limits_reject_while_streaming(self) -> None:
        path = self.write(VALID)
        with patch("fx_autotrade.return_matrix._MAX_FILE_BYTES", len(VALID) - 1):
            with self.assertRaisesRegex(ReturnMatrixError, "file exceeds"):
                load_return_matrix_csv(path)

        with patch("fx_autotrade.return_matrix._MAX_PHYSICAL_LINE_BYTES", 5):
            with self.assertRaisesRegex(ReturnMatrixError, "line safety limit"):
                load_return_matrix_csv(path)

        with patch("fx_autotrade.return_matrix._MAX_DATA_ROWS", 1):
            with self.assertRaisesRegex(ReturnMatrixError, "row count"):
                load_return_matrix_csv(path)

        three_candidates = (
            b"timestamp,a,b,c\n2026-01-01T00:00:00Z,0,0,0\n"
        )
        with patch("fx_autotrade.return_matrix._MAX_CANDIDATE_COLUMNS", 2):
            with self.assertRaisesRegex(ReturnMatrixError, "column count"):
                load_return_matrix_csv(
                    self.write(three_candidates, "three-candidates.csv")
                )

        with patch("fx_autotrade.return_matrix._MAX_MATRIX_CELLS", 3):
            with self.assertRaisesRegex(ReturnMatrixError, "cell count"):
                load_return_matrix_csv(path)

    def test_expected_failures_are_normalized(self) -> None:
        with self.assertRaises(ReturnMatrixError):
            load_return_matrix_csv(self.root / "missing.csv")
        with self.assertRaises(ReturnMatrixError):
            load_return_matrix_csv(None)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
