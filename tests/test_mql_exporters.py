from __future__ import annotations

from pathlib import Path
import re
import unittest

from fx_autotrade.symbol_specs import SPEC_KEYS


ROOT = Path(__file__).resolve().parents[1]
MT5_EXPORTER = ROOT / "mt5" / "ExportBidAskTicks.mq5"
MT4_COLLECTOR = ROOT / "mt4" / "CollectBidAskTicks.mq4"

TICK_HEADER = "timestamp_msc,timestamp_utc,bid,ask,flags"
FORBIDDEN_TRADE_CALL = re.compile(
    r"\b(?:OrderSend|OrderModify|OrderClose|OrderDelete|"
    r"PositionOpen|PositionClose|PositionModify)\s*\("
)
SPEC_WRITE = re.compile(
    r'Write(?:SpecRow|SymbolDouble|SymbolInteger|SymbolString|'
    r'UnsupportedSpec|UnavailableSpec)\(handle(?:,symbol)?,"([^"]+)"'
)


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _first_occurrences(values: list[str]) -> tuple[str, ...]:
    result: list[str] = []
    for value in values:
        if value not in result:
            result.append(value)
    return tuple(result)


class MqlExporterContractTests(unittest.TestCase):
    def test_mt5_exporter_matches_python_schema_v2(self) -> None:
        source = _source(MT5_EXPORTER)

        self.assertIn('const string SPEC_SCHEMA_VERSION = "2";', source)
        self.assertIn(
            'WriteText(handle,"fx_autotrade_export_id,"+export_id+"\\r\\n")',
            source,
        )
        self.assertIn(
            '"timestamp_msc,timestamp_utc,bid,ask,flags\\r\\n"', source
        )
        self.assertEqual(
            _first_occurrences(SPEC_WRITE.findall(source)), SPEC_KEYS
        )
        self.assertEqual(set(SPEC_WRITE.findall(source)), set(SPEC_KEYS))
        self.assertRegex(source, r"\bCopyTicksRange\s*\(")
        self.assertIn('tick_final+".partial"', source)
        self.assertIn('spec_final+".partial"', source)
        self.assertNotIn("InpAllowEmpty", source)
        self.assertIn("if(stats.total==0)", source)

    def test_mt4_collector_matches_shared_envelope_contract(self) -> None:
        source = _source(MT4_COLLECTOR)

        self.assertIn('const string SPEC_SCHEMA_VERSION="2";', source)
        self.assertIn(
            'const string TICK_EXPORT_ID_KEY="fx_autotrade_export_id";', source
        )
        self.assertIn(f'const string TICK_HEADER="{TICK_HEADER}";', source)
        self.assertEqual(
            _first_occurrences(SPEC_WRITE.findall(source)), SPEC_KEYS
        )
        self.assertEqual(set(SPEC_WRITE.findall(source)), set(SPEC_KEYS))
        self.assertRegex(source, r"\bvoid\s+OnTick\s*\(")
        self.assertIn('_ticks.csv.partial"', source)
        self.assertIn('g_spec_partial_path=g_spec_final_path+".partial"', source)

    def test_collectors_are_statically_read_only(self) -> None:
        for path in (MT5_EXPORTER, MT4_COLLECTOR):
            with self.subTest(path=path.name):
                source = _source(path)
                self.assertIsNone(FORBIDDEN_TRADE_CALL.search(source))
                self.assertNotIn("#include <Trade", source)


if __name__ == "__main__":
    unittest.main()
