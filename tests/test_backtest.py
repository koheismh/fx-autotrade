from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP, getcontext, localcontext
from typing import Sequence
import unittest

from fx_autotrade.backtest import BacktestConfig, BacktestEngine
from fx_autotrade.data import QuoteBar


D = Decimal


def quote_bar(
    index: int,
    bid_open: str,
    bid_close: str | None = None,
    *,
    bid_high: str | None = None,
    bid_low: str | None = None,
    spread: str = "0.10",
) -> QuoteBar:
    opened = D(bid_open)
    closed = D(bid_close if bid_close is not None else bid_open)
    high = D(bid_high) if bid_high is not None else max(opened, closed) + D("0.20")
    low = D(bid_low) if bid_low is not None else min(opened, closed) - D("0.20")
    width = D(spread)
    return QuoteBar(
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc)
        + timedelta(hours=4 * index),
        bid_open=opened,
        bid_high=high,
        bid_low=low,
        bid_close=closed,
        ask_open=opened + width,
        ask_high=high + width,
        ask_low=low + width,
        ask_close=closed + width,
    )


def config(**changes: object) -> BacktestConfig:
    base: dict[str, object] = {
        "initial_balance": D("1000000"),
        "risk_fraction": D("0.001"),
        "stop_distance": D("10"),
        "quote_to_account": D("1"),
        "slippage_price": D("0"),
        "commission_per_unit": D("0"),
        "min_units": 100,
        "unit_step": 100,
        "margin_rate": D("0.04"),
        "maintenance_margin_ratio": D("1"),
        "max_drawdown_fraction": D("0.12"),
        "close_at_end": True,
    }
    base.update(changes)
    return BacktestConfig(**base)  # type: ignore[arg-type]


class ConstantTarget:
    def __init__(self, target: int) -> None:
        self.target = target

    def signal(self, bars: Sequence[QuoteBar]) -> int:
        return self.target


class ContextMutatingTarget:
    def signal(self, bars: Sequence[QuoteBar]) -> int:
        getcontext().prec = 4
        getcontext().rounding = ROUND_DOWN
        return 1


class RecordingStrategy:
    def __init__(self, target: int = 0) -> None:
        self.target = target
        self.histories: list[tuple[int, datetime]] = []

    def signal(self, bars: Sequence[QuoteBar]) -> int:
        self.histories.append((len(bars), bars[-1].timestamp))
        return self.target


class ScriptedStrategy:
    def __init__(self, signals: Sequence[int]) -> None:
        self.signals = list(signals)
        self.index = 0

    def signal(self, bars: Sequence[QuoteBar]) -> int:
        signal = self.signals[self.index] if self.index < len(self.signals) else 0
        self.index += 1
        return signal


class BacktestEngineTests(unittest.TestCase):
    def test_signal_executes_at_next_bar_ask_open(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "101", "102", bid_low="100.8"),
            quote_bar(2, "102", "103", bid_low="101.8"),
        ]
        result = BacktestEngine(config()).run(bars, ConstantTarget(1))
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.entry_time, bars[1].timestamp)
        self.assertEqual(trade.entry_price, D("101.10"))
        self.assertEqual(trade.exit_price, D("103"))
        self.assertEqual(trade.exit_reason, "end_of_data")

    def test_strategy_only_receives_completed_prefix_and_not_final_signal(self) -> None:
        bars = [quote_bar(i, str(100 + i)) for i in range(4)]
        strategy = RecordingStrategy()
        BacktestEngine(config()).run(bars, strategy)
        self.assertEqual([length for length, _ in strategy.histories], [1, 2, 3])
        self.assertEqual(
            [timestamp for _, timestamp in strategy.histories],
            [bar.timestamp for bar in bars[:-1]],
        )

    def test_future_change_does_not_change_earlier_entry(self) -> None:
        original = [
            quote_bar(0, "100"),
            quote_bar(1, "101"),
            quote_bar(2, "102"),
            quote_bar(3, "103"),
        ]
        changed = original[:-1] + [quote_bar(3, "80")]
        first = BacktestEngine(config()).run(original, ConstantTarget(1))
        second = BacktestEngine(config()).run(changed, ConstantTarget(1))
        self.assertEqual(first.trades[0].entry_time, second.trades[0].entry_time)
        self.assertEqual(first.trades[0].entry_price, second.trades[0].entry_price)
        self.assertEqual(first.equity_curve[:2], second.equity_curve[:2])

    def test_bid_ask_short_pnl_formula(self) -> None:
        bars = [
            quote_bar(0, "101"),
            quote_bar(1, "101", "100", bid_high="101.2"),
            quote_bar(2, "100", "99", bid_high="100.2"),
        ]
        result = BacktestEngine(config()).run(bars, ConstantTarget(-1))
        trade = result.trades[0]
        self.assertEqual(trade.entry_price, D("101"))
        self.assertEqual(trade.exit_price, D("99.10"))
        self.assertEqual(trade.gross_pnl, D("190.00"))

    def test_slippage_and_commission_have_exact_cost_with_fixed_units(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "101", bid_low="99.8"),
            quote_bar(2, "101", "102", bid_low="100.8"),
        ]
        # Both configurations floor to 105 units. This isolates execution
        # costs from the position-sizing effect of adding costs.
        base_cfg = config(
            stop_distance=D("9.5"),
            min_units=1,
            unit_step=1,
        )
        costly_cfg = replace(
            base_cfg,
            slippage_price=D("0.01"),
            commission_per_unit=D("0.001"),
        )
        free = BacktestEngine(base_cfg).run(bars, ConstantTarget(1))
        costly = BacktestEngine(costly_cfg).run(bars, ConstantTarget(1))
        free_trade = free.trades[0]
        costly_trade = costly.trades[0]

        self.assertEqual(free_trade.units, 105)
        self.assertEqual(costly_trade.units, free_trade.units)
        self.assertEqual(free_trade.entry_price, D("100.10"))
        self.assertEqual(free_trade.exit_price, D("102"))
        self.assertEqual(free_trade.net_pnl, D("199.50"))
        self.assertEqual(costly_trade.entry_price, D("100.11"))
        self.assertEqual(costly_trade.exit_price, D("101.99"))
        self.assertEqual(costly_trade.gross_pnl, D("197.40"))
        self.assertEqual(costly_trade.entry_commission, D("0.105"))
        self.assertEqual(costly_trade.exit_commission, D("0.105"))
        self.assertEqual(costly_trade.net_pnl, D("197.190"))
        self.assertEqual(
            costly.final_balance,
            costly.initial_balance + costly_trade.net_pnl,
        )

    def test_normal_stop_uses_long_bid_stop_price(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="99.5"),
            quote_bar(2, "100", "99", bid_low="99.0"),
        ]
        result = BacktestEngine(
            config(stop_distance=D("1"), min_units=1000, unit_step=1000)
        ).run(bars, ConstantTarget(1))
        trade = result.trades[0]
        self.assertEqual(trade.entry_price, D("100.10"))
        self.assertEqual(trade.exit_price, D("99.10"))
        self.assertEqual(trade.exit_reason, "stop_loss")

    def test_normal_stop_loss_matches_round_trip_cost_risk_formula(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="98.9"),
        ]
        cfg = config(
            risk_fraction=D("0.001022"),
            stop_distance=D("1"),
            slippage_price=D("0.01"),
            commission_per_unit=D("0.001"),
            min_units=1,
            unit_step=1,
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        trade = result.trades[0]

        self.assertEqual(trade.units, 1_000)
        self.assertEqual(trade.entry_price, D("100.11"))
        self.assertEqual(trade.exit_price, D("99.09"))
        self.assertEqual(trade.gross_pnl, D("-1020.00"))
        self.assertEqual(trade.entry_commission, D("1.000"))
        self.assertEqual(trade.exit_commission, D("1.000"))
        self.assertEqual(trade.net_pnl, D("-1022.000"))
        self.assertEqual(
            -trade.net_pnl,
            cfg.initial_balance * cfg.risk_fraction,
        )

    def test_entry_is_rejected_when_stop_is_already_breached(self) -> None:
        bars = [quote_bar(0, "100"), quote_bar(1, "100")]
        cfg = config(
            stop_distance=D("0.05"),
            min_units=1,
            unit_step=1,
        )

        for target in (1, -1):
            with self.subTest(target=target):
                result = BacktestEngine(cfg).run(bars, ConstantTarget(target))
                self.assertFalse(result.trades)
                self.assertEqual(len(result.rejected_orders), 1)
                self.assertEqual(
                    result.rejected_orders[0].reason,
                    "stop_already_breached",
                )
                self.assertGreater(result.rejected_orders[0].requested_units, 0)

    def test_stop_is_active_on_entry_bar(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="99.0"),
        ]
        result = BacktestEngine(
            config(stop_distance=D("1"), min_units=1000, unit_step=1000)
        ).run(bars, ConstantTarget(1))
        trade = result.trades[0]
        self.assertEqual(trade.entry_time, trade.exit_time)
        self.assertEqual(trade.exit_price, D("99.10"))
        self.assertEqual(trade.exit_reason, "stop_loss")

    def test_gap_stop_uses_adverse_open_instead_of_stop_price(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="99.5"),
            quote_bar(2, "98", "98", bid_low="97.8"),
        ]
        result = BacktestEngine(
            config(stop_distance=D("1"), min_units=1000, unit_step=1000)
        ).run(bars, ConstantTarget(1))
        trade = result.trades[0]
        self.assertEqual(trade.exit_price, D("98"))
        self.assertEqual(trade.exit_reason, "stop_loss_gap")

    def test_short_stop_uses_ask_high(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_high="100.5"),
            quote_bar(2, "100.5", "101", bid_high="101.1"),
        ]
        result = BacktestEngine(
            config(stop_distance=D("1"), min_units=1000, unit_step=1000)
        ).run(bars, ConstantTarget(-1))
        trade = result.trades[0]
        self.assertEqual(trade.entry_price, D("100"))
        self.assertEqual(trade.exit_price, D("101"))
        self.assertEqual(trade.exit_reason, "stop_loss")

    def test_below_minimum_size_is_not_rounded_up(self) -> None:
        bars = [quote_bar(0, "100"), quote_bar(1, "100")]
        cfg = config(
            initial_balance=D("1000"),
            risk_fraction=D("0.001"),
            stop_distance=D("1"),
            min_units=1000,
            unit_step=1000,
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertFalse(result.trades)
        self.assertTrue(result.rejected_orders)
        self.assertEqual(result.rejected_orders[0].reason, "below_minimum_size")

    def test_insufficient_margin_rejects_whole_order(self) -> None:
        bars = [quote_bar(0, "100"), quote_bar(1, "100")]
        cfg = config(
            initial_balance=D("10000"),
            risk_fraction=D("1"),
            stop_distance=D("1"),
            min_units=1000,
            unit_step=1000,
            margin_rate=D("0.9"),
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertFalse(result.trades)
        self.assertEqual(result.rejected_orders[0].reason, "insufficient_margin")

    def test_invalid_maintenance_margin_product_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            config(
                margin_rate=D("0.5"),
                maintenance_margin_ratio=D("2"),
            )

    def test_margin_call_can_precede_a_distant_stop(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="99.5"),
            quote_bar(2, "95", "90", bid_low="88"),
        ]
        cfg = config(
            initial_balance=D("10000"),
            risk_fraction=D("1"),
            stop_distance=D("20"),
            min_units=1,
            unit_step=1,
            margin_rate=D("0.10"),
            max_drawdown_fraction=D("1"),
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertEqual(result.trades[0].exit_reason, "margin_call")
        self.assertGreater(result.trades[0].exit_price, D("80.10"))

    def test_margin_gap_can_produce_negative_balance(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="99.5"),
            quote_bar(2, "1", "1", bid_low="0.8"),
        ]
        cfg = config(
            initial_balance=D("10000"),
            risk_fraction=D("1"),
            stop_distance=D("20"),
            min_units=1,
            unit_step=1,
            margin_rate=D("0.10"),
            max_drawdown_fraction=D("1"),
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertEqual(result.trades[0].exit_reason, "margin_call_gap")
        self.assertLess(result.final_balance, D("0"))

    def test_reversal_closes_before_opening_opposite_side(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "101", "101", bid_low="100.8"),
            quote_bar(2, "102", "102", bid_low="101.8"),
            quote_bar(3, "101", "100", bid_high="101.2"),
        ]
        result = BacktestEngine(config()).run(
            bars, ScriptedStrategy([1, -1, -1])
        )
        self.assertEqual(len(result.trades), 2)
        first, second = result.trades
        self.assertEqual(first.side, "long")
        self.assertEqual(first.exit_reason, "signal")
        self.assertEqual(second.side, "short")
        self.assertEqual(first.exit_time, second.entry_time)
        self.assertEqual(first.exit_price, D("102"))
        self.assertEqual(second.entry_price, D("102"))

    def test_reversal_exit_rechecks_drawdown_before_opposite_entry(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "101", bid_low="100"),
            quote_bar(2, "100.81", "100.81", bid_low="100.81"),
        ]
        cfg = config(
            min_units=1,
            unit_step=1,
            slippage_price=D("0.05"),
            max_drawdown_fraction=D("0.00002"),
        )
        result = BacktestEngine(cfg).run(bars, ScriptedStrategy([1, -1]))
        self.assertTrue(result.risk_halted)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "signal")
        self.assertTrue(any(item.reason == "risk_halted" for item in result.rejected_orders))

    def test_entry_costs_can_trigger_drawdown_gate_immediately(self) -> None:
        bars = [quote_bar(0, "100"), quote_bar(1, "100")]
        cfg = config(
            max_drawdown_fraction=D("0.000005"),
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertTrue(result.risk_halted)
        self.assertEqual(result.halt_reason, "max_drawdown")
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "drawdown_stop")
        self.assertEqual(result.equity_curve[-1].position_units, 0)

    def test_intrabar_drawdown_threshold_precedes_stop_and_margin(self) -> None:
        cases = (
            (
                1,
                quote_bar(
                    1,
                    "100",
                    "100",
                    bid_high="100.2",
                    bid_low="99.4",
                ),
                D("100.10"),
                D("99.50"),
            ),
            (
                -1,
                quote_bar(
                    1,
                    "100",
                    "100",
                    bid_high="100.6",
                    bid_low="99.8",
                ),
                D("100"),
                D("100.60"),
            ),
        )
        cfg = config(
            risk_fraction=D("0.20"),
            stop_distance=D("1"),
            min_units=1,
            unit_step=1,
            max_drawdown_fraction=D("0.12"),
        )

        for target, entry_bar, entry_price, exit_price in cases:
            with self.subTest(target=target):
                result = BacktestEngine(cfg).run(
                    [quote_bar(0, "100"), entry_bar],
                    ConstantTarget(target),
                )
                trade = result.trades[0]
                self.assertTrue(result.risk_halted)
                self.assertEqual(result.halt_reason, "max_drawdown")
                self.assertEqual(trade.exit_reason, "drawdown_stop")
                self.assertEqual(trade.units, 200_000)
                self.assertEqual(trade.entry_price, entry_price)
                self.assertEqual(trade.exit_price, exit_price)
                self.assertEqual(trade.net_pnl, D("-120000.00"))
                self.assertEqual(result.max_drawdown, D("0.12"))

    def test_recovered_intrabar_excursion_is_kept_in_observed_max_drawdown(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="99.5"),
        ]
        cfg = config(
            risk_fraction=D("0.10"),
            stop_distance=D("1"),
            min_units=1,
            unit_step=1,
            max_drawdown_fraction=D("0.50"),
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))

        self.assertFalse(result.risk_halted)
        self.assertEqual(result.max_drawdown, D("0.06"))
        self.assertEqual(result.equity_curve[-1].drawdown, D("0.01"))

    def test_final_exit_costs_update_drawdown_halt_state(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "101", bid_low="100"),
            quote_bar(2, "100.81", "100.81", bid_low="100.81"),
        ]
        cfg = config(
            min_units=1,
            unit_step=1,
            slippage_price=D("0.05"),
            max_drawdown_fraction=D("0.00002"),
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertTrue(result.risk_halted)
        self.assertEqual(result.halt_reason, "max_drawdown")
        self.assertEqual(result.trades[0].exit_reason, "end_of_data")
        self.assertGreaterEqual(
            result.equity_curve[-1].drawdown,
            cfg.max_drawdown_fraction,
        )

    def test_phase1_rejects_disabling_final_liquidation(self) -> None:
        with self.assertRaisesRegex(ValueError, "close_at_end=false"):
            config(close_at_end=False)

    def test_used_margin_uses_same_liquidation_side_mark_as_equity(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "102"),
            quote_bar(2, "102", "102"),
        ]
        result = BacktestEngine(config()).run(bars, ConstantTarget(1))
        open_point = result.equity_curve[1]
        units = open_point.position_units
        expected = D(units) * D("102") * D("0.04")
        self.assertEqual(open_point.used_margin, expected)

    def test_drawdown_halts_and_rejects_queued_target(self) -> None:
        bars = [
            quote_bar(0, "100"),
            quote_bar(1, "100", "100", bid_low="99.8"),
            quote_bar(2, "98", "98", bid_low="97.8"),
            quote_bar(3, "99", "99", bid_low="98.8"),
        ]
        cfg = config(
            risk_fraction=D("0.01"),
            stop_distance=D("8"),
            min_units=1000,
            unit_step=1000,
            max_drawdown_fraction=D("0.001"),
        )
        result = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertTrue(result.risk_halted)
        self.assertEqual(result.halt_reason, "max_drawdown")
        self.assertEqual(result.trades[0].exit_reason, "drawdown_stop")
        self.assertTrue(any(item.reason == "risk_halted" for item in result.rejected_orders))
        self.assertEqual(result.equity_curve[-1].position_units, 0)

    def test_accounting_identity_and_determinism(self) -> None:
        bars = [quote_bar(i, str(100 + i)) for i in range(4)]
        cfg = config(commission_per_unit=D("0.001"))
        first = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        second = BacktestEngine(cfg).run(bars, ConstantTarget(1))
        self.assertEqual(first, second)
        self.assertEqual(
            first.final_balance - first.initial_balance,
            sum((trade.net_pnl for trade in first.trades), D("0")),
        )

    def test_engine_does_not_depend_on_ambient_decimal_context(self) -> None:
        bars = [
            quote_bar(0, "100.1234567890123456789012345"),
            quote_bar(
                1,
                "100.2345678901234567890123456",
                "100.3456789012345678901234567",
            ),
            quote_bar(
                2,
                "100.3456789012345678901234567",
                "100.4567890123456789012345678",
            ),
        ]
        with localcontext() as ambient:
            ambient.prec = 6
            ambient.rounding = ROUND_DOWN
            low_precision = BacktestEngine(config()).run(
                bars, ConstantTarget(1)
            )
        with localcontext() as ambient:
            ambient.prec = 18
            ambient.rounding = ROUND_UP
            high_precision = BacktestEngine(config()).run(
                bars, ConstantTarget(1)
            )
        self.assertEqual(low_precision, high_precision)
        self.assertEqual(
            BacktestEngine(config()).run(bars, ContextMutatingTarget()),
            high_precision,
        )


if __name__ == "__main__":
    unittest.main()
