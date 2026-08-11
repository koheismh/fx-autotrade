"""Project-owned decimal arithmetic context.

``decimal`` uses a context-local ambient configuration.  Library callers and
test runners are free to change that configuration, so calculations that rely
on the ambient context are not reproducible.  This module provides a fresh,
fixed context for every protected call and always restores the caller's
context, including when an exception is raised.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import (
    Context,
    DivisionByZero,
    FloatOperation,
    InvalidOperation,
    Overflow,
    ROUND_HALF_EVEN,
    Underflow,
    localcontext,
)
from functools import wraps
from typing import ParamSpec, TypeVar


DECIMAL_PRECISION = 50
DECIMAL_ROUNDING = ROUND_HALF_EVEN
DECIMAL_EMIN = -999_999
DECIMAL_EMAX = 999_999

_P = ParamSpec("_P")
_R = TypeVar("_R")


def new_decimal_context() -> Context:
    """Return a fresh copy of the project's deterministic decimal context."""

    return Context(
        prec=DECIMAL_PRECISION,
        rounding=DECIMAL_ROUNDING,
        Emin=DECIMAL_EMIN,
        Emax=DECIMAL_EMAX,
        capitals=1,
        clamp=0,
        traps=[
            InvalidOperation,
            DivisionByZero,
            Overflow,
            Underflow,
            FloatOperation,
        ],
    )


@contextmanager
def fixed_decimal_context() -> Iterator[Context]:
    """Run a block under the project context and restore ambient state after."""

    with localcontext(new_decimal_context()) as active_context:
        active_context.clear_flags()
        yield active_context


def with_fixed_decimal_context(
    function: Callable[_P, _R],
) -> Callable[_P, _R]:
    """Decorate a synchronous calculation with :func:`fixed_decimal_context`."""

    @wraps(function)
    def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with fixed_decimal_context():
            return function(*args, **kwargs)

    return wrapped
