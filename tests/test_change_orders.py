"""Интеграционные тесты согласования дополнительных работ."""
import json
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Client:
    def __init__(self, base):
        self.base, self.cookie = base, ""

    def json(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                if response.headers.get("Set-Cookie"):
                    self.cookie = response.headers["Set-Cookie"].split(";")[0]
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode())

    def login(self, username, password):
        return self.json("POST", "/api/login", {"username": username, "password": password})


class ChangeOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_change_orders_")
        cls.db = Path(cls.tmp) / "change-orders.sqlite3"
        cls.proc = subprocess.Popen(
            [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
             "--port", "8897", "--db", str(cls.db)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = "http://127.0.0.1:8897"
        for _ in range(100):
            try:
                with urllib.request.urlopen(cls.base + "/api/health", timeout=1):
                    break
            except Exception:
                time.sleep(0.1)
        else:
            cls.proc.kill()
            raise RuntimeError("сервер не поднялся")
        cls.owner, cls.foreman, cls.guest = Client(cls.base), Client(cls.base), Client(cls.base)
        assert cls.owner.login("owner", "owner123")[0] == 200
        assert cls.foreman.login("prorab", "prorab123")[0] == 200
        status, item = cls.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Основа для тестов дополнительных работ", "unit": "шт",
            "qty": "100", "price": "1",
        })
        assert status == 201, item
        status, task = cls.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item["id"], "assignee_id": 2,
            "due_date": "2027-03-01", "plan_qty": "1",
        })
        assert status == 200, task

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    def create_request(self, suffix):
        status, result = self.foreman.json("POST", "/api/projects/1/change-orders", {
            "request_id": "co-" + suffix,
            "description": "Дополнительная гидроизоляция " + suffix,
            "unit": "м2", "qty": "12.5", "comment": "Обнаружено после вскрытия",
        })
        self.assertEqual(status, 201, result)
        return result["id"]

    def test_guest_and_owner_cannot_create_foreman_request(self):
        body = {"request_id": "guest-co", "description": "Работа", "unit": "шт", "qty": "1"}
        self.assertEqual(self.guest.json("POST", "/api/projects/1/change-orders", body)[0], 401)
        self.assertEqual(self.owner.json("POST", "/api/projects/1/change-orders", body)[0], 403)

    def test_foreman_request_is_idempotent_and_payload_conflict_is_rejected(self):
        body = {"request_id": "co-idempotent", "description": "Усиление проёма",
                "unit": "шт", "qty": "2", "comment": "По факту"}
        first = self.foreman.json("POST", "/api/projects/1/change-orders", body)
        second = self.foreman.json("POST", "/api/projects/1/change-orders", body)
        self.assertEqual(first[0], 201, first)
        self.assertEqual(second[0], 200, second)
        self.assertTrue(second[1]["duplicate"])
        self.assertEqual(first[1]["id"], second[1]["id"])
        changed = dict(body, qty="3")
        self.assertEqual(self.foreman.json("POST", "/api/projects/1/change-orders", changed)[0], 409)

    def test_owner_must_provide_customer_confirmation_before_approval(self):
        oid = self.create_request("confirmation")
        status, result = self.owner.json("POST", f"/api/change-orders/{oid}/decision", {
            "action": "approve", "price": "450", "assignee_id": 2, "due_date": "2027-03-20",
            "customer_confirmed": False, "customer_confirmation_ref": "",
        })
        self.assertEqual(status, 400, result)
        rows = self.owner.json("GET", "/api/projects/1/change-orders")[1]["change_orders"]
        row = next(item for item in rows if item["id"] == oid)
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["estimate_item_id"])

    def test_rejection_requires_reason_and_keeps_estimate_unchanged(self):
        oid = self.create_request("reject")
        before = self.owner.json("GET", "/api/projects/1")[1]
        self.assertEqual(self.owner.json("POST", f"/api/change-orders/{oid}/decision",
                                         {"action": "reject", "comment": ""})[0], 400)
        status, result = self.owner.json("POST", f"/api/change-orders/{oid}/decision",
                                         {"action": "reject", "comment": "Не согласовано заказчиком"})
        self.assertEqual(status, 200, result)
        after = self.owner.json("GET", "/api/projects/1")[1]
        self.assertEqual(len(before["estimate"]), len(after["estimate"]))
        self.assertEqual(len(before["tasks"]), len(after["tasks"]))
        self.assertEqual(self.owner.json("POST", f"/api/change-orders/{oid}/decision",
                                         {"action": "reject", "comment": "Повтор"})[0], 409)

    def test_approval_creates_estimate_and_task_only_after_customer_confirmation(self):
        oid = self.create_request("approve")
        before = self.owner.json("GET", "/api/projects/1")[1]
        status, result = self.owner.json("POST", f"/api/change-orders/{oid}/decision", {
            "action": "approve", "price": "450.25", "assignee_id": 2,
            "due_date": "2027-03-20", "customer_confirmed": True,
            "customer_confirmation_ref": "Допсоглашение № 4 от 2026-12-29",
            "comment": "Согласовано владельцем",
        })
        self.assertEqual(status, 200, result)
        after = self.owner.json("GET", "/api/projects/1")[1]
        self.assertEqual(len(after["estimate"]), len(before["estimate"]) + 1)
        self.assertEqual(len(after["tasks"]), len(before["tasks"]) + 1)
        item = next(item for item in after["estimate"] if item["id"] == result["estimate_item_id"])
        task = next(task for task in after["tasks"] if task["id"] == result["task_id"])
        self.assertEqual(item["qty_milli"], 12500)
        self.assertEqual(item["price_kop"], 45025)
        self.assertEqual(task["plan_milli"], 12500)
        self.assertEqual(task["assignee_id"], 2)
        self.assertEqual(after["documents"], before["documents"])
        rows = self.owner.json("GET", "/api/projects/1/change-orders")[1]["change_orders"]
        row = next(item for item in rows if item["id"] == oid)
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["customer_confirmed"], 1)
        self.assertEqual(row["customer_confirmation_ref"], "Допсоглашение № 4 от 2026-12-29")
        self.assertEqual(self.owner.json("POST", f"/api/change-orders/{oid}/decision", {
            "action": "approve", "price": "450.25", "assignee_id": 2,
            "due_date": "2027-03-20", "customer_confirmed": True,
            "customer_confirmation_ref": "Допсоглашение № 4",
        })[0], 409)

    def test_approval_rolls_back_if_audit_write_fails(self):
        oid = self.create_request("audit-rollback")
        before = self.owner.json("GET", "/api/projects/1")[1]
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("""
                CREATE TRIGGER fail_change_order_audit
                BEFORE INSERT ON audit_events
                WHEN NEW.action='change_order_approved'
                BEGIN SELECT RAISE(ABORT, 'forced audit failure'); END
            """)
            conn.commit()
        finally:
            conn.close()
        status, _ = self.owner.json("POST", f"/api/change-orders/{oid}/decision", {
            "action": "approve", "price": "250", "assignee_id": 2,
            "due_date": "2027-03-20", "customer_confirmed": True,
            "customer_confirmation_ref": "Письмо заказчика от 29.12.2026",
        })
        self.assertEqual(status, 500)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("DROP TRIGGER fail_change_order_audit")
            conn.commit()
        finally:
            conn.close()
        after = self.owner.json("GET", "/api/projects/1")[1]
        self.assertEqual(len(after["estimate"]), len(before["estimate"]))
        self.assertEqual(len(after["tasks"]), len(before["tasks"]))
        row = next(item for item in self.owner.json("GET", "/api/projects/1/change-orders")[1]["change_orders"]
                   if item["id"] == oid)
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["estimate_item_id"])
        self.assertIsNone(row["task_id"])

    def test_parallel_approval_creates_only_one_estimate_item_and_task(self):
        oid = self.create_request("parallel-approval")
        owner_a, owner_b = Client(self.base), Client(self.base)
        self.assertEqual(owner_a.login("owner", "owner123")[0], 200)
        self.assertEqual(owner_b.login("owner", "owner123")[0], 200)
        body = {
            "action": "approve", "price": "275", "assignee_id": 2,
            "due_date": "2027-03-20", "customer_confirmed": True,
            "customer_confirmation_ref": "Письмо заказчика № 8",
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(owner_a.json, "POST", f"/api/change-orders/{oid}/decision", body),
                pool.submit(owner_b.json, "POST", f"/api/change-orders/{oid}/decision", body),
            ]
            results = [future.result() for future in futures]
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        rows = [payload for status, payload in results if status == 200]
        self.assertEqual(len(rows), 1)
        project = self.owner.json("GET", "/api/projects/1")[1]
        self.assertEqual(sum(1 for item in project["estimate"]
                             if item["name"] == "Дополнительная гидроизоляция parallel-approval"), 1)
        self.assertEqual(sum(1 for task in project["tasks"]
                             if task["item_name"] == "Дополнительная гидроизоляция parallel-approval"), 1)

    def test_foreman_sees_only_own_requests(self):
        oid = self.create_request("visibility")
        owner_rows = self.owner.json("GET", "/api/projects/1/change-orders")
        foreman_rows = self.foreman.json("GET", "/api/projects/1/change-orders")
        self.assertEqual(owner_rows[0], 200)
        self.assertEqual(foreman_rows[0], 200)
        self.assertIn(oid, [row["id"] for row in foreman_rows[1]["change_orders"]])
        owner_order = next(row for row in owner_rows[1]["change_orders"] if row["id"] == oid)
        self.assertEqual(owner_order["history"][0]["actor_name"], "Иван Петров")
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE change_order_history SET details='подмена' WHERE change_order_id=?", (oid,))
                conn.commit()
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM change_order_history WHERE change_order_id=?", (oid,))
                conn.commit()
            conn.rollback()
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
