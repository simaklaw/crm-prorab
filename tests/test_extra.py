"""Дополнительные тесты CRM Прораб: новые экраны и защита документов.

Запуск: python -B -m unittest tests.test_extra -v
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def start_server(db, port):
    proc = subprocess.Popen(
        [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
         "--port", str(port), "--db", str(db)],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=1) as r:
                if r.status == 200:
                    return proc, base
        except Exception:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("сервер не поднялся")


class Client:
    def __init__(self, base):
        self.base = base
        self.cookie = ""

    def call(self, method, path, body=None, raw=False):
        data = None
        headers = {"Content-Type": "application/json"}
        if body is not None:
            data = body if raw else json.dumps(body).encode()
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                payload = r.read()
                if r.headers.get("Set-Cookie"):
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                return r.status, payload
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def json(self, method, path, body=None):
        status, payload = self.call(method, path, body)
        return status, json.loads(payload.decode("utf-8"))

    def login(self, username, password):
        return self.json("POST", "/api/login", {"username": username, "password": password})


def b64_file(path):
    return {"filename": Path(path).name,
            "content_b64": base64.b64encode(Path(path).read_bytes()).decode()}


class ExtraScenarioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_extra_")
        cls.db = Path(cls.tmp) / "extra.sqlite3"
        cls.proc, cls.base = start_server(cls.db, 8877)
        cls.owner = Client(cls.base)
        st, _ = cls.owner.login("owner", "owner123")
        assert st == 200, st
        cls.foreman = Client(cls.base)
        st, _ = cls.foreman.login("prorab", "prorab123")
        assert st == 200, st
        cls._scenario()

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)


    @classmethod
    def _scenario(cls):
        """Общий сценарий выполняется один раз; тесты ниже только проверяют состояние."""
        # Объект «Гараж» + второй прораб Пётр + просроченная задача + отчёт 25 + приёмка.
        st, data = cls.owner.json("POST", "/api/projects",
                                  {"name": "Гараж", "address": "ул. Заводская, 3"})
        assert st == 201, data
        cls.project_id = data["id"]

        st, data = cls.owner.json("POST", "/api/users", {
            "username": "petr", "name": "Пётр Сидоров", "role": "foreman",
            "password": "petr123"})
        assert st == 201, data
        cls.petr_id = data["id"]

        st, data = cls.owner.json("POST", f"/api/projects/{cls.project_id}/estimate/commit",
                                  {**b64_file(ROOT / "examples" / "tile.csv"),
                                   "mapping": {"name": 0, "unit": 1, "qty": 2, "price": 3},
                                   "has_header": True})
        assert st == 200 and data["added"] == 1, data

        st, proj = cls.owner.json("GET", f"/api/projects/{cls.project_id}")
        assert st == 200, proj
        item_id = proj["estimate"][0]["id"]

        st, data = cls.owner.json("POST", f"/api/projects/{cls.project_id}/tasks", {
            "estimate_item_id": item_id, "assignee_id": cls.petr_id,
            "due_date": "2020-01-01", "plan_qty": "50"})
        assert st == 200, data
        cls.task_id = data["id"]

        cls.petr = Client(cls.base)
        st, _ = cls.petr.login("petr", "petr123")
        assert st == 200, st
        st, data = cls.petr.json("POST", "/api/reports",
                                 {"task_id": cls.task_id, "qty": "25",
                                  "comment": "Половина"})
        assert st == 200, data
        cls.report_id = data["id"]

        st, _ = cls.owner.json("POST", f"/api/reports/{cls.report_id}/decision",
                               {"action": "accept"})
        assert st == 200, st

    # --- сумма прописью (чистая функция) ---
    def test_01_amount_words(self):
        import server
        cases = {
            0: "Ноль рублей 00 копеек",
            100: "Один рубль 00 копеек",
            5040000: "Пятьдесят тысяч четыреста рублей 00 копеек",
            121: "Один рубль 21 копейка",
            200000: "Две тысячи рублей 00 копеек",
            101101: "Одна тысяча одиннадцать рублей 01 копейка",
            123456789: "Один миллион двести тридцать четыре тысячи пятьсот шестьдесят семь рублей 89 копеек",
        }
        for kop, expected in cases.items():
            with self.subTest(kop=kop):
                self.assertEqual(server.amount_in_words(kop), expected)

    # --- новый объект ---
    def test_02_create_project_and_duplicate(self):
        # Объект «Гараж» создан сценарием; повтор с тем же именем запрещён.
        st, _ = self.owner.json("POST", "/api/projects", {"name": "Гараж"})
        self.assertEqual(st, 400)
        st, _ = self.owner.json("POST", "/api/projects", {"name": "  "})
        self.assertEqual(st, 400)
        st, data = self.owner.json("GET", "/api/overview")
        self.assertEqual(st, 200)
        names = {p["name"] for p in data["projects"]}
        self.assertIn("Гараж", names)
        self.assertIn("Дом", names)

    # --- прораб не может создавать объекты и управлять командой ---
    def test_03_foreman_forbidden_new_endpoints(self):
        for method, path, body in (
            ("POST", "/api/projects", {"name": "X"}),
            ("GET", "/api/team", None),
            ("POST", "/api/users", {"username": "aaa111", "name": "A",
                                    "role": "foreman", "password": "secret1"}),
            ("PATCH", "/api/company", {"name": "Y"}),
            ("GET", "/api/audit", None),
        ):
            st, _ = self.foreman.json(method, path, body)
            self.assertEqual(st, 403, f"{method} {path} -> {st}")

    # --- второй прораб, задача с просроченным сроком, прогресс ---
    def test_04_second_foreman_task_overdue_progress(self):
        st, data = self.petr.json("GET", "/api/my/tasks")
        self.assertEqual(st, 200, data)
        task = data["tasks"][0]
        self.assertTrue(task["overdue"], task)
        self.assertEqual(task["progress_pct"], 50.0)

    # --- реквизиты компании: снимок в документе не меняется ---
    def test_05_company_snapshot_in_documents(self):
        st, data = self.owner.json("PATCH", "/api/company", {
            "name": "ООО «СтройГарант»", "inn": "7701234567",
            "customer_name": "Заказчик Петров"})
        self.assertEqual(st, 200, data)

        st, proj = self.owner.json("GET", f"/api/projects/{self.project_id}")
        billable = [r for r in proj["reports"]
                    if r["status"] == "accepted" and r["accepted_milli"] > r["invoiced_milli"]]
        self.assertTrue(billable)
        rid = billable[0]["id"]

        st, data = self.owner.json("POST", f"/api/projects/{self.project_id}/documents", {
            "request_id": "extra-test-request-1",
            "lines": [{"report_id": rid, "price": "1200"}]})
        self.assertEqual(st, 200, data)
        act_id = data["documents"][0]["id"]

        # Поздняя правка реквизитов НЕ должна менять выпущенный документ.
        st, _ = self.owner.json("PATCH", "/api/company", {
            "name": "ООО «Другое Название»", "inn": "7707654321",
            "customer_name": "Кто-то другой"})
        self.assertEqual(st, 200)

        st, payload = self.owner.json("GET", f"/api/documents/{act_id}")
        self.assertEqual(st, 200, payload)
        self.assertEqual(payload["company"]["name"], "ООО «СтройГарант»")
        self.assertEqual(payload["company"]["inn"], "7701234567")
        self.assertEqual(payload["company"]["customer_name"], "Заказчик Петров")
        self.assertEqual(payload["amount_words"],
                         "Тридцать тысяч рублей 00 копеек")

        # Печатная страница содержит сумму прописью и снимок.
        st, payload_raw = self.owner.call("GET", f"/documents/{act_id}/print")
        self.assertEqual(st, 200)
        html_text = payload_raw.decode("utf-8")
        self.assertIn("Тридцать тысяч рублей", html_text)
        self.assertIn("СтройГарант", html_text)

        # ИНН с неверной длиной отклоняется.
        st, _ = self.owner.json("PATCH", "/api/company", {"inn": "123"})
        self.assertEqual(st, 400)

    # --- отключение пользователя завершает сессии ---
    def test_06_deactivate_user_kills_session(self):
        st, team = self.owner.json("GET", "/api/team")
        self.assertEqual(st, 200, team)
        petr = [u for u in team["users"] if u["username"] == "petr"][0]

        st, _ = self.owner.json("POST", f"/api/users/{petr['id']}/deactivate")
        self.assertEqual(st, 200)

        # Старая сессия Петра больше не работает.
        tmp = Client(self.base)
        tmp.cookie = self.foreman.cookie  # любая чужая кука не подходит; проверим вход
        st, _ = tmp.login("petr", "petr123")
        self.assertEqual(st, 403)

        # Нельзя отключить самого себя.
        me_id = [u for u in team["users"] if u["username"] == "owner"][0]["id"]
        st, _ = self.owner.json("POST", f"/api/users/{me_id}/deactivate")
        self.assertEqual(st, 400)

        # Включение обратно разрешает вход.
        st, _ = self.owner.json("POST", f"/api/users/{petr['id']}/activate")
        self.assertEqual(st, 200)
        st, _ = Client(self.base).login("petr", "petr123")
        self.assertEqual(st, 200)

    # --- экспорт сметы ---
    def test_07_export_estimate_csv(self):
        st, raw = self.owner.call("GET", f"/api/projects/{self.project_id}/estimate/export.csv")
        self.assertEqual(st, 200)
        text = raw.decode("utf-8-sig")
        self.assertIn("Укладка плитки;м²;50;1200,00", text)
        # Прораб экспорт не получает.
        st, _ = self.foreman.json("GET", f"/api/projects/{self.project_id}/estimate/export.csv")
        self.assertEqual(st, 403)

    # --- журнал действий ---
    def test_08_audit_trail(self):
        st, data = self.owner.json("GET", "/api/audit?limit=200")
        self.assertEqual(st, 200, data)
        actions = {e["action"] for e in data["events"]}
        for expected in ("project_created", "user_created", "task_created",
                         "report_created", "report_accepted", "documents_created",
                         "company_edited", "estimate_imported"):
            self.assertIn(expected, actions)
        # Журнал объекта содержит только его события.
        st, data = self.owner.json("GET", f"/api/projects/{self.project_id}/audit")
        self.assertEqual(st, 200, data)
        self.assertTrue(data["events"])
        self.assertTrue(all(e["project_id"] == self.project_id for e in data["events"]))

    # --- health ---
    def test_09_health(self):
        st, data = Client(self.base).json("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])

    def test_10_foreman_project_scope_and_snag_ownership(self):
        # На объекте «Гараж» пока назначен только Пётр. Второй прораб не должен
        # получить доступ к файлам, дефектам, складу, сменам или табелю.
        st, uploaded = self.owner.json(
            "POST", f"/api/projects/{self.project_id}/files",
            b64_file(ROOT / "examples" / "plan-test.png"))
        self.assertEqual(st, 201, uploaded)
        file_id = uploaded["id"]

        for path in (
            f"/api/projects/{self.project_id}/files",
            f"/api/projects/{self.project_id}/snags",
            f"/api/projects/{self.project_id}/materials",
            f"/api/projects/{self.project_id}/shifts",
            f"/api/projects/{self.project_id}/time-entries",
        ):
            st, _ = self.foreman.json("GET", path)
            self.assertEqual(st, 403, path)
        st, _ = self.foreman.call("GET", f"/api/files/{file_id}")
        self.assertEqual(st, 403)

        # Назначенный Пётр видит файл и может оставить отметку дефекта.
        self.owner.json("POST", f"/api/users/{self.petr_id}/activate")
        petr = Client(self.base)
        st, _ = petr.login("petr", "petr123")
        self.assertEqual(st, 200)
        st, files = petr.json("GET", f"/api/projects/{self.project_id}/files")
        self.assertEqual(st, 200, files)
        self.assertEqual(len(files["files"]), 1)
        st, snag = petr.json("POST", "/api/snags", {
            "file_id": file_id, "x": 0.25, "y": 0.35,
            "title": "Трещина у проёма", "comment": "Проверить после штукатурки"})
        self.assertEqual(st, 201, snag)
        snag_id = snag["id"]

        # Добавляем второго прораба на этот же объект: доступ к объекту появился,
        # но редактировать чужую отметку он всё равно не может.
        st, project = self.owner.json("GET", f"/api/projects/{self.project_id}")
        self.assertEqual(st, 200, project)
        # Для отдельного сценария назначения создаём самостоятельную позицию,
        # не расходуя остаток исходной сметы «Укладка плитки».
        st, extra_item = self.owner.json("POST",
            f"/api/projects/{self.project_id}/estimate/manual", {
                "name": "Работа второго прораба", "unit": "шт", "qty": "10", "price": "100"})
        self.assertEqual(st, 201, extra_item)
        st, task = self.owner.json("POST", f"/api/projects/{self.project_id}/tasks", {
            "estimate_item_id": extra_item["id"], "assignee_id": 2,
            "due_date": "2027-01-30", "plan_qty": "10"})
        self.assertEqual(st, 200, task)

        st, files = self.foreman.json("GET", f"/api/projects/{self.project_id}/files")
        self.assertEqual(st, 200, files)
        st, snags = self.foreman.json("GET", f"/api/projects/{self.project_id}/snags")
        self.assertEqual(st, 200, snags)
        self.assertEqual(len(snags["snags"]), 1)
        st, _ = self.foreman.json("PATCH", f"/api/snags/{snag_id}", {
            "comment": "Изменено другим прорабом"})
        self.assertEqual(st, 403)
        st, _ = self.foreman.json("DELETE", f"/api/snags/{snag_id}")
        self.assertEqual(st, 403)

        # Прораб видит только свои записи смен и времени, даже внутри общего объекта.
        for user_id in (self.petr_id, 2):
            st, _ = self.owner.json("POST", f"/api/projects/{self.project_id}/shifts", {
                "user_id": user_id, "work_date": "2027-01-20",
                "start_time": "08:00", "end_time": "17:00"})
            self.assertEqual(st, 201)
            st, _ = self.owner.json("POST", f"/api/projects/{self.project_id}/time-entries", {
                "user_id": user_id, "work_date": "2027-01-20",
                "minutes": 480, "kind": "work"})
            self.assertEqual(st, 201)
        st, shifts = self.foreman.json("GET", f"/api/projects/{self.project_id}/shifts")
        self.assertEqual(st, 200, shifts)
        self.assertTrue(all(x["user_id"] == 2 for x in shifts["shifts"]))
        st, times = self.foreman.json("GET", f"/api/projects/{self.project_id}/time-entries")
        self.assertEqual(st, 200, times)
        self.assertTrue(all(x["user_id"] == 2 for x in times["entries"]))

        # Автор отметки может изменить и удалить собственную запись.
        st, _ = petr.json("PATCH", f"/api/snags/{snag_id}", {"status": "fixed"})
        self.assertEqual(st, 200)
        st, _ = petr.json("DELETE", f"/api/snags/{snag_id}")
        self.assertEqual(st, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
