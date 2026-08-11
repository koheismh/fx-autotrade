"""Dependency-light performance metrics for equity and trade P&L streams.

This module intentionally knows nothing about the backtest engine's concrete
record classes.  Callers may provide plain numbers, mappings, or objects that
conform structurally to :class:`SupportsEquity` / :class:`SupportsPnl`.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from decimal import Decimal
from numbers import Real
from statistics import fmean, stdev
from typing import Protocol, TypeAlias


Numeric: TypeAlias = Real | Decimal


class SupportsEquity(Protocol):
    """Structural interface accepted for an equity observation."""

    @property
    def equity(self) -> Numeric: ...


class SupportsPnl(Protocol):
    """Structural interface accepted for a trade P&L observation."""

    @property
    def pnl(self) -> Numeric: ...


EquityValue: TypeAlias = Numeric | Mapping[str, object] | SupportsEquity
PnlValue: TypeAlias = Numeric | Mapping[str, object] | SupportsPnl
MetricValue: TypeAlias = float | int | None


def _finite_real(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        raise TypeError(f"{name} must be a real number")
    converted = float(value)
    if not math.isfinite(converted):
        raise ValueError(f"{name} must be finite")
    return converted


def _extract_value(
    item: object,
    *,
    index: int,
    kind: str,
    keys: tuple[str, ...],
) -> float:
    if isinstance(item, (Real, Decimal)) and not isinstance(item, bool):
        return _finite_real(f"{kind}[{index}]", item)

    if isinstance(item, Mapping):
        for key in keys:
            if key in item:
                return _finite_real(f"{kind}[{index}][{key!r}]", item[key])
        expected = ", ".join(repr(key) for key in keys)
        raise KeyError(f"{kind}[{index}] must contain one of: {expected}")

    for attribute in keys:
        if hasattr(item, attribute):
            return _finite_real(
                f"{kind}[{index}].{attribute}", getattr(item, attribute)
            )

    expected = ", ".join(keys)
    raise TypeError(
        f"{kind}[{index}] must be a number, mapping, or object exposing {expected}"
    )


def _equity_numbers(values: Iterable[EquityValue]) -> list[float]:
    return [
        _extract_value(
            item,
            index=index,
            kind="equity_values",
            keys=("equity", "value"),
        )
        for index, item in enumerate(values)
    ]


def _pnl_numbers(values: Iterable[PnlValue]) -> list[float]:
    # Prefer an explicitly net field whenever both gross and net fields exist.
    return [
        _extract_value(
            item,
            index=index,
            kind="trade_pnls",
            keys=("net_pnl", "pnl", "realized_pnl", "profit"),
        )
        for index, item in enumerate(values)
    ]


def _period_returns(initial_balance: float, equities: list[float]) -> list[float]:
    if not equities:
        return []

    # Support both common conventions: a curve that includes its initial point
    # and a stream containing only observations after the initial balance.
    curve = equities if equities[0] == initial_balance else [initial_balance, *equities]
    returns: list[float] = []
    for previous, current in zip(curve, curve[1:]):
        if previous == 0:
            # Once an account is at zero, percentage return is undefined.  A
            # flat zero balance contributes zero instead of NaN/Infinity.
            period_return = 0.0 if current == 0 else (current / initial_balance)
        else:
            period_return = (current - previous) / abs(previous)
        if not math.isfinite(period_return):
            raise ValueError("period return must be finite")
        returns.append(period_return)
    return returns


def _maximum_drawdown(initial_balance: float, equities: list[float]) -> float:
    peak = initial_balance
    maximum = 0.0
    for equity in equities:
        if equity > peak:
            peak = equity
            continue
        drawdown = (peak - equity) / peak
        if drawdown > maximum:
            maximum = drawdown
    return maximum


def _annualized_sharpe(returns: list[float], periods_per_year: float) -> float:
    if len(returns) < 2:
        return 0.0
    sample_deviation = stdev(returns)
    if sample_deviation == 0:
        return 0.0
    result = fmean(returns) / sample_deviation * math.sqrt(periods_per_year)
    # Practical input produces a finite value, but never leak a non-standard
    # JSON NaN/Infinity if extreme finite inputs overflow the calculation.
    return result if math.isfinite(result) else 0.0


def compute_metrics(
    initial_balance: Numeric,
    equity_values: Iterable[EquityValue],
    trade_pnls: Iterable[PnlValue],
    periods_per_year: Numeric,
) -> dict[str, MetricValue]:
    """Compute core backtest metrics without importing engine record types.

    Returned fractions are decimal fractions (for example, ``0.10`` means ten
    percent).  Sharpe uses arithmetic period returns, sample standard
    deviation, no risk-free-rate adjustment, and the supplied annualisation
    factor.

    Profit factor is gross profit divided by absolute gross loss.  When there
    are no losses it is ``None`` if profit is positive (mathematically
    unbounded), or ``0.0`` when there is no profit either.  This deliberately
    avoids serialising Infinity; every returned value is strict-JSON safe.
    """

    starting_balance = _finite_real("initial_balance", initial_balance)
    annual_periods = _finite_real("periods_per_year", periods_per_year)
    if starting_balance <= 0:
        raise ValueError("initial_balance must be positive")
    if annual_periods <= 0:
        raise ValueError("periods_per_year must be positive")

    equities = _equity_numbers(equity_values)
    pnls = _pnl_numbers(trade_pnls)

    final_equity = equities[-1] if equities else starting_balance
    total_return = (final_equity - starting_balance) / starting_balance
    maximum_drawdown = _maximum_drawdown(starting_balance, equities)
    annualized_sharpe = _annualized_sharpe(
        _period_returns(starting_balance, equities), annual_periods
    )

    gross_profit = math.fsum(pnl for pnl in pnls if pnl > 0)
    gross_loss = -math.fsum(pnl for pnl in pnls if pnl < 0)
    net_profit = math.fsum(pnls)
    if gross_loss == 0:
        profit_factor: float | None = None if gross_profit > 0 else 0.0
    else:
        ratio = gross_profit / gross_loss
        profit_factor = ratio if math.isfinite(ratio) else None

    count = len(pnls)
    wins = sum(pnl > 0 for pnl in pnls)
    win_rate = wins / count if count else 0.0

    finite_metrics = {
        "total_return": total_return,
        "max_drawdown": maximum_drawdown,
        "annualized_sharpe": annualized_sharpe,
        "win_rate": win_rate,
        "net_profit": net_profit,
    }
    if not all(math.isfinite(value) for value in finite_metrics.values()):
        raise ValueError("calculated metrics must be finite")

    return {
        "total_return": total_return,
        "max_drawdown": maximum_drawdown,
        "annualized_sharpe": annualized_sharpe,
        "profit_factor": profit_factor,
        "win_rate": win_rate,
        "trade_count": count,
        "net_profit": net_profit,
    }
