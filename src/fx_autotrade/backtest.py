"""Deterministic, single-instrument FX backtester for Phase 1.

Scope and event policy
----------------------
* One instrument and at most one net position.
* The account currency equals the quote currency. ``quote_to_account`` exists
  for an explicit constant conversion, but synchronized cross conversion is a
  later phase.
* A signal produced from bar ``t`` can only execute at bar ``t + 1``.
* On each bar: opening gap protection -> queued target order -> post-execution
  drawdown gate -> intrabar protection -> close mark/DD -> next signal.
* Bid/Ask already contains spread; spread is never charged a second time.
* If stop, margin, and drawdown thresholds are reachable on one adverse OHLC
  path, the threshold reached first from the open wins. If the open gaps
  through stop and margin thresholds, margin call takes precedence. This
  conservative deterministic rule is recorded by the CLI in result metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, Sequence

from fx_autotrade.data import QuoteBar, validate_quote_bars
from fx_autotrade.decimal_context import (
    fixed_decimal_context,
    with_fixed_decimal_context,
)
from fx_autotrade.risk import (
    drawdown_fraction,
    required_margin,
    size_for_risk,
)


ZERO = Decimal("0")
ONE = Decimal("1")


class Strategy(Protocol):
    """Structural strategy interface used by the engine."""

    def signal(self, bars: Sequence[QuoteBar]) -> int: ...


@dataclass(frozen=True, slots=True)
class BacktestConfig:
    initial_balance: Decimal
    risk_fraction: Decimal
    stop_distance: Decimal
    quote_to_account: Decimal = ONE
    slippage_price: Decimal = ZERO
    commission_per_unit: Decimal = ZERO
    min_units: int = 1_000
    unit_step: int = 1_000
    margin_rate: Decimal = Decimal("0.04")
    maintenance_margin_ratio: Decimal = ONE
    max_drawdown_fraction: Decimal = Decimal("0.12")
    close_at_end: bool = True

    @with_fixed_decimal_context
    def __post_init__(self) -> None:
        positive = {
            "initial_balance": self.initial_balance,
            "risk_fraction": self.risk_fraction,
            "stop_distance": self.stop_distance,
            "quote_to_account": self.quote_to_account,
            "margin_rate": self.margin_rate,
            "maintenance_margin_ratio": self.maintenance_margin_ratio,
            "max_drawdown_fraction": self.max_drawdown_fraction,
        }
        for name, value in positive.items():
            if not isinstance(value, Decimal) or not value.is_finite() or value <= ZERO:
                raise ValueError(f"{name} must be a positive finite Decimal")
        non_negative = {
            "slippage_price": self.slippage_price,
            "commission_per_unit": self.commission_per_unit,
        }
        for name, value in non_negative.items():
            if not isinstance(value, Decimal) or not value.is_finite() or value < ZERO:
                raise ValueError(f"{name} must be a non-negative finite Decimal")
        if self.risk_fraction > ONE:
            raise ValueError("risk_fraction must not exceed 1")
        if self.margin_rate > ONE:
            raise ValueError("margin_rate must not exceed 1")
        if self.maintenance_margin_ratio > ONE:
            raise ValueError("maintenance_margin_ratio must not exceed 1")
        if self.margin_rate * self.maintenance_margin_ratio >= ONE:
            raise ValueError(
                "margin_rate * maintenance_margin_ratio must be less than 1"
            )
        if self.max_drawdown_fraction > ONE:
            raise ValueError("max_drawdown_fraction must not exceed 1")
        if not isinstance(self.min_units, int) or isinstance(self.min_units, bool):
            raise ValueError("min_units must be a positive integer")
        if self.min_units <= 0:
            raise ValueError("min_units must be a positive integer")
        if not isinstance(self.unit_step, int) or isinstance(self.unit_step, bool):
            raise ValueError("unit_step must be a positive integer")
        if self.unit_step <= 0:
            raise ValueError("unit_step must be a positive integer")
        if self.min_units % self.unit_step != 0:
            raise ValueError("min_units must be a multiple of unit_step")
        if not isinstance(self.close_at_end, bool):
            raise ValueError("close_at_end must be a boolean")
        if not self.close_at_end:
            raise ValueError("close_at_end=false is not supported in Phase 1")


@dataclass(frozen=True, slots=True)
class Trade:
    entry_time: datetime
    exit_time: datetime
    side: str
    units: int
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    entry_commission: Decimal
    exit_commission: Decimal
    net_pnl: Decimal
    exit_reason: str


@dataclass(frozen=True, slots=True)
class EquityPoint:
    timestamp: datetime
    balance: Decimal
    equity: Decimal
    peak_equity: Decimal
    drawdown: Decimal
    used_margin: Decimal
    position_side: int
    position_units: int


@dataclass(frozen=True, slots=True)
class OrderRejection:
    timestamp: datetime
    signal: int
    requested_units: int
    reason: str


@dataclass(frozen=True, slots=True)
class BacktestResult:
    initial_balance: Decimal
    final_balance: Decimal
    final_equity: Decimal
    max_drawdown: Decimal
    trades: tuple[Trade, ...]
    equity_curve: tuple[EquityPoint, ...]
    rejected_orders: tuple[OrderRejection, ...]
    risk_halted: bool
    halt_reason: str | None


@dataclass(slots=True)
class _Position:
    side: int
    units: int
    entry_time: datetime
    entry_price: Decimal
    stop_price: Decimal
    entry_commission: Decimal


class BacktestEngine:
    """Run a deterministic next-bar backtest."""

    def __init__(self, config: BacktestConfig) -> None:
        self.config = config

    @with_fixed_decimal_context
    def run(self, bars: Sequence[QuoteBar], strategy: Strategy) -> BacktestResult:
        ordered = tuple(bars)
        validate_quote_bars(ordered)

        cfg = self.config
        balance = cfg.initial_balance
        peak_equity = cfg.initial_balance
        observed_max_drawdown = ZERO
        position: _Position | None = None
        pending_target = 0
        risk_halted = False
        halt_reason: str | None = None
        trades: list[Trade] = []
        curve: list[EquityPoint] = []
        rejections: list[OrderRejection] = []

        def market_price(bar: QuoteBar, side: int, at: str) -> Decimal:
            if at == "open":
                return bar.bid_open if side == 1 else bar.ask_open
            if at == "close":
                return bar.bid_close if side == 1 else bar.ask_close
            raise ValueError(f"unsupported price point: {at}")

        def adverse_execution(base_price: Decimal, side: int) -> Decimal:
            # Closing a long is a sell; closing a short is a buy.
            price = (
                base_price - cfg.slippage_price
                if side == 1
                else base_price + cfg.slippage_price
            )
            if price <= ZERO:
                raise ValueError("slippage produced a non-positive execution price")
            return price

        def entry_execution(bar: QuoteBar, side: int) -> Decimal:
            price = (
                bar.ask_open + cfg.slippage_price
                if side == 1
                else bar.bid_open - cfg.slippage_price
            )
            if price <= ZERO:
                raise ValueError("slippage produced a non-positive entry price")
            return price

        def equity_at_price(price: Decimal) -> Decimal:
            if position is None:
                return balance
            gross = (
                Decimal(position.side)
                * (price - position.entry_price)
                * Decimal(position.units)
                * cfg.quote_to_account
            )
            return balance + gross

        def mark_equity(bar: QuoteBar, at: str = "close") -> Decimal:
            if position is None:
                return balance
            return equity_at_price(market_price(bar, position.side, at))

        def observe_equity(equity: Decimal) -> Decimal:
            """Update the high-water mark and maximum observed drawdown."""

            nonlocal peak_equity, observed_max_drawdown
            if equity > peak_equity:
                peak_equity = equity
            drawdown = drawdown_fraction(equity, peak_equity)
            if drawdown > observed_max_drawdown:
                observed_max_drawdown = drawdown
            return drawdown

        def latch_drawdown_halt() -> None:
            nonlocal risk_halted, halt_reason
            if not risk_halted:
                risk_halted = True
                halt_reason = "max_drawdown"

        def used_margin(bar: QuoteBar, at: str = "close") -> Decimal:
            if position is None:
                return ZERO
            return required_margin(
                position.units,
                market_price(bar, position.side, at),
                cfg.quote_to_account,
                cfg.margin_rate,
            )

        def close_position(
            bar: QuoteBar,
            base_price: Decimal,
            reason: str,
        ) -> None:
            nonlocal balance, position
            if position is None:
                return
            exit_price = adverse_execution(base_price, position.side)
            gross = (
                Decimal(position.side)
                * (exit_price - position.entry_price)
                * Decimal(position.units)
                * cfg.quote_to_account
            )
            exit_commission = cfg.commission_per_unit * Decimal(position.units)
            balance += gross - exit_commission
            trades.append(
                Trade(
                    entry_time=position.entry_time,
                    exit_time=bar.timestamp,
                    side="long" if position.side == 1 else "short",
                    units=position.units,
                    entry_price=position.entry_price,
                    exit_price=exit_price,
                    gross_pnl=gross,
                    entry_commission=position.entry_commission,
                    exit_commission=exit_commission,
                    net_pnl=gross - position.entry_commission - exit_commission,
                    exit_reason=reason,
                )
            )
            position = None

        def margin_liquidation_price(current: _Position) -> Decimal | None:
            units_value = Decimal(current.units) * cfg.quote_to_account
            mr = cfg.margin_rate * cfg.maintenance_margin_ratio
            if current.side == 1:
                denominator = ONE - mr
                threshold = (
                    current.entry_price - balance / units_value
                ) / denominator
            else:
                denominator = ONE + mr
                threshold = (
                    current.entry_price + balance / units_value
                ) / denominator
            return threshold if threshold > ZERO else None

        def drawdown_liquidation_price(current: _Position) -> Decimal | None:
            target_equity = peak_equity * (ONE - cfg.max_drawdown_fraction)
            units_value = Decimal(current.units) * cfg.quote_to_account
            threshold = current.entry_price + (
                Decimal(current.side) * (target_equity - balance) / units_value
            )
            return threshold if threshold > ZERO else None

        def opening_protection(bar: QuoteBar) -> bool:
            """Return True when an opening protective exit occurred."""

            if position is None:
                return False
            side = position.side
            open_price = market_price(bar, side, "open")
            margin_price = margin_liquidation_price(position)
            margin_gap = (
                margin_price is not None
                and (open_price <= margin_price if side == 1 else open_price >= margin_price)
            )
            stop_gap = (
                open_price <= position.stop_price
                if side == 1
                else open_price >= position.stop_price
            )
            if margin_gap:
                close_position(bar, open_price, "margin_call_gap")
                return True
            if stop_gap:
                close_position(bar, open_price, "stop_loss_gap")
                return True
            return False

        def intrabar_protection(bar: QuoteBar) -> bool:
            if position is None:
                return False
            side = position.side
            open_price = market_price(bar, side, "open")
            adverse_price = bar.bid_low if side == 1 else bar.ask_high
            margin_price = margin_liquidation_price(position)
            drawdown_price = drawdown_liquidation_price(position)

            candidates: list[tuple[Decimal, int, str]] = []

            def add_if_reachable(
                threshold: Decimal | None,
                priority: int,
                reason: str,
            ) -> None:
                if threshold is None:
                    return
                if side == 1:
                    reachable = adverse_price <= threshold <= open_price
                else:
                    reachable = open_price <= threshold <= adverse_price
                if reachable:
                    candidates.append((threshold, priority, reason))

            # Equal-price ties retain the existing conservative margin-first
            # policy. A stop tie follows, then the DD reason; realized costs at
            # either protective exit still latch the DD gate when applicable.
            add_if_reachable(margin_price, 0, "margin_call")
            add_if_reachable(position.stop_price, 1, "stop_loss")
            add_if_reachable(drawdown_price, 2, "drawdown_stop")

            if not candidates:
                # Even a recovered excursion contributes to observed max DD.
                observe_equity(equity_at_price(adverse_price))
                return False

            if side == 1:
                execution_base, _, reason = max(
                    candidates,
                    key=lambda item: (item[0], -item[1]),
                )
            else:
                execution_base, _, reason = min(
                    candidates,
                    key=lambda item: (item[0], item[1]),
                )

            threshold_drawdown = observe_equity(equity_at_price(execution_base))
            if reason == "drawdown_stop" or (
                threshold_drawdown >= cfg.max_drawdown_fraction
            ):
                latch_drawdown_halt()
            close_position(bar, execution_base, reason)
            realized_drawdown = observe_equity(balance)
            if realized_drawdown >= cfg.max_drawdown_fraction:
                latch_drawdown_halt()
            return True

        def open_position(bar: QuoteBar, side: int) -> bool:
            nonlocal balance, position
            risk_budget = balance * cfg.risk_fraction
            units = size_for_risk(
                risk_budget=risk_budget,
                stop_distance=cfg.stop_distance,
                quote_to_account=cfg.quote_to_account,
                slippage_price=cfg.slippage_price,
                commission_per_unit=cfg.commission_per_unit,
                min_units=cfg.min_units,
                unit_step=cfg.unit_step,
            )
            if units == 0:
                rejections.append(
                    OrderRejection(bar.timestamp, side, 0, "below_minimum_size")
                )
                return False

            entry_base = bar.ask_open if side == 1 else bar.bid_open
            price = entry_execution(bar, side)
            immediate_market = bar.bid_open if side == 1 else bar.ask_open
            stop_price = (
                entry_base - cfg.stop_distance
                if side == 1
                else entry_base + cfg.stop_distance
            )
            if stop_price <= ZERO:
                rejections.append(
                    OrderRejection(bar.timestamp, side, units, "invalid_stop_price")
                )
                return False
            stop_already_breached = (
                immediate_market <= stop_price
                if side == 1
                else immediate_market >= stop_price
            )
            if stop_already_breached:
                rejections.append(
                    OrderRejection(
                        bar.timestamp,
                        side,
                        units,
                        "stop_already_breached",
                    )
                )
                return False

            entry_commission = cfg.commission_per_unit * Decimal(units)
            margin = required_margin(
                units, immediate_market, cfg.quote_to_account, cfg.margin_rate
            )
            immediate_gross = (
                Decimal(side)
                * (immediate_market - price)
                * Decimal(units)
                * cfg.quote_to_account
            )
            projected_equity = balance - entry_commission + immediate_gross
            if projected_equity <= margin:
                rejections.append(
                    OrderRejection(bar.timestamp, side, units, "insufficient_margin")
                )
                return False

            balance -= entry_commission
            position = _Position(
                side=side,
                units=units,
                entry_time=bar.timestamp,
                entry_price=price,
                stop_price=stop_price,
                entry_commission=entry_commission,
            )
            return True

        def enforce_drawdown(bar: QuoteBar, at: str) -> bool:
            """Apply the high-water drawdown gate at a specific price point."""

            equity = mark_equity(bar, at)
            drawdown = observe_equity(equity)
            if not risk_halted and drawdown >= cfg.max_drawdown_fraction:
                latch_drawdown_halt()
                if position is not None:
                    close_position(
                        bar,
                        market_price(bar, position.side, at),
                        "drawdown_stop",
                    )
                    observe_equity(balance)
            return risk_halted

        def apply_target(bar: QuoteBar, target: int) -> None:
            if target not in (-1, 0, 1):
                raise ValueError("strategy signal must be -1, 0 or 1")
            if risk_halted:
                if target != 0:
                    rejections.append(
                        OrderRejection(bar.timestamp, target, 0, "risk_halted")
                    )
                return
            if position is not None and position.side != target:
                close_position(
                    bar,
                    market_price(bar, position.side, "open"),
                    "signal",
                )
                if enforce_drawdown(bar, "open"):
                    if target != 0:
                        rejections.append(
                            OrderRejection(bar.timestamp, target, 0, "risk_halted")
                        )
                    return
            if target != 0 and position is None:
                if open_position(bar, target):
                    # Spread, entry slippage, and entry commission are visible
                    # immediately and may exhaust the DD budget on this bar.
                    enforce_drawdown(bar, "open")

        for index, bar in enumerate(ordered):
            protective_exit = opening_protection(bar)

            # Opening equity can breach the DD limit before a queued entry.
            enforce_drawdown(bar, "open")

            if protective_exit:
                # Never immediately re-enter after a gap stop/margin event.
                pending_target = 0
            else:
                apply_target(bar, pending_target)

            intrabar_protection(bar)

            enforce_drawdown(bar, "close")
            closing_equity = mark_equity(bar, "close")
            closing_dd = drawdown_fraction(closing_equity, peak_equity)

            is_last = index == len(ordered) - 1
            if is_last and cfg.close_at_end and position is not None:
                close_position(
                    bar,
                    market_price(bar, position.side, "close"),
                    "end_of_data",
                )
                # Exit slippage and commission can cross the DD limit even
                # when the pre-liquidation close mark remains inside it.
                enforce_drawdown(bar, "close")
                closing_equity = balance
                closing_dd = drawdown_fraction(closing_equity, peak_equity)

            curve.append(
                EquityPoint(
                    timestamp=bar.timestamp,
                    balance=balance,
                    equity=closing_equity,
                    peak_equity=peak_equity,
                    drawdown=closing_dd,
                    used_margin=used_margin(bar, "close"),
                    position_side=position.side if position is not None else 0,
                    position_units=position.units if position is not None else 0,
                )
            )

            if not is_last and not risk_halted:
                # A tuple prefix makes future bars inaccessible to the strategy.
                # A nested context also prevents a third-party strategy from
                # mutating the engine's arithmetic context after it returns.
                with fixed_decimal_context():
                    pending_target = strategy.signal(tuple(ordered[: index + 1]))
                if pending_target not in (-1, 0, 1):
                    raise ValueError("strategy signal must be -1, 0 or 1")
            else:
                pending_target = 0

        final_equity = curve[-1].equity
        return BacktestResult(
            initial_balance=cfg.initial_balance,
            final_balance=balance,
            final_equity=final_equity,
            max_drawdown=observed_max_drawdown,
            trades=tuple(trades),
            equity_curve=tuple(curve),
            rejected_orders=tuple(rejections),
            risk_halted=risk_halted,
            halt_reason=halt_reason,
        )
