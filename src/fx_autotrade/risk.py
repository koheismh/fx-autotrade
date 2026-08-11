"""Small, deterministic risk calculations used by the backtester.

All monetary values are expected to be in account currency unless a parameter
name explicitly says otherwise.  Unit counts are returned as non-negative
integers; position direction belongs to the order layer, not the sizing layer.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import TypeAlias

from fx_autotrade.decimal_context import with_fixed_decimal_context


Numeric: TypeAlias = int | float | Decimal


def _finite_decimal(name: str, value: Numeric) -> Decimal:
    """Convert supported numeric input to a finite :class:`Decimal`.

    Floats are converted through their decimal string representation so a
    caller's literal ``0.1`` means decimal 0.1 rather than its binary expansion.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise TypeError(f"{name} must be a real number")
    try:
        converted = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ValueError(f"{name} must be a valid decimal number") from error
    if not converted.is_finite():
        raise ValueError(f"{name} must be finite")
    return converted


def _whole_units(name: str, value: Numeric, *, allow_zero: bool) -> int:
    converted = _finite_decimal(name, value)
    if converted < 0 or (not allow_zero and converted == 0):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be {qualifier}")
    if converted != converted.to_integral_value():
        raise ValueError(f"{name} must be a whole number of units")
    return int(converted)


def _floor_decimal_ratio(numerator: Decimal, denominator: Decimal) -> int:
    """Floor a non-negative Decimal ratio without context rounding.

    Decimal division honours the active context precision and can round a
    value just below an integer up to that integer.  Position sizing must
    never round upward, so calculate the quotient from each value's exact
    integer ratio instead.
    """

    numerator_integer, numerator_scale = numerator.as_integer_ratio()
    denominator_integer, denominator_scale = denominator.as_integer_ratio()
    return (numerator_integer * denominator_scale) // (
        numerator_scale * denominator_integer
    )


def _exact_fraction(value: Decimal) -> Fraction:
    numerator, denominator = value.as_integer_ratio()
    return Fraction(numerator, denominator)


@with_fixed_decimal_context
def floor_units(raw_units: Numeric, min_units: Numeric, unit_step: Numeric) -> int:
    """Round a raw position size down to the broker's unit grid.

    The result is never rounded up.  If the rounded result is below
    ``min_units``, zero is returned to mean "do not place an order".

    ``raw_units`` must be finite and non-negative.  ``min_units`` is a
    non-negative integer and ``unit_step`` is a positive integer.
    """

    raw = _finite_decimal("raw_units", raw_units)
    if raw < 0:
        raise ValueError("raw_units must be non-negative")
    minimum = _whole_units("min_units", min_units, allow_zero=True)
    step = _whole_units("unit_step", unit_step, allow_zero=False)

    rounded_steps = _floor_decimal_ratio(raw, Decimal(step))
    rounded = rounded_steps * step
    return rounded if rounded >= minimum else 0


@with_fixed_decimal_context
def size_for_risk(
    risk_budget: Numeric,
    stop_distance: Numeric,
    quote_to_account: Numeric,
    slippage_price: Numeric = 0,
    commission_per_unit: Numeric = 0,
    min_units: Numeric = 1_000,
    unit_step: Numeric = 1_000,
) -> int:
    """Return the largest valid unit size that does not exceed a risk budget.

    ``stop_distance`` and ``slippage_price`` are quote-currency price moves per
    base unit.  ``quote_to_account`` converts quote currency to account
    currency.  ``commission_per_unit`` is account currency per unit *per
    side*.  Entry and exit slippage and commissions are both included::

        loss_per_unit = (stop_distance + 2 * slippage_price) * conversion
                        + 2 * commission_per_unit

    The raw result is always floored through :func:`floor_units`; the function
    never spends more than ``risk_budget`` merely to reach the minimum size.
    """

    budget = _finite_decimal("risk_budget", risk_budget)
    stop = _finite_decimal("stop_distance", stop_distance)
    conversion = _finite_decimal("quote_to_account", quote_to_account)
    slippage = _finite_decimal("slippage_price", slippage_price)
    commission = _finite_decimal("commission_per_unit", commission_per_unit)

    if budget < 0:
        raise ValueError("risk_budget must be non-negative")
    if stop <= 0:
        raise ValueError("stop_distance must be positive")
    if conversion <= 0:
        raise ValueError("quote_to_account must be positive")
    if slippage < 0:
        raise ValueError("slippage_price must be non-negative")
    if commission < 0:
        raise ValueError("commission_per_unit must be non-negative")

    # Validate broker constraints even when a zero budget short-circuits sizing.
    minimum = _whole_units("min_units", min_units, allow_zero=True)
    step = _whole_units("unit_step", unit_step, allow_zero=False)
    if budget == 0:
        return 0

    loss_per_unit = (
        (_exact_fraction(stop) + 2 * _exact_fraction(slippage))
        * _exact_fraction(conversion)
        + 2 * _exact_fraction(commission)
    )
    if loss_per_unit <= 0:
        raise ValueError("per-unit loss must be finite and positive")

    # Floor the complete ratio exactly.  Dividing first under the active
    # Decimal context could round a value just below a unit boundary upward.
    raw_units = _exact_fraction(budget) / loss_per_unit
    rounded_steps = raw_units.numerator // (raw_units.denominator * step)
    rounded = rounded_steps * step
    return rounded if rounded >= minimum else 0


@with_fixed_decimal_context
def required_margin(
    units: Numeric,
    price: Numeric,
    quote_to_account: Numeric,
    margin_rate: Numeric,
) -> Decimal:
    """Return required account-currency margin for a position.

    ``units`` may be signed; its absolute magnitude is used so long and short
    positions require the same margin.  A zero margin rate is allowed for
    instruments that are explicitly configured as uncollateralised.
    """

    unit_count = _finite_decimal("units", units)
    market_price = _finite_decimal("price", price)
    conversion = _finite_decimal("quote_to_account", quote_to_account)
    rate = _finite_decimal("margin_rate", margin_rate)

    if market_price <= 0:
        raise ValueError("price must be positive")
    if conversion <= 0:
        raise ValueError("quote_to_account must be positive")
    if rate < 0:
        raise ValueError("margin_rate must be non-negative")

    margin = abs(unit_count) * market_price * conversion * rate
    if not margin.is_finite():
        raise ValueError("required margin must be finite")
    return margin


@with_fixed_decimal_context
def drawdown_fraction(equity: Numeric, peak: Numeric) -> Decimal:
    """Return current drawdown as a non-negative fraction of ``peak``.

    Equity above the supplied peak is not a drawdown and returns ``0.0``.
    Negative equity is permitted and consequently can produce drawdown above
    100 percent.  ``peak`` must be strictly positive.
    """

    current = _finite_decimal("equity", equity)
    high_water_mark = _finite_decimal("peak", peak)
    if high_water_mark <= 0:
        raise ValueError("peak must be positive")

    drawdown = (high_water_mark - current) / high_water_mark
    if not drawdown.is_finite():
        raise ValueError("drawdown must be finite")
    return max(Decimal(0), drawdown)
