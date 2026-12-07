"""OPS-972: published playback intervals follow contract v3 PositiveSeconds."""

import math
from decimal import Decimal
import pathlib
import re
import unittest

from service.adapters.base import AdapterError, public_interval


class PublicIntervalTests(unittest.TestCase):
    def test_raw_boundary_floats_get_at_most_four_fractional_digits(self):
        for raw in (1.527839379501529, 1.5556833125883713, 1.0, 2.5, 3599.99999, 1 / 3, 7.123456789):
            with self.subTest(raw=raw):
                value = public_interval(raw)
                self.assertGreaterEqual(Decimal(repr(value)).as_tuple().exponent, -4, repr(value))
                self.assertTrue(0 < value <= 3600)

    def test_nearest_even_on_the_shortest_decimal_like_time(self):
        self.assertEqual(public_interval(1.527839379501529), 1.5278)
        self.assertEqual(public_interval(1.00005), 1.0)
        self.assertEqual(public_interval(1.00015), 1.0002)
        self.assertEqual(public_interval(4.0), 4.0)

    def test_bounds_are_clamped_never_widened(self):
        self.assertEqual(public_interval(5000.0), 3600.0)
        self.assertEqual(public_interval(0.00001), 0.0001)

    def test_invalid_values_refuse(self):
        for raw in (0, -1.0, math.inf, math.nan, None, True, "1.5"):
            with self.subTest(raw=raw), self.assertRaises(AdapterError):
                public_interval(raw)

    def test_runtime_publishes_every_interval_through_the_projection(self):
        source = (pathlib.Path(__file__).resolve().parents[1] / "service" / "v3_runtime.py").read_text()
        writes = re.findall(r'\["now"\]\["interval"\]\s*=\s*([^\n]+)', source)
        self.assertTrue(writes)
        for expression in writes:
            self.assertTrue(expression.strip() == "None" or "public_interval(" in expression, expression)


if __name__ == "__main__":
    unittest.main()
