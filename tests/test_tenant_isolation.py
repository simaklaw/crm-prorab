"""Межкомпанейская изоляция: проверки через реальные HTTP API.

Вторую компанию создаём как fixture, поскольку публичного API регистрации
компаний в приложении нет. Все проверяемые операции выполняются через API.
"""
import base64
import io
import zipfile
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import server

ROOT = Path(__file__).resolve().parents[1]


def start_server(db_path, port):
    proc = subprocess.Popen(
        [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
         "--port", str(port), "--db", str(db_path)],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=1) as response:
                if response.status == 200:
                    return proc, base
        except Exception:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("сервер не поднялся")


class ApiClient:
    def __init__(self, base):
        self.base = base
        self.cookie = ""

    def request(self, method, path, body=None):
        import json
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.headers.get("Set-Cookie"):
                    self.cookie = response.headers["Set-Cookie"].split(";")[0]
                payload = response.read()
                return response.status, payload
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def json(self, method, path, body=None):
        import json
        status, payload = self.request(method, path, body)
        return status, json.loads(payload.decode("utf-8"))

    def login(self, username, password):
        return self.json("POST", "/api/login",
                         {"username": username, "password": password})


class TenantIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_tenants_")
        cls.db_path = Path(cls.tmp) / "tenants.sqlite3"
        cls.proc, cls.base = start_server(cls.db_path, 8893)

        # Создаём вторую компанию и её пользователей как тестовые данные.
        # Приложение не предоставляет endpoint регистрации компаний.
        conn = sqlite3.connect(cls.db_path)
        try:
            conn.execute(
                "INSERT INTO companies (id, name, inn, customer_name) VALUES (2,?,?,?)",
                ("Вторая компания", "2222222222", "Заказчик 2"))
            cls.owner2_id = cls._insert_user(conn, 2, "tenant2_owner",
                                              "Владелец 2", "owner", "owner2pass")
            cls.foreman2_id = cls._insert_user(conn, 2, "tenant2_foreman",
                                                "Прораб 2", "foreman", "foreman2pass")
            conn.commit()
        finally:
            conn.close()

        cls.owner1 = ApiClient(cls.base)
        cls.foreman1 = ApiClient(cls.base)
        cls.owner2 = ApiClient(cls.base)
        cls.foreman2 = ApiClient(cls.base)
        for client, username, password in (
            (cls.owner1, "owner", "owner123"),
            (cls.foreman1, "prorab", "prorab123"),
            (cls.owner2, "tenant2_owner", "owner2pass"),
            (cls.foreman2, "tenant2_foreman", "foreman2pass"),
        ):
            status, data = client.login(username, password)
            if status != 200:
                raise AssertionError(f"Не удалось войти как {username}: {status}, {data}")

        status, project = cls.owner2.json("POST", "/api/projects", {
            "name": "Закрытый объект второй компании",
            "address": "Адрес второй компании",
            "company_id": 1,
        })
        if status != 201:
            raise AssertionError(f"Не удалось создать объект tenant 2: {status}, {project}")
        cls.project2_id = project["id"]

        status, item = cls.owner2.json("POST",
            f"/api/projects/{cls.project2_id}/estimate/manual", {
                "name": "Работа второй компании", "unit": "шт",
                "qty": "10", "price": "100",
            })
        if status != 201:
            raise AssertionError(f"Не удалось создать позицию: {status}, {item}")

        status, task = cls.owner2.json("POST",
            f"/api/projects/{cls.project2_id}/tasks", {
                "estimate_item_id": item["id"],
                "assignee_id": cls.foreman2_id,
                "due_date": "2027-03-01", "plan_qty": "10",
            })
        if status != 200:
            raise AssertionError(f"Не удалось создать задачу: {status}, {task}")
        cls.task2_id = task["id"]
        cls.item2_id = item["id"]

        status, report = cls.foreman2.json("POST", "/api/reports", {
            "task_id": cls.task2_id, "qty": "2",
            "comment": "Отчёт второй компании",
            "author_id": 1, "company_id": 1,
        })
        if status not in (200, 201):
            raise AssertionError(f"Не удалось создать отчёт: {status}, {report}")
        cls.report2_id = report["id"]

        status, decision = cls.owner2.json(
            "POST", f"/api/reports/{cls.report2_id}/decision",
            {"action": "accept", "comment": "Принято"})
        if status != 200:
            raise AssertionError(f"Не удалось принять отчёт: {status}, {decision}")

        status, uploaded = cls.owner2.json(
            "POST", f"/api/projects/{cls.project2_id}/files", {
                "filename": "private-plan.pdf", "mime": "application/pdf",
                "content_b64": base64.b64encode(b"tenant two private document").decode("ascii"),
                "company_id": 1, "created_by": 1,
            })
        if status != 201:
            raise AssertionError(f"Не удалось загрузить файл: {status}, {uploaded}")
        cls.file2_id = uploaded["id"]

    @staticmethod
    def _insert_user(conn, company_id, username, name, role, password):
        salt = secrets.token_hex(16)
        cur = conn.execute(
            "INSERT INTO users (company_id, username, name, role, salt, password_hash, is_active) "
            "VALUES (?,?,?,?,?,?,1)",
            (company_id, username, name, role, salt, server.hash_password(password, salt)))
        return cur.lastrowid

    def setUp(self):
        # Каждый тест получает независимую сметную позицию: распределение задач
        # одного сценария не должно расходовать объём другого сценария.
        status, item = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/estimate/manual", {
                "name": "Изолированная позиция теста", "unit": "шт",
                "qty": "10", "price": "100"})
        self.assertEqual(status, 201, item)
        self.item2_id = item["id"]

    def _new_accepted_report(self, comment):
        # Каждый тест получает отдельную задачу, чтобы не расходовать общий
        # лимит плана тестовой задачи из setUpClass.
        status, task = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/tasks", {
                "estimate_item_id": self.item2_id, "assignee_id": self.foreman2_id,
                "due_date": "2027-03-15", "plan_qty": "2",
            })
        self.assertEqual(status, 200, task)
        status, report = self.foreman2.json("POST", "/api/reports", {
            "task_id": task["id"], "qty": "2", "comment": comment,
        })
        self.assertIn(status, (200, 201), report)
        status, decision = self.owner2.json(
            "POST", f"/api/reports/{report['id']}/decision",
            {"action": "accept", "comment": "Принято"})
        self.assertEqual(status, 200, decision)
        return report["id"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    def test_owner_cannot_read_or_change_another_tenant_project(self):
        status, _ = self.owner1.json("GET", f"/api/projects/{self.project2_id}")
        self.assertEqual(status, 404)

        status, _ = self.owner1.json("PATCH", f"/api/projects/{self.project2_id}", {
            "name": "Попытка изменить чужой объект"})
        self.assertEqual(status, 404)

        status, _ = self.owner1.json("GET", f"/api/projects/{self.project2_id}/files")
        self.assertEqual(status, 404)

    def test_direct_resource_ids_do_not_bypass_tenant_scope(self):
        status, _ = self.owner1.request("GET", f"/api/files/{self.file2_id}")
        self.assertEqual(status, 404)

        status, _ = self.owner1.json("GET", f"/api/files/{self.file2_id}/mesh-info")
        self.assertEqual(status, 404)

        status, _ = self.owner1.json("DELETE", f"/api/files/{self.file2_id}")
        self.assertEqual(status, 404)

        status, _ = self.owner1.json("PATCH", f"/api/tasks/{self.task2_id}", {
            "start_date": "2027-02-01", "due_date": "2027-03-01"})
        self.assertEqual(status, 404)

        status, _ = self.owner1.json("POST",
            f"/api/reports/{self.report2_id}/decision",
            {"action": "return", "comment": "Попытка изменить чужой отчёт"})
        self.assertEqual(status, 404)

    def test_client_cannot_forge_company_or_author_fields(self):
        status, project = self.owner1.json("POST", "/api/projects", {
            "name": "Объект компании 1", "company_id": 2})
        self.assertEqual(status, 201, project)

        conn = sqlite3.connect(self.db_path)
        try:
            company_id = conn.execute(
                "SELECT company_id FROM projects WHERE id=?", (project["id"],)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(company_id, 1)

        status, uploaded = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/files", {
                "filename": "another.pdf", "mime": "application/pdf",
                "content_b64": base64.b64encode(b"content").decode("ascii"),
                "company_id": 1, "created_by": 1,
            })
        self.assertEqual(status, 201, uploaded)

        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT company_id, created_by FROM project_files WHERE id=?",
                (uploaded["id"],)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, (2, self.owner2_id))

        # author_id и принадлежность отчёта берутся из сессии и задачи,
        # а не из одноимённых полей входного JSON.
        conn = sqlite3.connect(self.db_path)
        try:
            report_row = conn.execute(
                "SELECT r.author_id, p.company_id FROM reports r "
                "JOIN tasks t ON t.id=r.task_id JOIN projects p ON p.id=t.project_id "
                "WHERE r.id=?", (self.report2_id,)).fetchone()
        finally:
            conn.close()
        self.assertEqual(report_row, (self.foreman2_id, 2))


    def test_owner_cannot_change_users_of_another_tenant(self):
        for action in ("deactivate", "activate"):
            status, _ = self.owner1.json(
                "POST", f"/api/users/{self.foreman2_id}/{action}")
            self.assertEqual(status, 404, action)

        conn = sqlite3.connect(self.db_path)
        try:
            active = conn.execute(
                "SELECT is_active FROM users WHERE id=?", (self.foreman2_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(active, 1)

    def test_deactivation_revokes_sessions_and_reactivation_needs_new_login(self):
        status, result = self.owner2.json(
            "POST", f"/api/users/{self.foreman2_id}/deactivate")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["is_active"], 0)

        conn = sqlite3.connect(self.db_path)
        try:
            active, sessions = conn.execute(
                "SELECT u.is_active, COUNT(s.token_hash) FROM users u "
                "LEFT JOIN sessions s ON s.user_id=u.id WHERE u.id=? GROUP BY u.id",
                (self.foreman2_id,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(active, 0)
        self.assertEqual(sessions, 0)

        # Старый токен отозван на сервере; /api/me не восстанавливает профиль.
        status, data = self.foreman2.json("GET", "/api/me")
        self.assertEqual(status, 200)
        self.assertIsNone(data.get("user"))

        status, result = self.owner2.json(
            "POST", f"/api/users/{self.foreman2_id}/activate")
        self.assertEqual(status, 200, result)
        self.assertEqual(result["is_active"], 1)

        # Активация учётной записи не должна оживлять старую сессию.
        status, _ = self.foreman2.json("GET", "/api/overview")
        self.assertEqual(status, 401)

        status, _ = self.foreman2.login("tenant2_foreman", "foreman2pass")
        self.assertEqual(status, 200)

    def test_owner_cannot_deactivate_self(self):
        status, data = self.owner1.json(
            "POST", "/api/users/1/deactivate")
        self.assertEqual(status, 400, data)
        self.assertIn("самого себя", data.get("error", ""))

    def test_estimate_item_plan_allocation_and_acceptance_are_capped_across_tasks(self):
        status, item = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/estimate/manual", {
                "name": "Общий лимит распределения", "unit": "м2", "qty": "5", "price": "100"})
        self.assertEqual(status, 201, item)
        status, task1 = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/tasks", {
                "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
                "due_date": "2027-03-10", "plan_qty": "5"})
        self.assertEqual(status, 200, task1)
        status, rejected = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/tasks", {
                "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
                "due_date": "2027-03-11", "plan_qty": "0.001"})
        self.assertEqual(status, 400, rejected)
        self.assertIn("доступно 0", rejected.get("error", ""))
        status, reduced = self.owner2.json("PATCH",
            f"/api/estimate-items/{item['id']}", {"qty": "4"})
        self.assertEqual(status, 409, reduced)

        # План задачи можно уменьшить, но только в пределах уже принятого объёма.
        status, resized_task = self.owner2.json(
            "PATCH", f"/api/tasks/{task1['id']}", {"plan_qty": "4"})
        self.assertEqual(status, 200, resized_task)
        status, reduced = self.owner2.json(
            "PATCH", f"/api/estimate-items/{item['id']}", {"qty": "4"})
        self.assertEqual(status, 200, reduced)

        status, report1 = self.foreman2.json("POST", "/api/reports", {
            "task_id": task1["id"], "qty": "3", "comment": "Первая часть сметной позиции"})
        self.assertIn(status, (200, 201), report1)
        status, accepted1 = self.owner2.json("POST",
            f"/api/reports/{report1['id']}/decision", {"action": "accept"})
        self.assertEqual(status, 200, accepted1)
        status, too_small = self.owner2.json(
            "PATCH", f"/api/tasks/{task1['id']}", {"plan_qty": "2"})
        self.assertEqual(status, 409, too_small)

        # Старые БД могли содержать задачи с повторно распределённым объёмом.
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute(
                "INSERT INTO tasks (project_id, estimate_item_id, assignee_id, due_date, "
                "plan_milli, created_at, start_date) VALUES (?,?,?,?,?,?,?)",
                (self.project2_id, item["id"], self.foreman2_id, "2027-03-12",
                 5000, "2027-03-01T00:00:00Z", "2027-03-01"))
            legacy_task_id = cur.lastrowid
            conn.commit()
        finally:
            conn.close()
        status, report2 = self.foreman2.json("POST", "/api/reports", {
            "task_id": legacy_task_id, "qty": "3", "comment": "Историческая избыточная задача"})
        self.assertIn(status, (200, 201), report2)
        status, rejected_accept = self.owner2.json("POST",
            f"/api/reports/{report2['id']}/decision", {"action": "accept"})
        self.assertEqual(status, 400, rejected_accept)
        self.assertIn("позиции сметы", rejected_accept.get("error", ""))
        conn = sqlite3.connect(self.db_path)
        try:
            total_accepted = conn.execute(
                "SELECT COALESCE(SUM(r.accepted_milli),0) FROM reports r "
                "JOIN tasks t ON t.id=r.task_id WHERE t.estimate_item_id=? "
                "AND r.status='accepted'", (item["id"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(total_accepted, 3000)

    def test_project_progress_uses_accepted_volume_and_plan_value_weighting(self):
        status, project = self.owner2.json("POST", "/api/projects", {
            "name": "Проверка фактического прогресса", "address": "Тестовый объект",
        })
        self.assertEqual(status, 201, project)
        pid = project["id"]
        status, item = self.owner2.json("POST", f"/api/projects/{pid}/estimate/manual", {
            "name": "Единая позиция для двух задач", "unit": "м2",
            "qty": "10", "price": "100",
        })
        self.assertEqual(status, 201, item)

        tasks = []
        for plan, due in (("1", "2027-04-01"), ("9", "2027-04-02")):
            status, task = self.owner2.json("POST", f"/api/projects/{pid}/tasks", {
                "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
                "due_date": due, "plan_qty": plan,
            })
            self.assertEqual(status, 200, task)
            tasks.append(task["id"])

        status, small_report = self.foreman2.json("POST", "/api/reports", {
            "task_id": tasks[0], "qty": "1", "comment": "Полностью выполнена малая задача",
        })
        self.assertIn(status, (200, 201), small_report)
        status, accepted_small = self.owner2.json(
            "POST", f"/api/reports/{small_report['id']}/decision", {"action": "accept"})
        self.assertEqual(status, 200, accepted_small)

        status, pending_report = self.foreman2.json("POST", "/api/reports", {
            "task_id": tasks[1], "qty": "3", "comment": "Ожидает проверки",
        })
        self.assertIn(status, (200, 201), pending_report)
        status, pending_detail = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, pending_detail)
        self.assertEqual(pending_detail["work_progress_pct"], 10.0)
        large_task = next(x for x in pending_detail["tasks"] if x["id"] == tasks[1])
        self.assertEqual(large_task["pending_milli"], 3000)
        self.assertEqual(large_task["accepted_milli"], 0)
        self.assertEqual(large_task["remaining_milli"], 9000)

        status, partial = self.owner2.json(
            "POST", f"/api/reports/{pending_report['id']}/decision",
            {"action": "accept", "accepted_qty": "2"})
        self.assertEqual(status, 200, partial)
        status, after_partial = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, after_partial)
        self.assertEqual(after_partial["work_progress_pct"], 30.0)
        large_task = next(x for x in after_partial["tasks"] if x["id"] == tasks[1])
        self.assertEqual(large_task["pending_milli"], 0)
        self.assertEqual(large_task["accepted_milli"], 2000)
        self.assertEqual(large_task["remaining_milli"], 7000)

        status, returned_report = self.foreman2.json("POST", "/api/reports", {
            "task_id": tasks[1], "qty": "1", "comment": "Нужна доработка",
        })
        self.assertIn(status, (200, 201), returned_report)
        status, returned = self.owner2.json(
            "POST", f"/api/reports/{returned_report['id']}/decision",
            {"action": "return", "comment": "Исправить замечания"},
        )
        self.assertEqual(status, 200, returned)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE reports SET accepted_milli=7000 WHERE id=?",
                         (returned_report["id"],))
            conn.commit()
        finally:
            conn.close()

        status, after_return = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, after_return)
        self.assertEqual(after_return["work_progress_pct"], 30.0)
        large_task = next(x for x in after_return["tasks"] if x["id"] == tasks[1])
        self.assertEqual(large_task["returned_milli"], 1000)
        self.assertEqual(large_task["accepted_milli"], 2000)
        estimate_item = next(x for x in after_return["estimate"] if x["id"] == item["id"])
        self.assertEqual(estimate_item["planned_milli"], 10000)
        self.assertEqual(estimate_item["accepted_milli"], 3000)

        status, overview = self.owner2.json("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        overview_project = next(x for x in overview["projects"] if x["id"] == pid)
        self.assertEqual(overview_project["work_progress_pct"], 30.0)

        status, batch = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "progress-docs-batch-01",
            "lines": [{"report_id": small_report["id"]}, {"report_id": pending_report["id"]}],
        })
        self.assertEqual(status, 200, batch)
        act = next(x for x in batch["documents"] if x["kind"] == "act")
        status, voided = self.owner2.json("POST", f"/api/documents/{act['id']}/void", {
            "reason": "Проверка независимости прогресса от сторно",
        })
        self.assertEqual(status, 200, voided)
        status, after_void = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, after_void)
        self.assertEqual(after_void["work_progress_pct"], 30.0)
        status, reissued = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "progress-docs-batch-02",
            "lines": [{"report_id": small_report["id"]}, {"report_id": pending_report["id"]}],
        })
        self.assertEqual(status, 200, reissued)
        status, after_reissue = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, after_reissue)
        self.assertEqual(after_reissue["work_progress_pct"], 30.0)

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE reports SET accepted_milli=12000 WHERE id=?",
                         (pending_report["id"],))
            conn.commit()
        finally:
            conn.close()
        status, overaccepted = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, overaccepted)
        large_task = next(x for x in overaccepted["tasks"] if x["id"] == tasks[1])
        self.assertEqual(large_task["progress_pct"], 100.0)
        self.assertEqual(large_task["remaining_milli"], 0)
        self.assertEqual(overaccepted["work_progress_pct"], 100.0)

    def test_concurrent_task_creation_cannot_overallocate_estimate_item(self):
        from concurrent.futures import ThreadPoolExecutor
        status, item = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/estimate/manual", {
                "name": "Конкурентное распределение", "unit": "шт", "qty": "5", "price": "100"})
        self.assertEqual(status, 201, item)
        cookie = self.owner2.cookie
        def create(plan):
            client = ApiClient(self.base)
            client.cookie = cookie
            return client.json("POST", f"/api/projects/{self.project2_id}/tasks", {
                "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
                "due_date": "2027-03-13", "plan_qty": plan})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ("3", "3")))
        self.assertEqual(sorted(status for status, _ in results), [200, 400], results)
        conn = sqlite3.connect(self.db_path)
        try:
            planned = conn.execute(
                "SELECT COALESCE(SUM(plan_milli),0) FROM tasks WHERE estimate_item_id=?",
                (item["id"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(planned, 3000)
        self.assertLessEqual(planned, 5000)

    def test_concurrent_acceptance_cannot_exceed_task_plan(self):
        from concurrent.futures import ThreadPoolExecutor

        status, item = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/estimate/manual", {
                "name": "Проверка конкурентной приёмки", "unit": "шт",
                "qty": "5", "price": "100"})
        self.assertEqual(status, 201, item)
        status, task = self.owner2.json("POST",
            f"/api/projects/{self.project2_id}/tasks", {
                "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
                "due_date": "2027-03-10", "plan_qty": "5"})
        self.assertEqual(status, 200, task)

        reports = []
        for idx in (1, 2):
            status, report = self.foreman2.json("POST", "/api/reports", {
                "task_id": task["id"], "qty": "4",
                "comment": f"Конкурентный отчёт {idx}",
                "request_id": f"accept-race-{idx:02d}-001",
            })
            self.assertIn(status, (200, 201), report)
            reports.append(report["id"])

        cookie = self.owner2.cookie
        def accept(report_id):
            client = ApiClient(self.base)
            client.cookie = cookie
            return client.json("POST", f"/api/reports/{report_id}/decision", {
                "action": "accept", "comment": "Параллельная приёмка"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(accept, reports))
        self.assertEqual(sorted(status for status, _ in results), [200, 400], results)

        conn = sqlite3.connect(self.db_path)
        try:
            accepted, total = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(accepted_milli),0) FROM reports "
                "WHERE task_id=? AND status='accepted'", (task["id"],)).fetchone()
        finally:
            conn.close()
        self.assertEqual(accepted, 1)
        self.assertEqual(total, 4000)
        self.assertLessEqual(total, 5000)

    def test_concurrent_stock_issues_and_returns_cannot_overdraw(self):
        from concurrent.futures import ThreadPoolExecutor

        status, material = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/materials", {
                "name": "Материал для проверки гонок", "unit": "мешок"})
        self.assertEqual(status, 201, material)
        path = f"/api/projects/{self.project2_id}/materials/{material['id']}/moves"

        status, receipt = self.owner2.json("POST", path, {
            "request_id": "stock-race-in-0001", "move_type": "in", "qty": "10"})
        self.assertEqual(status, 201, receipt)
        cookie = self.owner2.cookie

        def post_move(body):
            client = ApiClient(self.base)
            client.cookie = cookie
            return client.json("POST", path, body)

        issues = [
            {"request_id": f"stock-race-out-{idx:04d}", "move_type": "out", "qty": "7"}
            for idx in (1, 2)
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            issue_results = list(pool.map(post_move, issues))
        self.assertEqual(sorted(status for status, _ in issue_results), [201, 400], issue_results)

        returns = [
            {"request_id": f"stock-race-return-{idx:04d}", "move_type": "return",
             "qty": "5", "issued_to_user_id": self.owner2_id}
            for idx in (1, 2)
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            return_results = list(pool.map(post_move, returns))
        self.assertEqual(sorted(status for status, _ in return_results), [201, 400], return_results)

        conn = sqlite3.connect(self.db_path)
        try:
            balance = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN move_type IN ('in','return') "
                "THEN qty_milli ELSE -qty_milli END),0) FROM stock_moves WHERE material_id=?",
                (material["id"],)).fetchone()[0]
            outstanding = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN move_type='out' THEN qty_milli "
                "WHEN move_type='return' THEN -qty_milli ELSE 0 END),0) "
                "FROM stock_moves WHERE material_id=? AND issued_to_user_id=?",
                (material["id"], self.owner2_id)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(balance, 8000)
        self.assertEqual(outstanding, 2000)
        self.assertGreaterEqual(balance, 0)
        self.assertGreaterEqual(outstanding, 0)

    def test_concurrent_payments_cannot_exceed_invoice_total(self):
        from concurrent.futures import ThreadPoolExecutor

        report_id = self._new_accepted_report("Проверка параллельных оплат")
        status, batch = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/documents", {
                "request_id": "payment-race-doc-001", "lines": [{"report_id": report_id}]})
        self.assertEqual(status, 200, batch)
        invoice_id = next(d["id"] for d in batch["documents"] if d["kind"] == "invoice")
        cookie = self.owner2.cookie

        def pay(idx):
            client = ApiClient(self.base)
            client.cookie = cookie
            return client.json("POST", f"/api/documents/{invoice_id}/payments", {
                "request_id": f"payment-race-{idx:04d}",
                "amount_kop": 15000, "paid_date": "2027-01-15",
                "method": "bank", "comment": f"Платёж {idx}",
            })

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(pay, (1, 2)))
        self.assertEqual(sorted(status for status, _ in results), [201, 400], results)

        conn = sqlite3.connect(self.db_path)
        try:
            count, paid = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(amount_kop),0) FROM invoice_payments "
                "WHERE document_id=?", (invoice_id,)).fetchone()
        finally:
            conn.close()
        self.assertEqual(count, 1)
        self.assertEqual(paid, 15000)
        self.assertLessEqual(paid, 20000)

    def test_document_creation_rolls_back_when_audit_insert_fails(self):
        report_id = self._new_accepted_report("Откат документа при сбое аудита")
        request_id = "audit-fail-doc-001"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_documents_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='documents_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json(
                "POST", f"/api/projects/{self.project2_id}/documents", {
                    "request_id": request_id, "lines": [{"report_id": report_id}]})
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_documents_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            batches = conn.execute(
                "SELECT COUNT(*) FROM doc_batches WHERE request_id=?", (request_id,)).fetchone()[0]
            docs = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE batch_id IN "
                "(SELECT id FROM doc_batches WHERE request_id=?)", (request_id,)).fetchone()[0]
            invoiced = conn.execute(
                "SELECT invoiced_milli FROM reports WHERE id=?", (report_id,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((batches, docs, invoiced), (0, 0, 0))

    def test_payment_creation_rolls_back_when_audit_insert_fails(self):
        report_id = self._new_accepted_report("Откат оплаты при сбое аудита")
        status, batch = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/documents", {
                "request_id": "audit-fail-payment-doc", "lines": [{"report_id": report_id}]})
        self.assertEqual(status, 200, batch)
        invoice_id = next(d["id"] for d in batch["documents"] if d["kind"] == "invoice")
        request_id = "audit-fail-payment-01"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_payment_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='payment_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json(
                "POST", f"/api/documents/{invoice_id}/payments", {
                    "request_id": request_id, "amount_kop": 5000,
                    "paid_date": "2027-01-15", "method": "bank"})
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_payment_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            count, paid = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(amount_kop),0) FROM invoice_payments "
                "WHERE document_id=?", (invoice_id,)).fetchone()
        finally:
            conn.close()
        self.assertEqual((count, paid), (0, 0))

    def test_document_uses_price_frozen_at_acceptance(self):
        report_id = self._new_accepted_report("Цена должна остаться зафиксированной")
        status, changed = self.owner2.json(
            "PATCH", f"/api/estimate-items/{self.item2_id}", {"price": "999"})
        self.assertEqual(status, 200, changed)

        try:
            status, created = self.owner2.json(
                "POST", f"/api/projects/{self.project2_id}/documents", {
                    "request_id": "frozen-price-batch-01",
                    "lines": [{"report_id": report_id}],
                })
            self.assertEqual(status, 200, created)
            self.assertEqual(created["documents"][0]["total_kop"], 20000)
            detail_status, detail = self.owner2.json(
                "GET", f"/api/documents/{created['documents'][0]['id']}")
            self.assertEqual(detail_status, 200, detail)
            self.assertEqual(detail["lines"][0]["price_kop"], 10000)
            self.assertEqual(detail["lines"][0]["amount_kop"], 20000)
        finally:
            status, restored = self.owner2.json(
                "PATCH", f"/api/estimate-items/{self.item2_id}", {"price": "100"})
            self.assertEqual(status, 200, restored)

    def test_project_financial_totals_reconcile_manual_price_override_and_reissue(self):
        status, project = self.owner2.json("POST", "/api/projects", {
            "name": "Финансовая сверка — несколько отчётов",
            "address": "Тестовый адрес",
        })
        self.assertEqual(status, 201, project)
        pid = project["id"]
        status, item = self.owner2.json("POST", f"/api/projects/{pid}/estimate/manual", {
            "name": "Отделочные работы", "unit": "м2", "qty": "10", "price": "100",
        })
        self.assertEqual(status, 201, item)

        report_ids = []
        for index in range(2):
            status, task = self.owner2.json("POST", f"/api/projects/{pid}/tasks", {
                "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
                "due_date": "2027-03-20", "plan_qty": "2",
            })
            self.assertEqual(status, 200, task)
            status, report = self.foreman2.json("POST", "/api/reports", {
                "task_id": task["id"], "qty": "2",
                "comment": f"Финансовая сверка, отчёт {index + 1}",
            })
            self.assertIn(status, (200, 201), report)
            status, decision = self.owner2.json(
                "POST", f"/api/reports/{report['id']}/decision", {"action": "accept"})
            self.assertEqual(status, 200, decision)
            report_ids.append(report["id"])

        # Изменение текущей сметы не должно менять цену двух уже принятых отчётов.
        status, changed = self.owner2.json(
            "PATCH", f"/api/estimate-items/{item['id']}", {"price": "200"})
        self.assertEqual(status, 200, changed)
        status, before_docs = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, before_docs)
        self.assertEqual(
            [r["accepted_price_kop"] for r in before_docs["reports"] if r["id"] in report_ids],
            [10000, 10000])

        status, batch = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "finance-override-batch-01",
            "lines": [{"report_id": report_ids[0], "price": "125"},
                      {"report_id": report_ids[1]}],
        })
        self.assertEqual(status, 200, batch)
        act = next(d for d in batch["documents"] if d["kind"] == "act")
        invoice = next(d for d in batch["documents"] if d["kind"] == "invoice")
        self.assertEqual(invoice["total_kop"], 45000)
        status, invoice_detail = self.owner2.json("GET", f"/api/documents/{invoice['id']}")
        self.assertEqual(status, 200, invoice_detail)
        self.assertEqual(
            [(line["price_kop"], line["amount_kop"]) for line in invoice_detail["lines"]],
            [(12500, 25000), (10000, 20000)])

        status, detail = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, detail)
        self.assertEqual(detail["accepted_total_kop"], 40000)
        self.assertEqual(detail["invoiced_total_kop"], 45000)
        self.assertEqual(detail["unbilled_kop"], 0)
        self.assertEqual(detail["billing_variance_kop"], 5000)
        self.assertEqual(detail["paid_kop"], 0)
        self.assertEqual(detail["debt_kop"], 45000)

        status, overview = self.owner2.json("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        overview_project = next(p for p in overview["projects"] if p["id"] == pid)
        self.assertEqual(overview_project["accepted_total_kop"], 40000)
        self.assertEqual(overview_project["invoiced_total_kop"], 45000)
        self.assertEqual(overview_project["unbilled_kop"], 0)
        self.assertEqual(overview_project["billing_variance_kop"], 5000)
        self.assertEqual(overview_project["debt_kop"], 45000)

        conn = sqlite3.connect(self.db_path)
        try:
            audit = conn.execute(
                "SELECT details FROM audit_events WHERE action='documents_created' "
                "AND entity_id=(SELECT id FROM doc_batches WHERE request_id=?)",
                ("finance-override-batch-01",)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(audit)
        self.assertIn("100,00", audit[0])
        self.assertIn("125,00", audit[0])
        self.assertIn("50,00", audit[0])

        # Сторно освобождает объёмы и исключает цену аннулированной партии из variance.
        status, voided = self.owner2.json("POST", f"/api/documents/{act['id']}/void", {
            "reason": "Проверка пересборки финансовых итогов",
        })
        self.assertEqual(status, 200, voided)
        status, after_void = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, after_void)
        self.assertEqual(after_void["accepted_total_kop"], 40000)
        self.assertEqual(after_void["invoiced_total_kop"], 0)
        self.assertEqual(after_void["unbilled_kop"], 40000)
        self.assertEqual(after_void["billing_variance_kop"], 0)

        # Повторный выпуск по умолчанию использует цену приёмки, даже если смета уже дороже.
        status, reissued = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "finance-reissue-batch-01",
            "lines": [{"report_id": report_ids[0]}, {"report_id": report_ids[1]}],
        })
        self.assertEqual(status, 200, reissued)
        self.assertEqual(reissued["documents"][0]["total_kop"], 40000)
        status, after_reissue = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, after_reissue)
        self.assertEqual(after_reissue["accepted_total_kop"], 40000)
        self.assertEqual(after_reissue["invoiced_total_kop"], 40000)
        self.assertEqual(after_reissue["unbilled_kop"], 0)
        self.assertEqual(after_reissue["billing_variance_kop"], 0)
        self.assertEqual(after_reissue["debt_kop"], 40000)

        # Отрицательное отклонение тоже должно считаться и записываться точно до копейки.
        reissued_act = next(d for d in reissued["documents"] if d["kind"] == "act")
        status, voided_again = self.owner2.json("POST", f"/api/documents/{reissued_act['id']}/void", {
            "reason": "Проверка отрицательного отклонения",
        })
        self.assertEqual(status, 200, voided_again)
        status, discounted = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "finance-discount-batch-01",
            "lines": [{"report_id": report_ids[0], "price": "99.75"},
                      {"report_id": report_ids[1]}],
        })
        self.assertEqual(status, 200, discounted)
        self.assertEqual(discounted["documents"][0]["total_kop"], 39950)
        status, discounted_detail = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, discounted_detail)
        self.assertEqual(discounted_detail["billing_variance_kop"], -50)

        conn = sqlite3.connect(self.db_path)
        try:
            discount_audit = conn.execute(
                "SELECT details FROM audit_events WHERE action='documents_created' "
                "AND entity_id=(SELECT id FROM doc_batches WHERE request_id=?)",
                ("finance-discount-batch-01",)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(discount_audit)
        self.assertIn("−0,50", discount_audit[0])

    def test_document_idempotency_key_cannot_cross_project_or_tenant(self):
        request_id = "shared-batch-0001"
        report_id = self._new_accepted_report("Документ для проверки изоляции")
        status, created = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/documents", {
                "request_id": request_id,
                "lines": [{"report_id": report_id}],
            })
        self.assertEqual(status, 200, created)
        self.assertEqual(len(created["documents"]), 2)

        status, own_project = self.owner1.json("POST", "/api/projects", {
            "name": "Свой объект для проверки ключа",
            "address": "Адрес компании 1",
        })
        self.assertEqual(status, 201, own_project)

        # Existing batch lookup happens before line processing; a reused key
        # must not disclose documents from another tenant.
        status, result = self.owner1.json(
            "POST", f"/api/projects/{own_project['id']}/documents", {
                "request_id": request_id,
                "lines": [{"report_id": self.report2_id}],
            })
        self.assertEqual(status, 409, result)
        self.assertNotIn("documents", result)
        self.assertNotIn("АКТ-", str(result))
        self.assertNotIn("СЧЁТ-", str(result))

    def test_concurrent_document_retries_create_only_one_batch(self):
        from concurrent.futures import ThreadPoolExecutor

        request_id = "concurrent-batch-0001"
        report_id = self._new_accepted_report("Параллельное выставление")
        cookies = self.owner2.cookie

        def submit():
            client = ApiClient(self.base)
            client.cookie = cookies
            return client.json(
                "POST", f"/api/projects/{self.project2_id}/documents", {
                    "request_id": request_id,
                    "lines": [{"report_id": report_id}],
                })

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: submit(), range(8)))

        self.assertTrue(all(status in (200, 201) for status, _ in results), results)
        document_ids = {
            doc["id"]
            for _, payload in results
            for doc in payload.get("documents", [])
        }
        self.assertEqual(len(document_ids), 2)

        conn = sqlite3.connect(self.db_path)
        try:
            batches = conn.execute(
                "SELECT COUNT(*) FROM doc_batches WHERE request_id=?",
                (request_id,)).fetchone()[0]
            docs = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE batch_id IN "
                "(SELECT id FROM doc_batches WHERE request_id=?)",
                (request_id,)).fetchone()[0]
            invoiced = conn.execute(
                "SELECT invoiced_milli FROM reports WHERE id=?",
                (report_id,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(batches, 1)
        self.assertEqual(docs, 2)
        self.assertEqual(invoiced, 2000)

    def test_document_batch_rolls_back_after_line_insert_failure(self):
        request_id = "rollback-batch-0001"
        report_id = self._new_accepted_report("Откат при ошибке строки документа")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_document_line BEFORE INSERT ON document_lines "
                "BEGIN SELECT RAISE(ABORT, 'injected document line failure'); END")
            conn.commit()
        finally:
            conn.close()

        try:
            status, payload = self.owner2.json(
                "POST", f"/api/projects/{self.project2_id}/documents", {
                    "request_id": request_id,
                    "lines": [{"report_id": report_id}],
                })
            self.assertGreaterEqual(status, 400, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_document_line")
                conn.commit()
            finally:
                conn.close()

        conn = sqlite3.connect(self.db_path)
        try:
            batches = conn.execute(
                "SELECT COUNT(*) FROM doc_batches WHERE request_id=?",
                (request_id,)).fetchone()[0]
            docs = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE batch_id IN "
                "(SELECT id FROM doc_batches WHERE request_id=?)",
                (request_id,)).fetchone()[0]
            invoiced = conn.execute(
                "SELECT invoiced_milli FROM reports WHERE id=?",
                (report_id,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(batches, 0)
        self.assertEqual(docs, 0)
        self.assertEqual(invoiced, 0)

    def test_concurrent_owner_deactivation_cannot_leave_company_without_owner(self):
        from concurrent.futures import ThreadPoolExecutor

        # Изолированная компания с ровно двумя владельцами: другие тесты и
        # учётные записи tenant 2 не затрагиваются.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO companies (id, name, inn, customer_name) VALUES (3,?,?,?)",
                ("Тест гонки владельцев", "", ""))
            owner_a_id = self._insert_user(
                conn, 3, "race_owner_a", "Владелец A", "owner", "racepassa")
            owner_b_id = self._insert_user(
                conn, 3, "race_owner_b", "Владелец B", "owner", "racepassb")
            conn.commit()
        finally:
            conn.close()

        owner_a, owner_b = ApiClient(self.base), ApiClient(self.base)
        status, login = owner_a.login("race_owner_a", "racepassa")
        self.assertEqual(status, 200, login)
        status, login = owner_b.login("race_owner_b", "racepassb")
        self.assertEqual(status, 200, login)

        def deactivate(client, target_id):
            return client.json("POST", f"/api/users/{target_id}/deactivate")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda args: deactivate(*args),
                [(owner_a, owner_b_id), (owner_b, owner_a_id)]
            ))

        statuses = [status for status, _ in results]
        self.assertEqual(statuses.count(200), 1, results)
        self.assertTrue(all(status in (200, 400, 401) for status in statuses), results)

        conn = sqlite3.connect(self.db_path)
        try:
            active_owners = conn.execute(
                "SELECT COUNT(*) FROM users WHERE company_id=3 AND role='owner' AND is_active=1"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(active_owners, 1)

    def test_user_deactivation_rolls_back_if_audit_insert_fails(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_user_deactivation_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='user_deactivated' "
                "BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json(
                "POST", f"/api/users/{self.foreman2_id}/deactivate")
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_user_deactivation_audit")
                conn.commit()
            finally:
                conn.close()

        conn = sqlite3.connect(self.db_path)
        try:
            active, sessions = conn.execute(
                "SELECT u.is_active, COUNT(s.token_hash) FROM users u "
                "LEFT JOIN sessions s ON s.user_id=u.id WHERE u.id=? GROUP BY u.id",
                (self.foreman2_id,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(active, 1)
        self.assertGreater(sessions, 0)

    def test_report_submission_and_foreman_deactivation_are_serialized(self):
        from concurrent.futures import ThreadPoolExecutor

        status, created = self.owner2.json("POST", "/api/users", {
            "username": "tenant2_report_race", "name": "Прораб гонки отчёта",
            "role": "foreman", "password": "reportrace",
        })
        self.assertEqual(status, 201, created)
        target_id = created["id"]
        status, task = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/tasks", {
                "estimate_item_id": self.item2_id, "assignee_id": target_id,
                "due_date": "2027-03-25", "plan_qty": "5",
            })
        self.assertEqual(status, 200, task)

        foreman = ApiClient(self.base)
        status, login = foreman.login("tenant2_report_race", "reportrace")
        self.assertEqual(status, 200, login)
        owner = ApiClient(self.base)
        owner.cookie = self.owner2.cookie

        def submit_report():
            return foreman.json("POST", "/api/reports", {
                "task_id": task["id"], "qty": "1",
                "comment": "Отчёт одновременно с деактивацией",
                "request_id": "report-race-0001",
            })

        def deactivate():
            return owner.json("POST", f"/api/users/{target_id}/deactivate")

        with ThreadPoolExecutor(max_workers=2) as pool:
            report_future = pool.submit(submit_report)
            deactivate_future = pool.submit(deactivate)
            report_result = report_future.result()
            deactivate_result = deactivate_future.result()

        self.assertEqual(deactivate_result[0], 200, deactivate_result)
        # 401 означает, что отзыв сессии завершился до аутентификации запроса;
        # 403 — запрос аутентифицирован раньше, но повторная проверка внутри
        # транзакции уже увидела отключённую учётную запись.
        self.assertIn(report_result[0], (200, 401, 403), report_result)

        conn = sqlite3.connect(self.db_path)
        try:
            active = conn.execute(
                "SELECT is_active FROM users WHERE id=?", (target_id,)).fetchone()[0]
            reports = conn.execute(
                "SELECT COUNT(*) FROM reports WHERE task_id=?", (task["id"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(active, 0)
        self.assertEqual(reports, 1 if report_result[0] == 200 else 0)

    def test_workforce_assignment_and_deactivation_are_serialized(self):
        from concurrent.futures import ThreadPoolExecutor

        status, created = self.owner2.json("POST", "/api/users", {
            "username": "tenant2_race_fm", "name": "Прораб гонки назначения",
            "role": "foreman", "password": "raceforeman",
        })
        self.assertEqual(status, 201, created)
        target_id = created["id"]
        owner_cookie = self.owner2.cookie
        shift_client, deactivate_client = ApiClient(self.base), ApiClient(self.base)
        shift_client.cookie = owner_cookie
        deactivate_client.cookie = owner_cookie

        def create_shift():
            return shift_client.json(
                "POST", f"/api/projects/{self.project2_id}/shifts", {
                    "user_id": target_id, "work_date": "2027-03-21",
                    "start_time": "08:00", "end_time": "17:00",
                })

        def deactivate():
            return deactivate_client.json("POST", f"/api/users/{target_id}/deactivate")

        with ThreadPoolExecutor(max_workers=2) as pool:
            shift_future = pool.submit(create_shift)
            deactivate_future = pool.submit(deactivate)
            shift_result = shift_future.result()
            deactivate_result = deactivate_future.result()

        self.assertEqual(deactivate_result[0], 200, deactivate_result)
        self.assertIn(shift_result[0], (201, 400), shift_result)

        conn = sqlite3.connect(self.db_path)
        try:
            active, shift_count, membership_count = conn.execute(
                "SELECT u.is_active, "
                "(SELECT COUNT(*) FROM shifts s WHERE s.user_id=u.id AND s.project_id=?), "
                "(SELECT COUNT(*) FROM project_members pm WHERE pm.user_id=u.id AND pm.project_id=?) "
                "FROM users u WHERE u.id=?",
                (self.project2_id, self.project2_id, target_id)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(active, 0)
        if shift_result[0] == 201:
            self.assertEqual((shift_count, membership_count), (1, 1))
        else:
            self.assertEqual((shift_count, membership_count), (0, 0))

        # После деактивации сотрудника нельзя назначить повторно ни в задачу,
        # ни в смену, ни в табель.
        status, task = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/tasks", {
                "estimate_item_id": self.item2_id, "assignee_id": target_id,
                "due_date": "2027-03-22", "plan_qty": "1",
            })
        self.assertEqual(status, 400, task)
        status, shift = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/shifts", {
                "user_id": target_id, "work_date": "2027-03-22",
            })
        self.assertEqual(status, 400, shift)
        status, entry = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/time-entries", {
                "user_id": target_id, "work_date": "2027-03-22",
                "minutes": 60, "kind": "work",
            })
        self.assertEqual(status, 400, entry)

    def test_task_creation_rolls_back_if_audit_insert_fails(self):
        status, created = self.owner2.json("POST", "/api/users", {
            "username": "tenant2_task_audit", "name": "Прораб отката задачи",
            "role": "foreman", "password": "taskpass",
        })
        self.assertEqual(status, 201, created)
        target_id = created["id"]
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_task_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='task_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected task audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json(
                "POST", f"/api/projects/{self.project2_id}/tasks", {
                    "estimate_item_id": self.item2_id, "assignee_id": target_id,
                    "due_date": "2027-03-23", "plan_qty": "1",
                })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_task_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            tasks = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE assignee_id=? AND project_id=?",
                (target_id, self.project2_id)).fetchone()[0]
            members = conn.execute(
                "SELECT COUNT(*) FROM project_members WHERE user_id=? AND project_id=?",
                (target_id, self.project2_id)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((tasks, members), (0, 0))

    def test_time_entry_creation_rolls_back_if_audit_insert_fails(self):
        status, created = self.owner2.json("POST", "/api/users", {
            "username": "tenant2_time_audit", "name": "Прораб отката табеля",
            "role": "foreman", "password": "timepass",
        })
        self.assertEqual(status, 201, created)
        target_id = created["id"]
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_time_entry_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='time_entry_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected time-entry audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json(
                "POST", f"/api/projects/{self.project2_id}/time-entries", {
                    "user_id": target_id, "work_date": "2027-03-24",
                    "minutes": 60, "kind": "work",
                })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_time_entry_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            entries = conn.execute(
                "SELECT COUNT(*) FROM time_entries WHERE user_id=? AND project_id=?",
                (target_id, self.project2_id)).fetchone()[0]
            members = conn.execute(
                "SELECT COUNT(*) FROM project_members WHERE user_id=? AND project_id=?",
                (target_id, self.project2_id)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((entries, members), (0, 0))

    def test_shift_and_project_membership_roll_back_if_shift_audit_fails(self):
        status, created = self.owner2.json("POST", "/api/users", {
            "username": "tenant2_shiftfm", "name": "Прораб для проверки смены",
            "role": "foreman", "password": "shiftpass",
        })
        self.assertEqual(status, 201, created)
        foreman_id = created["id"]

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_shift_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='shift_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json(
                "POST", f"/api/projects/{self.project2_id}/shifts", {
                    "user_id": foreman_id, "work_date": "2027-03-20",
                    "start_time": "08:00", "end_time": "17:00",
                })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_shift_audit")
                conn.commit()
            finally:
                conn.close()

        conn = sqlite3.connect(self.db_path)
        try:
            shifts = conn.execute(
                "SELECT COUNT(*) FROM shifts WHERE project_id=? AND user_id=?",
                (self.project2_id, foreman_id)).fetchone()[0]
            memberships = conn.execute(
                "SELECT COUNT(*) FROM project_members WHERE project_id=? AND user_id=?",
                (self.project2_id, foreman_id)).fetchone()[0]
            membership_audits = conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE company_id=2 "
                "AND action='project_member_assigned' AND actor_id=? AND details LIKE ?",
                (self.owner2_id, "%Прораб для проверки смены%")).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((shifts, memberships, membership_audits), (0, 0, 0))

    def test_file_mutations_roll_back_if_audit_insert_fails(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_file_upload_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='file_uploaded' "
                "BEGIN SELECT RAISE(ABORT, 'injected file upload audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json(
                "POST", f"/api/projects/{self.project2_id}/files", {
                    "filename": "must-rollback.txt", "mime": "text/plain",
                    "content_b64": base64.b64encode(b"rollback").decode("ascii"),
                })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_file_upload_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM project_files WHERE project_id=? AND name='must-rollback.txt'",
                (self.project2_id,)).fetchone()[0], 0)
        finally:
            conn.close()

        status, uploaded = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/files", {
                "filename": "delete-rollback.txt", "mime": "text/plain",
                "content_b64": base64.b64encode(b"keep").decode("ascii"),
            })
        self.assertEqual(status, 201, uploaded)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_file_delete_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='file_deleted' "
                "BEGIN SELECT RAISE(ABORT, 'injected file delete audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json("DELETE", f"/api/files/{uploaded['id']}")
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_file_delete_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT data FROM project_files WHERE id=?",
                               (uploaded["id"],)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], b"keep")
        finally:
            conn.close()

    def test_snag_mutations_roll_back_if_audit_insert_fails(self):
        status, uploaded = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/files", {
                "filename": "snag-audit-plan.pdf", "mime": "application/pdf",
                "content_b64": base64.b64encode(b"plan").decode("ascii"),
            })
        self.assertEqual(status, 201, uploaded)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_snag_create_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='snag_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected snag create audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json("POST", "/api/snags", {
                "file_id": uploaded["id"], "x": 0.25, "y": 0.5,
                "title": "Must not persist", "comment": "rollback",
            })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_snag_create_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM snags WHERE file_id=?", (uploaded["id"],)
            ).fetchone()[0], 0)
        finally:
            conn.close()

        status, snag = self.owner2.json("POST", "/api/snags", {
            "file_id": uploaded["id"], "x": 0.25, "y": 0.5,
            "title": "Existing defect", "comment": "keep",
        })
        self.assertEqual(status, 201, snag)
        for action, method, body, expected_title in (
            ("snag_edited", "PATCH", {"title": "Changed"}, "Existing defect"),
            ("snag_deleted", "DELETE", None, "Existing defect"),
        ):
            trigger = "fail_" + action + "_audit"
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    f"CREATE TRIGGER {trigger} BEFORE INSERT ON audit_events "
                    f"WHEN NEW.action='{action}' "
                    "BEGIN SELECT RAISE(ABORT, 'injected snag audit failure'); END")
                conn.commit()
            finally:
                conn.close()
            try:
                status, payload = self.owner2.json(method, f"/api/snags/{snag['id']}", body)
                self.assertEqual(status, 500, payload)
            finally:
                conn = sqlite3.connect(self.db_path)
                try:
                    conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                    conn.commit()
                finally:
                    conn.close()
            conn = sqlite3.connect(self.db_path)
            try:
                row = conn.execute("SELECT title FROM snags WHERE id=?",
                                   (snag["id"],)).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row[0], expected_title)
            finally:
                conn.close()

    def test_shift_and_time_entry_deletions_roll_back_if_audit_insert_fails(self):
        status, shift = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/shifts", {
                "user_id": self.foreman2_id, "work_date": "2027-03-26",
                "start_time": "08:00", "end_time": "17:00",
            })
        self.assertEqual(status, 201, shift)
        status, entry = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/time-entries", {
                "user_id": self.foreman2_id, "work_date": "2027-03-26",
                "minutes": 60, "kind": "work",
            })
        self.assertEqual(status, 201, entry)

        for action, path, table, record_id in (
            ("shift_deleted", f"/api/shifts/{shift['id']}", "shifts", shift["id"]),
            ("time_entry_deleted", f"/api/time-entries/{entry['id']}", "time_entries", entry["id"]),
        ):
            trigger = "fail_" + action + "_audit"
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    f"CREATE TRIGGER {trigger} BEFORE INSERT ON audit_events "
                    f"WHEN NEW.action='{action}' "
                    "BEGIN SELECT RAISE(ABORT, 'injected delete audit failure'); END")
                conn.commit()
            finally:
                conn.close()
            try:
                status, payload = self.owner2.json("DELETE", path)
                self.assertEqual(status, 500, payload)
            finally:
                conn = sqlite3.connect(self.db_path)
                try:
                    conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                    conn.commit()
                finally:
                    conn.close()
            conn = sqlite3.connect(self.db_path)
            try:
                self.assertIsNotNone(conn.execute(
                    f"SELECT id FROM {table} WHERE id=?", (record_id,)).fetchone())
            finally:
                conn.close()

    def test_paired_act_cannot_void_invoice_with_payments(self):
        status, before_project = self.owner2.json("GET", f"/api/projects/{self.project2_id}")
        self.assertEqual(status, 200, before_project)
        report_id = self._new_accepted_report("Оплаченный счёт защищён от сторно через акт")
        status, batch = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/documents", {
                "request_id": "paired-void-payment-01", "lines": [{"report_id": report_id}]})
        self.assertEqual(status, 200, batch)
        act = next(d for d in batch["documents"] if d["kind"] == "act")
        invoice = next(d for d in batch["documents"] if d["kind"] == "invoice")

        status, payment = self.owner2.json(
            "POST", f"/api/documents/{invoice['id']}/payments", {
                "request_id": "paired-void-pay-001", "amount_kop": 5000,
                "paid_date": "2027-01-15", "method": "bank",
            })
        self.assertEqual(status, 201, payment)

        # Попытка аннулировать акт не должна обходить запрет по оплаченному счёту.
        status, payload = self.owner2.json(
            "POST", f"/api/documents/{act['id']}/void", {"reason": "Проверка обхода"})
        self.assertEqual(status, 409, payload)

        status, act_detail = self.owner2.json("GET", f"/api/documents/{act['id']}")
        self.assertEqual(status, 200, act_detail)
        self.assertEqual(act_detail["document"]["status"], "issued")
        status, invoice_detail = self.owner2.json("GET", f"/api/documents/{invoice['id']}")
        self.assertEqual(status, 200, invoice_detail)
        self.assertEqual(invoice_detail["document"]["status"], "issued")
        status, payments = self.owner2.json("GET", f"/api/documents/{invoice['id']}/payments")
        self.assertEqual(status, 200, payments)
        self.assertEqual(payments["paid_kop"], 5000)
        self.assertEqual(payments["debt_kop"], invoice["total_kop"] - 5000)
        self.assertEqual(payments["payment_status"], "partial")

        # Для акта долг не рассчитывается, даже если API чтения платежей вызван напрямую.
        status, act_payments = self.owner2.json("GET", f"/api/documents/{act['id']}/payments")
        self.assertEqual(status, 200, act_payments)
        self.assertEqual(act_payments["paid_kop"], 0)
        self.assertEqual(act_payments["debt_kop"], 0)
        self.assertEqual(act_payments["payment_status"], "issued")

        status, project = self.owner2.json("GET", f"/api/projects/{self.project2_id}")
        self.assertEqual(status, 200, project)
        self.assertEqual(project["invoiced_total_kop"],
                         before_project["invoiced_total_kop"] + invoice["total_kop"])
        self.assertEqual(project["paid_kop"], before_project["paid_kop"] + 5000)
        self.assertEqual(project["debt_kop"],
                         before_project["debt_kop"] + invoice["total_kop"] - 5000)

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute(
                "SELECT invoiced_milli FROM reports WHERE id=?", (report_id,)).fetchone()[0], 2000)
        finally:
            conn.close()

    def test_payment_and_paired_document_void_are_serialized(self):
        from concurrent.futures import ThreadPoolExecutor

        report_id = self._new_accepted_report("Гонка оплаты и сторно")
        status, batch = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/documents", {
                "request_id": "void-payment-race-01", "lines": [{"report_id": report_id}]})
        self.assertEqual(status, 200, batch)
        act = next(d for d in batch["documents"] if d["kind"] == "act")
        invoice = next(d for d in batch["documents"] if d["kind"] == "invoice")
        cookie = self.owner2.cookie

        def pay():
            client = ApiClient(self.base)
            client.cookie = cookie
            return client.json("POST", f"/api/documents/{invoice['id']}/payments", {
                "request_id": "void-pay-race-001", "amount_kop": 1000,
                "paid_date": "2027-01-16", "method": "bank",
            })

        def void_act():
            client = ApiClient(self.base)
            client.cookie = cookie
            return client.json("POST", f"/api/documents/{act['id']}/void", {
                "reason": "Параллельная проверка оплаты и аннулирования",
            })

        with ThreadPoolExecutor(max_workers=2) as pool:
            payment_future = pool.submit(pay)
            void_future = pool.submit(void_act)
            payment_result = payment_future.result()
            void_result = void_future.result()

        self.assertIn(payment_result[0], (201, 409), payment_result)
        self.assertIn(void_result[0], (200, 409), void_result)
        self.assertEqual(
            int(payment_result[0] == 201) + int(void_result[0] == 200), 1,
            (payment_result, void_result))

        conn = sqlite3.connect(self.db_path)
        try:
            paid = conn.execute(
                "SELECT COALESCE(SUM(amount_kop),0) FROM invoice_payments WHERE document_id=?",
                (invoice["id"],)).fetchone()[0]
            statuses = conn.execute(
                "SELECT kind, status FROM documents WHERE id IN (?,?) ORDER BY kind",
                (act["id"], invoice["id"])).fetchall()
        finally:
            conn.close()
        if void_result[0] == 200:
            self.assertEqual(paid, 0)
            self.assertEqual([row[1] for row in statuses], ["voided", "voided"])
        else:
            self.assertEqual(paid, 1000)
            self.assertEqual([row[1] for row in statuses], ["issued", "issued"])

    def test_project_archive_preserves_history_and_allows_invoice_payments(self):
        # The existing shared project has an accepted but unbilled report and must not archive.
        status, blocked = self.owner2.json("POST", f"/api/projects/{self.project2_id}/archive", {
            "reason": "Проверка блокирующих условий",
        })
        self.assertEqual(status, 409, blocked)
        self.assertIn("unbilled_accepted", [x["code"] for x in blocked.get("blockers", [])])

        status, project = self.owner2.json("POST", "/api/projects", {
            "name": "Объект для архивации", "address": "Архивный адрес",
        })
        self.assertEqual(status, 201, project)
        pid = project["id"]
        status, item = self.owner2.json("POST", f"/api/projects/{pid}/estimate/manual", {
            "name": "Архивная работа", "unit": "шт", "qty": "1", "price": "100",
        })
        self.assertEqual(status, 201, item)
        status, task = self.owner2.json("POST", f"/api/projects/{pid}/tasks", {
            "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
            "due_date": "2027-03-15", "plan_qty": "1",
        })
        self.assertEqual(status, 200, task)
        status, report = self.foreman2.json("POST", "/api/reports", {
            "task_id": task["id"], "qty": "1", "comment": "Полностью выполнено",
        })
        self.assertIn(status, (200, 201), report)
        status, decision = self.owner2.json("POST", f"/api/reports/{report['id']}/decision", {
            "action": "accept", "comment": "Принято полностью",
        })
        self.assertEqual(status, 200, decision)
        status, batch = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "archive_docs_0001", "lines": [{"report_id": report["id"]}],
        })
        self.assertEqual(status, 200, batch)
        invoice = next(x for x in batch["documents"] if x["kind"] == "invoice")
        status, material = self.owner2.json("POST", f"/api/projects/{pid}/materials", {
            "name": "Материал для проверки архива", "unit": "шт",
        })
        self.assertEqual(status, 201, material)
        status, file_row = self.owner2.json("POST", f"/api/projects/{pid}/files", {
            "filename": "archive-plan.pdf", "mime": "application/pdf",
            "content_b64": base64.b64encode(b"archive test plan").decode("ascii"),
        })
        self.assertEqual(status, 201, file_row)
        status, snag = self.owner2.json("POST", "/api/snags", {
            "file_id": file_row["id"], "x": 0.4, "y": 0.6, "title": "Дефект до закрытия",
        })
        self.assertEqual(status, 201, snag)
        status, stock_in = self.owner2.json("POST", f"/api/projects/{pid}/materials/{material['id']}/moves", {
            "move_type": "in", "qty": "2", "request_id": "archive_stock_in_02",
        })
        self.assertEqual(status, 201, stock_in)
        status, stock_out = self.owner2.json("POST", f"/api/projects/{pid}/materials/{material['id']}/moves", {
            "move_type": "out", "qty": "1", "issued_to_user_id": self.foreman2_id,
            "request_id": "archive_stock_out_02",
        })
        self.assertEqual(status, 201, stock_out)

        status, blocked = self.owner2.json("POST", f"/api/projects/{pid}/archive", {
            "reason": "Проверка незакрытых дефектов и выдач",
        })
        self.assertEqual(status, 409, blocked)
        blocker_codes = [x["code"] for x in blocked.get("blockers", [])]
        self.assertIn("open_snags", blocker_codes)
        self.assertIn("outstanding_stock", blocker_codes)

        status, stock_return = self.owner2.json("POST", f"/api/projects/{pid}/materials/{material['id']}/moves", {
            "move_type": "return", "qty": "1", "issued_to_user_id": self.foreman2_id,
            "request_id": "archive_stock_return_02",
        })
        self.assertEqual(status, 201, stock_return)
        status, closed_snag = self.owner2.json("PATCH", f"/api/snags/{snag['id']}", {
            "status": "closed",
        })
        self.assertEqual(status, 200, closed_snag)
        status, deleted_snag = self.owner2.json("DELETE", f"/api/snags/{snag['id']}")
        self.assertEqual(status, 200, deleted_snag)

        status, archived = self.owner2.json("POST", f"/api/projects/{pid}/archive", {
            "reason": "Работы завершены, объект закрыт",
        })
        self.assertEqual(status, 200, archived)

        # The project remains readable, but new work mutations are rejected at the DB boundary.
        status, detail = self.owner2.json("GET", f"/api/projects/{pid}")
        self.assertEqual(status, 200, detail)
        self.assertTrue(detail["project"]["archived_at"])
        status, payload = self.owner2.json("POST", f"/api/projects/{pid}/estimate/manual", {
            "name": "Поздняя работа", "unit": "шт", "qty": "1", "price": "50",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("POST", f"/api/projects/{pid}/materials", {
            "name": "Поздний материал", "unit": "шт",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("PATCH", f"/api/projects/{pid}", {
            "name": "Переименовать архив", "address": "Новый адрес",
        })
        self.assertEqual(status, 409, payload)

        # Legacy and less frequently used mutation routes are guarded by SQLite triggers too.
        status, payload = self.foreman2.json("POST", "/api/reports", {
            "task_id": task["id"], "qty": "1", "comment": "После архивации",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("POST", f"/api/projects/{pid}/tasks", {
            "estimate_item_id": item["id"], "assignee_id": self.foreman2_id,
            "due_date": "2027-03-20", "plan_qty": "1",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("POST", f"/api/projects/{pid}/shifts", {
            "user_id": self.foreman2_id, "work_date": "2026-12-28",
            "start_time": "08:00", "end_time": "17:00",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("POST", f"/api/projects/{pid}/time-entries", {
            "user_id": self.foreman2_id, "work_date": "2026-12-28",
            "minutes": 60, "kind": "work",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("POST", f"/api/projects/{pid}/materials/{material['id']}/moves", {
            "move_type": "in", "qty": "1", "request_id": "archive_stock_in_01",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("POST", f"/api/projects/{pid}/files", {
            "filename": "late.pdf", "mime": "application/pdf",
            "content_b64": base64.b64encode(b"late file").decode("ascii"),
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("POST", "/api/snags", {
            "file_id": file_row["id"], "x": 0.5, "y": 0.5, "title": "Поздний дефект",
        })
        self.assertEqual(status, 409, payload)
        status, payload = self.owner2.json("DELETE", f"/api/files/{file_row['id']}")
        self.assertEqual(status, 409, payload)

        # Existing invoice and its financial history remain available; payments are still allowed.
        status, doc = self.owner2.json("GET", f"/api/documents/{invoice['id']}")
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["document"]["total_kop"], 10000)
        status, payload = self.owner2.json("POST", f"/api/documents/{invoice['id']}/void", {
            "reason": "Не должно аннулироваться после архивации",
        })
        self.assertEqual(status, 409, payload)
        status, payment = self.owner2.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "amount_kop": 3000, "paid_date": "2026-12-28",
            "method": "bank", "comment": "Первая частичная оплата",
            "request_id": "archive_payment_01",
        })
        self.assertEqual(status, 201, payment)
        self.assertEqual(payment["paid_kop"], 3000)
        self.assertEqual(payment["debt_kop"], 7000)
        self.assertEqual(payment["payment_status"], "partial")

        # Повтор того же request_id не должен создавать вторую запись оплаты.
        status, repeated = self.owner2.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "amount_kop": 3000, "paid_date": "2026-12-28",
            "method": "bank", "comment": "Первая частичная оплата",
            "request_id": "archive_payment_01",
        })
        self.assertEqual(status, 200, repeated)
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(repeated["paid_kop"], 3000)

        status, payment2 = self.owner2.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "amount_kop": 2000, "paid_date": "2026-12-29",
            "method": "cash", "comment": "Вторая частичная оплата",
            "request_id": "archive_payment_02",
        })
        self.assertEqual(status, 201, payment2)
        self.assertEqual(payment2["paid_kop"], 5000)
        self.assertEqual(payment2["debt_kop"], 5000)
        self.assertEqual(payment2["payment_status"], "partial")

        status, overpay = self.owner2.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "amount_kop": 5001, "paid_date": "2026-12-30",
            "method": "bank", "comment": "Попытка переплаты",
            "request_id": "archive_payment_03",
        })
        self.assertEqual(status, 400, overpay)

        status, payments = self.owner2.json("GET", f"/api/documents/{invoice['id']}/payments")
        self.assertEqual(status, 200, payments)
        self.assertEqual(len(payments["payments"]), 2)
        self.assertEqual(payments["paid_kop"], 5000)
        self.assertEqual(payments["debt_kop"], 5000)
        self.assertEqual(payments["payment_status"], "partial")

        # Экспорт и печатная форма доступны в архиве и сохраняют реквизиты документа.
        status, registry_bytes = self.owner2.request("GET", f"/api/projects/{pid}/documents/export.csv")
        self.assertEqual(status, 200)
        registry = registry_bytes.decode("utf-8-sig")
        self.assertIn(invoice["number"], registry)
        self.assertIn("50,00", registry)
        status, print_bytes = self.owner2.request("GET", f"/documents/{invoice['id']}/print")
        self.assertEqual(status, 200)
        self.assertIn(invoice["number"], print_bytes.decode("utf-8"))

        # Резервная копия должна сохранить архивные реквизиты, оплаты и BLOB-вложение.
        status, backup_bytes = self.owner2.request("GET", "/api/admin/backup.zip")
        self.assertEqual(status, 200)
        backup_db = Path(self.tmp) / "archived-project-backup.sqlite3"
        with zipfile.ZipFile(io.BytesIO(backup_bytes)) as archive:
            backup_db.write_bytes(archive.read("crm.sqlite3"))
        restored_db = sqlite3.connect(backup_db)
        try:
            archived_row = restored_db.execute(
                "SELECT archived_at, archived_by, archive_reason FROM projects WHERE id=?",
                (pid,)).fetchone()
            self.assertTrue(archived_row[0])
            self.assertEqual(archived_row[1], self.owner2_id)
            self.assertEqual(archived_row[2], "Работы завершены, объект закрыт")
            self.assertEqual(restored_db.execute(
                "SELECT COALESCE(SUM(amount_kop),0) FROM invoice_payments WHERE document_id=?",
                (invoice["id"],)).fetchone()[0], 5000)
            self.assertEqual(restored_db.execute(
                "SELECT data FROM project_files WHERE id=?", (file_row["id"],)).fetchone()[0],
                b"archive test plan")
            self.assertEqual(restored_db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(restored_db.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            restored_db.close()

        status, overview = self.owner2.json("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertNotIn(pid, [x["id"] for x in overview["projects"]])
        self.assertIn(pid, [x["id"] for x in overview["archived_projects"]])

        status, restored = self.owner2.json("POST", f"/api/projects/{pid}/restore", {})
        self.assertEqual(status, 200, restored)
        status, overview = self.owner2.json("GET", "/api/overview")
        self.assertIn(pid, [x["id"] for x in overview["projects"]])
        self.assertNotIn(pid, [x["id"] for x in overview["archived_projects"]])
        status, item2 = self.owner2.json("POST", f"/api/projects/{pid}/estimate/manual", {
            "name": "Работа после восстановления", "unit": "шт", "qty": "1", "price": "10",
        })
        self.assertEqual(status, 201, item2)
        status, task2 = self.owner2.json("POST", f"/api/projects/{pid}/tasks", {
            "estimate_item_id": item2["id"], "assignee_id": self.foreman2_id,
            "due_date": "2027-03-25", "plan_qty": "1",
        })
        self.assertEqual(status, 200, task2)
        status, report2 = self.foreman2.json("POST", "/api/reports", {
            "task_id": task2["id"], "qty": "1", "comment": "Новая работа после восстановления",
        })
        self.assertIn(status, (200, 201), report2)
        status, decision2 = self.owner2.json("POST", f"/api/reports/{report2['id']}/decision", {
            "action": "accept", "comment": "Принято после восстановления",
        })
        self.assertEqual(status, 200, decision2)
        status, batch2 = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "restore_docs_0001", "lines": [{"report_id": report2["id"]}],
        })
        self.assertEqual(status, 200, batch2)
        invoice2 = next(x for x in batch2["documents"] if x["kind"] == "invoice")

        # На активном объекте аннулирование разрешено, а выставленный объём пересчитывается.
        status, voided = self.owner2.json("POST", f"/api/documents/{invoice2['id']}/void", {
            "reason": "Проверка аннулирования после восстановления",
        })
        self.assertEqual(status, 200, voided)
        status, voided_invoice = self.owner2.json("GET", f"/api/documents/{invoice2['id']}")
        self.assertEqual(status, 200, voided_invoice)
        self.assertEqual(voided_invoice["document"]["status"], "voided")
        status, batch3 = self.owner2.json("POST", f"/api/projects/{pid}/documents", {
            "request_id": "restore_docs_0002", "lines": [{"report_id": report2["id"]}],
        })
        self.assertEqual(status, 200, batch3)
        invoice3 = next(x for x in batch3["documents"] if x["kind"] == "invoice")
        self.assertEqual(invoice3["total_kop"], 1000)

    def test_project_archive_rolls_back_if_audit_insert_fails(self):
        status, project = self.owner2.json("POST", "/api/projects", {
            "name": "Объект с ошибкой аудита", "address": "",
        })
        self.assertEqual(status, 201, project)
        pid = project["id"]
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_project_archive_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='project_archived' "
                "BEGIN SELECT RAISE(ABORT, 'injected archive audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json("POST", f"/api/projects/{pid}/archive", {
                "reason": "Не должно сохраниться",
            })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_project_archive_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertIsNone(conn.execute(
                "SELECT archived_at FROM projects WHERE id=?", (pid,)).fetchone()[0])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action='project_archived' AND project_id=?",
                (pid,)).fetchone()[0], 0)
        finally:
            conn.close()

    def test_project_and_company_mutations_roll_back_if_audit_insert_fails(self):
        conn = sqlite3.connect(self.db_path)
        try:
            project_before = conn.execute(
                "SELECT name, address FROM projects WHERE id=?", (self.project2_id,)).fetchone()
            company_before = conn.execute(
                "SELECT name, inn, customer_name FROM companies WHERE id=2").fetchone()
        finally:
            conn.close()

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_project_create_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='project_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected project create audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json("POST", "/api/projects", {
                "name": "Must rollback project", "address": "No address",
            })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_project_create_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM projects WHERE company_id=2 AND name='Must rollback project'"
            ).fetchone()[0], 0)
        finally:
            conn.close()

        for action, method, path, body in (
            ("project_edited", "PATCH", f"/api/projects/{self.project2_id}",
             {"name": "Must not rename project", "address": "Changed"}),
            ("company_edited", "PATCH", "/api/company",
             {"name": "Must not rename company", "inn": "2222222222",
              "customer_name": "Changed"}),
        ):
            trigger = "fail_" + action + "_audit"
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    f"CREATE TRIGGER {trigger} BEFORE INSERT ON audit_events "
                    f"WHEN NEW.action='{action}' "
                    "BEGIN SELECT RAISE(ABORT, 'injected edit audit failure'); END")
                conn.commit()
            finally:
                conn.close()
            try:
                status, payload = self.owner2.json(method, path, body)
                self.assertEqual(status, 500, payload)
            finally:
                conn = sqlite3.connect(self.db_path)
                try:
                    conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                    conn.commit()
                finally:
                    conn.close()

        conn = sqlite3.connect(self.db_path)
        try:
            project = conn.execute("SELECT name, address FROM projects WHERE id=?",
                                   (self.project2_id,)).fetchone()
            company = conn.execute("SELECT name, inn, customer_name FROM companies WHERE id=2").fetchone()
            self.assertEqual(tuple(project), tuple(project_before))
            self.assertEqual(tuple(company), tuple(company_before))
        finally:
            conn.close()

    def test_user_creation_rolls_back_if_audit_insert_fails(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_user_create_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='user_created' "
                "BEGIN SELECT RAISE(ABORT, 'injected user create audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json("POST", "/api/users", {
                "username": "audit_rollback_user", "name": "Audit rollback",
                "role": "foreman", "password": "secure123",
            })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_user_create_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertIsNone(conn.execute(
                "SELECT id FROM users WHERE username='audit_rollback_user'").fetchone())
        finally:
            conn.close()

    def test_task_edit_rolls_back_if_audit_insert_fails(self):
        conn = sqlite3.connect(self.db_path)
        try:
            before = conn.execute(
                "SELECT start_date, due_date, depends_on_id FROM tasks WHERE id=?",
                (self.task2_id,)).fetchone()
            conn.execute(
                "CREATE TRIGGER fail_task_edit_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='task_edited' "
                "BEGIN SELECT RAISE(ABORT, 'injected task edit audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, payload = self.owner2.json("PATCH", f"/api/tasks/{self.task2_id}", {
                "start_date": "2027-02-01", "due_date": "2027-02-28",
            })
            self.assertEqual(status, 500, payload)
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_task_edit_audit")
                conn.commit()
            finally:
                conn.close()
        conn = sqlite3.connect(self.db_path)
        try:
            after = conn.execute(
                "SELECT start_date, due_date, depends_on_id FROM tasks WHERE id=?",
                (self.task2_id,)).fetchone()
            self.assertEqual(tuple(after), tuple(before))
        finally:
            conn.close()

    def test_estimate_material_and_catalog_mutations_roll_back_if_audit_fails(self):
        cases = (
            ("estimate_item_manual", "POST",
             f"/api/projects/{self.project2_id}/estimate/manual",
             {"name": "Must rollback estimate row", "unit": "м2", "qty": "3", "price": "100"},
             "estimate_items", "name", "Must rollback estimate row"),
            ("material_created", "POST", f"/api/projects/{self.project2_id}/materials",
             {"name": "Must rollback material", "unit": "меш", "min_qty": "2"},
             "materials", "name", "Must rollback material"),
            ("price_book_added", "POST", "/api/price-book",
             {"name": "Must rollback catalog item", "unit": "м2", "qty": "1", "price": "100"},
             "price_book", "name", "Must rollback catalog item"),
        )
        for action, method, path, body, table, column, value in cases:
            trigger = "fail_" + action + "_audit"
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    f"CREATE TRIGGER {trigger} BEFORE INSERT ON audit_events "
                    f"WHEN NEW.action='{action}' "
                    "BEGIN SELECT RAISE(ABORT, 'injected mutation audit failure'); END")
                conn.commit()
            finally:
                conn.close()
            try:
                status, payload = self.owner2.json(method, path, body)
                self.assertEqual(status, 500, payload)
            finally:
                conn = sqlite3.connect(self.db_path)
                try:
                    conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                    conn.commit()
                finally:
                    conn.close()
            conn = sqlite3.connect(self.db_path)
            try:
                self.assertEqual(conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column}=? AND "
                    + ("project_id=?" if table != "price_book" else "company_id=?"),
                    (value, self.project2_id if table != "price_book" else 2)
                ).fetchone()[0], 0)
            finally:
                conn.close()

    def test_payment_and_stock_idempotency_keys_cannot_cross_resources(self):
        # Идемпотентность ограничена компанией, но ключ нельзя переносить
        # на другой счёт или другой материал внутри той же компании.
        report_a = self._new_accepted_report("Проверка ключа оплаты — счёт А")
        report_b = self._new_accepted_report("Проверка ключа оплаты — счёт Б")
        status, batch_a = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/documents", {
                "request_id": "resource-key-doc-a-001",
                "lines": [{"report_id": report_a}],
            })
        self.assertEqual(status, 200, batch_a)
        status, batch_b = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/documents", {
                "request_id": "resource-key-doc-b-001",
                "lines": [{"report_id": report_b}],
            })
        self.assertEqual(status, 200, batch_b)
        invoice_a = next(d for d in batch_a["documents"] if d["kind"] == "invoice")
        invoice_b = next(d for d in batch_b["documents"] if d["kind"] == "invoice")
        payment = {
            "request_id": "same-payment-resource-key-01",
            "amount_kop": 1000, "paid_date": "2027-01-20", "method": "bank",
        }
        status, created = self.owner2.json(
            "POST", f"/api/documents/{invoice_a['id']}/payments", payment)
        self.assertEqual(status, 201, created)
        status, conflict = self.owner2.json(
            "POST", f"/api/documents/{invoice_b['id']}/payments", payment)
        self.assertEqual(status, 409, conflict)
        status, payments_b = self.owner2.json(
            "GET", f"/api/documents/{invoice_b['id']}/payments")
        self.assertEqual(status, 200, payments_b)
        self.assertEqual(payments_b["paid_kop"], 0)

        status, material_a = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/materials", {
                "name": "Материал ключа А", "unit": "шт",
            })
        self.assertEqual(status, 201, material_a)
        status, material_b = self.owner2.json(
            "POST", f"/api/projects/{self.project2_id}/materials", {
                "name": "Материал ключа Б", "unit": "шт",
            })
        self.assertEqual(status, 201, material_b)
        stock_key = {
            "request_id": "same-stock-resource-key-01",
            "move_type": "in", "qty": "3", "price": "10",
        }
        path_a = f"/api/projects/{self.project2_id}/materials/{material_a['id']}/moves"
        path_b = f"/api/projects/{self.project2_id}/materials/{material_b['id']}/moves"
        status, receipt = self.owner2.json("POST", path_a, stock_key)
        self.assertEqual(status, 201, receipt)
        status, conflict = self.owner2.json("POST", path_b, stock_key)
        self.assertEqual(status, 409, conflict)
        status, moves_b = self.owner2.json("GET", path_b)
        self.assertEqual(status, 200, moves_b)
        self.assertEqual(moves_b["moves"], [])
        self.assertEqual(moves_b["material"]["balance_milli"], 0)


    def test_report_photos_are_validated_idempotent_and_tenant_scoped(self):
        report_id = self._new_accepted_report("Фотофиксация принятой работы")
        # Минимальное корректное PNG-изображение; проверяем не только расширение,
        # но и сигнатуру фактических байтов файла.
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGO8E6DBwMDAxMDAwMDAAAAQzgFYDf6O+gAAAABJRU5ErkJggg==")
        payload = {
            "request_id": "report-photo-batch-001",
            "photos": [{
                "filename": "work-progress.png",
                "content_b64": base64.b64encode(png).decode("ascii"),
            }],
        }
        status, uploaded = self.foreman2.json(
            "POST", f"/api/reports/{report_id}/photos", payload)
        self.assertEqual(status, 201, uploaded)
        self.assertFalse(uploaded["idempotent"])
        self.assertEqual(len(uploaded["photos"]), 1)
        photo_id = uploaded["photos"][0]["id"]

        # Повтор того же запроса возвращает прежний файл, не создавая дубль.
        status, repeated = self.foreman2.json(
            "POST", f"/api/reports/{report_id}/photos", payload)
        self.assertEqual(status, 200, repeated)
        self.assertTrue(repeated["idempotent"])
        self.assertEqual([x["id"] for x in repeated["photos"]], [photo_id])

        changed = {
            **payload,
            "photos": [{
                "filename": "different.png",
                "content_b64": base64.b64encode(png).decode("ascii"),
            }],
        }
        status, conflict = self.foreman2.json(
            "POST", f"/api/reports/{report_id}/photos", changed)
        self.assertEqual(status, 409, conflict)

        # Чужая компания не может прикрепить фото к отчёту или скачать его.
        status, denied = self.foreman1.json(
            "POST", f"/api/reports/{report_id}/photos", payload)
        self.assertEqual(status, 404, denied)
        status, _ = self.owner1.request("GET", f"/api/files/{photo_id}")
        self.assertEqual(status, 404)

        status, content = self.foreman2.request("GET", f"/api/files/{photo_id}")
        self.assertEqual(status, 200)
        self.assertEqual(content, png)

        status, project = self.owner2.json(
            "GET", f"/api/projects/{self.project2_id}")
        self.assertEqual(status, 200, project)
        report = next(x for x in project["reports"] if x["id"] == report_id)
        self.assertEqual([x["id"] for x in report["photos"]], [photo_id])

        status, invalid = self.foreman2.json(
            "POST", f"/api/reports/{report_id}/photos", {
                "request_id": "report-photo-invalid-01",
                "photos": [{
                    "filename": "fake.png",
                    "content_b64": base64.b64encode(b"not an image").decode("ascii"),
                }],
            })
        self.assertEqual(status, 400, invalid)

    def test_procurement_price_trends_are_owner_only_and_company_scoped(self):
        def create_receipt(owner, foreman, project_id, label):
            status, profile = foreman.json("GET", "/api/me")
            self.assertEqual(status, 200, profile)
            status, shift = owner.json("POST", f"/api/projects/{project_id}/shifts", {
                "user_id": profile["user"]["id"], "work_date": "2027-03-19",
                "start_time": "08:00", "end_time": "17:00",
                "note": "Назначение для теста закупки",
            })
            self.assertEqual(status, 201, shift)
            status, material = owner.json("POST", f"/api/projects/{project_id}/materials", {
                "name": label, "unit": "шт",
            })
            self.assertEqual(status, 201, material)
            status, created = foreman.json("POST", f"/api/projects/{project_id}/purchase-requests", {
                "request_id": "trend-" + str(time.time_ns()),
                "need_by": "2027-03-20", "comment": "tenant price trend test",
                "items": [{"material_id": material["id"], "qty": "2"}],
            })
            self.assertEqual(status, 201, created)
            request_id = created["request"]["id"]
            line_id = created["request"]["lines"][0]["id"]
            status, approved = owner.json("POST", f"/api/purchase-requests/{request_id}/decision", {
                "action": "approve", "comment": "approved",
            })
            self.assertEqual(status, 200, approved)
            status, ordered = owner.json("PATCH", f"/api/purchase-requests/{request_id}/order", {
                "supplier": "Тестовый поставщик " + label,
                "order_number": "TR-" + str(time.time_ns()),
                "expected_delivery": "2027-03-21",
            })
            self.assertEqual(status, 200, ordered)
            status, received = owner.json("POST", f"/api/purchase-requests/{request_id}/receive", {
                "line_id": line_id, "qty": "2", "price": "150",
                "request_id": "trend-receipt-" + str(time.time_ns()),
            })
            self.assertEqual(status, 201, received)
            return material["id"]

        first_material_id = create_receipt(
            self.owner1, self.foreman1, 1, "Тренд первой компании")
        second_material_id = create_receipt(
            self.owner2, self.foreman2, self.project2_id, "Тренд второй компании")

        status, owner_one = self.owner1.json("GET", "/api/procurement/price-trends")
        self.assertEqual(status, 200, owner_one)
        self.assertEqual({row["material_id"] for row in owner_one["series"]}, {first_material_id})
        self.assertNotIn(second_material_id, {row["material_id"] for row in owner_one["series"]})

        status, owner_two = self.owner2.json("GET", "/api/procurement/price-trends")
        self.assertEqual(status, 200, owner_two)
        self.assertEqual({row["material_id"] for row in owner_two["series"]}, {second_material_id})
        self.assertNotIn(first_material_id, {row["material_id"] for row in owner_two["series"]})

        status, denied = self.foreman1.json("GET", "/api/procurement/price-trends")
        self.assertEqual(status, 403, denied)
        status, denied = self.foreman2.json("GET", "/api/procurement/price-trends")
        self.assertEqual(status, 403, denied)

    def test_project_team_assignment_is_owner_only_and_idempotent(self):
        status, created = self.owner2.json("POST", "/api/users", {
            "username": "tenant2_project_member", "name": "Прораб для назначения",
            "role": "foreman", "password": "memberpass",
        })
        self.assertEqual(status, 201, created)
        foreman_id = created["id"]

        path = f"/api/projects/{self.project2_id}/members"
        status, before = self.owner2.json("GET", path)
        self.assertEqual(status, 200, before)
        self.assertIn(foreman_id, {x["id"] for x in before["available_foremen"]})

        status, assigned = self.owner2.json("POST", path, {"user_id": foreman_id})
        self.assertEqual(status, 201, assigned)
        self.assertFalse(assigned["already_assigned"])

        status, after = self.owner2.json("GET", path)
        self.assertEqual(status, 200, after)
        self.assertIn(foreman_id, {x["user_id"] for x in after["members"]})
        self.assertNotIn(foreman_id, {x["id"] for x in after["available_foremen"]})

        status, repeated = self.owner2.json("POST", path, {"user_id": foreman_id})
        self.assertEqual(status, 200, repeated)
        self.assertTrue(repeated["already_assigned"])

        guest = ApiClient(self.base)
        status, denied = guest.json("GET", path)
        self.assertEqual(status, 401, denied)

        status, denied = self.foreman2.json("GET", path)
        self.assertEqual(status, 403, denied)
        status, foreign = self.owner1.json("GET", path)
        self.assertEqual(status, 404, foreign)

        status, invalid = self.owner2.json("POST", path, {"user_id": self.foreman1.json("GET", "/api/me")[1]["user"]["id"]})
        self.assertEqual(status, 400, invalid)

    def test_second_tenant_resources_remain_accessible_to_their_owner(self):
        status, project = self.owner2.json("GET", f"/api/projects/{self.project2_id}")
        self.assertEqual(status, 200)
        self.assertEqual(project["project"]["company_id"], 2)

        status, payload = self.owner2.request("GET", f"/api/files/{self.file2_id}")
        self.assertEqual(status, 200)
        self.assertIn(b"tenant two private document", payload)


    def test_change_order_endpoints_are_tenant_scoped(self):
        status, created = self.foreman2.json("POST",
            f"/api/projects/{self.project2_id}/change-orders", {
                "request_id": "tenant-change-order-001",
                "description": "Работа второй компании",
                "unit": "м2", "qty": "3", "comment": "Только для tenant 2",
            })
        self.assertEqual(status, 201, created)
        change_order_id = created["id"]
        self.assertEqual(self.owner2.json("GET",
            f"/api/projects/{self.project2_id}/change-orders")[0], 200)
        self.assertEqual(self.owner1.json("GET",
            f"/api/projects/{self.project2_id}/change-orders")[0], 404)
        status, result = self.owner1.json("POST",
            f"/api/change-orders/{change_order_id}/decision", {
                "action": "reject", "comment": "Чужой объект",
            })
        self.assertEqual(status, 404, result)
        rows = self.owner2.json("GET",
            f"/api/projects/{self.project2_id}/change-orders")[1]["change_orders"]
        self.assertEqual(next(row for row in rows if row["id"] == change_order_id)["status"], "pending")


if __name__ == "__main__":
    unittest.main(verbosity=2)
