import unittest

from stock_cost import allocate_return_cost, issue_cost_split


class StockCostArithmeticTests(unittest.TestCase):
    def test_unknown_legacy_pool_is_consumed_before_known_average_pool(self):
        first = issue_cost_split(
            known_qty_milli=5000,
            known_cost_kop=12500,
            unknown_qty_milli=2000,
            issue_qty_milli=3000,
        )
        self.assertEqual(first, {
            "unknown_qty_milli": 2000,
            "known_qty_milli": 1000,
            "cost_total_kop": 2500,
            "remaining_unknown_qty_milli": 0,
            "remaining_known_qty_milli": 4000,
            "remaining_known_cost_kop": 10000,
        })

    def test_known_pool_uses_current_balance_not_historical_receipts(self):
        # После двух ранее проведённых выдач в пуле осталось 3 единицы
        # с балансовой стоимостью 450,00. Новая выдача 1 единицы стоит 150,00.
        result = issue_cost_split(
            known_qty_milli=3000,
            known_cost_kop=45000,
            unknown_qty_milli=0,
            issue_qty_milli=1000,
        )
        self.assertEqual(result["cost_total_kop"], 15000)
        self.assertEqual(result["remaining_known_qty_milli"], 2000)
        self.assertEqual(result["remaining_known_cost_kop"], 30000)

    def test_final_issue_takes_exact_remaining_kopecks(self):
        first = issue_cost_split(known_qty_milli=3, known_cost_kop=1,
                                 unknown_qty_milli=0, issue_qty_milli=1)
        second = issue_cost_split(
            known_qty_milli=first["remaining_known_qty_milli"],
            known_cost_kop=first["remaining_known_cost_kop"],
            unknown_qty_milli=0, issue_qty_milli=1,
        )
        final = issue_cost_split(
            known_qty_milli=second["remaining_known_qty_milli"],
            known_cost_kop=second["remaining_known_cost_kop"],
            unknown_qty_milli=0, issue_qty_milli=1,
        )
        self.assertEqual(
            first["cost_total_kop"] + second["cost_total_kop"] + final["cost_total_kop"],
            1,
        )
        self.assertEqual(final["remaining_known_cost_kop"], 0)

    def test_partial_returns_restore_original_known_and_unknown_split(self):
        # Исходная выдача: 2 единицы из legacy-пула + 1 известная единица
        # стоимостью 100,01. Возвраты не должны оценивать legacy-часть.
        first = allocate_return_cost(
            issue_qty_milli=3000, issue_unknown_qty_milli=2000,
            issue_known_qty_milli=1000, issue_cost_kop=10001,
            already_returned_qty_milli=0, already_returned_unknown_qty_milli=0,
            already_returned_known_qty_milli=0, already_returned_cost_kop=0,
            return_qty_milli=1000,
        )
        second = allocate_return_cost(
            issue_qty_milli=3000, issue_unknown_qty_milli=2000,
            issue_known_qty_milli=1000, issue_cost_kop=10001,
            already_returned_qty_milli=1000,
            already_returned_unknown_qty_milli=667,
            already_returned_known_qty_milli=333,
            already_returned_cost_kop=3334,
            return_qty_milli=2000,
        )
        self.assertEqual(first["unknown_qty_milli"], 667)
        self.assertEqual(first["known_qty_milli"], 333)
        self.assertEqual(first["cost_total_kop"], 3334)
        self.assertEqual(second["unknown_qty_milli"], 1333)
        self.assertEqual(second["known_qty_milli"], 667)
        self.assertEqual(second["cost_total_kop"], 6667)
        self.assertEqual(first["cost_total_kop"] + second["cost_total_kop"], 10001)
        self.assertEqual(first["unknown_qty_milli"] + second["unknown_qty_milli"], 2000)
        self.assertEqual(first["known_qty_milli"] + second["known_qty_milli"], 1000)

    def test_rejects_issue_overdraw_and_return_overdraw(self):
        with self.assertRaises(ValueError):
            issue_cost_split(1000, 100, 0, 1001)
        with self.assertRaises(ValueError):
            allocate_return_cost(
                issue_qty_milli=1000, issue_unknown_qty_milli=0,
                issue_known_qty_milli=1000, issue_cost_kop=100,
                already_returned_qty_milli=0, already_returned_unknown_qty_milli=0,
                already_returned_known_qty_milli=0, already_returned_cost_kop=0,
                return_qty_milli=1001,
            )


if __name__ == "__main__":
    unittest.main()
