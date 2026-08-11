"""Simple, deterministic strategies used to verify the backtest wiring.

The moving-average strategy in this module is deliberately a baseline.  It is
not evidence of a profitable trading rule and must not be optimised or promoted
to live trading on the strength of Phase 1 results.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

from fx_autotrade.data import QuoteBar
from fx_autotrade.decimal_context import with_fixed_decimal_context


@dataclass(frozen=True, slots=True)
class MovingAverageCrossStrategy:
    """Return a target position from completed mid-price closes.

    ``signal`` returns ``1`` for long, ``-1`` for short and ``0`` while the
    slow window is warming up or both averages are equal.
    """

    fast_window: int
    slow_window: int
    allow_short: bool = True

    def __post_init__(self) -> None:
        if (
            not isinstance(self.fast_window, int)
            or isinstance(self.fast_window, bool)
            or not isinstance(self.slow_window, int)
            or isinstance(self.slow_window, bool)
        ):
            raise ValueError("moving-average windows must be integers")
        if not isinstance(self.allow_short, bool):
            raise ValueError("allow_short must be a boolean")
        if self.fast_window <= 0:
            raise ValueError("fast_window must be positive")
        if self.slow_window <= self.fast_window:
            raise ValueError("slow_window must be greater than fast_window")

    @with_fixed_decimal_context
    def signal(self, bars: Sequence[QuoteBar]) -> int:
        if len(bars) < self.slow_window:
            return 0

        closes = tuple(
            (bar.bid_close + bar.ask_close) / Decimal("2") for bar in bars
        )
        fast = sum(closes[-self.fast_window :], Decimal("0")) / Decimal(
            self.fast_window
        )
        slow = sum(closes[-self.slow_window :], Decimal("0")) / Decimal(
            self.slow_window
        )
        if fast > slow:
            return 1
        if fast < slow and self.allow_short:
            return -1
        return 0
