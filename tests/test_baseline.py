from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP, localcontext
import unittest

from fx_autotrade.data import QuoteBar
from fx_autotrade.strategies.baseline import MovingAverageCrossStrategy


D = Decimal


def close_bar(index: int, close: str) -> QuoteBar:
    value = D(close)
    spread = D("0.10")
    return QuoteBar(
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc)
        + timedelta(hours=4 * index),
        bid_open=value,
        bid_high=value + D("0.20"),
        bid_low=value - D("0.20"),
        bid_close=value,
        ask_open=value + spread,
        ask_high=value + spread + D("0.20"),
        ask_low=value + spread - D("0.20"),
        ask_close=value + spread,
    )


class MovingAverageCrossStrategyTests(unittest.TestCase):
    def test_warmup_is_flat(self) -> None:
        strategy = MovingAverageCrossStrategy(2, 3)
        self.assertEqual(strategy.signal([close_bar(0, "100"), close_bar(1, "101")]), 0)

    def test_long_and_short_signals_use_completed_mid_closes(self) -> None:
        strategy = MovingAverageCrossStrategy(2, 3)
        rising = [close_bar(i, str(100 + i)) for i in range(3)]
        falling = [close_bar(i, str(103 - i)) for i in range(3)]
        self.assertEqual(strategy.signal(rising), 1)
        self.assertEqual(strategy.signal(falling), -1)

    def test_short_can_be_disabled(self) -> None:
        strategy = MovingAverageCrossStrategy(2, 3, allow_short=False)
        falling = [close_bar(i, str(103 - i)) for i in range(3)]
        self.assertEqual(strategy.signal(falling), 0)

    def test_signal_does_not_depend_on_ambient_decimal_context(self) -> None:
        strategy = MovingAverageCrossStrategy(2, 3)
        bars = [
            close_bar(0, "100.0000000000000000000000000"),
            close_bar(1, "100.0000000000000000000000000"),
            close_bar(2, "100.0000000000000000000000001"),
        ]

        with localcontext() as ambient:
            ambient.prec = 6
            ambient.rounding = ROUND_DOWN
            low_precision_signal = strategy.signal(bars)

        with localcontext() as ambient:
            ambient.prec = 18
            ambient.rounding = ROUND_UP
            high_precision_signal = strategy.signal(bars)

        self.assertEqual(low_precision_signal, 1)
        self.assertEqual(high_precision_signal, 1)

    def test_invalid_windows_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MovingAverageCrossStrategy(0, 3)
        with self.assertRaises(ValueError):
            MovingAverageCrossStrategy(3, 3)
        with self.assertRaises(ValueError):
            MovingAverageCrossStrategy(1.5, 3)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            MovingAverageCrossStrategy(1, 3, allow_short=1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
