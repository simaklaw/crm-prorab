"""Тесты модулей v3: справочник расценок, ручные позиции, сроки/зависимости
задач, файлы объекта и отметки дефектов (snag).

Запуск: python -B -m unittest tests.test_modules -v
"""
import base64
import json
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from urllib.parse import quote
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 1x1 прозрачный PNG (минимальный план/фото)
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")

OBJ_CUBE = """# тестовый куб
v -1 -1 -1
v 1 -1 -1
v 1 1 -1
v -1 1 -1
v -1 -1 1
v 1 -1 1
v 1 1 1
v -1 1 1
f 1 2 3
f 1 3 4
f 5 6 7
f 5 7 8
"""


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

    def json(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.headers.get("Set-Cookie"):
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def raw(self, method, path):
        headers = {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def login(self, u, p):
        return self.json("POST", "/api/login", {"username": u, "password": p})


class ModulesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_mod_")
        cls.db = Path(cls.tmp) / "mod.sqlite3"
        cls.proc, cls.base = start_server(cls.db, 8895)
        cls.owner = Client(cls.base)
        st, _ = cls.owner.login("owner", "owner123")
        assert st == 200, st
        cls.foreman = Client(cls.base)
        st, _ = cls.foreman.login("prorab", "prorab123")
        assert st == 200, st

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    # --- справочник расценок ---
    def test_01_price_book_crud_and_search(self):
        st, data = self.owner.json("POST", "/api/price-book", {
            "name": "Кладка перегородок", "unit": "м²", "qty": "10",
            "price": "1500,50", "section": "Отделочные", "note": "газоблок",
            "norm_code": "08-02-001-01", "norm_source": "ФСНБ-2022, ФГИС ЦС"})
        self.assertEqual(st, 201, data)
        bid = data["id"]

        # Дубль (то же наименование+единица) запрещён.
        st, _ = self.owner.json("POST", "/api/price-book", {
            "name": "Кладка перегородок", "unit": "м²", "price": "100"})
        self.assertEqual(st, 400)

        # Код нормы без источника не принимается: код должен быть проверяемым.
        st, error = self.owner.json("POST", "/api/price-book", {
            "name": "Позиция без источника нормы", "unit": "шт", "price": "100",
            "norm_code": "01-01-001-01"})
        self.assertEqual(st, 400, error)
        self.assertIn("источник", str(error))

        # Пустая цена — ошибка, не ноль.
        st, _ = self.owner.json("POST", "/api/price-book", {
            "name": "Пустая цена", "unit": "шт", "price": ""})
        self.assertEqual(st, 400)

        st, data = self.owner.json("GET", "/api/price-book?q=" + quote("перегородок"))
        self.assertEqual(st, 200)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["price_kop"], 150050)
        self.assertEqual(data["items"][0]["amount_kop"], 1500500)
        self.assertEqual(data["items"][0]["norm_code"], "08-02-001-01")
        self.assertEqual(data["items"][0]["norm_source"], "ФСНБ-2022, ФГИС ЦС")
        self.assertIn("Отделочные", data["sections"])

        # Поиск находит позицию и по коду нормы.
        st, data = self.owner.json("GET", "/api/price-book?q=" + quote("08-02-001-01"))
        self.assertEqual(st, 200)
        self.assertEqual([item["id"] for item in data["items"]], [bid])
        type(self).book_id = bid

        # Прораб справочник не видит и не ведёт.
        st, _ = self.foreman.json("GET", "/api/price-book")
        self.assertEqual(st, 403)
        st, _ = self.foreman.json("POST", "/api/price-book", {
            "name": "X", "unit": "шт", "price": "10"})
        self.assertEqual(st, 403)

    def test_02_from_price_book_and_manual_items(self):
        # Ручная позиция прямо в смету «Дома».
        st, data = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Кладка перегородок", "unit": "м²", "qty": "10", "price": "1500",
            "norm_code": "08-02-001-01", "norm_source": "ФСНБ-2022, ФГИС ЦС"})
        self.assertEqual(st, 201, data)
        manual_id = data["id"]

        # Ту же позицию — в справочник (уже есть с ценой 1500,50 → дубль запрещён),
        # поэтому сначала удалим созданную в test_01, затем сохраним из сметы.
        st, _ = self.owner.json("DELETE", f"/api/price-book/{self.book_id}")
        self.assertEqual(st, 200)
        st, data = self.owner.json("POST", f"/api/estimate-items/{manual_id}/to-price-book",
                                   {"section": "Отделочные"})
        self.assertEqual(st, 201, data)
        type(self).book_id = data["id"]

        # Код нормы и источник из сметы переехали в справочник.
        st, data = self.owner.json("GET", "/api/price-book?q=" + quote("08-02-001-01"))
        self.assertEqual(st, 200)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["norm_source"], "ФСНБ-2022, ФГИС ЦС")

        # Второй объект: позиция из справочника одной кнопкой.
        st, data = self.owner.json("POST", "/api/projects",
                                   {"name": "Баня", "address": "участок 7"})
        self.assertEqual(st, 201, data)
        pid = data["id"]
        st, data = self.owner.json("POST", f"/api/projects/{pid}/estimate/from-price-book",
                                   {"ids": [self.book_id]})
        self.assertEqual(st, 200, data)
        self.assertEqual(data["added"], 1)

        st, proj = self.owner.json("GET", f"/api/projects/{pid}")
        self.assertEqual(len(proj["estimate"]), 1)
        self.assertEqual(proj["estimate"][0]["price_kop"], 150000)
        self.assertEqual(proj["estimate"][0]["norm_code"], "08-02-001-01")
        self.assertEqual(proj["estimate"][0]["norm_source"], "ФСНБ-2022, ФГИС ЦС")
        self.assertEqual(proj["estimate_total_kop"], 1500000)

        # Пустая цена ручной позиции — ошибка.
        st, _ = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Без цены", "unit": "шт", "qty": "1", "price": ""})
        self.assertEqual(st, 400)

    # --- сроки и зависимости задач (Гант) ---
    def test_03_task_dates_and_dependencies(self):
        st, proj = self.owner.json("GET", "/api/projects/1")
        # В «Доме» после test_02 одна ручная позиция.
        item_id = proj["estimate"][0]["id"]
        st, data = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item_id, "assignee_id": 2,
            "start_date": "2027-02-01", "due_date": "2027-02-10", "plan_qty": "5"})
        self.assertEqual(st, 200, data)
        t1 = data["id"]

        st, data = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item_id, "assignee_id": 2,
            "start_date": "2027-02-11", "due_date": "2027-02-20", "plan_qty": "5",
            "depends_on_id": t1})
        self.assertEqual(st, 200, data)
        t2 = data["id"]

        # Цикл запрещён: t1 после t2 при t2 после t1.
        st, _ = self.owner.json("PATCH", f"/api/tasks/{t1}", {"depends_on_id": t2})
        self.assertEqual(st, 400)
        # Сама на себя — запрещено.
        st, _ = self.owner.json("PATCH", f"/api/tasks/{t1}", {"depends_on_id": t1})
        self.assertEqual(st, 400)
        # Начало позже срока — запрещено.
        st, _ = self.owner.json("PATCH", f"/api/tasks/{t1}",
                                {"start_date": "2027-03-01", "due_date": "2027-02-01"})
        self.assertEqual(st, 400)
        # Несуществующая дата — запрещено.
        st, _ = self.owner.json("PATCH", f"/api/tasks/{t1}", {"due_date": "2027-02-30"})
        self.assertEqual(st, 400)

        # Корректная правка сроков проходит и видна в карточке объекта.
        st, data = self.owner.json("PATCH", f"/api/tasks/{t1}",
                                   {"start_date": "2027-02-02", "due_date": "2027-02-12"})
        self.assertEqual(st, 200, data)
        st, proj = self.owner.json("GET", "/api/projects/1")
        task1 = [t for t in proj["tasks"] if t["id"] == t1][0]
        self.assertEqual(task1["start_date"], "2027-02-02")
        task2 = [t for t in proj["tasks"] if t["id"] == t2][0]
        self.assertEqual(task2["depends_on_id"], t1)

        # Прораб сроки не правит.
        st, _ = self.foreman.json("PATCH", f"/api/tasks/{t1}", {"due_date": "2027-02-15"})
        self.assertEqual(st, 403)

    # --- файлы объекта и дефекты ---
    def test_04_files_and_snags(self):
        st, data = self.owner.json("POST", "/api/projects/1/files", {
            "filename": "plan1.png", "mime": "image/png",
            "content_b64": base64.b64encode(PNG_1X1).decode()})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["kind"], "photo")
        plan_id = data["id"]

        st, data = self.owner.json("POST", "/api/projects/1/files", {
            "filename": "house.obj", "mime": "model/obj",
            "content_b64": base64.b64encode(OBJ_CUBE.encode()).decode()})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["kind"], "model3d")
        model_id = data["id"]

        # Файл отдаётся только авторизованным своей компании.
        st, raw = self.owner.raw("GET", f"/api/files/{plan_id}")
        self.assertEqual(st, 200)
        self.assertEqual(raw[:8], PNG_1X1[:8])
        st, _ = Client(self.base).raw("GET", f"/api/files/{plan_id}")
        self.assertEqual(st, 401)

        # Прораб ставит отметку дефекта на плане.
        st, data = self.foreman.json("POST", "/api/snags", {
            "file_id": plan_id, "x": 0.5, "y": 0.25,
            "title": "Трещина в перегородке", "comment": "Второй этаж"})
        self.assertEqual(st, 201, data)
        snag_id = data["id"]

        # Координаты вне плана отклоняются.
        st, _ = self.foreman.json("POST", "/api/snags", {
            "file_id": plan_id, "x": 1.5, "y": 0.5, "title": "Вне плана"})
        self.assertEqual(st, 400)

        st, data = self.owner.json("GET", "/api/projects/1/snags")
        self.assertEqual(st, 200)
        self.assertEqual(len(data["snags"]), 1)
        self.assertEqual(data["snags"][0]["status"], "open")
        self.assertEqual(data["snags"][0]["author_name"], "Иван Петров")

        # Владелец закрывает дефект; файл с открытыми отметками удалять нельзя.
        st, _ = self.owner.json("PATCH", f"/api/snags/{snag_id}", {"status": "closed"})
        self.assertEqual(st, 200)
        st, _ = self.owner.json("DELETE", f"/api/files/{plan_id}")
        self.assertEqual(st, 409)

        st, _ = self.owner.json("DELETE", f"/api/snags/{snag_id}")
        self.assertEqual(st, 200)
        st, _ = self.owner.json("DELETE", f"/api/files/{plan_id}")
        self.assertEqual(st, 200)
        st, _ = self.owner.json("DELETE", f"/api/files/{model_id}")
        self.assertEqual(st, 200)

        # Прораб файлы не удаляет (только владелец).
        st, data = self.owner.json("POST", "/api/projects/1/files", {
            "filename": "doc.pdf", "mime": "application/pdf",
            "content_b64": base64.b64encode(b"%PDF-1.4 fake").decode()})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["kind"], "doc")
        st, _ = self.foreman.json("DELETE", f"/api/files/{data['id']}")
        self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
