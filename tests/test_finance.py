"""Unit-тесты чистого финансового домена без запуска HTTP-сервера и SQLite."""
import unittest

from finance import (
    amount_in_words,
    calculate_line_amount_kop,
    fmt_money,
    fmt_signed_money,
)


class FinanceDomainTests(unittest.TestCase):
    def test_line_amount_uses_half_up_rounding_in_integer_arithmetic(self):
        self.assertEqual(calculate_line_amount_kop(1000, 1000, 2**63 - 1), 1000)
        self.assertEqual(calculate_line_amount_kop(333, 333, 2**63 - 1), 111)
        self.assertEqual(calculate_line_amount_kop(1, 500, 2**63 - 1), 1)
        self.assertEqual(calculate_line_amount_kop(1, 499, 2**63 - 1), 0)
        self.assertEqual(calculate_line_amount_kop(-1, 500, 2**63 - 1), -1)
        self.assertEqual(calculate_line_amount_kop(1, -500, 2**63 - 1), -1)
        self.assertEqual(calculate_line_amount_kop(-1, -500, 2**63 - 1), 1)
        self.assertEqual(calculate_line_amount_kop(-1, 499, 2**63 - 1), 0)
        self.assertEqual(calculate_line_amount_kop(-1, -499, 2**63 - 1), 0)

    def test_line_amount_rejects_sqlite_integer_overflow(self):
        with self.assertRaisesRegex(ValueError, "превышает допустимый предел"):
            calculate_line_amount_kop(10**12, 10**12, 2**63 - 1)

    def test_money_formatting(self):
        self.assertEqual(fmt_money(123456789), "1\u00a0234\u00a0567,89\u00a0₽")
        self.assertEqual(fmt_signed_money(125), "+1,25\u00a0₽")
        self.assertEqual(fmt_signed_money(-125), "−1,25\u00a0₽")
        self.assertEqual(fmt_signed_money(0), "+0,00\u00a0₽")
        self.assertEqual(fmt_money(-150), "−1,50\u00a0₽")
        self.assertEqual(fmt_money(-1), "−0,01\u00a0₽")
        self.assertEqual(fmt_money(-100), "−1,00\u00a0₽")

    def test_amount_in_words(self):
        self.assertEqual(amount_in_words(0), "Ноль рублей 00 копеек")
        self.assertEqual(amount_in_words(100), "Один рубль 00 копеек")
        self.assertEqual(amount_in_words(200), "Два рубля 00 копеек")
        self.assertEqual(amount_in_words(2100), "Двадцать один рубль 00 копеек")
        self.assertEqual(amount_in_words(123456789), "Один миллион двести тридцать четыре тысячи пятьсот шестьдесят семь рублей 89 копеек")
        self.assertEqual(amount_in_words(-150), "Минус один рубль 50 копеек")
        self.assertEqual(amount_in_words(-1), "Минус ноль рублей 01 копейка")
        self.assertEqual(amount_in_words(-100), "Минус один рубль 00 копеек")


if __name__ == "__main__":
    unittest.main()
