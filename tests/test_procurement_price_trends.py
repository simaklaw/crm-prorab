"""Unit tests for procurement price trend aggregation and anomaly rules."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


def receipt(month, price, supplier_id=1, supplier_name="Поставщик А",
            material_id=10, purchase_request_id=None, material="Цемент",
            unit="мешок", qty=1000, transport=0):
    return {
        "created_at": month + "-15T10:00:00Z",
        "qty_milli": qty, "price_kop": price,
        "transport_cost_kop": transport, "supplier_id": supplier_id,
        "supplier_name": supplier_name, "material_id": material_id,
        "purchase_request_id": purchase_request_id,
        "material_name": material, "material_unit": unit,
    }


class ProcurementPriceTrendTest(unittest.TestCase):
    def test_weighted_monthly_price_and_supplier_delivery_cost(self):
        rows = [receipt("2026-01", 10000, purchase_request_id=1, qty=1000),
                receipt("2026-01", 20000, purchase_request_id=2, qty=3000, transport=4000)]
        series, alerts = server._build_procurement_price_trends(rows)
        self.assertEqual(len(series), 1)
        january = series[0]["months"][0]
        self.assertEqual(january["receipt_count"], 2)
        self.assertEqual(january["qty_milli"], 4000)
        self.assertEqual(january["average_supplier_price_kop"], 17500)
        self.assertEqual(january["average_landed_price_kop"], 18500)
        self.assertEqual(alerts, [])

    def test_alert_requires_two_receipts_in_both_adjacent_months(self):
        rows = [receipt("2026-01", 10000, purchase_request_id=1), receipt("2026-01", 10000, purchase_request_id=2),
                receipt("2026-02", 12500, purchase_request_id=3), receipt("2026-02", 12500, purchase_request_id=4)]
        _, alerts = server._build_procurement_price_trends(rows)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["increase_basis_points"], 2500)
        self.assertEqual(alerts[0]["from_month"], "2026-01")
        self.assertEqual(alerts[0]["month"], "2026-02")

    def test_single_receipt_does_not_create_false_alert(self):
        rows = [receipt("2026-01", 10000, purchase_request_id=1), receipt("2026-01", 10000, purchase_request_id=2),
                receipt("2026-02", 15000, purchase_request_id=3)]
        _, alerts = server._build_procurement_price_trends(rows)
        self.assertEqual(alerts, [])

    def test_gap_month_does_not_compare_non_adjacent_periods(self):
        rows = [receipt("2026-01", 10000, purchase_request_id=1), receipt("2026-01", 10000, purchase_request_id=2),
                receipt("2026-03", 15000, purchase_request_id=3), receipt("2026-03", 15000, purchase_request_id=4)]
        _, alerts = server._build_procurement_price_trends(rows)
        self.assertEqual(alerts, [])

    def test_material_unit_and_supplier_are_separate_series(self):
        rows = [receipt("2026-01", 10000, supplier_id=1, material_id=10, unit="мешок", purchase_request_id=1),
                receipt("2026-01", 11000, supplier_id=2, supplier_name="Поставщик Б",
                        material_id=10, unit="мешок", purchase_request_id=2),
                receipt("2026-01", 12000, supplier_id=1, material_id=10, unit="кг", purchase_request_id=3),
                receipt("2026-01", 13000, supplier_id=1, material_id=11, unit="мешок", purchase_request_id=4)]
        series, _ = server._build_procurement_price_trends(rows)
        self.assertEqual(len(series), 4)
        self.assertEqual({(x["material_unit"], x["supplier_id"]) for x in series},
                         {("мешок", 1), ("мешок", 2), ("кг", 1)})

    def test_partial_receipts_of_same_order_do_not_count_as_independent_orders(self):
        rows = [
            receipt("2026-01", 10000, purchase_request_id=1),
            receipt("2026-01", 10000, purchase_request_id=1),
            receipt("2026-02", 12500, purchase_request_id=2),
            receipt("2026-02", 12500, purchase_request_id=2),
        ]
        series, alerts = server._build_procurement_price_trends(rows)
        self.assertEqual(alerts, [])
        self.assertEqual([x["order_count"] for x in series[0]["months"]], [1, 1])
        self.assertEqual([x["receipt_count"] for x in series[0]["months"]], [2, 2])

    def test_alert_uses_distinct_orders_and_reports_both_counts(self):
        rows = [
            receipt("2026-01", 10000, purchase_request_id=1),
            receipt("2026-01", 10000, purchase_request_id=1),
            receipt("2026-01", 10000, purchase_request_id=2),
            receipt("2026-02", 12500, purchase_request_id=3),
            receipt("2026-02", 12500, purchase_request_id=4),
        ]
        _, alerts = server._build_procurement_price_trends(rows)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["previous_receipts"], 3)
        self.assertEqual(alerts[0]["previous_orders"], 2)
        self.assertEqual(alerts[0]["current_orders"], 2)

    def test_calendar_month_rollover(self):
        self.assertEqual(server._next_calendar_month("2026-12"), "2027-01")


if __name__ == "__main__":
    unittest.main()
