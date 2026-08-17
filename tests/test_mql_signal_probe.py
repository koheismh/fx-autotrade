from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "mt5" / "CoreSignalProbe.mq5"

FORBIDDEN_TRADE_CALL = re.compile(
    r"\b(?:OrderSend|OrderModify|OrderClose|OrderDelete|"
    r"PositionOpen|PositionClose|PositionModify)\s*\("
)


class MqlSignalProbeContractTests(unittest.TestCase):
    def test_probe_is_read_only_and_uses_completed_bars(self) -> None:
        source = PROBE.read_text(encoding="utf-8")

        self.assertIsNone(FORBIDDEN_TRADE_CALL.search(source))
        self.assertNotIn("#include <Trade", source)
        self.assertIn("void OnTick()", source)
        self.assertIn("CalculateSignal(1,signal,fast,slow)", source)
        self.assertIn("iClose(_Symbol,InpTimeframe,shift+index)", source)
        self.assertIn("InpAllowShort", source)

    def test_probe_has_safe_output_and_deterministic_signal_schema(self) -> None:
        source = PROBE.read_text(encoding="utf-8")

        self.assertIn(
            'const string SIGNAL_HEADER = '
            '"timestamp_server,signal,fast_sma,slow_sma\\r\\n";',
            source,
        )
        self.assertIn("IsSafeRelativeDirectory", source)
        self.assertIn("FileIsExist(path,location)", source)
        self.assertIn("FileFlush(g_handle)", source)
        self.assertIn("INIT_PARAMETERS_INCORRECT", source)
        self.assertIn("InpFastPeriod<=0 || InpSlowPeriod<=InpFastPeriod", source)


if __name__ == "__main__":
    unittest.main()
