"""Regression tests: procurement analytics must include the complete receipt history."""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


class FakeHandler:
    def __init__(self):
        self.payload = None
        self.status = 200

    def require_user(self, conn, role=None):
        return {"id": 1, "company_id": 1, "role": "owner"}

    def send_json(self, payload, status=200, headers=None):
        self.payload = payload
        self.status = status


class ProcurementHistoryLimitTests(unittest.TestCase):
    RECEIPTS = 2001

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(server.SCHEMA)
        self.conn.execute(
            "INSERT INTO companies (id, name) VALUES (1, 'Тестовая компания')")
        self.conn.execute(
            "INSERT INTO users (id, company_id, username, name, role, salt, password_hash) "
            "VALUES (1, 1, 'owner', 'Владелец', 'owner', 'salt', 'hash')")
        self.conn.execute(
            "INSERT INTO projects (id, company_id, name) VALUES (1, 1, 'Объект')")
        self.conn.execute(
            "INSERT INTO materials (id, company_id, project_id, name, unit, created_at) "
            "VALUES (1, 1, 1, 'Цемент', 'мешок', '2026-01-01')")
        for i in range(1, self.RECEIPTS + 1):
            self.conn.execute(
                "INSERT INTO purchase_requests "
                "(id, company_id, project_id, requested_by, status, need_by, created_at, updated_at, supplier) "
                "VALUES (?, 1, 1, 1, 'received', '2026-01-20', '2026-01-01', '2026-01-01', 'Поставщик')",
                (i,))
            self.conn.execute(
                "INSERT INTO purchase_request_lines "
                "(id, request_id, material_id, name_snapshot, unit_snapshot, qty_milli, planned_price_kop) "
                "VALUES (?, ?, 1, 'Цемент', 'мешок', 1000, 10000)",
                (i, i))
            self.conn.execute(
                "INSERT INTO purchase_receipts "
                "(id, company_id, request_id, fingerprint, purchase_request_id, line_id, stock_move_id, "
                "qty_milli, price_kop, created_at) "
                "VALUES (?, 1, ?, 'fp', ?, ?, 1, 1000, 10000, '2026-01-15T10:00:00Z')",
                (i, f"receipt-{i}", i, i))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_company_procurement_analytics_uses_every_receipt(self):
        handler = FakeHandler()
        server.procurement_analytics(handler, self.conn)
        self.assertEqual(handler.payload["receipts_considered"], self.RECEIPTS)
        self.assertFalse(handler.payload["truncated"])
        self.assertEqual(handler.payload["rows"][0]["receipt_count"], self.RECEIPTS)

    def test_project_procurement_analytics_uses_every_receipt(self):
        handler = FakeHandler()
        server.project_procurement_analytics(handler, self.conn, "1")
        self.assertEqual(handler.payload["summary"]["receipt_count"], self.RECEIPTS)
        self.assertFalse(handler.payload["truncated"])
        self.assertEqual(handler.payload["rows"][0]["receipt_count"], self.RECEIPTS)

    def test_price_trends_uses_every_receipt(self):
        handler = FakeHandler()
        server.procurement_price_trends(handler, self.conn)
        self.assertEqual(handler.payload["receipts_considered"], self.RECEIPTS)
        self.assertFalse(handler.payload["truncated"])
        self.assertEqual(handler.payload["series"][0]["months"][0]["receipt_count"], self.RECEIPTS)


if __name__ == "__main__":
    unittest.main()
