from __future__ import annotations

from decimal import ROUND_DOWN, getcontext, localcontext
import unittest

from fx_autotrade.decimal_context import (
    DECIMAL_EMAX,
    DECIMAL_EMIN,
    DECIMAL_PRECISION,
    DECIMAL_ROUNDING,
    fixed_decimal_context,
    with_fixed_decimal_context,
)


class DecimalContextTests(unittest.TestCase):
    def test_context_is_fixed_and_callers_ambient_state_is_restored(self) -> None:
        with localcontext() as ambient:
            ambient.prec = 7
            ambient.rounding = ROUND_DOWN
            ambient.Emin = -99
            ambient.Emax = 99

            with fixed_decimal_context() as active:
                self.assertEqual(active.prec, DECIMAL_PRECISION)
                self.assertEqual(active.rounding, DECIMAL_ROUNDING)
                self.assertEqual(active.Emin, DECIMAL_EMIN)
                self.assertEqual(active.Emax, DECIMAL_EMAX)

            restored = getcontext()
            self.assertEqual(restored.prec, 7)
            self.assertEqual(restored.rounding, ROUND_DOWN)
            self.assertEqual(restored.Emin, -99)
            self.assertEqual(restored.Emax, 99)

    def test_decorator_restores_context_when_calculation_raises(self) -> None:
        @with_fixed_decimal_context
        def fail() -> None:
            self.assertEqual(getcontext().prec, DECIMAL_PRECISION)
            raise RuntimeError("expected")

        with localcontext() as ambient:
            ambient.prec = 9
            with self.assertRaisesRegex(RuntimeError, "expected"):
                fail()
            self.assertEqual(getcontext().prec, 9)


if __name__ == "__main__":
    unittest.main()
