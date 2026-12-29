""""Интеграционные тесты прямых расходов объекта."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import unittest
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
            with urllib.request.urlopen(req, timeout=20) as response:
                if response.headers.get("Set-Cookie"):
                    self.cookie = response.headers["Set-Cookie"].split(";")[0]
                raw = response.read().decode()
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode()
            return error.code, json.loads(raw) if raw else {}


class ProjectExpenseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_project_expenses_")
        cls.db = Path(cls.tmp) / "expenses.sqlite3"
        cls.proc = subprocess.Popen(
            [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
             "--port", "8902", "--db", str(cls.db)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = "http://127.0.0.1:8902"
        for _ in range(120):
            try:
                with urllib.request.urlopen(cls.base + "/api/health", timeout=1):
                    break
            except Exception:
                time.sleep(0.1)
        else:
            cls.proc.kill()
            raise RuntimeError("сервер не поднялся")
        cls.owner, cls.foreman = Client(cls.base), Client(cls.base)
        assert cls.owner.json("POST", "/api/login", {
            "username": "owner", "password": "owner123"})[0] == 200
        assert cls.foreman.json("POST", "/api/login", {
            "username": "prorab", "password": "prorab123"})[0] == 200

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    def setUp(self):
        suffix = self._testMethodName.replace("test_", "").replace("_", "-")
        status, project = self.owner.json("POST", "/api/projects", {
            "name": "Расходы " + suffix, "address": "Тестовый объект"})
        self.assertIn(status, (200, 201), project)
        self.project_id = project["id"]

    def payload(self, request_id=None, **changes):
        if request_id is None:
            request_id = "expense-" + self._testMethodName.replace("_", "-")[:40]
        body = {
            "expense_date": "2026-12-29",
            "category": "Аренда техники",
            "payee": "ООО Тест",
            "amount": "1250.50",
            "method": "bank",
            "comment": "Работа экскаватора",
            "request_id": request_id,
        }
        body.update(changes)
        return body

    def test_create_expense_is_idempotent_and_separate_from_invoice_totals(self):
        path = f"/api/projects/{self.project_id}/expenses"
        first = self.owner.json("POST", path, self.payload())
        duplicate = self.owner.json("POST", path, self.payload())
        self.assertEqual(first[0], 201, first)
        self.assertEqual(duplicate[0], 200, duplicate)
        self.assertTrue(duplicate[1]["duplicate"])
        self.assertEqual(first[1]["id"], duplicate[1]["id"])
        detail = self.owner.json("GET", f"/api/projects/{self.project_id}")
        self.assertEqual(detail[0], 200, detail)
        self.assertEqual(detail[1]["project_expenses_total_kop"], 125050)
        self.assertEqual(detail[1]["invoiced_total_kop"], 0)
        self.assertEqual(detail[1]["paid_kop"], 0)
        listed = self.owner.json("GET", path)
        self.assertEqual(listed[0], 200, listed)
        self.assertEqual(listed[1]["active_total_kop"], 125050)
        self.assertEqual(listed[1]["expenses"][0]["created_by_name"], "Анна Смирнова")
        check = sqlite3.connect(self.db)
        try:
            audit = check.execute(
                "SELECT action FROM audit_events WHERE entity='project_expense' AND entity_id=? "
                "ORDER BY id", (first[1]["id"],)).fetchall()
            self.assertEqual([row[0] for row in audit], ["project_expense_created"])
            with self.assertRaises(sqlite3.IntegrityError):
                check.execute("DELETE FROM project_expenses WHERE id=?", (first[1]["id"],))
            check.rollback()
            self.assertEqual(check.execute(
                "SELECT COUNT(*) FROM project_expenses WHERE id=?", (first[1]["id"],)).fetchone()[0], 1)
        finally:
            check.close()

    def test_request_id_payload_conflict_is_rejected(self):
        path = f"/api/projects/{self.project_id}/expenses"
        self.assertEqual(self.owner.json("POST", path, self.payload())[0], 201)
        status, result = self.owner.json("POST", path, self.payload(amount="1251.00"))
        self.assertEqual(status, 409, result)

    def test_foreman_cannot_read_or_create_direct_expenses(self):
        path = f"/api/projects/{self.project_id}/expenses"
        self.assertEqual(self.foreman.json("GET", path)[0], 403)
        self.assertEqual(self.foreman.json("POST", path, self.payload())[0], 403)

    def test_expense_requires_positive_amount_and_valid_method(self):
        path = f"/api/projects/{self.project_id}/expenses"
        self.assertEqual(self.owner.json("POST", path, self.payload(amount="0"))[0], 400)
        self.assertEqual(self.owner.json("POST", path, self.payload(method="crypto"))[0], 400)
        self.assertEqual(self.owner.json("POST", path, self.payload(expense_date="29.12.2026"))[0], 400)

    def test_void_keeps_history_and_removes_amount_from_active_total(self):
        path = f"/api/projects/{self.project_id}/expenses"
        status, expense = self.owner.json("POST", path, self.payload())
        self.assertEqual(status, 201, expense)
        void_path = f"/api/project-expenses/{expense['id']}/void"
        self.assertEqual(self.owner.json("POST", void_path, {})[0], 400)
        voided = self.owner.json("POST", void_path, {"reason": "Ошибка при вводе"})
        self.assertEqual(voided[0], 200, voided)
        self.assertEqual(voided[1]["status"], "voided")
        duplicate = self.owner.json("POST", void_path, {"reason": "Ошибка при вводе"})
        self.assertEqual(duplicate[0], 200, duplicate)
        self.assertTrue(duplicate[1]["duplicate"])
        listed = self.owner.json("GET", path)
        self.assertEqual(listed[1]["active_total_kop"], 0)
        self.assertEqual(listed[1]["voided_total_kop"], 125050)
        self.assertEqual(len(listed[1]["expenses"]), 1)
        self.assertEqual(listed[1]["expenses"][0]["void_reason"], "Ошибка при вводе")
        check = sqlite3.connect(self.db)
        try:
            audit = check.execute(
                "SELECT action FROM audit_events WHERE entity='project_expense' AND entity_id=? "
                "ORDER BY id", (expense["id"],)).fetchall()
            self.assertEqual([row[0] for row in audit],
                             ["project_expense_created", "project_expense_voided"])
        finally:
            check.close()

    def test_archived_project_rejects_new_and_void_expense_operations(self):
        path = f"/api/projects/{self.project_id}/expenses"
        status, expense = self.owner.json("POST", path, self.payload())
        self.assertEqual(status, 201, expense)
        status, archived = self.owner.json("POST", f"/api/projects/{self.project_id}/archive", {
            "reason": "Завершён"})
        self.assertEqual(status, 200, archived)
        status, result = self.owner.json("POST", path, self.payload())
        self.assertEqual(status, 409, result)
        status, result = self.owner.json(
            "POST", f"/api/project-expenses/{expense['id']}/void", {"reason": "Попытка после архива"})
        self.assertEqual(status, 409, result)
        listed = self.owner.json("GET", path)
        self.assertEqual(listed[1]["active_total_kop"], 125050)
        self.assertEqual(listed[1]["expenses"][0]["status"], "active")

    def test_nonexistent_or_foreign_expense_id_is_not_disclosed(self):
        status, result = self.owner.json("POST", "/api/project-expenses/999999/void", {
            "reason": "Проверка доступа"})
        self.assertEqual(status, 404, result)


if __name__ == "__main__":
    unittest.main()
