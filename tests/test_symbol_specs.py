from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from fx_autotrade.symbol_specs import (
    SPEC_KEYS,
    SymbolSpecError,
    load_symbol_spec_csv,
    load_symbol_spec_csv_bytes,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "mt5_symbol_spec.csv"


class SymbolSpecTests(unittest.TestCase):
    def test_loads_complete_snapshot_and_typed_values(self) -> None:
        snapshot = load_symbol_spec_csv(FIXTURE)
        snapshot.require_usable()

        self.assertEqual(len(snapshot.entries), len(SPEC_KEYS))
        self.assertEqual(snapshot.broker, "OANDA Japan Inc.")
        self.assertEqual(snapshot.server, "OANDA-Japan MT5 Demo")
        self.assertEqual(snapshot.symbol, "USDJPY")
        self.assertEqual(snapshot.integer("digits"), 4)
        self.assertEqual(snapshot.decimal("point"), Decimal("0.0001"))
        self.assertEqual(
            snapshot.captured_at,
            datetime(2024, 1, 2, tzinfo=timezone.utc),
        )
        self.assertEqual(snapshot.to_json_safe()["errors"], {})

    def test_bytes_and_path_loaders_are_identical(self) -> None:
        self.assertEqual(
            load_symbol_spec_csv_bytes(FIXTURE.read_bytes()),
            load_symbol_spec_csv(FIXTURE),
        )

    def test_cross_checks_bound_tick_facts(self) -> None:
        snapshot = load_symbol_spec_csv(FIXTURE)
        snapshot.validate_tick_bounds(
            tick_count=6,
            first_tick=datetime(2024, 1, 1, tzinfo=timezone.utc),
            last_tick=datetime(
                2024, 1, 1, 0, 1, 59, 999000, tzinfo=timezone.utc
            ),
            duplicate_millisecond_count=1,
        )
        with self.assertRaisesRegex(SymbolSpecError, "do not match"):
            snapshot.validate_tick_bounds(
                tick_count=5,
                first_tick=datetime(2024, 1, 1, tzinfo=timezone.utc),
                last_tick=datetime(
                    2024, 1, 1, 0, 1, 59, 999000, tzinfo=timezone.utc
                ),
                duplicate_millisecond_count=1,
            )

    def test_rejects_reordered_missing_extra_or_wrong_type_rows(self) -> None:
        original = FIXTURE.read_text(encoding="utf-8")
        lines = original.splitlines()
        invalid = {
            "reordered": "\n".join([lines[0], lines[2], lines[1], *lines[3:]]) + "\n",
            "missing": "\n".join(lines[:-1]) + "\n",
            "extra": original + "unknown,string,value,ok,0\n",
            "wrong type": original.replace(
                "digits,integer,4,ok,0", "digits,double,4,ok,0"
            ),
        }
        for name, text in invalid.items():
            with self.subTest(name=name), self.assertRaises(SymbolSpecError):
                load_symbol_spec_csv_bytes(text.encode("utf-8"))

    def test_error_status_is_retained_but_unusable(self) -> None:
        raw = FIXTURE.read_text(encoding="utf-8").replace(
            "tick_value,double,0.0000000000000000,ok,0",
            "tick_value,double,,error,4303",
        )
        snapshot = load_symbol_spec_csv_bytes(raw.encode("utf-8"))
        self.assertIsNone(snapshot.entry("tick_value").value)
        self.assertEqual(snapshot.entry("tick_value").error_code, 4303)
        with self.assertRaisesRegex(SymbolSpecError, "unavailable"):
            snapshot.require_usable()

    def test_rejects_malformed_status_values_and_encoding(self) -> None:
        original = FIXTURE.read_text(encoding="utf-8")
        malformed = (
            original.replace("digits,integer,4,ok,0", "digits,integer,,ok,0"),
            original.replace("digits,integer,4,ok,0", "digits,integer,4,ok,5"),
            original.replace("digits,integer,4,ok,0", "digits,integer,4,error,5"),
            original.replace("digits,integer,4,ok,0", "digits,integer,,bad,5"),
            original.replace(
                "point,double,0.0001000000000000,ok,0",
                "point,double,1e-3,ok,0",
            ),
            original.replace(
                "point,double,0.0001000000000000,ok,0",
                "point,double,0.001,ok,0",
            ),
        )
        for text in malformed:
            with self.subTest(text=text[:30]), self.assertRaises(SymbolSpecError):
                load_symbol_spec_csv_bytes(text.encode("utf-8"))
        with self.assertRaisesRegex(SymbolSpecError, "UTF-8"):
            load_symbol_spec_csv_bytes(b"\xff\xfe")
        with self.assertRaises(TypeError):
            load_symbol_spec_csv_bytes("not bytes")  # type: ignore[arg-type]

    def test_rejects_inconsistent_export_metadata(self) -> None:
        original = FIXTURE.read_text(encoding="utf-8")
        replacements = (
            ("tick_count,integer,6,ok,0", "tick_count,integer,0,ok,0"),
            (
                "invalid_bid_ask_count,integer,0,ok,0",
                "invalid_bid_ask_count,integer,1,ok,0",
            ),
            (
                "first_tick_utc,datetime,2024-01-01T00:00:00.000Z,ok,0",
                "first_tick_utc,datetime,2024-01-02T00:00:00.000Z,ok,0",
            ),
        )
        for old, new in replacements:
            with self.subTest(new=new):
                snapshot = load_symbol_spec_csv_bytes(
                    original.replace(old, new).encode("utf-8")
                )
                with self.assertRaises(SymbolSpecError):
                    snapshot.require_usable()

    def test_file_errors_propagate_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(FileNotFoundError):
                load_symbol_spec_csv(Path(temp) / "missing.csv")


if __name__ == "__main__":
    unittest.main()
