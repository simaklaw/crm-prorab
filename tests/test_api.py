"""Автотесты API строительной CRM. Запуск: python -B -m unittest discover -s tests -v"""
import base64
import http.client
import json
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def b64(path):
    return base64.b64encode(Path(path).read_bytes()).decode()


class ServerTest(unittest.TestCase):
    """Базовый класс: поднимает сервер на случайном порту с временной базой."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_test_")
        cls.db = str(Path(cls.tmp) / "test.sqlite3")
        cls.start_server()

    @classmethod
    def start_server(cls):
        cls.srv = server.make_server("127.0.0.1", 0, cls.db)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def stop_server(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.stop_server()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None, cookie=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hdrs = dict(headers or {})
        if cookie:
            hdrs["Cookie"] = cookie
        payload = None
        if raw is not None:
            payload = raw
            hdrs.setdefault("Content-Type", "application/octet-stream")
        elif body is not None:
            payload = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=hdrs)
        res = conn.getresponse()
        data = res.read()
        set_cookie = res.getheader("Set-Cookie") or ""
        conn.close()
        ctype = res.getheader("Content-Type") or ""
        parsed = json.loads(data) if "json" in ctype else data.decode("utf-8", "replace")
        return res.status, parsed, set_cookie

    def login(self, username, password):
        status, data, cookie = self.req("POST", "/api/login",
                                        {"username": username, "password": password})
        self.assertEqual(status, 200, data)
        return cookie.split(";")[0]


class ScenarioTest(ServerTest):
    """Сценарий из ТЗ: ошибка цены → импорт → дубль → задача → отчёт → приёмка → документы → перезапуск."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.owner = cls().login("owner", "owner123")
        cls.foreman = cls().login("prorab", "prorab123")

    def test_01_seed_idempotent(self):
        conn = server.connect()
        try:
            server.seed(conn)
            server.seed(conn)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM companies").fetchone()["c"], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM projects").fetchone()["c"], 1)
        finally:
            conn.close()

    def test_02_login_wrong_password(self):
        status, data, _ = self.req("POST", "/api/login",
                                   {"username": "owner", "password": "nope"})
        self.assertEqual(status, 401)
        self.assertIn("Неверный логин", data["error"])

    def test_03_foreman_forbidden(self):
        f = self.foreman
        cases = [
            ("GET", "/api/overview", None),
            ("POST", "/api/projects/1/estimate/parse",
             {"filename": "tile.csv", "content_b64": b64(EXAMPLES / "tile.csv")}),
            ("POST", "/api/projects/1/estimate/commit",
             {"filename": "tile.csv", "content_b64": b64(EXAMPLES / "tile.csv"),
              "mapping": {"name": 0, "unit": 1, "qty": 2, "price": 3}, "has_header": True}),
            ("POST", "/api/projects/1/tasks", {}),
            ("POST", "/api/reports/1/decision", {"action": "accept"}),
            ("POST", "/api/projects/1/documents", {"request_id": "x" * 12, "lines": []}),
            ("PATCH", "/api/estimate-items/1", {"price": "1"}),
            ("GET", "/api/integrations/dadata/status", None),
            ("POST", "/api/integrations/dadata/party-suggest", {"query": "7701234567"}),
        ]
        for method, path, body in cases:
            status, data, _ = self.req(method, path, body, cookie=f)
            self.assertEqual(status, 403, f"{method} {path}: {data}")
        status, _, _ = self.req("GET", "/documents/1/print", cookie=f)
        self.assertIn(status, (403, 404))

    def test_04_missing_price_error_row2_zero_added(self):
        payload = {"filename": "missing-price.csv", "content_b64": b64(EXAMPLES / "missing-price.csv")}
        status, data, _ = self.req("POST", "/api/projects/1/estimate/parse", payload, cookie=self.owner)
        self.assertEqual(status, 200)
        mapping = data["suggested_mapping"]
        self.assertEqual(mapping, {"name": 0, "unit": 1, "qty": 2, "price": 3})
        payload.update(mapping=mapping, has_header=data["has_header"])
        status, pv, _ = self.req("POST", "/api/projects/1/estimate/preview", payload, cookie=self.owner)
        self.assertEqual(status, 200)
        self.assertEqual(pv["valid_count"], 0)
        self.assertEqual(pv["invalid_count"], 1)
        self.assertEqual(pv["rows"][0]["row_num"], 2)
        self.assertTrue(any("Цена не указана" in e for e in pv["rows"][0]["errors"]))
        status, res, _ = self.req("POST", "/api/projects/1/estimate/commit", payload, cookie=self.owner)
        self.assertEqual(status, 422)
        self.assertEqual(res["added"], 0)
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        self.assertEqual(len(detail["estimate"]), 0)

    def test_05_import_tile_csv_60000(self):
        payload = {"filename": "tile.csv", "content_b64": b64(EXAMPLES / "tile.csv"),
                   "mapping": {"name": 0, "unit": 1, "qty": 2, "price": 3}, "has_header": True}
        status, pv, _ = self.req("POST", "/api/projects/1/estimate/preview", payload, cookie=self.owner)
        self.assertEqual(status, 200)
        self.assertEqual(pv["valid_count"], 1)
        self.assertEqual(pv["total_kop"], 6_000_000)  # 60 000 ₽
        status, res, _ = self.req("POST", "/api/projects/1/estimate/commit", payload, cookie=self.owner)
        self.assertEqual(status, 200)
        self.assertEqual(res["added"], 1)
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        self.assertEqual(len(detail["estimate"]), 1)
        item = detail["estimate"][0]
        self.assertEqual((item["name"], item["unit"], item["qty_milli"], item["price_kop"]),
                         ("Укладка плитки", "м²", 50_000, 120_000))
        self.assertEqual(detail["estimate_total_kop"], 6_000_000)
        ScenarioTest.item_id = item["id"]

    def test_06_duplicate_import_keeps_one_row(self):
        payload = {"filename": "tile.csv", "content_b64": b64(EXAMPLES / "tile.csv"),
                   "mapping": {"name": 0, "unit": 1, "qty": 2, "price": 3}, "has_header": True}
        status, res, _ = self.req("POST", "/api/projects/1/estimate/commit", payload, cookie=self.owner)
        self.assertEqual(status, 200)
        self.assertTrue(res["duplicate"])
        self.assertEqual(res["added"], 0)
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        self.assertEqual(len(detail["estimate"]), 1)

    def test_07_task_plan_50(self):
        status, res, _ = self.req("POST", "/api/projects/1/tasks", {
            "estimate_item_id": self.item_id, "assignee_id": 2,
            "due_date": "2027-01-15", "plan_qty": "50"}, cookie=self.owner)
        self.assertEqual(status, 200, res)
        ScenarioTest.task_id = res["id"]
        self.assertEqual(res["unit"], "м²")
        status, data, _ = self.req("GET", "/api/my/tasks", cookie=self.foreman)
        self.assertEqual(status, 200)
        t = data["tasks"][0]
        self.assertEqual(t["plan_milli"], 50_000)
        self.assertEqual(t["unit"], "м²")
        self.assertEqual(t["estimate_item_id"], self.item_id)

    def test_08_foreman_reports_45(self):
        payload = {"request_id": "report-idem-0001", "task_id": self.task_id,
                   "qty": "45", "comment": "Второй этаж"}
        status, res, _ = self.req("POST", "/api/reports", payload, cookie=self.foreman)
        self.assertEqual(status, 200, res)
        self.assertFalse(res["idempotent"])
        ScenarioTest.report_id = res["id"]

        # Потерянный ответ / повторная отправка из офлайн-очереди не создаёт вторую запись.
        status, duplicate, _ = self.req("POST", "/api/reports", payload, cookie=self.foreman)
        self.assertEqual(status, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["id"], self.report_id)

        # Один request_id нельзя повторно использовать для иного содержимого.
        changed = {**payload, "qty": "46"}
        status, conflict, _ = self.req("POST", "/api/reports", changed, cookie=self.foreman)
        self.assertEqual(status, 409)
        self.assertIn("уже использован", conflict["error"])

        _, data, _ = self.req("GET", "/api/my/reports", cookie=self.foreman)
        matching = [r for r in data["reports"] if r["id"] == self.report_id]
        self.assertEqual(len(matching), 1)
        r = matching[0]
        self.assertEqual(r["qty_milli"], 45_000)
        self.assertEqual(r["comment"], "Второй этаж")
        self.assertEqual(r["status"], "submitted")

    def test_09_accept_more_than_submitted_forbidden(self):
        status, res, _ = self.req("POST", f"/api/reports/{self.report_id}/decision",
                                  {"action": "accept", "accepted_qty": "46"}, cookie=self.owner)
        self.assertEqual(status, 400)
        self.assertIn("больше сданного", res["error"])

    def test_10_partial_accept_42_remaining_8(self):
        status, res, _ = self.req("POST", f"/api/reports/{self.report_id}/decision",
                                  {"action": "accept", "accepted_qty": "42"}, cookie=self.owner)
        self.assertEqual(status, 200, res)
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        r = next(x for x in detail["reports"] if x["id"] == self.report_id)
        self.assertEqual(r["qty_milli"], 45_000)       # исходные 45 сохранены
        self.assertEqual(r["accepted_milli"], 42_000)  # принятые 42 отдельно
        t = detail["tasks"][0]
        self.assertEqual(t["remaining_milli"], 8_000)  # до плана осталось 8

        # Суммарная приёмка по задаче не может превысить её план,
        # даже если следующий отдельный отчёт не превышает собственный сданный объём.
        status, extra, _ = self.req("POST", "/api/reports", {
            "request_id": "report-over-plan-01", "task_id": self.task_id,
            "qty": "9", "comment": "Дополнительный объём"}, cookie=self.foreman)
        self.assertEqual(status, 200, extra)
        status, over, _ = self.req("POST", f"/api/reports/{extra['id']}/decision",
                                   {"action": "accept"}, cookie=self.owner)
        self.assertEqual(status, 400)
        self.assertIn("сверх плана задачи", over["error"])
        self.assertIn("доступно для приёмки 8", over["error"])
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        self.assertEqual(detail["tasks"][0]["remaining_milli"], 8_000)

        # повторное решение запрещено
        status, _, _ = self.req("POST", f"/api/reports/{self.report_id}/decision",
                                {"action": "accept"}, cookie=self.owner)
        self.assertEqual(status, 409)

    def test_11_documents_42_and_50400_idempotent(self):
        rid = str(uuid.uuid4())
        ScenarioTest.request_id = rid
        body = {"request_id": rid, "lines": [{"report_id": self.report_id, "price": "1200"}]}
        status, res, _ = self.req("POST", "/api/projects/1/documents", body, cookie=self.owner)
        self.assertEqual(status, 200, res)
        self.assertFalse(res["idempotent"])
        docs = res["documents"]
        self.assertEqual({d["kind"] for d in docs}, {"act", "invoice"})
        for d in docs:
            self.assertEqual(d["total_kop"], 5_040_000)  # 50 400 ₽
        ScenarioTest.doc_ids = [d["id"] for d in docs]
        for did in self.doc_ids:
            _, full, _ = self.req("GET", f"/api/documents/{did}", cookie=self.owner)
            self.assertEqual(len(full["lines"]), 1)
            line = full["lines"][0]
            self.assertEqual((line["qty_milli"], line["price_kop"], line["amount_kop"]),
                             (42_000, 120_000, 5_040_000))
        # двойной клик / повторный запрос с тем же request_id
        status, res2, _ = self.req("POST", "/api/projects/1/documents", body, cookie=self.owner)
        self.assertEqual(status, 200)
        self.assertTrue(res2["idempotent"])
        self.assertEqual([d["id"] for d in res2["documents"]], self.doc_ids)
        # новый request_id: работа уже выставлена
        body2 = {"request_id": str(uuid.uuid4()),
                 "lines": [{"report_id": self.report_id, "price": "1200"}]}
        status, res3, _ = self.req("POST", "/api/projects/1/documents", body2, cookie=self.owner)
        self.assertEqual(status, 409)
        self.assertIn("уже полностью выставлена", res3["error"])
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        self.assertEqual(len(detail["documents"]), 2)
        self.assertEqual(detail["invoiced_total_kop"], 5_040_000)

    def test_12_estimate_edit_does_not_rewrite_accepted_work_or_documents(self):
        # Если аудит не записался, изменение сметы также должно откатиться.
        conn = server.connect()
        try:
            before = conn.execute(
                "SELECT price_kop, qty_milli, name, unit FROM estimate_items WHERE id=?",
                (self.item_id,)).fetchone()
            conn.execute(
                "CREATE TRIGGER fail_estimate_edit_audit BEFORE INSERT ON audit_events "
                "WHEN NEW.action='estimate_item_edited' "
                "BEGIN SELECT RAISE(ABORT, 'injected estimate audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            status, _, _ = self.req("PATCH", f"/api/estimate-items/{self.item_id}",
                                    {"price": "1600"}, cookie=self.owner)
            self.assertEqual(status, 500)
        finally:
            conn = server.connect()
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_estimate_edit_audit")
                conn.commit()
            finally:
                conn.close()
        conn = server.connect()
        try:
            after = conn.execute(
                "SELECT price_kop, qty_milli, name, unit FROM estimate_items WHERE id=?",
                (self.item_id,)).fetchone()
            self.assertEqual(tuple(after), tuple(before))
        finally:
            conn.close()

        status, _, _ = self.req("PATCH", f"/api/estimate-items/{self.item_id}",
                                {"price": "1500", "qty": "55",
                                 "name": "Укладка плитки — обновлённая смета",
                                 "unit": "м.п."}, cookie=self.owner)
        self.assertEqual(status, 200)

        # Уже выпущенные документы — неизменяемые снимки строк, включая описание и единицу.
        for did in self.doc_ids:
            _, full, _ = self.req("GET", f"/api/documents/{did}", cookie=self.owner)
            self.assertEqual(full["document"]["total_kop"], 5_040_000)
            self.assertEqual(
                (full["lines"][0]["description"], full["lines"][0]["unit"],
                 full["lines"][0]["qty_milli"], full["lines"][0]["price_kop"],
                 full["lines"][0]["amount_kop"]),
                ("Укладка плитки", "м²", 42_000, 120_000, 5_040_000))

        # История принятого отчёта тоже показывает исходное описание, а не новую смету.
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        accepted = next(x for x in detail["reports"] if x["id"] == self.report_id)
        self.assertEqual((accepted["item_name"], accepted["unit"]),
                         ("Укладка плитки", "м²"))
        self.assertEqual((accepted["accepted_price_kop"], accepted["accepted_name_snapshot"],
                          accepted["accepted_unit_snapshot"]),
                         (120_000, "Укладка плитки", "м²"))

        # Новый отчёт, принятый после изменения сметы, получает уже новые реквизиты/ставку.
        status, report, _ = self.req("POST", "/api/reports", {
            "request_id": "report-after-estimate-edit",
            "task_id": self.task_id, "qty": "5", "comment": "После изменения сметы"
        }, cookie=self.foreman)
        self.assertEqual(status, 200, report)
        status, accepted_result, _ = self.req(
            "POST", f"/api/reports/{report['id']}/decision",
            {"action": "accept"}, cookie=self.owner)
        self.assertEqual(status, 200, accepted_result)
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=self.owner)
        latest = next(x for x in detail["reports"] if x["id"] == report["id"])
        self.assertEqual((latest["item_name"], latest["unit"], latest["accepted_price_kop"]),
                         ("Укладка плитки — обновлённая смета", "м.п.", 150_000))

        status, docs, _ = self.req("POST", "/api/projects/1/documents", {
            "request_id": str(uuid.uuid4()), "lines": [{"report_id": report["id"]}]
        }, cookie=self.owner)
        self.assertEqual(status, 200, docs)
        for doc in docs["documents"]:
            _, full, _ = self.req("GET", f"/api/documents/{doc['id']}", cookie=self.owner)
            self.assertEqual((full["lines"][0]["description"], full["lines"][0]["unit"],
                              full["lines"][0]["price_kop"], full["lines"][0]["amount_kop"]),
                             ("Укладка плитки — обновлённая смета", "м.п.", 150_000, 750_000))

    def test_13_print_pages(self):
        for did in self.doc_ids:
            status, page, _ = self.req("GET", f"/documents/{did}/print", cookie=self.owner)
            self.assertEqual(status, 200)
            self.assertIn("42", page)
            self.assertIn("50\u00a0400,00", page)
            self.assertIn("Дом", page)
            self.assertIn("window.print()", page)

    def test_14_restart_keeps_data_and_blocks_reinvoice(self):
        self.stop_server()
        self.start_server()  # та же база, новый сервер
        owner = self.login("owner", "owner123")
        ScenarioTest.owner = owner
        _, detail, _ = self.req("GET", "/api/projects/1", cookie=owner)
        self.assertEqual(len(detail["estimate"]), 1)
        self.assertEqual(len(detail["documents"]), 4)
        self.assertEqual(detail["invoiced_total_kop"], 5_790_000)
        for did in self.doc_ids:
            status, full, _ = self.req("GET", f"/api/documents/{did}", cookie=owner)
            self.assertEqual(status, 200)
            self.assertEqual(full["document"]["total_kop"], 5_040_000)
        status, res, _ = self.req("POST", "/api/projects/1/documents", {
            "request_id": str(uuid.uuid4()),
            "lines": [{"report_id": self.report_id, "price": "1200"}]}, cookie=owner)
        self.assertEqual(status, 409)
        # идемпотентность переживает перезапуск
        status, res, _ = self.req("POST", "/api/projects/1/documents", {
            "request_id": self.request_id,
            "lines": [{"report_id": self.report_id, "price": "1200"}]}, cookie=owner)
        self.assertEqual(status, 200)
        self.assertTrue(res["idempotent"])

    def test_15_return_report_with_comment(self):
        status, res, _ = self.req("POST", "/api/reports", {
            "task_id": self.task_id, "qty": "3", "comment": "остаток"}, cookie=self.foreman)
        self.assertEqual(status, 200)
        rid = res["id"]
        status, res, _ = self.req("POST", f"/api/reports/{rid}/decision",
                                  {"action": "return"}, cookie=self.owner)
        self.assertEqual(status, 400)  # без комментария нельзя
        status, res, _ = self.req("POST", f"/api/reports/{rid}/decision",
                                  {"action": "return", "comment": "Перемерьте объём"}, cookie=self.owner)
        self.assertEqual(status, 200)
        _, data, _ = self.req("GET", "/api/my/reports", cookie=self.foreman)
        r = next(x for x in data["reports"] if x["id"] == rid)
        self.assertEqual(r["status"], "returned")
        self.assertEqual(r["decision_comment"], "Перемерьте объём")

    def test_16_voice_unavailable_manual_path_works(self):
        status, st, _ = self.req("GET", "/api/voice/status", cookie=self.foreman)
        self.assertEqual(status, 200)
        if not st["available"]:
            status, res, _ = self.req("POST", "/api/transcribe", raw=b"fake-audio",
                                      cookie=self.foreman)
            self.assertEqual(status, 501)
            self.assertIn("вручную", res["error"])
        # ручной путь работает независимо от голоса (отчёт уже создан в test_08)
        _, data, _ = self.req("GET", "/api/my/reports", cookie=self.foreman)
        self.assertTrue(any(r["comment"] == "Второй этаж" for r in data["reports"]))

    def test_17_unauthenticated_blocked(self):
        for path in ("/api/overview", "/api/my/tasks", "/api/projects/1"):
            status, _, _ = self.req("GET", path)
            self.assertEqual(status, 401)


class ImportFormatsTest(ServerTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.owner = cls().login("owner", "owner123")

    def commit(self, payload):
        return self.req("POST", "/api/projects/1/estimate/commit", payload, cookie=self.owner)

    def test_xlsx_import(self):
        payload = {"filename": "tile.xlsx", "content_b64": b64(EXAMPLES / "tile.xlsx"),
                   "mapping": {"name": 0, "unit": 1, "qty": 2, "price": 3}, "has_header": True}
        status, res, _ = self.commit(payload)
        self.assertEqual(status, 200, res)
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["total_kop"], 6_000_000)

    def test_xls_rejected_with_hint(self):
        payload = {"filename": "old.xls", "content_b64": base64.b64encode(b"xx").decode()}
        status, res, _ = self.req("POST", "/api/projects/1/estimate/parse", payload, cookie=self.owner)
        self.assertEqual(status, 400)
        self.assertIn("XLSX", res["error"])
        self.assertIn("сохраните копию", res["error"])

    def test_decimal_comma_and_rounding(self):
        csv_text = ("Наименование;Единица;Количество;Цена\n"
                    "Штукатурка;м²;45,5;1200,50\n"
                    "Грунтовка;м²;0,333;3,33\n")
        payload = {"filename": "comma.csv",
                   "content_b64": base64.b64encode(csv_text.encode()).decode(),
                   "mapping": {"name": 0, "unit": 1, "qty": 2, "price": 3}, "has_header": True}
        status, pv, _ = self.req("POST", "/api/projects/1/estimate/preview", payload, cookie=self.owner)
        self.assertEqual(status, 200)
        self.assertEqual(pv["valid_count"], 2)
        # 45,5 * 1200,50 = 54 622,75 ₽ -> 5 462 275 коп
        self.assertEqual(pv["rows"][0]["amount_kop"], 5_462_275)
        # 0,333 * 3,33 = 1,10889 ₽ -> 111 коп (округление до копеек на сервере)
        self.assertEqual(pv["rows"][1]["amount_kop"], 111)
        status, res, _ = self.commit(payload)
        self.assertEqual(res["added"], 2)

    def test_invalid_rows_skipped_valid_added(self):
        csv_text = ("Наименование;Единица;Количество;Цена\n"
                    "Работа А;м²;10;100\n"
                    "Работа Б;м²;0;100\n"
                    "Работа В;;5;100\n"
                    "Работа Г;м²;3;abc\n")
        payload = {"filename": "mixed.csv",
                   "content_b64": base64.b64encode(csv_text.encode()).decode(),
                   "mapping": {"name": 0, "unit": 1, "qty": 2, "price": 3}, "has_header": True}
        status, pv, _ = self.req("POST", "/api/projects/1/estimate/preview", payload, cookie=self.owner)
        self.assertEqual(pv["valid_count"], 1)
        self.assertEqual(pv["invalid_count"], 3)
        self.assertEqual(pv["rows"][1]["row_num"], 3)
        status, res, _ = self.commit(payload)
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["skipped"], 3)

    def test_mapping_required(self):
        payload = {"filename": "tile.csv", "content_b64": b64(EXAMPLES / "tile.csv"),
                   "mapping": {"name": 0, "unit": 1, "qty": 2, "price": None}, "has_header": True}
        status, res, _ = self.req("POST", "/api/projects/1/estimate/preview", payload, cookie=self.owner)
        self.assertEqual(status, 400)
        self.assertIn("Сопоставьте", res["error"])



class ProjectMembershipSecurityTest(ServerTest):
    """Проверяет явное назначение на объект и ролевые ограничения файлов/дефектов."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.owner = cls().login("owner", "owner123")
        cls.foreman = cls().login("prorab", "prorab123")

    def test_project_membership_and_snag_permissions(self):
        # Новый объект не должен быть доступен прорабу до назначения.
        status, project, _ = self.req("POST", "/api/projects",
                                      {"name": "Объект с ограниченным доступом",
                                       "address": "Тестовый адрес"}, cookie=self.owner)
        self.assertEqual(status, 201, project)
        pid = project["id"]

        protected_paths = [
            f"/api/projects/{pid}/files",
            f"/api/projects/{pid}/materials",
            f"/api/projects/{pid}/snags",
            f"/api/projects/{pid}/shifts",
            f"/api/projects/{pid}/time-entries",
        ]
        for path in protected_paths:
            status, data, _ = self.req("GET", path, cookie=self.foreman)
            self.assertEqual(status, 403, f"{path}: {data}")

        # В объект заранее загружен файл: одной лишь известности file_id недостаточно.
        payload = {"filename": "private.pdf", "mime": "application/pdf",
                   "content_b64": base64.b64encode(b"private project file").decode()}
        status, private_file, _ = self.req("POST", f"/api/projects/{pid}/files",
                                           payload, cookie=self.owner)
        self.assertEqual(status, 201, private_file)
        status, _, _ = self.req("GET", f"/api/files/{private_file['id']}", cookie=self.foreman)
        self.assertEqual(status, 403)

        # Назначение через задачу автоматически создаёт явное членство в объекте.
        status, item, _ = self.req("POST", f"/api/projects/{pid}/estimate/manual", {
            "name": "Контрольная работа", "unit": "шт", "qty": "10", "price": "100"
        }, cookie=self.owner)
        self.assertEqual(status, 201, item)
        _, team, _ = self.req("GET", "/api/team", cookie=self.owner)
        foreman_id = next(u["id"] for u in team["users"] if u["username"] == "prorab")

        # Назначение смены само по себе также оформляет членство на объекте.
        status, shift_project, _ = self.req("POST", "/api/projects",
            {"name": "Объект только со сменой"}, cookie=self.owner)
        self.assertEqual(status, 201, shift_project)
        status, shift, _ = self.req("POST", f"/api/projects/{shift_project['id']}/shifts", {
            "user_id": foreman_id, "work_date": "2030-01-15",
            "start_time": "08:00", "end_time": "17:00"
        }, cookie=self.owner)
        self.assertEqual(status, 201, shift)
        status, shift_list, _ = self.req("GET",
            f"/api/projects/{shift_project['id']}/shifts", cookie=self.foreman)
        self.assertEqual(status, 200, shift_list)
        self.assertEqual(len(shift_list["shifts"]), 1)

        # Запись табеля владельцем за прораба также назначает его на объект.
        status, time_project, _ = self.req("POST", "/api/projects",
            {"name": "Объект только с табелем"}, cookie=self.owner)
        self.assertEqual(status, 201, time_project)
        status, time_entry, _ = self.req("POST",
            f"/api/projects/{time_project['id']}/time-entries", {
                "user_id": foreman_id, "work_date": "2030-01-16",
                "minutes": 480, "kind": "work"
            }, cookie=self.owner)
        self.assertEqual(status, 201, time_entry)
        status, time_list, _ = self.req("GET",
            f"/api/projects/{time_project['id']}/time-entries", cookie=self.foreman)
        self.assertEqual(status, 200, time_list)
        self.assertEqual(len(time_list["entries"]), 1)

        status, task, _ = self.req("POST", f"/api/projects/{pid}/tasks", {
            "estimate_item_id": item["id"], "assignee_id": foreman_id,
            "due_date": "2030-01-15", "plan_qty": "10"
        }, cookie=self.owner)
        self.assertEqual(status, 200, task)

        conn = server.connect()
        try:
            member = conn.execute(
                "SELECT 1 FROM project_members WHERE company_id=1 AND project_id=? AND user_id=?",
                (pid, foreman_id)).fetchone()
            self.assertIsNotNone(member, "назначение не записано в project_members")
        finally:
            conn.close()

        for path in protected_paths:
            status, data, _ = self.req("GET", path, cookie=self.foreman)
            self.assertEqual(status, 200, f"{path}: {data}")
        status, file_bytes, _ = self.req("GET", f"/api/files/{private_file['id']}", cookie=self.foreman)
        self.assertEqual(status, 200)
        self.assertEqual(file_bytes, "private project file")

        # Прораб может зарегистрировать собственный дефект и отметить его исправленным,
        # но не может закрыть запись, повторно открыть её или удалить после исправления.
        upload = {"filename": "floor.png", "mime": "image/png",
                  "content_b64": base64.b64encode(b"fake image bytes").decode()}
        status, plan, _ = self.req("POST", f"/api/projects/{pid}/files", upload, cookie=self.foreman)
        self.assertEqual(status, 201, plan)
        status, snag, _ = self.req("POST", "/api/snags", {
            "file_id": plan["id"], "x": 0.25, "y": 0.5,
            "title": "Проверка трещины", "comment": "Обнаружена на осмотре"
        }, cookie=self.foreman)
        self.assertEqual(status, 201, snag)

        status, denied, _ = self.req("PATCH", f"/api/snags/{snag['id']}",
                                     {"status": "closed"}, cookie=self.foreman)
        self.assertEqual(status, 403)
        self.assertIn("только владелец", denied["error"])

        status, fixed, _ = self.req("PATCH", f"/api/snags/{snag['id']}",
                                    {"status": "fixed"}, cookie=self.foreman)
        self.assertEqual(status, 200, fixed)
        status, denied, _ = self.req("PATCH", f"/api/snags/{snag['id']}",
                                     {"status": "open"}, cookie=self.foreman)
        self.assertEqual(status, 403)
        status, deleted, _ = self.req("DELETE", f"/api/snags/{snag['id']}", cookie=self.foreman)
        self.assertEqual(status, 200, deleted)

        # Для отдельной отметки проверяем финальное закрытие владельцем.
        status, snag2, _ = self.req("POST", "/api/snags", {
            "file_id": plan["id"], "x": 0.6, "y": 0.4,
            "title": "Дефект для финальной приёмки"
        }, cookie=self.foreman)
        self.assertEqual(status, 201, snag2)
        status, closed, _ = self.req("PATCH", f"/api/snags/{snag2['id']}",
                                     {"status": "closed"}, cookie=self.owner)
        self.assertEqual(status, 200, closed)
        status, denied, _ = self.req("PATCH", f"/api/snags/{snag2['id']}",
                                     {"title": "Попытка правки закрытого", "status": "closed"},
                                     cookie=self.foreman)
        self.assertEqual(status, 403)
        status, denied, _ = self.req("DELETE", f"/api/snags/{snag2['id']}", cookie=self.foreman)
        self.assertEqual(status, 403)

        # Проверяем миграцию старой базы: историческая задача превращается в project_members
        # при следующем запуске сервера без ручного изменения базы.
        status, legacy, _ = self.req("POST", "/api/projects",
                                     {"name": "Объект после миграции"}, cookie=self.owner)
        self.assertEqual(status, 201, legacy)
        status, legacy_item, _ = self.req("POST",
            f"/api/projects/{legacy['id']}/estimate/manual",
            {"name": "Старая работа", "unit": "м", "qty": "5", "price": "50"},
            cookie=self.owner)
        self.assertEqual(status, 201, legacy_item)
        conn = server.connect()
        try:
            conn.execute(
                "INSERT INTO tasks (project_id, estimate_item_id, assignee_id, due_date, plan_milli, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (legacy["id"], legacy_item["id"], foreman_id, "2030-01-15", 5000,
                 "2026-01-01T00:00:00Z"))
            conn.commit()
            conn.execute("DELETE FROM project_members WHERE project_id=? AND user_id=?",
                         (legacy["id"], foreman_id))
            conn.commit()
        finally:
            conn.close()

        self.stop_server()
        self.start_server()
        status, data, _ = self.req("GET", f"/api/projects/{legacy['id']}/files", cookie=self.foreman)
        self.assertEqual(status, 200, data)
        conn = server.connect()
        try:
            member = conn.execute(
                "SELECT 1 FROM project_members WHERE project_id=? AND user_id=?",
                (legacy["id"], foreman_id)).fetchone()
            self.assertIsNotNone(member, "миграция не восстановила назначение из существующей задачи")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
