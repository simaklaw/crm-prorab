"""Сквозной сценарий заявки на закупку, согласования и прихода на склад."""
import http.client
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402


class ProcurementApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_procurement_")
        cls.db = str(Path(cls.tmp) / "procurement.sqlite3")
        cls.srv = server.make_server("127.0.0.1", 0, cls.db)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.owner = cls.login("owner", "owner123")
        cls.foreman = cls.login("prorab", "prorab123")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def request(cls, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=15)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
        conn.close()
        return status, json.loads(raw) if raw else {}

    @classmethod
    def login(cls, username, password):
        status, data = cls.request("POST", "/api/login",
                                   {"username": username, "password": password})
        if status != 200:
            raise AssertionError(f"Login failed: {status}, {data}")
        # The session cookie is returned by Set-Cookie, so use a separate login
        # helper below which retains the header.
        return cls._cookie_for(username, password)

    @classmethod
    def _cookie_for(cls, username, password):
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=15)
        payload = json.dumps({"username": username, "password": password}).encode()
        conn.request("POST", "/api/login", body=payload,
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        cookie = (response.getheader("Set-Cookie") or "").split(";")[0]
        status = response.status
        conn.close()
        if status != 200 or not cookie:
            raise AssertionError("Session cookie was not issued")
        return cookie

    def test_request_approval_order_partial_and_final_receipt(self):
        status, project = self.request("POST", "/api/projects", {
            "name": "Объект для закупок", "address": "Тестовый адрес",
        }, self.owner)
        self.assertEqual(status, 201, project)
        pid = project["id"]
        status, item = self.request("POST", f"/api/projects/{pid}/estimate/manual", {
            "name": "Подготовительные работы", "unit": "шт", "qty": "10", "price": "100",
        }, self.owner)
        self.assertEqual(status, 201, item)
        status, task = self.request("POST", f"/api/projects/{pid}/tasks", {
            "estimate_item_id": item["id"], "assignee_id": 2,
            "due_date": "2027-01-20", "plan_qty": "10",
        }, self.owner)
        self.assertEqual(status, 200, task)

        status, material = self.request("POST", f"/api/projects/{pid}/materials", {
            "name": "Цемент М500", "unit": "мешок", "min_qty": "2",
        }, self.owner)
        self.assertEqual(status, 201, material)
        material_id = material["id"]
        status, material2 = self.request("POST", f"/api/projects/{pid}/materials", {
            "name": "Арматура 12", "unit": "м",
        }, self.owner)
        self.assertEqual(status, 201, material2)
        material2_id = material2["id"]

        status, created = self.request("POST", f"/api/projects/{pid}/purchase-requests", {
            "request_id": "proc-request-001",
            "need_by": "2027-01-15",
            "comment": "Нужно до заливки перекрытия",
            "items": [{"material_id": material_id, "qty": "10"}, {"material_id": material2_id, "qty": "5"}],
        }, self.foreman)
        self.assertEqual(status, 201, created)
        request_id = created["request"]["id"]
        self.assertEqual(created["request"]["status"], "pending")
        self.assertEqual(created["request"]["lines"][0]["qty_milli"], 10000)
        self.assertEqual(created["request"]["history"][0]["action"], "created")
        self.assertEqual(len(created["request"]["history"][0]["details"]["snapshot"]["lines"]), 2)
        status, replay_request = self.request("POST", f"/api/projects/{pid}/purchase-requests", {
            "request_id": "proc-request-001",
            "need_by": "2027-01-15",
            "comment": "Нужно до заливки перекрытия",
            "items": [{"material_id": material_id, "qty": "10"}, {"material_id": material2_id, "qty": "5"}],
        }, self.foreman)
        self.assertEqual(status, 200, replay_request)
        self.assertTrue(replay_request["idempotent"])
        self.assertEqual(replay_request["request"]["id"], request_id)
        status, changed_replay = self.request("POST", f"/api/projects/{pid}/purchase-requests", {
            "request_id": "proc-request-001",
            "need_by": "2027-01-16",
            "comment": "Изменённый состав с тем же ключом",
            "items": [{"material_id": material_id, "qty": "10"}, {"material_id": material2_id, "qty": "5"}],
        }, self.foreman)
        self.assertEqual(status, 409, changed_replay)

        status, archive = self.request("POST", f"/api/projects/{pid}/archive",
                                       {"reason": "Проверка незавершённой закупки"}, self.owner)
        self.assertEqual(status, 409, archive)
        self.assertIn("open_purchase_requests", [x["code"] for x in archive.get("blockers", [])])

        status, denied = self.request("POST", f"/api/purchase-requests/{request_id}/decision",
                                      {"action": "approve"}, self.foreman)
        self.assertEqual(status, 403)

        status, listing = self.request("GET", f"/api/projects/{pid}/purchase-requests", cookie=self.owner)
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["requests"]), 1)

        status, decision = self.request("POST", f"/api/purchase-requests/{request_id}/decision",
                                         {"action": "approve", "comment": "Согласовано",
                                          "items": [{"material_id": material_id, "qty": "8"}, {"material_id": material2_id, "qty": "4"}],
                                          "need_by": "2027-01-16"}, self.owner)
        self.assertEqual(status, 200, decision)
        self.assertEqual(decision["status"], "approved")
        self.assertEqual(decision["request"]["need_by"], "2027-01-16")
        self.assertEqual(decision["request"]["lines"][0]["qty_milli"], 8000)
        approval_history = decision["request"]["history"][-1]
        self.assertEqual(approval_history["action"], "approve")
        self.assertEqual(approval_history["details"]["before"]["lines"][0]["qty_milli"], 10000)
        self.assertEqual(approval_history["details"]["after"]["lines"][0]["qty_milli"], 8000)
        self.assertEqual(approval_history["details"]["before"]["need_by"], "2027-01-15")
        self.assertEqual(approval_history["details"]["after"]["need_by"], "2027-01-16")
        line_id = decision["request"]["lines"][0]["id"]
        line2_id = decision["request"]["lines"][1]["id"]
        self.assertEqual(decision["request"]["lines"][1]["qty_milli"], 4000)

        status, order = self.request("PATCH", f"/api/purchase-requests/{request_id}/order", {
            "supplier": "ООО Поставщик", "order_number": "PO-2027-001",
            "expected_delivery": "2027-01-14",
        }, self.owner)
        self.assertEqual(status, 200, order)
        self.assertEqual(order["request"]["history"][-1]["action"], "order_updated")

        line_id = created["request"]["lines"][0]["id"]
        first = {
            "line_id": line_id, "qty": "4", "price": "125.50",
            "request_id": "proc-receipt-001",
        }
        conn = server.connect()
        try:
            conn.execute(
                "CREATE TRIGGER fail_purchase_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='purchase_received' "
                "BEGIN SELECT RAISE(ABORT, 'injected purchase audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        status, failed_receipt = self.request(
            "POST", f"/api/purchase-requests/{request_id}/receive", first, self.owner)
        self.assertEqual(status, 500, failed_receipt)
        conn = server.connect()
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM stock_moves WHERE material_id=?", (material_id,)
            ).fetchone()[0], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE material_id=?", (material_id,)
            ).fetchone()[0], 0)
            conn.execute("DROP TRIGGER fail_purchase_audit")
            conn.commit()
        finally:
            conn.close()

        status, receipt = self.request("POST", f"/api/purchase-requests/{request_id}/receive",
                                       first, self.owner)
        self.assertEqual(status, 201, receipt)
        self.assertEqual(receipt["status"], "partially_received")
        status, too_many = self.request("POST", f"/api/purchase-requests/{request_id}/receive", {
            "line_id": line_id, "qty": "5", "price": "125.50",
            "request_id": "proc-receipt-over",
        }, self.owner)
        self.assertEqual(status, 400, too_many)

        status, replay = self.request("POST", f"/api/purchase-requests/{request_id}/receive",
                                      first, self.owner)
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["stock_move_id"], receipt["stock_move_id"])

        status, final = self.request("POST", f"/api/purchase-requests/{request_id}/receive", {
            "line_id": line_id, "qty": "4", "price": "130",
            "request_id": "proc-receipt-002",
        }, self.owner)
        self.assertEqual(status, 201, final)
        self.assertEqual(final["status"], "partially_received")
        status, second_line_receipt = self.request("POST", f"/api/purchase-requests/{request_id}/receive", {
            "line_id": line2_id, "qty": "4", "price": "130",
            "request_id": "proc-receipt-004",
        }, self.owner)
        self.assertEqual(status, 201, second_line_receipt)
        self.assertEqual(second_line_receipt["status"], "received")

        status, materials = self.request("GET", f"/api/projects/{pid}/materials", cookie=self.owner)
        self.assertEqual(status, 200)
        stock = next(x for x in materials["materials"] if x["id"] == material_id)
        self.assertEqual(stock["balance_milli"], 8000)
        self.assertEqual(stock["purchased_kop"], 102200)  # 4*125.50 + 4*130
        stock2 = next(x for x in materials["materials"] if x["id"] == material2_id)
        self.assertEqual(stock2["balance_milli"], 4000)
        self.assertEqual(stock2["purchased_kop"], 52000)

        # New purchase receipts are mirrored into the append-only cost ledger
        # in the same transaction; a retry must not duplicate the event.
        conn = server.connect()
        try:
            events = conn.execute(
                "SELECT material_id, event_type, qty_delta_milli, unknown_qty_delta_milli, "
                "cost_delta_kop, source_type, source_id FROM stock_cost_events "
                "WHERE material_id IN (?,?) ORDER BY material_id, id",
                (material_id, material2_id)).fetchall()
            by_material = {}
            for event in events:
                by_material.setdefault(int(event["material_id"]), []).append(dict(event))
            self.assertEqual(len(by_material[material_id]), 2)
            self.assertEqual(
                [(e["event_type"], e["qty_delta_milli"], e["unknown_qty_delta_milli"], e["cost_delta_kop"])
                 for e in by_material[material_id]],
                [("receipt", 4000, 0, 50200), ("receipt", 4000, 0, 52000)])
            self.assertEqual(
                [(e["event_type"], e["qty_delta_milli"], e["cost_delta_kop"])
                 for e in by_material[material2_id]],
                [("receipt", 4000, 52000)])
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM stock_cost_events WHERE source_type='stock_move' "
                    "AND source_id=?", (receipt["stock_move_id"],)
                ).fetchone()[0], 1)
        finally:
            conn.close()

        status, completed_replay = self.request("POST", f"/api/purchase-requests/{request_id}/receive", {
            "line_id": line_id, "qty": "0.001", "price": "130",
            "request_id": "proc-receipt-after-complete",
        }, self.owner)
        self.assertEqual(status, 409, completed_replay)

        status, history_listing = self.request(
            "GET", f"/api/projects/{pid}/purchase-requests", cookie=self.owner)
        self.assertEqual(status, 200, history_listing)
        history = history_listing["requests"][0]["history"]
        actions = [entry["action"] for entry in history]
        self.assertEqual(actions.count("created"), 1)
        self.assertEqual(actions.count("approve"), 1)
        self.assertEqual(actions.count("order_updated"), 1)
        self.assertEqual(actions.count("received"), 3)
        receipt_events = [entry for entry in history if entry["action"] == "received"]
        self.assertEqual(sum(entry["details"]["receipt"]["qty_milli"] for entry in receipt_events), 12000)
        history_id = history[-1]["id"]
        conn = server.connect()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE purchase_request_history SET actor_name='подмена' WHERE id=?",
                    (history_id,))
        finally:
            conn.close()
        conn = server.connect()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM purchase_request_history WHERE id=?", (history_id,))
        finally:
            conn.close()

        status, archived = self.request("POST", f"/api/projects/{pid}/archive",
                                        {"reason": "Закупка полностью получена"}, self.owner)
        self.assertEqual(status, 200, archived)

        self.assertEqual(second_line_receipt["status"], "received")


    def test_delivery_transport_allocation_preserves_every_kopeck_and_is_idempotent(self):
        status, project = self.request("POST", "/api/projects", {
            "name": "Объект для распределения доставки",
        }, self.owner)
        self.assertEqual(status, 201, project)
        status, membership = self.request(
            "POST", f"/api/projects/{project['id']}/members", {"user_id": 2}, self.owner)
        self.assertEqual(status, 201, membership)

        material_ids = []
        for name in ("Материал А", "Материал Б"):
            status, material = self.request(
                "POST", f"/api/projects/{project['id']}/materials",
                {"name": name, "unit": "шт"}, self.owner)
            self.assertEqual(status, 201, material)
            material_ids.append(material["id"])

        status, purchase = self.request(
            "POST", f"/api/projects/{project['id']}/purchase-requests", {
                "request_id": "delivery-allocation-01",
                "need_by": "2027-01-20",
                "items": [{"material_id": mid, "qty": "1"} for mid in material_ids],
            }, self.foreman)
        self.assertEqual(status, 201, purchase)
        request_id = purchase["request"]["id"]
        lines = purchase["request"]["lines"]

        status, decision = self.request(
            "POST", f"/api/purchase-requests/{request_id}/decision", {
                "action": "approve", "comment": "Согласовано",
                "items": [{"material_id": mid, "qty": "1"} for mid in material_ids],
            }, self.owner)
        self.assertEqual(status, 200, decision)
        status, order = self.request(
            "PATCH", f"/api/purchase-requests/{request_id}/order", {
                "supplier": "Поставщик для проверки доставки",
                "order_number": "DELIVERY-001",
            }, self.owner)
        self.assertEqual(status, 200, order)

        for index, line in enumerate(lines, start=1):
            status, receipt = self.request(
                "POST", f"/api/purchase-requests/{request_id}/receive", {
                    "line_id": line["id"], "qty": "1", "price": "10.00",
                    "request_id": f"delivery-receipt-0{index}",
                    "delivery_ref": "ONE-DELIVERY",
                }, self.owner)
            self.assertEqual(status, 201, receipt)

        status, details = self.request(
            "GET", f"/api/projects/{project['id']}/purchase-requests", cookie=self.owner)
        self.assertEqual(status, 200, details)
        delivery = details["requests"][0]["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 2)

        status, allocated = self.request(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.01"}, self.owner)
        self.assertEqual(status, 200, allocated)
        self.assertEqual(allocated["transport_cost_kop"], 1)
        self.assertEqual(sum(x["transport_cost_kop"] for x in allocated["allocations"]), 1)
        self.assertEqual(
            [x["transport_cost_kop"] for x in allocated["allocations"]], [1, 0])

        status, replay = self.request(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.01"}, self.owner)
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["transport_cost_kop"], 1)

        status, conflict = self.request(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.02"}, self.owner)
        self.assertEqual(status, 409, conflict)

        conn = server.connect()
        try:
            rows = conn.execute(
                "SELECT transport_cost_kop FROM purchase_delivery_allocations "
                "WHERE delivery_id=? ORDER BY receipt_id", (delivery["id"],)).fetchall()
            self.assertEqual([int(row["transport_cost_kop"]) for row in rows], [1, 0])
            self.assertEqual(sum(int(row["transport_cost_kop"]) for row in rows), 1)
        finally:
            conn.close()

    def test_supplier_active_flag_requires_json_boolean(self):
        status, created = self.request("POST", "/api/suppliers", {
            "name": "ООО Поставщик для проверки",
            "inn": "1234567890",
            "contact_name": "Иван",
            "phone": "+7 900 000-00-00",
        }, self.owner)
        self.assertEqual(status, 201, created)
        supplier_id = created["supplier"]["id"]
        self.assertEqual(created["supplier"]["is_active"], 1)

        status, denied = self.request("GET", "/api/suppliers", cookie=self.foreman)
        self.assertEqual(status, 403, denied)

        status, deactivated = self.request(
            "PATCH", f"/api/suppliers/{supplier_id}", {"is_active": False}, self.owner)
        self.assertEqual(status, 200, deactivated)
        self.assertEqual(deactivated["supplier"]["is_active"], 0)

        for invalid_value in ("false", "true", 0, 1, None):
            with self.subTest(invalid_value=invalid_value):
                status, error = self.request(
                    "PATCH", f"/api/suppliers/{supplier_id}",
                    {"is_active": invalid_value}, self.owner)
                self.assertEqual(status, 400, error)
                self.assertIn("is_active", error.get("error", ""))

        status, still_inactive = self.request(
            "GET", "/api/suppliers", cookie=self.owner)
        self.assertEqual(status, 200, still_inactive)
        supplier = next(x for x in still_inactive["suppliers"] if x["id"] == supplier_id)
        self.assertEqual(supplier["is_active"], 0)

        status, activated = self.request(
            "PATCH", f"/api/suppliers/{supplier_id}", {"is_active": True}, self.owner)
        self.assertEqual(status, 200, activated)
        self.assertEqual(activated["supplier"]["is_active"], 1)



    def test_supplier_received_value_aggregates_all_partial_receipts(self):
        status, supplier = self.request("POST", "/api/suppliers", {
            "name": "ООО Агрегатор поставок", "inn": "7701234567",
        }, self.owner)
        self.assertEqual(status, 201, supplier)

        status, project = self.request("POST", "/api/projects", {
            "name": "Объект для суммы поставок",
        }, self.owner)
        self.assertEqual(status, 201, project)
        status, membership = self.request(
            "POST", f"/api/projects/{project['id']}/members", {"user_id": 2}, self.owner)
        self.assertEqual(status, 201, membership)
        status, material = self.request("POST", f"/api/projects/{project['id']}/materials", {
            "name": "Крепёж", "unit": "шт",
        }, self.owner)
        self.assertEqual(status, 201, material)

        status, purchase = self.request("POST", f"/api/projects/{project['id']}/purchase-requests", {
            "request_id": "supplier-total-01", "need_by": "2027-01-20",
            "items": [{"material_id": material["id"], "qty": "3"}],
        }, self.foreman)
        self.assertEqual(status, 201, purchase)
        request_id = purchase["request"]["id"]
        line_id = purchase["request"]["lines"][0]["id"]

        status, decision = self.request("POST", f"/api/purchase-requests/{request_id}/decision", {
            "action": "approve", "comment": "Согласовано",
            "items": [{"material_id": material["id"], "qty": "3"}],
        }, self.owner)
        self.assertEqual(status, 200, decision)

        status, order = self.request("PATCH", f"/api/purchase-requests/{request_id}/order", {
            "supplier": "ООО Агрегатор поставок", "order_number": "AGG-001",
        }, self.owner)
        self.assertEqual(status, 200, order)

        status, first = self.request("POST", f"/api/purchase-requests/{request_id}/receive", {
            "line_id": line_id, "qty": "1", "price": "10.01",
            "request_id": "supplier-receipt-01",
        }, self.owner)
        self.assertEqual(status, 201, first)
        status, second = self.request("POST", f"/api/purchase-requests/{request_id}/receive", {
            "line_id": line_id, "qty": "2", "price": "10.02",
            "request_id": "supplier-receipt-02",
        }, self.owner)
        self.assertEqual(status, 201, second)

        status, listing = self.request("GET", "/api/suppliers", cookie=self.owner)
        self.assertEqual(status, 200, listing)
        row = next(x for x in listing["suppliers"] if x["id"] == supplier["supplier"]["id"])
        self.assertEqual(row["order_count"], 1)
        self.assertEqual(row["received_value_kop"], 3005)


if __name__ == "__main__":
    unittest.main()
