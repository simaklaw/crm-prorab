"""Граничные проверки денежных сумм и количеств до записи в SQLite."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


class NumericLimitsTest(unittest.TestCase):
    def test_quantity_limit_and_decimal_comma(self):
        self.assertEqual(server.qty_to_milli("1 000,125".replace(" ", "")), 1_000_125)
        self.assertEqual(server.qty_to_milli("1000000000"), server.MAX_QTY_MILLI)
        with self.assertRaises(server.ApiError):
            server.qty_to_milli("1000000000.001")
        with self.assertRaises(server.ApiError):
            server.qty_to_milli("1e100")

    def test_price_limit(self):
        self.assertEqual(server.price_to_kop("10000000000"), server.MAX_PRICE_KOP)
        with self.assertRaises(server.ApiError):
            server.price_to_kop("10000000000.01")
        with self.assertRaises(server.ApiError):
            server.price_to_kop("1e100")

    def test_line_rounding_and_sqlite_integer_bound(self):
        self.assertEqual(server.line_amount_kop(1000, 1000), 1000)
        self.assertEqual(server.line_amount_kop(333, 333), 111)
        self.assertEqual(server.line_amount_kop(1, 500), 1)
        with self.assertRaises(server.ApiError):
            server.line_amount_kop(server.MAX_QTY_MILLI, server.MAX_PRICE_KOP)


if __name__ == "__main__":
    unittest.main()
