"""Тесты v5: платежи по счетам, аннулирование документов, склад,
экспорт таймшита/реестра, смена пароля, Host-гард, GLB/IFC-метаданные,
ночные смены и виды времени отпуск/больничный.

Запуск: python -B -m unittest tests.test_v5 -v
"""
import base64
import hashlib
import io
import json
import struct
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import server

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

    def json(self, method, path, body=None, headers_extra=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if headers_extra:
            headers.update(headers_extra)
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.headers.get("Set-Cookie"):
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def raw(self, method, path, headers_extra=None):
        headers = {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if headers_extra:
            headers.update(headers_extra)
        req = urllib.request.Request(self.base + path, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def login(self, u, p):
        return self.json("POST", "/api/login", {"username": u, "password": p})


def make_glb():
    js = json.dumps({"asset": {"version": "2.0", "generator": "test"},
                     "meshes": [{"primitives": []}], "nodes": [{}],
                     "accessors": [{}, {}], "materials": [], "scenes": [{}]}).encode()
    js += b" " * ((4 - len(js) % 4) % 4)
    return b"glTF" + struct.pack("<II", 2, 12 + len(js)) + struct.pack("<I4s", len(js), b"JSON") + js


IFC_SAMPLE = b"""ISO-10303-21;
HEADER;
FILE_NAME('house.ifc','2026-01-01T00:00:00',('Tester'),('CRM'),'test','test','');
FILE_SCHEMA(('IFC4'));
ENDSEC;
DATA;
#1=IFCWALL('id1',#2,'Wall',$, $, #3, #4, .NOTDEFINED.);
#2=IFCSLAB('id2',#2,'Slab',$, $, #3, #4, .NOTDEFINED.);
#3=IFCDOOR('id3',#2,'Door',$, $, #4, #5, .NOTDEFINED.);
ENDSEC;
END-ISO-10303-21;
"""


class ExecutiveDocumentSignerIdentitySnapshotTest(unittest.TestCase):
    def test_complete_guid_and_source_are_declared_not_verified(self):
        valid_guid = "550e8400-e29b-41d4-a716-446655440000"
        source = "Заявлено пользователем"
        snapshot = server._executive_document_signer_identity_snapshot([{
            "name": "Полные данные", "role": "Представитель",
            "external_person_id": valid_guid.upper(), "external_person_id_source": source,
        }])

        self.assertEqual(snapshot[0]["external_person_id_status"], "declared_not_verified")
        self.assertEqual(snapshot[0]["external_person_id"], valid_guid.upper())

    def test_absent_guid_and_source_are_not_provided(self):
        snapshot = server._executive_document_signer_identity_snapshot([
            {"name": "Без внешнего GUID", "role": "Представитель"},
        ])

        self.assertEqual(snapshot[0]["external_person_id_status"], "not_provided")
        self.assertEqual(snapshot[0]["external_person_id"], "")
        self.assertEqual(snapshot[0]["external_person_id_source"], "")

    def test_partial_or_unpaired_guid_is_invalid_or_incomplete(self):
        valid_guid = "550e8400-e29b-41d4-a716-446655440000"
        partial_guid = "550e8400-e29b-41D4-A716"
        source = "Заявлено пользователем"
        participants = [
            {"name": "Усечённый GUID", "role": "Представитель",
             "external_person_id": partial_guid},
            {"name": "Нет источника", "role": "Представитель",
             "external_person_id": valid_guid},
            {"name": "Источник без GUID", "role": "Представитель",
             "external_person_id_source": source},
            {"name": "Некорректный GUID", "role": "Представитель",
             "external_person_id": "not-a-guid", "external_person_id_source": source},
        ]
        snapshot = server._executive_document_signer_identity_snapshot(participants)

        self.assertEqual([item["external_person_id_status"] for item in snapshot], [
            "invalid_or_incomplete", "invalid_or_incomplete",
            "invalid_or_incomplete", "invalid_or_incomplete",
        ])
        self.assertEqual(snapshot[0]["external_person_id"], partial_guid)
        self.assertEqual(snapshot[0]["external_person_id_source"], "")

    def test_participant_cleaner_rejects_partial_or_unpaired_guid(self):
        valid_guid = "550e8400-e29b-41d4-a716-446655440000"
        partial_guid = "550e8400-e29b-41D4-A716"
        source = "Заявлено пользователем"
        for person_id, person_source in (
            (partial_guid, ""), (valid_guid, ""), ("", source),
            ("not-a-guid", source),
        ):
            with self.subTest(person_id=person_id, person_source=person_source):
                with self.assertRaises(server.ApiError):
                    server._clean_executive_document_participant({
                        "name": "Тестовый участник", "role": "Представитель",
                        "external_person_id": person_id,
                        "external_person_id_source": person_source,
                    }, "AOSR")


class V5Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_v5_")
        cls.db = Path(cls.tmp) / "v5.sqlite3"
        cls.proc, cls.base = start_server(cls.db, 8891)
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

    def test_aosr_draft_creation_idempotency_access_and_docx_export(self):
        suffix = str(time.time_ns())[-10:]
        payload = {
            "doc_type": "AOSR", "request_id": "aosr-" + suffix,
            "internal_uuid": "client-controlled-not-accepted",
            "doc_number": "АОСР-" + suffix,
            "document_date": "2026-12-29", "inspection_date": "2026-12-29",
            "work_name": "Гидроизоляция фундаментной плиты",
            "work_location": "Оси 1–4 / А–В, отметка -3.200",
            "project_document": "РД-АР-12, лист 8, редакция 2",
            "materials_description": "Мембрана полимерная, партия 17",
            "quality_documents": "Паспорт качества № 17 от 2026-12-10",
            "inspection_result": "Результат подлежит заполнению комиссией после осмотра.",
            "subsequent_work": "Устройство защитного слоя после фактического освидетельствования.",
            "participants": [{
                "name": "Иванов Иван Иванович", "role": "Представитель подрядчика",
                "organization": "ООО Подрядчик", "authority": "Приказ № 5",
            }],
        }
        st, created = self.owner.json(
            "POST", "/api/projects/1/executive-documents", payload)
        self.assertEqual(st, 201, created)
        document = created["document"]
        self.assertEqual(document["status"], "draft")
        document_uuid = document["internal_uuid"]
        self.assertEqual(str(uuid.UUID(document_uuid)), document_uuid)
        self.assertEqual(uuid.UUID(document_uuid).version, 4)
        self.assertNotEqual(document_uuid, payload["internal_uuid"])
        self.assertEqual(document["participants"][0]["name"], "Иванов Иван Иванович")
        self.assertEqual(document["completeness"]["total"], 9)
        self.assertIn("Файлы приложений", document["completeness"]["missing"])
        self.assertTrue(any(item["code"] == "participants" and item["complete"]
                            for item in document["completeness"]["items"]))

        st, duplicate = self.owner.json(
            "POST", "/api/projects/1/executive-documents", payload)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["document"]["internal_uuid"], document_uuid)
        changed = {**payload, "work_name": "Иное содержание"}
        st, error = self.owner.json(
            "POST", "/api/projects/1/executive-documents", changed)
        self.assertEqual(st, 409, error)

        st, _ = self.foreman.json(
            "POST", "/api/projects/1/executive-documents", {
                **payload, "request_id": "aosr-foreman-" + suffix})
        self.assertEqual(st, 403)

        st, listing = self.owner.json("GET", "/api/projects/1/executive-documents")
        self.assertEqual(st, 200, listing)
        listed_document = next(x for x in listing["documents"] if x["id"] == document["id"])
        self.assertEqual(listed_document["internal_uuid"], document_uuid)

        st, raw, headers = self.owner.raw(
            "GET", f"/api/executive-documents/{document['id']}/aosr.docx")
        self.assertEqual(st, 200)
        self.assertEqual(raw[:2], b"PK")
        self.assertIn("wordprocessingml.document", headers.get("Content-Type", ""))
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            xml = archive.read("word/document.xml").decode("utf-8")
        self.assertIn("ПРОЕКТ. НЕ ПОДТВЕРЖДАЕТ ФАКТИЧЕСКОЕ ОСВИДЕТЕЛЬСТВОВАНИЕ", xml)
        self.assertIn("Гидроизоляция фундаментной плиты", xml)
        self.assertIn("Иванов Иван Иванович", xml)
        self.assertIn("Подписи проставляются участниками", xml)

        st, _, _ = self.foreman.raw(
            "GET", f"/api/executive-documents/{document['id']}/aosr.docx")
        self.assertEqual(st, 403)

        invalid = {**payload, "request_id": "aosr-invalid-" + suffix,
                   "work_location": ""}
        st, error = self.owner.json(
            "POST", "/api/projects/1/executive-documents", invalid)
        self.assertEqual(st, 400, error)
        invalid_calendar_date = {**payload, "request_id": "aosr-date-" + suffix,
                                 "inspection_date": "2026-99-99"}
        st, error = self.owner.json(
            "POST", "/api/projects/1/executive-documents", invalid_calendar_date)
        self.assertEqual(st, 400, error)

        # Приложение хранится как project_file, связано с АОСР по file_id,
        # а повторный request_id не создаёт дубликат.
        attachment_payload = {
            "request_id": "aosr-file-" + suffix,
            "filename": "passport.pdf",
            "content_b64": base64.b64encode(b"%PDF-1.4\nAOSR evidence").decode("ascii"),
            "category": "quality", "doc_number": "ПАСП-17",
            "doc_date": "2026-12-10", "pages": 2,
        }
        url = f"/api/executive-documents/{document['id']}/attachments"
        st, attached = self.owner.json("POST", url, attachment_payload)
        self.assertEqual(st, 201, attached)
        attachment = attached["attachment"]
        self.assertEqual(attachment["category"], "quality")
        self.assertEqual(len(attachment["sha256"]), 64)
        self.assertFalse(attached["idempotent"])
        st, duplicate_attachment = self.owner.json("POST", url, attachment_payload)
        self.assertEqual(st, 200, duplicate_attachment)
        self.assertTrue(duplicate_attachment["idempotent"])
        self.assertEqual(duplicate_attachment["attachment"]["file_id"], attachment["file_id"])

        st, listing = self.foreman.json("GET", "/api/projects/1/executive-documents")
        self.assertEqual(st, 200, listing)
        listed = next(x for x in listing["documents"] if x["id"] == document["id"])
        self.assertEqual(listed["attachments"][0]["file_id"], attachment["file_id"])
        self.assertEqual(listed["completeness"]["completed"], 9)
        self.assertEqual(listed["completeness"]["missing"], [])
        st, raw, headers = self.foreman.raw("GET", f"/api/files/{attachment['file_id']}")
        self.assertEqual(st, 200)
        self.assertEqual(raw, b"%PDF-1.4\nAOSR evidence")
        self.assertIn("application/pdf", headers.get("Content-Type", ""))

        st, _ = self.owner.json("DELETE", f"/api/files/{attachment['file_id']}")
        self.assertEqual(st, 409)

        edit_payload = {
            "expected_version": 1, "request_id": "aosr-edit-" + suffix,
            "change_summary": "Уточнено место выполнения",
            "work_name": "Гидроизоляция фундаментной плиты — участок 2",
            "participants": payload["participants"],
        }
        st, edited = self.owner.json(
            "PUT", f"/api/executive-documents/{document['id']}", edit_payload)
        self.assertEqual(st, 200, edited)
        self.assertEqual(edited["document"]["version"], 2)
        self.assertEqual(edited["document"]["internal_uuid"], document_uuid)
        self.assertEqual(edited["document"]["work_name"], edit_payload["work_name"])
        self.assertEqual(len(edited["document"]["attachments"]), 1)
        st, duplicate_edit = self.owner.json(
            "PUT", f"/api/executive-documents/{document['id']}", edit_payload)
        self.assertEqual(st, 200, duplicate_edit)
        self.assertTrue(duplicate_edit["idempotent"])
        st, versions = self.owner.json(
            "GET", f"/api/executive-documents/{document['id']}/versions")
        self.assertEqual(st, 200, versions)
        self.assertEqual([v["version"] for v in versions["versions"]], [2, 1])
        self.assertEqual(versions["versions"][0]["snapshot"]["work_name"], edit_payload["work_name"])
        st, _ = self.foreman.json(
            "PUT", f"/api/executive-documents/{document['id']}",
            {**edit_payload, "request_id": "aosr-foreman-edit-" + suffix})
        self.assertEqual(st, 403)
        st, _ = self.foreman.json(
            "GET", f"/api/executive-documents/{document['id']}/versions")
        self.assertEqual(st, 403)
        stale = {**edit_payload, "request_id": "aosr-stale-" + suffix,
                 "expected_version": 1, "work_name": "Перезапись старой версии"}
        st, conflict = self.owner.json(
            "PUT", f"/api/executive-documents/{document['id']}", stale)
        self.assertEqual(st, 409, conflict)

        bad_date = {**attachment_payload, "request_id": "aosr-file-bad-" + suffix,
                    "doc_date": "2026-99-99"}
        st, error = self.owner.json("POST", url, bad_date)
        self.assertEqual(st, 400, error)
        bad_extension = {**attachment_payload, "request_id": "aosr-file-ext-" + suffix,
                         "filename": "evidence.html"}
        st, error = self.owner.json("POST", url, bad_extension)
        self.assertEqual(st, 400, error)


    def test_aook_draft_structured_payload_docx_versions_and_validation(self):
        suffix = str(time.time_ns())[-10:]
        payload = {
            "doc_type": "AOOK", "request_id": "aook-" + suffix,
            "doc_number": "АООК-" + suffix, "document_date": "2026-12-29",
            "inspection_date": "2026-12-29", "work_name": "Монолитная фундаментная плита",
            "work_location": "Оси 1–4 / А–В, отметка -3.200",
            "project_document": "КЖ-12, листы 8–12, редакция 2",
            "participants": [{
                "name": "Иванов Иван Иванович", "category": "builder",
                "position": "Начальник участка", "organization": "ООО Подрядчик",
                "authority": "Приказ № 5",
            }],
            "aook_data": {
                "construction_description": "Фундаментная плита из монолитного железобетона",
                "project_designers": "ООО Проект; ГИП Петров П.П.",
                "hidden_works_refs": "АОСР-01 от 2026-12-10; АОСР-02 от 2026-12-12",
                "materials_quality": "Бетон B25, паспорт партии 17",
                "supporting_documents": "Исполнительная схема ИГ-4",
                "tests": "Протокол испытаний № 7 от 2026-12-20",
                "start_date": "2026-12-01", "end_date": "2026-12-22",
                "compliance": "Соответствие разделу КЖ и СП, указанным в проекте",
                "decision": {"use_as_intended": True, "partial_load_percent": None,
                             "full_load_conditions": "", "subsequent_work": "Монтаж стен подвала"},
                "additional_info": "Примечание комиссии", "copies_count": "3",
            },
        }
        st, created = self.owner.json("POST", "/api/projects/1/executive-documents", payload)
        self.assertEqual(st, 201, created)
        document = created["document"]
        self.assertEqual(document["doc_type"], "AOOK")
        self.assertEqual(document["aook_data"]["construction_description"],
                         payload["aook_data"]["construction_description"])
        self.assertEqual(document["participants"][0]["category"], "builder")
        self.assertEqual(document["completeness"]["total"], 9)
        self.assertTrue(any(x["code"] == "decision" and x["complete"]
                            for x in document["completeness"]["items"]))
        st, duplicate = self.owner.json("POST", "/api/projects/1/executive-documents", payload)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])

        st, raw, headers = self.owner.raw("GET", f"/api/executive-documents/{document['id']}/aook.docx")
        self.assertEqual(st, 200)
        self.assertEqual(raw[:2], b"PK")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            xml = archive.read("word/document.xml").decode("utf-8")
        for text_value in ("АКТ ОСВИДЕТЕЛЬСТВОВАНИЯ ОТВЕТСТВЕННЫХ КОНСТРУКЦИЙ",
                           "ПРОЕКТ. НЕ ПОДТВЕРЖДАЕТ ФАКТИЧЕСКОЕ ОСВИДЕТЕЛЬСТВОВАНИЕ",
                           "Скрытые работы", "Решение комиссии", "Иванов Иван Иванович",
                           "Подписи проставляются уполномоченными лицами", "Подпись"):
            self.assertIn(text_value, xml)
        st, _, _ = self.foreman.raw("GET", f"/api/executive-documents/{document['id']}/aook.docx")
        self.assertEqual(st, 403)

        edit = {"expected_version": 1, "request_id": "aook-edit-" + suffix,
                "change_summary": "Уточнена конструкция",
                "work_name": "Фундаментная плита секции Б",
                "aook_data": {**payload["aook_data"], "construction_description": "Плита секции Б"}}
        st, updated = self.owner.json("PUT", f"/api/executive-documents/{document['id']}", edit)
        self.assertEqual(st, 200, updated)
        self.assertEqual(updated["document"]["version"], 2)
        st, versions = self.owner.json("GET", f"/api/executive-documents/{document['id']}/versions")
        self.assertEqual(st, 200, versions)
        self.assertEqual([x["version"] for x in versions["versions"]], [2, 1])
        self.assertEqual(versions["versions"][0]["snapshot"]["aook_data_json"],
                         updated["document"]["aook_data"] and __import__("json").dumps(
                             updated["document"]["aook_data"], ensure_ascii=False))

        bad_percent = {**payload, "request_id": "aook-badpct-" + suffix,
                       "aook_data": {**payload["aook_data"],
                                     "decision": {"partial_load_percent": 101}}}
        st, error = self.owner.json("POST", "/api/projects/1/executive-documents", bad_percent)
        self.assertEqual(st, 400, error)
        boolean_percent = {**payload, "request_id": "aook-boolpct-" + suffix,
                           "aook_data": {**payload["aook_data"],
                                         "decision": {"partial_load_percent": True}}}
        st, error = self.owner.json("POST", "/api/projects/1/executive-documents", boolean_percent)
        self.assertEqual(st, 400, error)
        bad_dates = {**payload, "request_id": "aook-baddate-" + suffix,
                     "aook_data": {**payload["aook_data"], "start_date": "2026-12-31"}}
        st, error = self.owner.json("POST", "/api/projects/1/executive-documents", bad_dates)
        self.assertEqual(st, 400, error)
        st, _ = self.foreman.json("PUT", f"/api/executive-documents/{document['id']}",
                                  {**edit, "request_id": "aook-foreman-" + suffix})
        self.assertEqual(st, 403)




    def test_construction_journal_working_registry_roles_idempotency_and_immutable_entries(self):
        suffix = str(time.time_ns())[-10:]
        payload = {
            "journal_number": "ОЖР-" + suffix,
            "construction_type": "construction",
            "start_date": "2026-12-01",
            "permit_number": "25-ВЛ-001",
            "permit_date": "2026-11-20",
            "parties": {
                "developer": {"organization": "ООО Заказчик", "representative": "Петров П.П.",
                              "position": "Директор", "authority": "Устав"},
                "construction_organization": {"organization": "ООО Подрядчик",
                    "representative": "Иванов И.И.", "position": "Начальник участка",
                    "authority": "Приказ № 5"},
            },
            "request_id": "journal-" + suffix,
        }
        st, created = self.owner.json("POST", "/api/projects/1/construction-journals", payload)
        self.assertEqual(st, 201, created)
        journal = created["journal"]
        self.assertEqual(journal["mode"], "paper_working")
        self.assertEqual(journal["mode_label"], "Рабочий реестр / бумажная заготовка")
        self.assertEqual(str(uuid.UUID(journal["c13_4_document_uuid"])), journal["c13_4_document_uuid"])
        self.assertEqual(journal["title_version"], 1)
        self.assertEqual(journal["status"], "active")
        st, duplicate = self.owner.json("POST", "/api/projects/1/construction-journals", payload)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        # Прораб видит журнал только после явного назначения на объект.
        # Используем свежесозданного прораба: основной тестовый прораб мог быть
        # назначен на объект 1 другим тестом, и проверка стала бы зависимой от порядка.
        st, outsider_user = self.owner.json("POST", "/api/users", {
            "username": "journal-outsider-" + suffix, "name": "Посторонний прораб",
            "role": "foreman", "password": "outsider123"})
        self.assertEqual(st, 201, outsider_user)
        outsider = Client(self.base)
        st, _ = outsider.login("journal-outsider-" + suffix, "outsider123")
        self.assertEqual(st, 200)
        st, error = outsider.json("GET", "/api/projects/1/construction-journals")
        self.assertEqual(st, 404, error)
        st, assigned = self.owner.json("POST", "/api/projects/1/members", {"user_id": 2})
        self.assertIn(st, (200, 201), assigned)
        st, listed = self.foreman.json("GET", "/api/projects/1/construction-journals")
        self.assertEqual(st, 200, listed)
        self.assertTrue(any(x["id"] == journal["id"] for x in listed["journals"]))

        staff = {"section_no": 1, "entry_date": "2026-12-01",
                 "request_id": "staff-" + suffix,
                 "payload": {"organization": "ООО Подрядчик", "person_name": "Сидоров С.С.",
                    "position": "Прораб", "work_type": "Общестроительные работы",
                    "start_date": "2026-12-01"}}
        st, entry = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", staff)
        self.assertEqual(st, 201, entry)
        self.assertEqual(entry["entry"]["section_no"], 1)
        self.assertEqual(str(uuid.UUID(entry["entry"]["c13_4_record_uuid"])),
                         entry["entry"]["c13_4_record_uuid"])
        st, duplicate_entry = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", staff)
        self.assertEqual(st, 200, duplicate_entry)
        self.assertTrue(duplicate_entry["idempotent"])
        self.assertEqual(duplicate_entry["entry"]["c13_4_record_uuid"],
                         entry["entry"]["c13_4_record_uuid"])

        no_staff_dates = {**staff, "request_id": "staffnodate-" + suffix,
                          "payload": {k:v for k,v in staff["payload"].items() if k != "start_date"}}
        st, error = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", no_staff_dates)
        self.assertEqual(st, 400, error)

        special = {"section_no": 2, "entry_date": "2026-12-03",
                   "request_id": "special-" + suffix,
                   "payload": {"journal_name": "Журнал сварочных работ",
                       "issued_date": "2026-12-01", "organization": "ООО Подрядчик",
                       "representative": "Иванов И.И.", "representative_position": "Начальник участка",
                       "handover_date": "2026-12-03", "receiver_organization": "ООО Заказчик",
                       "receiver": "Петров П.П.", "receiver_position": "Директор",
                       "handover_basis": "Акт выдачи спецжурнала № 3", "link_or_file": "Журнал сварочных работ.pdf"}}
        st, special_entry = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", special)
        self.assertEqual(st, 201, special_entry)
        self.assertEqual(special_entry["entry"]["payload"]["receiver_organization"], "ООО Заказчик")
        st, error = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries",
            {**special, "request_id": "special-fm-" + suffix})
        self.assertEqual(st, 403, error)
        bad_handover = {**special, "request_id": "special-bad-" + suffix,
                        "payload": {**special["payload"], "handover_date": "2026-11-30"}}
        st, error = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", bad_handover)
        self.assertEqual(st, 400, error)

        # Раздел 5 теперь требует реальный исполнительный документ CRM:
        # свободный текст без executive_document_id отклоняется.
        free_entry = {"section_no": 5, "entry_date": "2026-12-04",
            "request_id": "execfree-" + suffix,
            "payload": {"document_name": "АОСР", "document_number": "АОСР-17",
                "document_date": "2026-12-04", "work_type": "Гидроизоляция",
                "work_location": "Оси 1–2", "signers": "Заказчик — Петров; подрядчик — Иванов",
                "confirmed_signed": True}}
        st, error = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", free_entry)
        self.assertEqual(st, 400, error)
        self.assertIn("исполнительный документ из реестра CRM", str(error))

        uppercase_person_guid = "550E8400-E29B-41D4-A716-446655440000"
        identity_source = "Заявлено пользователем; внешний источник не сверялся"
        participants_with_identity = [
            {"name": "Петров П.П.", "role": "Представитель заказчика",
             "organization": "ООО Заказчик", "position": "Директор",
             "external_person_id": uppercase_person_guid,
             "external_person_id_source": identity_source},
            {"name": "Иванов И.И.", "role": "Представитель подрядчика",
             "organization": "ООО Подрядчик", "position": "Начальник участка"}]
        document_body = {
            "doc_type": "AOSR", "doc_number": "АОСР-" + suffix,
            "document_date": "2026-12-04", "inspection_date": "2026-12-04",
            "work_name": "Гидроизоляция фундаментной плиты",
            "work_location": "Оси 1–2, отметка -3.200", "project_document": "КЖ-1, лист 4"}
        invalid_identity_cases = [
            ("invalid-guid", {**participants_with_identity[0],
                               "external_person_id": "550e8400-1234-7234-8234-123456789abc"}),
            ("missing-source", {**participants_with_identity[0],
                                "external_person_id_source": ""}),
            ("source-without-guid", {**participants_with_identity[0],
                                     "external_person_id": "", "external_person_id_source": identity_source}),
            ("client-verified", {**participants_with_identity[0],
                                 "external_person_id_status": "verified"}),
        ]
        for case, invalid_participant in invalid_identity_cases:
            st, error = self.owner.json("POST", "/api/projects/1/executive-documents", {
                **document_body, "doc_type": "AOSR",
                "request_id": "aosr-" + case + "-" + suffix,
                "participants": [invalid_participant, participants_with_identity[1]]})
            self.assertEqual(st, 400, (case, error))

        st, created_doc = self.owner.json("POST", "/api/projects/1/executive-documents", {
            **document_body, "doc_type": "AOSR", "request_id": "aosr-journal-" + suffix,
            "participants": participants_with_identity})
        self.assertEqual(st, 201, created_doc)
        executive_document = created_doc["document"]
        self.assertEqual(executive_document["participants"][0]["external_person_id"],
                         uppercase_person_guid.lower())
        self.assertEqual(executive_document["participants"][0]["external_person_id_source"],
                         identity_source)
        self.assertEqual(executive_document["participants"][0]["external_person_id_status"],
                         "declared_not_verified")
        self.assertEqual(executive_document["participants"][1]["external_person_id_status"],
                         "not_provided")
        linked_entry = {"section_no": 5, "entry_date": "2026-12-04",
            "request_id": "execlinked-" + suffix,
            "payload": {"document_name": "АОСР", "document_number": executive_document["doc_number"],
                "document_date": executive_document["document_date"], "work_type": "Гидроизоляция",
                "work_location": "Оси 1–2",
                "signers": "ООО Заказчик — Директор — Петров П.П.; ООО Подрядчик — Начальник участка — Иванов И.И.",
                "confirmed_signed": True, "signatureIsPresent": True,
                "executive_document_id": executive_document["id"],
                "confirmation_method": "otp_verified", "confirmation_actor_id": 999999,
                "confirmation_actor_name": "Клиентская подмена",
                "confirmation_recorded_at": "2000-01-01T00:00:00+00:00"}}
        mismatched_signers = {**linked_entry, "request_id": "execsigners-" + suffix,
            "payload": {**linked_entry["payload"], "signers": "Подписанты, не совпадающие с карточкой"}}
        st, error = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", mismatched_signers)
        self.assertEqual(st, 400, error)
        self.assertIn("должны совпадать", str(error))
        # Без подписанного оригинала запись раздела 5 не принимается.
        st, error = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", linked_entry)
        self.assertEqual(st, 400, error)
        self.assertIn("подписанный оригинал", str(error))

        # Подписанный оригинал хранится как приложение карточки документа
        # с SHA-256; запись журнала ссылается на конкретный файл.
        signed_bytes = b"%PDF-1.4\nSigned AOSR original"
        st, attached = self.owner.json(
            "POST", f"/api/executive-documents/{executive_document['id']}/attachments", {
                "request_id": "signedorig-" + suffix,
                "filename": "АОСР-signed.pdf",
                "content_b64": base64.b64encode(signed_bytes).decode("ascii"),
                "category": "other", "doc_number": executive_document["doc_number"],
                "doc_date": "2026-12-04", "pages": 2})
        self.assertEqual(st, 201, attached)
        signed_attachment = attached["attachment"]
        linked_entry["payload"]["signed_original_file_id"] = signed_attachment["file_id"]
        st, signed_result = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", linked_entry)
        self.assertEqual(st, 201, signed_result)
        stored_payload = signed_result["entry"]["payload"]
        self.assertEqual(stored_payload["executive_document_id"], executive_document["id"])
        self.assertEqual(stored_payload["executive_document_internal_uuid"],
                         executive_document["internal_uuid"])
        self.assertEqual(stored_payload["executive_document_type"], "AOSR")
        self.assertEqual(stored_payload["executive_document_version"], 1)
        self.assertEqual(stored_payload["signers"], stored_payload["executive_document_signers_snapshot"])
        self.assertIn("Петров", stored_payload["executive_document_signers_snapshot"])
        signer_identity_snapshot = stored_payload["executive_document_signers_identity_snapshot"]
        self.assertEqual(signer_identity_snapshot[0]["external_person_id"], uppercase_person_guid.lower())
        self.assertEqual(signer_identity_snapshot[0]["external_person_id_source"], identity_source)
        self.assertEqual(signer_identity_snapshot[0]["external_person_id_status"], "declared_not_verified")
        self.assertEqual(signer_identity_snapshot[1]["external_person_id_status"], "not_provided")
        self.assertEqual(stored_payload["confirmation_method"], "manual_crm_checkbox")
        self.assertEqual(stored_payload["confirmation_actor_id"], signed_result["entry"]["created_by"])
        self.assertEqual(stored_payload["confirmation_actor_name"], signed_result["entry"]["created_by_name"])
        self.assertEqual(stored_payload["confirmation_recorded_at"], signed_result["entry"]["created_at"])
        self.assertNotEqual(stored_payload["confirmation_actor_name"], "Клиентская подмена")
        self.assertTrue(linked_entry["payload"]["signatureIsPresent"])
        self.assertNotIn("signatureIsPresent", json.dumps(stored_payload))
        st, print_html, _ = self.owner.raw(
            "GET", f"/api/construction-journals/{journal['id']}/print")
        self.assertEqual(st, 200, print_html[:500])
        print_text = print_html.decode("utf-8")
        self.assertIn(uppercase_person_guid.lower(), print_text)
        self.assertIn(identity_source, print_text)
        self.assertIn("declared_not_verified", print_text)
        self.assertIn("Способ подтверждения в CRM", print_text)
        self.assertIn("Ручная отметка пользователя CRM", print_text)
        self.assertIn("ID пользователя CRM, сделавшего отметку", print_text)
        self.assertIn("Время фиксации ручного подтверждения", print_text)
        self.assertNotIn("[object Object]", print_text)
        self.assertNotIn("signatureIsPresent", print_text)
        self.assertEqual(stored_payload["signed_original_file_id"], signed_attachment["file_id"])
        self.assertEqual(stored_payload["signed_original_name"], "АОСР-signed.pdf")
        self.assertEqual(stored_payload["signed_original_sha256"], signed_attachment["sha256"])
        self.assertEqual(stored_payload["signed_original_size_bytes"], len(signed_bytes))
        st, repeated_entry = self.owner.json(
            "POST", f"/api/construction-journals/{journal['id']}/entries", linked_entry)
        self.assertEqual(st, 200, repeated_entry)
        self.assertTrue(repeated_entry["idempotent"])
        self.assertEqual(repeated_entry["entry"]["payload"], stored_payload)
        with sqlite3.connect(self.db) as audit_db:
            confirmation_event = audit_db.execute(
                "SELECT id, actor_id, actor_name, created_at, details FROM construction_journal_events "
                "WHERE journal_id=? AND event='section5_manual_confirmation_recorded'",
                (journal["id"],)).fetchone()
            event_count = audit_db.execute(
                "SELECT COUNT(*) FROM construction_journal_events "
                "WHERE journal_id=? AND event='section5_manual_confirmation_recorded'",
                (journal["id"],)).fetchone()[0]
        self.assertIsNotNone(confirmation_event)
        self.assertEqual(event_count, 1)
        self.assertEqual(confirmation_event[1], stored_payload["confirmation_actor_id"])
        self.assertEqual(confirmation_event[2], stored_payload["confirmation_actor_name"])
        self.assertEqual(confirmation_event[3], stored_payload["confirmation_recorded_at"])
        self.assertIn(executive_document["internal_uuid"], confirmation_event[4])
        self.assertIn(signed_attachment["sha256"], confirmation_event[4])
        with sqlite3.connect(self.db) as audit_db:
            with self.assertRaises(sqlite3.IntegrityError):
                audit_db.execute(
                    "UPDATE construction_journal_events SET details='tampered' WHERE id=?",
                    (confirmation_event[0],))

        updated_participants = [
            {**participants_with_identity[0], "external_person_id": "",
             "external_person_id_source": ""},
            {**participants_with_identity[1], "external_person_id": "550e8400-e29b-41d4-a716-446655440001",
             "external_person_id_source": identity_source}]
        st, updated_document = self.owner.json(
            "PUT", f"/api/executive-documents/{executive_document['id']}", {
                **document_body, "expected_version": 1,
                "request_id": "aosr-edit-identity-" + suffix,
                "change_summary": "Обновлены заявленные сведения об участниках",
                "participants": updated_participants})
        self.assertEqual(st, 200, updated_document)
        self.assertEqual(updated_document["document"]["participants"][0]["external_person_id_status"],
                         "not_provided")
        self.assertEqual(updated_document["document"]["participants"][1]["external_person_id"],
                         "550e8400-e29b-41d4-a716-446655440001")

        st, replay_after_identity_update = self.owner.json(
            "POST", f"/api/construction-journals/{journal['id']}/entries", linked_entry)
        self.assertEqual(st, 200, replay_after_identity_update)
        self.assertTrue(replay_after_identity_update["idempotent"])
        self.assertEqual(replay_after_identity_update["entry"]["payload"], stored_payload)
        changed_replay = {**linked_entry, "payload": {
            **linked_entry["payload"], "work_location": "Изменённое место работ"}}
        st, changed_replay_error = self.owner.json(
            "POST", f"/api/construction-journals/{journal['id']}/entries", changed_replay)
        self.assertEqual(st, 409, changed_replay_error)

        # Позднее изменение карточки документа не переписывает снимок Section 5.
        st, later_attachment = self.owner.json(
            "POST", f"/api/executive-documents/{executive_document['id']}/attachments", {
                "request_id": "laterattach-" + suffix,
                "filename": "АОСР-дополнительное-приложение.pdf",
                "content_b64": base64.b64encode(b"%PDF-1.4\nLater attachment").decode("ascii"),
                "category": "other", "doc_number": executive_document["doc_number"],
                "doc_date": "2026-12-04", "pages": 1})
        self.assertEqual(st, 201, later_attachment)
        st, journals_after_attachment = self.owner.json(
            "GET", "/api/projects/1/construction-journals")
        self.assertEqual(st, 200, journals_after_attachment)
        refreshed_journal = next(x for x in journals_after_attachment["journals"]
                                 if x["id"] == journal["id"])
        refreshed_entry = next(x for x in refreshed_journal["entries"]
                               if x["request_id"] == linked_entry["request_id"])
        self.assertEqual(refreshed_entry["payload"]["executive_document_internal_uuid"],
                         executive_document["internal_uuid"])
        self.assertEqual(refreshed_entry["payload"]["executive_document_attachments_count"], 1)
        self.assertEqual(refreshed_entry["payload"], stored_payload)
        foreign_file = {**linked_entry, "request_id": "execforeign-" + suffix,
                        "payload": {**linked_entry["payload"],
                                    "signed_original_file_id": signed_attachment["file_id"] + 999999}}
        st, error = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", foreign_file)
        self.assertEqual(st, 400, error)
        wrong_number = {**linked_entry, "request_id": "execwrong-" + suffix,
                        "payload": {**linked_entry["payload"], "document_number": "АОСР-XXX"}}
        st, error = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", wrong_number)
        self.assertEqual(st, 400, error)
        st, error = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries",
            {**linked_entry, "request_id": "execforeman-" + suffix})
        self.assertEqual(st, 403, error)

        work = {"section_no": 3, "entry_date": "2026-12-02",
                "request_id": "work-" + suffix,
                "payload": {"conditions": "Работа в дневную смену",
                    "work_name": "Армирование фундаментной плиты",
                    "work_location": "Оси 1–4, отметка -3.200",
                    "method": "По ППР", "materials": "Арматура А500С",
                    "tests": "Освидетельствование перед бетонированием",
                    "contractor_representative": "Иванов И.И.",
                    "contractor_position": "Начальник участка"}}
        # Без ФИО/должности представителя подрядчика запись раздела 3 не принимается.
        incomplete_work = {**work, "request_id": "workbad-" + suffix,
                           "payload": {k: v for k, v in work["payload"].items()
                                       if k != "contractor_representative"}}
        st, error = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", incomplete_work)
        self.assertEqual(st, 400, error)
        self.assertIn("ФИО представителя подрядчика", str(error))
        st, work_entry = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", work)
        self.assertEqual(st, 201, work_entry)
        self.assertEqual(str(uuid.UUID(work_entry["entry"]["c13_4_record_uuid"])),
                         work_entry["entry"]["c13_4_record_uuid"])
        self.assertEqual(work_entry["entry"]["payload"]["contractor_representative"], "Иванов И.И.")
        self.assertEqual(work_entry["entry"]["payload"]["contractor_position"], "Начальник участка")

        for client, role, section_no in (
            (self.owner, "owner", 4), (self.foreman, "foreman", 4),
            (self.owner, "owner", 6), (self.foreman, "foreman", 6),
        ):
            forbidden = {**work, "section_no": section_no,
                         "request_id": f"section-{section_no}-{role}-" + suffix}
            st, error = client.json("POST",
                f"/api/construction-journals/{journal['id']}/entries", forbidden)
            self.assertEqual(st, 403, (section_no, role, error))
        with sqlite3.connect(self.db) as journal_db:
            unsupported_entries = journal_db.execute(
                "SELECT COUNT(*) FROM construction_journal_entries "
                "WHERE journal_id=? AND section_no IN (4,6)", (journal["id"],)
            ).fetchone()[0]
        self.assertEqual(unsupported_entries, 0)

        correction = {**work, "request_id": "correct-" + suffix,
                      "correction_of_id": work_entry["entry"]["id"],
                      "correction_reason": "Уточнено место выполнения",
                      "payload": {**work["payload"], "work_location": "Оси 1–5, отметка -3.200"}}
        st, corrected = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries", correction)
        self.assertEqual(st, 201, corrected)
        self.assertEqual(corrected["entry"]["correction_of_id"], work_entry["entry"]["id"])
        self.assertEqual(corrected["entry"]["correction_of_uuid"],
                         work_entry["entry"]["c13_4_record_uuid"])

        st, refreshed = self.foreman.json("GET", "/api/projects/1/construction-journals")
        self.assertEqual(st, 200, refreshed)
        stored = next(x for x in refreshed["journals"] if x["id"] == journal["id"])
        self.assertEqual(stored["sections"]["1"], 1)
        self.assertEqual(stored["sections"]["3"], 2)
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE construction_journal_entries SET correction_reason='rewrite' WHERE id=?",
                             (work_entry["entry"]["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM construction_journal_entries WHERE id=?",
                             (work_entry["entry"]["id"],))
        finally:
            conn.close()

        invalid = {**payload, "request_id": "journalbad-" + suffix,
                   "journal_number": "ОЖР-BAD-" + suffix, "end_date": "2026-11-30"}
        st, error = self.owner.json("POST", "/api/projects/1/construction-journals", invalid)
        self.assertEqual(st, 400, error)

        # Титульные изменения: optimistic locking + обязательное основание.
        title_body = {
            "journal_number": payload["journal_number"], "construction_type": "construction",
            "start_date": "2026-12-01", "permit_number": "25-ВЛ-001", "permit_date": "2026-11-20",
            "parties": payload["parties"], "expected_version": 1,
            "change_summary": "Уточнён номер разрешения", "request_id": "titlechg-" + suffix}
        st, error = self.foreman.json("PUT",
            f"/api/construction-journals/{journal['id']}/title", title_body)
        self.assertEqual(st, 403, error)
        st, error = self.owner.json("PUT",
            f"/api/construction-journals/{journal['id']}/title",
            {**title_body, "request_id": "titlebad-" + suffix, "expected_version": 99})
        self.assertEqual(st, 409, error)
        st, retitled = self.owner.json("PUT",
            f"/api/construction-journals/{journal['id']}/title", title_body)
        self.assertEqual(st, 200, retitled)
        self.assertEqual(retitled["journal"]["title_version"], 2)
        st, versions = self.owner.json("GET",
            f"/api/construction-journals/{journal['id']}/title-versions")
        self.assertEqual(st, 200, versions)
        self.assertEqual([v["version"] for v in versions["versions"]], [2, 1])
        self.assertEqual(versions["versions"][0]["snapshot"]["parties"]["developer"]["organization"],
                         "ООО Заказчик")

        # Закрытие: идемпотентно, необратимо для записей и титула.
        close_body = {"actual_end_date": "2026-12-28", "close_reason": "Работы завершены",
                      "confirmed_closed": True, "request_id": "close-" + suffix}
        st, error = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/close",
            {**close_body, "confirmed_closed": False, "request_id": "closebad-" + suffix})
        self.assertEqual(st, 400, error)
        st, closed = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/close", close_body)
        self.assertEqual(st, 200, closed)
        self.assertEqual(closed["journal"]["status"], "closed")
        self.assertEqual(closed["journal"]["actual_end_date"], "2026-12-28")
        st, duplicate_close = self.owner.json("POST",
            f"/api/construction-journals/{journal['id']}/close", close_body)
        self.assertEqual(st, 200, duplicate_close)
        self.assertTrue(duplicate_close["idempotent"])
        st, error = self.foreman.json("POST",
            f"/api/construction-journals/{journal['id']}/entries",
            {**work, "request_id": "afterclose-" + suffix})
        self.assertEqual(st, 409, error)
        st, error = self.owner.json("PUT",
            f"/api/construction-journals/{journal['id']}/title",
            {**title_body, "request_id": "titleclosed-" + suffix, "expected_version": 2})
        self.assertEqual(st, 409, error)

        # Печатная форма: полный журнал, история титула и явная отметка
        # рабочего режима; посторонний прораб доступ не получает.
        st, raw, headers = self.owner.raw(
            "GET", f"/api/construction-journals/{journal['id']}/print")
        self.assertEqual(st, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        printed = raw.decode("utf-8")
        self.assertIn("Рабочая форма CRM; не является электронным журналом XML", printed)
        self.assertIn("Пользователь CRM вручную подтвердил факт подписания; CRM не проверяла подписи и полномочия", printed)
        self.assertIn("Внутренний UUID карточки CRM (не внешний ID C13.4)", printed)
        self.assertIn(executive_document["internal_uuid"], printed)
        self.assertIn("Общий журнал работ № " + payload["journal_number"], printed)
        self.assertIn("Журнал сварочных работ", printed)
        self.assertIn("Армирование фундаментной плиты", printed)
        self.assertIn("Представитель подрядчика", printed)
        self.assertIn("Начальник участка", printed)
        self.assertIn("Освидетельствование перед бетонированием", printed)
        self.assertIn(executive_document["doc_number"], printed)
        self.assertIn("Уточнён номер разрешения", printed)
        self.assertIn("Журнал закрыт", printed)
        self.assertIn("Работы завершены", printed)
        self.assertNotIn("<script", printed.lower())
        st, _, _ = outsider.raw(
            "GET", f"/api/construction-journals/{journal['id']}/print")
        self.assertEqual(st, 404)
        st, raw, _ = self.foreman.raw(
            "GET", f"/api/construction-journals/{journal['id']}/print")
        self.assertEqual(st, 200)
        self.assertIn("Армирование фундаментной плиты", raw.decode("utf-8"))
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE construction_journal_title_versions SET change_summary='rewrite' WHERE journal_id=?",
                    (journal["id"],))
        finally:
            conn.close()


    def test_declared_journal_participants_are_typed_immutable_and_not_authority(self):
        suffix = str(time.time_ns())[-10:]
        st, created = self.owner.json("POST", "/api/projects/1/construction-journals", {
            "journal_number": "ОЖР-УЧ-" + suffix,
            "construction_type": "construction",
            "start_date": "2026-12-01",
            "parties": {"construction_organization": {
                "organization": "ООО Подрядчик", "representative": "Иванов И.И.",
                "position": "Начальник участка", "authority": "свободный текст титула"}},
            "request_id": "journal-party-" + suffix,
        })
        self.assertEqual(st, 201, created)
        journal_id = created["journal"]["id"]
        self.assertEqual(created["journal"]["participants"], [])
        proof_bytes = b"declared authority document proof"
        st, uploaded = self.owner.json("POST", "/api/projects/1/files", {
            "filename": "power-of-attorney.pdf", "mime": "application/pdf", "kind": "doc",
            "content_b64": base64.b64encode(proof_bytes).decode("ascii"),
        })
        self.assertEqual(st, 201, uploaded)
        other_project_st, other_project = self.owner.json("POST", "/api/projects", {
            "name": "Объект с чужим файлом " + suffix, "address": "Тестовый адрес",
        })
        self.assertEqual(other_project_st, 201, other_project)
        other_file_st, other_file = self.owner.json(
            "POST", f"/api/projects/{other_project['id']}/files", {
                "filename": "foreign-authority.pdf", "mime": "application/pdf", "kind": "doc",
                "content_b64": base64.b64encode(b"foreign project file").decode("ascii"),
            })
        self.assertEqual(other_file_st, 201, other_file)
        body = {
            "party_role": "construction_organization",
            "organization_name": "ООО Подрядчик участка",
            "inn": "1000000002",
            "ogrn": "1000000000000",
            "last_name": "Иванов",
            "first_name": "Иван",
            "middle_name": "Иванович",
            "position": "Начальник участка",
            "authority_doc_name": "Приказ",
            "authority_doc_number": "5-у",
            "authority_doc_date": "2026-11-01",
            "nrs_number": "ПИ-000000",
            "authority_file_id": uploaded["id"],
            "request_id": "participant-" + suffix,
        }
        st, created_participant = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/participants", body)
        self.assertEqual(st, 201, created_participant)
        participant = created_participant["participant"]
        self.assertFalse(created_participant["idempotent"])
        self.assertEqual(participant["authority_status"], "declared_not_verified")
        self.assertEqual(participant["verification"], "declared_not_verified")
        self.assertEqual(str(uuid.UUID(participant["c13_4_participant_uuid"])),
                         participant["c13_4_participant_uuid"])
        self.assertNotEqual(participant["c13_4_participant_uuid"],
                            created["journal"]["c13_4_document_uuid"])
        self.assertEqual(participant["authority_document"],
                         {"name": "Приказ", "number": "5-у", "date": "2026-11-01"})
        self.assertEqual(participant["authority_file"]["id"], uploaded["id"])
        self.assertEqual(participant["authority_file"]["name"], "power-of-attorney.pdf")
        self.assertEqual(participant["authority_file"]["size_bytes"], len(proof_bytes))
        self.assertEqual(participant["authority_file"]["sha256"], hashlib.sha256(proof_bytes).hexdigest())
        self.assertEqual(participant["authority_file"]["verification"], "user_provided_not_verified")
        self.assertEqual(participant["party_role_label"], "Лицо, осуществляющее строительство")

        work_payload = {
            "conditions": "Работа в дневную смену", "work_name": "Армирование плиты",
            "work_location": "Оси 1–2, отметка -3.200", "method": "По ППР",
            "contractor_representative": "Иванов Иван Иванович",
            "contractor_position": "Начальник участка",
            "contractor_participant_id": participant["id"],
        }
        st, linked_work = self.owner.json("POST",
            f"/api/construction-journals/{journal_id}/entries", {
                "section_no": 3, "entry_date": "2026-12-02",
                "request_id": "participant-work-" + suffix, "payload": work_payload,
            })
        self.assertEqual(st, 201, linked_work)
        entry_payload = linked_work["entry"]["payload"]
        snapshot = entry_payload["contractor_participant_snapshot"]
        self.assertEqual(entry_payload["contractor_representative"], "Иванов Иван Иванович")
        self.assertEqual(entry_payload["contractor_position"], "Начальник участка")
        self.assertEqual(snapshot["id"], participant["id"])
        self.assertEqual(snapshot["c13_4_participant_uuid"], participant["c13_4_participant_uuid"])
        self.assertEqual(snapshot["party_role"], "construction_organization")
        self.assertEqual(snapshot["organization_name"], body["organization_name"])
        self.assertEqual(snapshot["name"], "Иванов Иван Иванович")
        self.assertEqual(snapshot["authority_document"], participant["authority_document"])
        self.assertEqual(snapshot["authority_file"]["sha256"], participant["authority_file"]["sha256"])
        self.assertEqual(snapshot["authority_status"], "declared_not_verified")

        st, free_text_work = self.owner.json("POST",
            f"/api/construction-journals/{journal_id}/entries", {
                "section_no": 3, "entry_date": "2026-12-02",
                "request_id": "participant-work-free-" + suffix,
                "payload": {**work_payload, "contractor_participant_id": None},
            })
        self.assertEqual(st, 201, free_text_work)
        self.assertNotIn("contractor_participant_snapshot", free_text_work["entry"]["payload"])

        for field, value, request_key in (
            ("contractor_representative", "Петров П.П.", "participant-work-name-"),
            ("contractor_position", "Директор", "participant-work-position-"),
        ):
            st, mismatch = self.owner.json("POST",
                f"/api/construction-journals/{journal_id}/entries", {
                    "section_no": 3, "entry_date": "2026-12-02",
                    "request_id": request_key + suffix,
                    "payload": {**work_payload, field: value},
                })
            self.assertEqual(st, 400, mismatch)

        other_journal_body = {
            "journal_number": "ОЖР-ЧУЖОЙ-" + suffix,
            "construction_type": "construction", "start_date": "2026-12-01",
            "request_id": "other-journal-" + suffix,
        }
        st, other_journal = self.owner.json(
            "POST", "/api/projects/1/construction-journals", other_journal_body)
        self.assertEqual(st, 201, other_journal)
        st, other_participant = self.owner.json("POST",
            f"/api/construction-journals/{other_journal['journal']['id']}/participants",
            {**body, "authority_file_id": None, "request_id": "other-participant-" + suffix})
        self.assertEqual(st, 201, other_participant)
        st, foreign_journal_error = self.owner.json("POST",
            f"/api/construction-journals/{journal_id}/entries", {
                "section_no": 3, "entry_date": "2026-12-02",
                "request_id": "foreign-participant-" + suffix,
                "payload": {**work_payload,
                            "contractor_participant_id": other_participant["participant"]["id"]},
            })
        self.assertEqual(st, 400, foreign_journal_error)

        st, wrong_role = self.owner.json("POST",
            f"/api/construction-journals/{journal_id}/participants", {
                **body, "party_role": "developer", "authority_file_id": None,
                "request_id": "participant-wrong-role-" + suffix,
            })
        self.assertEqual(st, 201, wrong_role)
        st, wrong_role_error = self.owner.json("POST",
            f"/api/construction-journals/{journal_id}/entries", {
                "section_no": 3, "entry_date": "2026-12-02",
                "request_id": "wrong-role-entry-" + suffix,
                "payload": {**work_payload,
                            "contractor_participant_id": wrong_role["participant"]["id"]},
            })
        self.assertEqual(st, 400, wrong_role_error)

        st, duplicate = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/participants", body)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["participant"]["id"], participant["id"])

        st, error = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/participants",
            {**body, "last_name": "Петров"})
        self.assertEqual(st, 409, error)
        st, foreign_error = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/participants",
            {**body, "request_id": "foreign-file-" + suffix,
             "authority_file_id": other_file["id"]})
        self.assertEqual(st, 400, foreign_error)
        st, invalid_file_error = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/participants",
            {**body, "request_id": "invalid-file-" + suffix,
             "authority_file_id": 99999999})
        self.assertEqual(st, 400, invalid_file_error)
        for invalid in (
            {**body, "request_id": "bad-inn-" + suffix, "inn": "1000000000"},
            {**body, "request_id": "bad-ogrn-" + suffix, "ogrn": "1000000000001"},
            {**body, "request_id": "bad-role-" + suffix, "party_role": "state_supervision"},
            {**body, "request_id": "bad-control-" + suffix, "party_role": "construction_control"},
            {**body, "request_id": "bad-status-" + suffix, "authority_status": "verified"},
            {**body, "request_id": "bad-guid-" + suffix,
             "c13_4_participant_uuid": "11111111-1111-4111-8111-111111111111"},
            {**body, "request_id": "bad-doc-" + suffix, "authority_doc_name": ""},
        ):
            st, error = self.owner.json(
                "POST", f"/api/construction-journals/{journal_id}/participants", invalid)
            self.assertEqual(st, 400, error)

        st, error = self.foreman.json(
            "POST", f"/api/construction-journals/{journal_id}/participants",
            {**body, "request_id": "foreman-" + suffix})
        self.assertEqual(st, 403, error)
        st, error = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/entries",
            {"section_no": 4, "entry_date": "2026-12-02", "payload": {},
             "request_id": "section4-" + suffix})
        self.assertEqual(st, 403, error)
        st, error = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/entries",
            {"section_no": 6, "entry_date": "2026-12-02", "payload": {},
             "request_id": "section6-" + suffix})
        self.assertEqual(st, 403, error)

        st, listed = self.owner.json("GET", "/api/projects/1/construction-journals")
        self.assertEqual(st, 200, listed)
        stored = next(item for item in listed["journals"] if item["id"] == journal_id)
        self.assertEqual(len(stored["participants"]), 2)
        self.assertTrue(any(item["last_name"] == "Иванов" and
                            item["party_role"] == "construction_organization"
                            for item in stored["participants"]))
        self.assertIn("свободный текст титула",
                      stored["parties"]["construction_organization"]["authority"])

        st, raw, _ = self.owner.raw("GET", f"/api/construction-journals/{journal_id}/print")
        self.assertEqual(st, 200)
        printed = raw.decode("utf-8")
        self.assertIn("Иванов Иван Иванович", printed)
        self.assertIn("заявлено, CRM не проверяет", printed)
        self.assertIn(hashlib.sha256(proof_bytes).hexdigest(), printed)
        self.assertIn("не подтверждают подлинность", printed)
        self.assertIn(participant["c13_4_participant_uuid"], printed)
        self.assertIn("Карточка заявленного представителя", printed)
        self.assertIn("Статус полномочий: заявлено, CRM не проверяет", printed)
        self.assertNotIn("[object Object]", printed)
        self.assertIn("не открывает разделы 4 и 6", printed)

        st, closed = self.owner.json("POST", f"/api/construction-journals/{journal_id}/close", {
            "actual_end_date": "2026-12-20",
            "close_reason": "Работы по тестовому журналу завершены",
            "confirmed_closed": True,
            "request_id": "close-party-" + suffix,
        })
        self.assertEqual(st, 200, closed)
        st, error = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/participants",
            {**body, "request_id": "after-close-" + suffix})
        self.assertEqual(st, 409, error)
        st, replay = self.owner.json(
            "POST", f"/api/construction-journals/{journal_id}/participants", body)
        self.assertEqual(st, 200, replay)
        self.assertTrue(replay["idempotent"])
        st, delete_error = self.owner.json("DELETE", f"/api/files/{uploaded['id']}", {})
        self.assertEqual(st, 409, delete_error)

        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE construction_journal_participants SET last_name='Подмена' WHERE id=?",
                    (participant["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "DELETE FROM construction_journal_participants WHERE id=?",
                    (participant["id"],))
        finally:
            conn.close()


    def test_c13_4_object_identifiers_api_validation_history_and_access(self):
        suffix = str(time.time_ns())[-10:]
        object_id = "123e4567-e89b-42d3-a456-426614174000"
        object_uuid = "d7f1e2a3-45b6-4c78-8d90-123456789abc"
        path = "/api/projects/1/construction-object-identifiers"
        st, initial = self.owner.json("GET", path)
        self.assertEqual(st, 200, initial)
        self.assertEqual(initial["identifiers"]["version"], 0)
        self.assertEqual(initial["identifiers"]["permanent_object_id"], "")
        self.assertEqual(initial["identifiers"]["permanent_object_uuid"], "")

        body = {
            "permanent_object_id": object_id,
            "permanent_object_uuid": object_uuid,
            "permanent_object_id_source": "Выписка об объекте, раздел 1",
            "permanent_object_uuid_source": "Реестровая карточка ОКС, реквизит UUID",
            "expected_version": 0,
            "change_summary": "Внесены реквизиты из документа объекта",
            "request_id": "objguid-" + suffix,
        }
        st, denied = self.foreman.json("PUT", path, body)
        self.assertEqual(st, 403, denied)
        invalid = {**body, "permanent_object_id": object_id.upper(),
                   "request_id": "objguidbad-" + suffix}
        st, error = self.owner.json("PUT", path, invalid)
        self.assertEqual(st, 400, error)
        missing_source = {**body, "permanent_object_id_source": "",
                          "request_id": "objguidsrc-" + suffix}
        st, error = self.owner.json("PUT", path, missing_source)
        self.assertEqual(st, 400, error)

        st, saved = self.owner.json("PUT", path, body)
        self.assertEqual(st, 201, saved)
        ids = saved["identifiers"]
        self.assertEqual(ids["version"], 1)
        self.assertEqual(ids["permanent_object_id"], object_id)
        self.assertEqual(ids["permanent_object_uuid"], object_uuid)
        self.assertNotEqual(ids["permanent_object_id"], ids["permanent_object_uuid"])
        self.assertEqual(ids["verification"], "not_verified_by_crm")
        self.assertEqual(len(ids["history"]), 1)

        st, replay = self.owner.json("PUT", path, body)
        self.assertEqual(st, 200, replay)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["identifiers"]["version"], 1)
        stale = {**body, "expected_version": 0, "request_id": "objguidstale-" + suffix}
        st, conflict = self.owner.json("PUT", path, stale)
        self.assertEqual(st, 409, conflict)

        corrected_id = "987e6543-e21b-43d2-8765-abcdef012345"
        changed = {**body, "permanent_object_id": corrected_id,
                   "permanent_object_id_source": "Уточняющий документ об объекте",
                   "expected_version": 1, "change_summary": "Исправлен GUID по уточняющему документу",
                   "request_id": "objguidchg-" + suffix}
        st, updated = self.owner.json("PUT", path, changed)
        self.assertEqual(st, 201, updated)
        self.assertEqual(updated["identifiers"]["version"], 2)
        self.assertEqual([v["version"] for v in updated["identifiers"]["history"]], [2, 1])
        self.assertEqual(updated["identifiers"]["history"][1]["permanent_object_id"], object_id)

        st, other_project = self.owner.json("POST", "/api/projects", {
            "name": "GUID conflict project " + suffix, "address": "Test"})
        self.assertEqual(st, 201, other_project)
        duplicate = {**body, "permanent_object_id": corrected_id,
                     "permanent_object_uuid": "", "permanent_object_uuid_source": "",
                     "expected_version": 0, "request_id": "objguiddup-" + suffix}
        st, conflict = self.owner.json(
            "PUT", f"/api/projects/{other_project['id']}/construction-object-identifiers", duplicate)
        self.assertEqual(st, 409, conflict)

        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE construction_object_identifier_versions SET change_summary='rewrite' "
                    "WHERE project_id=1")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM construction_object_identifier_versions WHERE project_id=1")
        finally:
            conn.close()


    def _accepted_report_and_docs(self, suffix, period_start=None, period_end=None):
        """Создаёт позицию сметы, задачу, отчёт 10 шт по 100 ₽ и принимает; возвращает (report_id, doc_ids)."""
        st, data = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": f"Работа {suffix}", "unit": "шт", "qty": "100", "price": "100"})
        self.assertEqual(st, 201, data)
        item_id = data["id"]
        st, data = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item_id, "assignee_id": 2,
            "due_date": "2027-03-01", "plan_qty": "100"})
        self.assertEqual(st, 200, data)
        task_id = data["id"]
        st, data = self.foreman.json("POST", "/api/reports", {
            "task_id": task_id, "qty": "10", "comment": "готово"})
        self.assertIn(st, (200, 201), data)
        rid = data["id"]
        st, data = self.owner.json("POST", f"/api/reports/{rid}/decision", {
            "action": "accept", "comment": "ok"})
        self.assertEqual(st, 200, data)
        document_body = {
            "request_id": f"req-{suffix}-0001",
            "lines": [{"report_id": rid, "price": "100"}],
        }
        if period_start:
            document_body["period_start"] = period_start
            document_body["period_end"] = period_end
        st, data = self.owner.json("POST", "/api/projects/1/documents", document_body)
        self.assertEqual(st, 200, data)
        return rid, [d["id"] for d in data["documents"]], data["documents"]


    def test_ks2_working_xlsx_export_is_based_on_issued_act_snapshot(self):
        import openpyxl

        suffix = str(time.time_ns())
        report_id, doc_ids, docs = self._accepted_report_and_docs(
            "ks2-" + suffix[-10:], period_start="2026-12-01", period_end="2026-12-29")
        act = next(d for d in docs if d["kind"] == "act")
        status, payload, headers = self.owner.raw("GET", f"/api/documents/{act['id']}/ks2.xlsx")
        self.assertEqual(status, 200)
        self.assertIn("spreadsheetml", headers.get("Content-Type", ""))
        self.assertIn("KS-2-working-", headers.get("Content-Disposition", ""))
        workbook = openpyxl.load_workbook(io.BytesIO(payload), data_only=True)
        sheet = workbook["КС-2"]
        self.assertIn("РАБОЧАЯ ФОРМА КС-2", sheet["A1"].value)
        self.assertIn("проверьте договорные реквизиты", sheet["A2"].value)
        self.assertEqual(sheet["A4"].value, "Исполнитель")
        self.assertTrue(sheet["B4"].value)
        self.assertEqual(sheet["A8"].value, "Отчётный период с")
        self.assertEqual(sheet["B8"].value, "2026-12-01")
        self.assertEqual(sheet["F8"].value, "2026-12-29")
        self.assertEqual(sheet["A12"].value, 1)
        self.assertEqual(sheet["C12"].value, "Работа ks2-" + suffix[-10:])
        self.assertEqual(sheet["E12"].value, 10)
        self.assertEqual(sheet["F12"].value, 100)
        self.assertEqual(sheet["G12"].value, 1000)
        self.assertEqual(sheet["G13"].value, 1000)
        source = workbook["Источник данных"]
        self.assertEqual(source["B2"].value, act["id"])
        self.assertEqual(source["B8"].value, report_id)

        status, _, _ = self.foreman.raw("GET", f"/api/documents/{act['id']}/ks2.xlsx")
        self.assertEqual(status, 403)
        invoice = next(d for d in docs if d["kind"] == "invoice")
        status, error = self.owner.json("GET", f"/api/documents/{invoice['id']}/ks2.xlsx")
        self.assertEqual(status, 400, error)


    def test_ks3_aggregates_issued_acts_for_period_and_year_to_date(self):
        import openpyxl

        suffix = str(time.time_ns())
        db = sqlite3.connect(self.db)
        try:
            db.execute(
                "UPDATE documents SET period_start='2026-01-01', period_end='2026-11-30' "
                "WHERE kind='act' AND status='issued' AND period_start IS NULL")
            baseline = db.execute(
                "SELECT COALESCE(SUM(total_kop),0) FROM documents WHERE kind='act' AND status='issued' "
                "AND period_start >= '2026-01-01' AND period_end <= '2026-12-29'").fetchone()[0]
            baseline_period = db.execute(
                "SELECT COALESCE(SUM(total_kop),0) FROM documents WHERE kind='act' AND status='issued' "
                "AND period_start >= '2026-12-01' AND period_end <= '2026-12-29'").fetchone()[0]
            db.commit()
        finally:
            db.close()
        _, _, first_docs = self._accepted_report_and_docs(
            "ks3a-" + suffix[-10:], period_start="2026-12-01", period_end="2026-12-29")
        _, _, second_docs = self._accepted_report_and_docs(
            "ks3b-" + suffix[-10:], period_start="2026-12-01", period_end="2026-12-29")
        act = next(d for d in first_docs if d["kind"] == "act")

        status, payload, headers = self.owner.raw("GET", f"/api/documents/{act['id']}/ks3.xlsx")
        self.assertEqual(status, 200)
        self.assertIn("spreadsheetml", headers.get("Content-Type", ""))
        self.assertIn("KS-3-working-", headers.get("Content-Disposition", ""))
        workbook = openpyxl.load_workbook(io.BytesIO(payload), data_only=True)
        sheet = workbook["КС-3"]
        self.assertIn("РАБОЧАЯ ФОРМА КС-3", sheet["A1"].value)
        self.assertIn("оплаты, авансы и задолженность", sheet["A2"].value)
        self.assertEqual(sheet["B7"].value, "2026-12-01")
        self.assertEqual(sheet["E7"].value, "2026-12-29")
        total_row = next(row for row in range(1, sheet.max_row + 1)
                         if sheet.cell(row, 1).value == "ИТОГО")
        self.assertEqual(sheet.cell(total_row, 4).value, (baseline + 200000) / 100)
        self.assertEqual(sheet.cell(total_row, 5).value, (baseline_period + 200000) / 100)
        source = workbook["Источник данных"]
        second_act_id = next(d["id"] for d in second_docs if d["kind"] == "act")
        first_source_row = next(row for row in range(2, source.max_row + 1)
                                if source.cell(row, 1).value == act["id"])
        second_source_row = next(row for row in range(2, source.max_row + 1)
                                 if source.cell(row, 1).value == second_act_id)
        self.assertEqual(source.cell(first_source_row, 2).value, act["number"])
        self.assertTrue(source.cell(second_source_row, 2).value.startswith("АКТ-"))
        completeness_row = next(row for row in range(1, source.max_row + 1)
                                 if source.cell(row, 1).value == "История полная по периодам")
        self.assertEqual(source.cell(completeness_row, 2).value, "Да")

        invoice = next(d for d in first_docs if d["kind"] == "invoice")
        status, error = self.owner.json("GET", f"/api/documents/{invoice['id']}/ks3.xlsx")
        self.assertEqual(status, 400, error)
        status, _, _ = self.foreman.raw("GET", f"/api/documents/{act['id']}/ks3.xlsx")
        self.assertEqual(status, 403)

    def test_ks3_flags_incomplete_history_when_issued_acts_have_no_period(self):
        import openpyxl

        suffix = str(time.time_ns())
        db = sqlite3.connect(self.db)
        try:
            baseline_period = db.execute(
                "SELECT COALESCE(SUM(total_kop),0) FROM documents WHERE kind='act' AND status='issued' "
                "AND period_start >= '2026-12-01' AND period_end <= '2026-12-29'").fetchone()[0]
        finally:
            db.close()
        self._accepted_report_and_docs("ks3legacy-" + suffix[-10:])
        _, _, dated_docs = self._accepted_report_and_docs(
            "ks3dated-" + suffix[-10:], period_start="2026-12-01", period_end="2026-12-29")
        act = next(d for d in dated_docs if d["kind"] == "act")

        status, payload, _ = self.owner.raw("GET", f"/api/documents/{act['id']}/ks3.xlsx")
        self.assertEqual(status, 200)
        workbook = openpyxl.load_workbook(io.BytesIO(payload), data_only=True)
        sheet = workbook["КС-3"]
        self.assertIn("акты без отчётного периода", sheet["A2"].value)
        work_row = next(row for row in range(11, sheet.max_row + 1)
                        if sheet.cell(row, 2).value == "Работа ks3dated-" + suffix[-10:])
        self.assertIsNone(sheet.cell(work_row, 4).value)
        self.assertEqual(sheet.cell(work_row, 5).value, 1000)
        total_row = next(row for row in range(1, sheet.max_row + 1)
                         if sheet.cell(row, 1).value == "ИТОГО")
        self.assertIsNone(sheet.cell(total_row, 4).value)
        self.assertEqual(sheet.cell(total_row, 5).value, (baseline_period + 100000) / 100)
        source = workbook["Источник данных"]
        completeness_row = next(row for row in range(1, source.max_row + 1)
                                 if source.cell(row, 1).value == "История полная по периодам")
        self.assertEqual(source.cell(completeness_row, 2).value, "Нет")

    def test_m11_export_uses_issue_snapshots_and_is_scoped_to_recipient(self):
        import openpyxl

        suffix = str(time.time_ns())
        material_name = "Материал М11 " + suffix
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": material_name, "unit": "мешок"})
        self.assertEqual(st, 201, material)
        mid = material["id"]
        st, inbound = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "m11-in-" + suffix[-16:], "move_type": "in",
            "qty": "10", "price": "250"})
        self.assertEqual(st, 201, inbound)

        st, issued = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "m11-out-" + suffix[-16:], "move_type": "out",
            "qty": "3.125", "comment": "На участок армирования"})
        self.assertEqual(st, 201, issued)
        issue_id = issued["id"]

        db = sqlite3.connect(self.db)
        try:
            original_foreman_name = db.execute(
                "SELECT name FROM users WHERE id=2").fetchone()[0]
            db.execute("UPDATE materials SET name=?, unit=? WHERE id=?",
                       ("Переименованный материал", "упак.", mid))
            db.execute("UPDATE users SET name=? WHERE id=2", ("Новое имя прораба",))
            db.commit()
        finally:
            db.close()

        st, payload, headers = self.foreman.raw("GET", f"/api/stock-moves/{issue_id}/m11.xlsx")
        self.assertEqual(st, 200)
        self.assertIn("spreadsheetml", headers.get("Content-Type", ""))
        self.assertIn("M-11-working-", headers.get("Content-Disposition", ""))
        workbook = openpyxl.load_workbook(io.BytesIO(payload), data_only=True)
        sheet = workbook["М-11"]
        self.assertIn("РАБОЧАЯ ФОРМА М-11", sheet["A1"].value)
        self.assertEqual(sheet["A4"].value, "Организация")
        self.assertEqual(sheet["B6"].value, "М-11-" + str(issue_id).zfill(6))
        self.assertEqual(sheet["B7"].value, original_foreman_name)
        self.assertEqual(sheet["F7"].value, original_foreman_name)
        self.assertEqual(sheet["C12"].value, material_name)
        self.assertEqual(sheet["D12"].value, "мешок")
        self.assertEqual(sheet["E12"].value, 3.125)
        self.assertEqual(sheet["F12"].value, original_foreman_name)
        source = workbook["Источник данных"]
        self.assertEqual(source["B2"].value, issue_id)
        self.assertEqual(source["B13"].value, "Да")

        st, owner_issue = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "m11-owner-" + suffix[-16:], "move_type": "out",
            "qty": "1", "comment": "Для владельца"})
        self.assertEqual(st, 201, owner_issue)
        st, _, _ = self.foreman.raw("GET", f"/api/stock-moves/{owner_issue['id']}/m11.xlsx")
        self.assertEqual(st, 404)
        st, _, _ = self.owner.raw("GET", f"/api/stock-moves/{owner_issue['id']}/m11.xlsx")
        self.assertEqual(st, 200)

        st, _, _ = self.owner.raw("GET", f"/api/stock-moves/{inbound['id']}/m11.xlsx")
        self.assertEqual(st, 404)


    def test_document_reporting_period_requires_valid_complete_ordered_dates(self):
        base = {
            "request_id": "period-validation-0001",
            "lines": [{"report_id": 999999, "price": "100"}],
        }
        st, incomplete = self.owner.json("POST", "/api/projects/1/documents", {
            **base, "period_start": "2026-12-01"})
        self.assertEqual(st, 400, incomplete)
        self.assertIn("обе границы", incomplete["error"].lower())

        st, reversed_period = self.owner.json("POST", "/api/projects/1/documents", {
            **base, "request_id": "period-validation-0002",
            "period_start": "2026-12-29", "period_end": "2026-12-01"})
        self.assertEqual(st, 400, reversed_period)
        self.assertIn("позже", reversed_period["error"].lower())

        st, malformed = self.owner.json("POST", "/api/projects/1/documents", {
            **base, "request_id": "period-validation-0003",
            "period_start": "2026-02-30", "period_end": "2026-03-01"})
        self.assertEqual(st, 400, malformed)
        self.assertIn("не является существующей датой", malformed["error"].lower())


    def test_purchase_request_keeps_planned_price_snapshot_after_price_book_change(self):
        suffix = str(time.time_ns())
        name = "Плановая цена " + suffix
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": name, "unit": "шт"})
        self.assertEqual(st, 201, material)
        st, price = self.owner.json("POST", "/api/price-book", {
            "name": name, "unit": "шт", "price": "125.50"})
        self.assertEqual(st, 201, price)
        st, created = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "need_by": "2027-03-10", "comment": "snapshot test",
            "request_id": "plan-" + suffix[-16:],
            "items": [{"material_id": material["id"], "qty": "4"}]})
        self.assertEqual(st, 201, created)
        line = created["request"]["lines"][0]
        self.assertEqual(line["planned_price_kop"], 12550)

        st, deleted = self.owner.json("DELETE", f"/api/price-book/{price['id']}")
        self.assertEqual(st, 200, deleted)
        st, decision = self.owner.json("POST",
            f"/api/purchase-requests/{created['request']['id']}/decision", {
                "action": "approve", "comment": "approved",
                "items": [{"material_id": material["id"], "qty": "4"}]})
        self.assertEqual(st, 200, decision)
        self.assertEqual(decision["request"]["lines"][0]["planned_price_kop"], 12550)

        # Для старой заявки без снимка позднее добавленная расценка не становится
        # плановой ценой задним числом при согласовании.
        legacy_name = "Без плана " + suffix
        st, legacy_material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": legacy_name, "unit": "шт"})
        self.assertEqual(st, 201, legacy_material)
        st, legacy_request = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "need_by": "2027-03-10", "comment": "legacy snapshot test",
            "request_id": "legacy-" + suffix[-16:],
            "items": [{"material_id": legacy_material["id"], "qty": "2"}]})
        self.assertEqual(st, 201, legacy_request)
        self.assertIsNone(legacy_request["request"]["lines"][0]["planned_price_kop"])
        st, late_price = self.owner.json("POST", "/api/price-book", {
            "name": legacy_name, "unit": "шт", "price": "99.00"})
        self.assertEqual(st, 201, late_price)
        st, legacy_decision = self.owner.json("POST",
            f"/api/purchase-requests/{legacy_request['request']['id']}/decision", {
                "action": "approve", "comment": "approved",
                "items": [{"material_id": legacy_material["id"], "qty": "2"}]})
        self.assertEqual(st, 200, legacy_decision)
        self.assertIsNone(legacy_decision["request"]["lines"][0]["planned_price_kop"])


    def test_supplier_registry_is_company_scoped_and_price_history_is_empty_until_receipt(self):
        st, created = self.owner.json("POST", "/api/suppliers", {
            "name": "  ООО Тест-Снаб  ", "inn": "1234567890",
            "contact_name": "Иван", "phone": "+7 900 000-00-00"})
        self.assertEqual(st, 201, created)
        supplier_id = created["supplier"]["id"]
        st, duplicate = self.owner.json("POST", "/api/suppliers", {"name": "ооо   тест-снаб"})
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["supplier"]["id"], supplier_id)
        st, suppliers = self.owner.json("GET", "/api/suppliers")
        self.assertEqual(st, 200, suppliers)
        listed = next(x for x in suppliers["suppliers"] if x["id"] == supplier_id)
        self.assertEqual(listed["inn"], "1234567890")
        self.assertEqual(listed["order_count"], 0)
        st, history = self.owner.json("GET", f"/api/suppliers/{supplier_id}/price-history")
        self.assertEqual(st, 200, history)
        self.assertEqual(history["prices"], [])
        st, invalid = self.owner.json("POST", "/api/suppliers", {"name": "Ошибочный ИНН", "inn": "12345"})
        self.assertEqual(st, 400, invalid)
        st, _ = self.foreman.json("GET", "/api/suppliers")
        self.assertEqual(st, 403)


    def test_purchase_documents_are_verified_immutable_and_hidden_from_project_files(self):
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": f"Материал для накладной {time.time_ns()}", "unit": "шт"})
        self.assertEqual(st, 201, material)
        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": f"purchase-doc-{time.time_ns()}",
            "need_by": "2027-02-01", "comment": "Проверка вложений",
            "items": [{"material_id": material["id"], "qty": "3"}]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        pdf = b"%PDF-1.4\\n1 0 obj<</Type/Catalog>>endobj\\n%%EOF"
        st, uploaded = self.owner.json("POST", f"/api/purchase-requests/{request_id}/files", {
            "filename": "../../накладная.pdf", "mime": "text/plain",
            "doc_type": "waybill", "content_b64": base64.b64encode(pdf).decode("ascii")})
        self.assertEqual(st, 201, uploaded)
        self.assertEqual(uploaded["name"], "накладная.pdf")
        self.assertEqual(uploaded["mime"], "application/pdf")

        st, invalid = self.owner.json("POST", f"/api/purchase-requests/{request_id}/files", {
            "filename": "fake.pdf", "content_b64": base64.b64encode(b"<html>not pdf</html>").decode("ascii")})
        self.assertEqual(st, 400, invalid)
        st, _ = self.foreman.json("POST", f"/api/purchase-requests/{request_id}/files", {
            "filename": "other.pdf", "content_b64": base64.b64encode(pdf).decode("ascii")})
        self.assertEqual(st, 403)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(x for x in listed["requests"] if x["id"] == request_id)
        self.assertEqual(len(request["documents"]), 1)
        self.assertEqual(request["documents"][0]["doc_type"], "waybill")
        self.assertEqual(request["history"][-1]["action"], "document_attached")

        st, files = self.owner.json("GET", "/api/projects/1/files")
        self.assertEqual(st, 200, files)
        self.assertFalse(any(x["id"] == uploaded["file_id"] for x in files["files"]))
        st, body, headers = self.owner.raw("GET", f"/api/files/{uploaded['file_id']}")
        self.assertEqual(st, 200)
        self.assertEqual(body, pdf)
        self.assertEqual(headers.get("Content-Type"), "application/pdf")
        st, _, _ = self.foreman.raw("GET", f"/api/files/{uploaded['file_id']}")
        self.assertEqual(st, 404)
        st, deleted = self.owner.json("DELETE", f"/api/files/{uploaded['file_id']}")
        self.assertEqual(st, 409, deleted)

        db = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE purchase_documents SET doc_type='invoice' WHERE file_id=?",
                           (uploaded["file_id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM purchase_documents WHERE file_id=?", (uploaded["file_id"],))
        finally:
            db.close()


    def test_delivery_transport_cost_is_allocated_once_and_added_to_material_cost(self):
        suffix = str(time.time_ns())
        first_name = f"Материал А доставка {suffix}"
        second_name = f"Материал Б доставка {suffix}"
        st, first = self.owner.json("POST", "/api/projects/1/materials", {
            "name": first_name, "unit": "шт"})
        self.assertEqual(st, 201, first)
        st, second = self.owner.json("POST", "/api/projects/1/materials", {
            "name": second_name, "unit": "шт"})
        self.assertEqual(st, 201, second)
        for material_name in (first_name, second_name):
            st, planned = self.owner.json("POST", "/api/price-book", {
                "name": material_name, "unit": "шт", "price": "90.00"})
            self.assertEqual(st, 201, planned)
        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": f"purchase-freight-{suffix}",
            "need_by": "2027-02-01", "comment": "Общая доставка двух материалов",
            "items": [
                {"material_id": first["id"], "qty": "3"},
                {"material_id": second["id"], "qty": "1"},
            ]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        lines = created["request"]["lines"]
        st, approved = self.owner.json("POST", f"/api/purchase-requests/{request_id}/decision", {
            "action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH", f"/api/purchase-requests/{request_id}/order", {
            "supplier": "ООО Транспортный тест", "order_number": f"FRT-{suffix}",
            "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        # Два частичных прихода одной позиции и вторая позиция входят в одну физическую доставку.
        for line, qty, request_key in (
            (lines[0], "1", "freight-receipt-a1"),
            (lines[0], "1", "freight-receipt-a2"),
            (lines[1], "1", "freight-receipt-b1"),
        ):
            st, received = self.owner.json("POST", f"/api/purchase-requests/{request_id}/receive", {
                "line_id": line["id"], "qty": qty, "price": "100",
                "request_id": request_key, "delivery_ref": "TRUCK-SHARED-01"})
            self.assertEqual(st, 201, received)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(x for x in listed["requests"] if x["id"] == request_id)
        self.assertEqual(len(request["deliveries"]), 1)
        delivery = request["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 3)
        self.assertEqual(delivery["status"], "open")
        st, _ = self.foreman.json("POST", f"/api/purchase-deliveries/{delivery['id']}/allocate", {
            "transport_cost": "10.00"})
        self.assertEqual(st, 403)

        st, allocated = self.owner.json("POST", f"/api/purchase-deliveries/{delivery['id']}/allocate", {
            "transport_cost": "10.00"})
        self.assertEqual(st, 200, allocated)
        self.assertEqual(sum(x["transport_cost_kop"] for x in allocated["allocations"]), 1000)
        self.assertEqual([x["transport_cost_kop"] for x in allocated["allocations"]], [334, 333, 333])
        with sqlite3.connect(self.db) as db:
            freight_events = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery["id"],)).fetchall()
        self.assertEqual([row[0] for row in freight_events], [334, 333, 333])

        st, repeated = self.owner.json("POST", f"/api/purchase-deliveries/{delivery['id']}/allocate", {
            "transport_cost": "10.00"})
        self.assertEqual(st, 200, repeated)
        self.assertTrue(repeated["idempotent"])
        st, changed = self.owner.json("POST", f"/api/purchase-deliveries/{delivery['id']}/allocate", {
            "transport_cost": "11.00"})
        self.assertEqual(st, 409, changed)
        st, late_receipt = self.owner.json("POST", f"/api/purchase-requests/{request_id}/receive", {
            "line_id": lines[0]["id"], "qty": "1", "price": "100",
            "request_id": "freight-receipt-late", "delivery_ref": "TRUCK-SHARED-01"})
        self.assertEqual(st, 409, late_receipt)

        st, materials = self.owner.json("GET", "/api/projects/1/materials")
        self.assertEqual(st, 200, materials)
        first_row = next(x for x in materials["materials"] if x["id"] == first["id"])
        second_row = next(x for x in materials["materials"] if x["id"] == second["id"])
        self.assertEqual(first_row["transport_kop"], 667)
        self.assertEqual(second_row["transport_kop"], 333)
        self.assertEqual(first_row["purchased_kop"], 20667)
        self.assertEqual(second_row["purchased_kop"], 10333)

        # Распределённая доставка должна войти в межобъектную оценку,
        # а не потеряться между закупкой и складским перемещением.
        st, destination = self.owner.json("POST", "/api/projects", {
            "name": f"Объект-получатель доставки {suffix}",
            "address": "Тестовый адрес",
        })
        self.assertIn(st, (200, 201), destination)
        st, transfer = self.owner.json("POST", "/api/projects/1/stock-transfers", {
            "destination_project_id": destination["id"],
            "material_id": first["id"], "qty": "1",
            "request_id": f"freight-transfer-{suffix}",
            "comment": "Проверка переноса полной себестоимости с доставкой",
        })
        self.assertEqual(st, 201, transfer)
        self.assertEqual(transfer["unit_cost_kop"], 10334)
        self.assertEqual(transfer["total_cost_kop"], 10334)
        st, received_transfer = self.owner.json(
            "POST", "/api/stock-transfers/" + str(transfer["id"]) + "/receive")
        self.assertEqual(st, 200, received_transfer)
        st, destination_materials = self.owner.json(
            "GET", "/api/projects/" + str(destination["id"]) + "/materials")
        self.assertEqual(st, 200, destination_materials)
        moved_material = next(
            row for row in destination_materials["materials"] if row["name"] == first_name)
        self.assertEqual(moved_material["balance_milli"], 1000)
        self.assertEqual(moved_material["transferred_in_kop"], 10334)
        self.assertEqual(moved_material["purchased_kop"], 0)

        st, supplier_history = self.owner.json(
            "GET", f"/api/suppliers/{request['supplier_id']}/price-history")
        self.assertEqual(st, 200, supplier_history)
        landed = sorted(x["landed_price_kop"] for x in supplier_history["prices"]
                        if x["purchase_request_id"] == request_id)
        self.assertEqual(landed, [10333, 10333, 10334])
        self.assertEqual(sum(x["transport_cost_kop"] for x in supplier_history["prices"]
                             if x["purchase_request_id"] == request_id), 1000)

        st, analytics = self.owner.json("GET", "/api/procurement/analytics")
        self.assertEqual(st, 200, analytics)
        analytics_first = next(x for x in analytics["rows"]
                               if x["material_name"] == first_name)
        analytics_second = next(x for x in analytics["rows"]
                                if x["material_name"] == second_name)
        self.assertEqual(analytics_first["average_supplier_price_kop"], 10000)
        self.assertEqual(analytics_first["average_landed_price_kop"], 10334)
        self.assertEqual(analytics_second["average_landed_price_kop"], 10333)
        self.assertEqual(analytics_first["last_price_vs_average_kop"], -1)

        st, project_analytics = self.owner.json(
            "GET", "/api/projects/1/procurement/analytics")
        self.assertEqual(st, 200, project_analytics)
        self.assertEqual(project_analytics["summary"]["goods_value_kop"], 30000)
        self.assertEqual(project_analytics["summary"]["transport_cost_kop"], 1000)
        self.assertEqual(project_analytics["summary"]["actual_value_kop"], 31000)
        self.assertEqual(project_analytics["summary"]["receipt_count"], 3)
        self.assertEqual(project_analytics["summary"]["planned_value_kop"], 27000)
        self.assertEqual(project_analytics["summary"]["variance_kop"], 4000)
        project_first = next(x for x in project_analytics["rows"]
                             if x["material_name"] == first_name)
        self.assertEqual(project_first["variance_kop"], 2667)
        st, _ = self.foreman.json("GET", "/api/projects/1/procurement/analytics")
        self.assertEqual(st, 403)
        st, missing_project = self.owner.json("GET", "/api/projects/999999/procurement/analytics")
        self.assertEqual(st, 404, missing_project)

        db = sqlite3.connect(self.db)
        try:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM stock_moves WHERE material_id IN (?,?)",
                (first["id"], second["id"])).fetchone()[0], 3)
            self.assertEqual(db.execute(
                "SELECT SUM(transport_cost_kop) FROM purchase_delivery_allocations WHERE delivery_id=?",
                (delivery["id"],)).fetchone()[0], 1000)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE purchase_delivery_allocations SET transport_cost_kop=0 WHERE delivery_id=?",
                           (delivery["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM purchase_delivery_allocations WHERE delivery_id=?", (delivery["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE purchase_deliveries SET transport_cost_kop=0 WHERE id=?",
                           (delivery["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM purchase_deliveries WHERE id=?", (delivery["id"],))
        finally:
            db.close()

    def test_freight_allocation_breaks_equal_remainders_by_receipt_id(self):
        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал равных остатков фрахта " + suffix, "unit": "шт"})
        self.assertEqual(st, 201, material)

        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "equal-remainder-freight-" + suffix,
            "need_by": "2027-02-01", "comment": "Проверка разрешения равных остатков",
            "items": [{"material_id": material["id"], "qty": "3"}]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line = created["request"]["lines"][0]

        st, approved = self.owner.json(
            "POST", f"/api/purchase-requests/{request_id}/decision",
            {"action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json(
            "PATCH", f"/api/purchase-requests/{request_id}/order",
            {"supplier": "ООО Равные остатки", "order_number": "TIE-" + suffix,
             "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        for index in range(1, 4):
            st, received = self.owner.json(
                "POST", f"/api/purchase-requests/{request_id}/receive",
                {"line_id": line["id"], "qty": "1", "price": "1.00",
                 "request_id": f"tie-freight-{index}-{suffix}",
                 "delivery_ref": "TIE-TRUCK-" + suffix})
            self.assertEqual(st, 201, received)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(row for row in listed["requests"] if row["id"] == request_id)
        self.assertEqual(len(request["deliveries"]), 1)
        delivery = request["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 3)

        st, allocated = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.01"})
        self.assertEqual(st, 200, allocated)
        # Three equal weights produce equal remainders. The one residual kopeck
        # must go to the lowest receipt id, independent of incidental ordering.
        receipt_ids = [row["receipt_id"] for row in allocated["allocations"]]
        self.assertEqual(receipt_ids, sorted(receipt_ids))
        self.assertEqual(
            [row["transport_cost_kop"] for row in allocated["allocations"]],
            [1, 0, 0])
        self.assertEqual(
            sum(row["transport_cost_kop"] for row in allocated["allocations"]), 1)

        with sqlite3.connect(self.db) as db:
            persisted = db.execute(
                "SELECT receipt_id, transport_cost_kop "
                "FROM purchase_delivery_allocations WHERE delivery_id=? ORDER BY receipt_id",
                (delivery["id"],)).fetchall()
            freight_events = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery["id"],)).fetchall()
            delivery_state = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery["id"],)).fetchone()
        self.assertEqual([row[1] for row in persisted], [1, 0, 0])
        self.assertEqual([row[0] for row in freight_events], [1, 0, 0])
        self.assertEqual(delivery_state, ("allocated", 1))

    def test_freight_allocation_falls_back_to_quantity_when_all_receipt_values_round_to_zero(self):
        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал нулевой округлённой стоимости для фрахта " + suffix, "unit": "шт"})
        self.assertEqual(st, 201, material)

        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "zero-value-freight-" + suffix,
            "need_by": "2027-02-01", "comment": "Проверка распределения по количеству",
            "items": [{"material_id": material["id"], "qty": "0.006"}]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line = created["request"]["lines"][0]

        st, approved = self.owner.json(
            "POST", f"/api/purchase-requests/{request_id}/decision",
            {"action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json(
            "PATCH", f"/api/purchase-requests/{request_id}/order",
            {"supplier": "ООО Нулевая округлённая стоимость", "order_number": "ZERO-" + suffix,
             "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        receipts = []
        for index, qty in enumerate(("0.001", "0.002", "0.003"), start=1):
            st, received = self.owner.json(
                "POST", f"/api/purchase-requests/{request_id}/receive",
                {"line_id": line["id"], "qty": qty, "price": "0.01",
                 "request_id": f"zero-freight-{index}-{suffix}",
                 "delivery_ref": "ZERO-VALUE-TRUCK-" + suffix})
            self.assertEqual(st, 201, received)
            receipts.append(received)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(row for row in listed["requests"] if row["id"] == request_id)
        self.assertEqual(len(request["deliveries"]), 1)
        delivery = request["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 3)

        # Each receipt's goods value rounds to zero kopecks:
        # (1, 2, 3 milli-units) * 1 kopeck / 1000.
        with sqlite3.connect(self.db) as db:
            receipt_values = db.execute(
                "SELECT qty_milli, price_kop, "
                "((qty_milli * price_kop + 500) / 1000) "
                "FROM purchase_receipts WHERE delivery_id=? ORDER BY id",
                (delivery["id"],)).fetchall()
        self.assertEqual(receipt_values, [(1, 1, 0), (2, 1, 0), (3, 1, 0)])

        st, allocated = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "1.01"})
        self.assertEqual(st, 200, allocated)
        # With all rounded goods-value weights at zero, use quantities 1:2:3.
        # Largest-remainder allocation of 101 kopecks is 17 / 34 / 50.
        expected = [17, 34, 50]
        self.assertEqual(
            [row["transport_cost_kop"] for row in allocated["allocations"]],
            expected)
        self.assertEqual(sum(expected), 101)

        with sqlite3.connect(self.db) as db:
            persisted = db.execute(
                "SELECT pr.qty_milli, pr.price_kop, a.transport_cost_kop "
                "FROM purchase_receipts pr "
                "JOIN purchase_delivery_allocations a ON a.receipt_id=pr.id "
                "WHERE a.delivery_id=? ORDER BY pr.id", (delivery["id"],)).fetchall()
            freight_events = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery["id"],)).fetchall()
            delivery_state = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery["id"],)).fetchone()
        self.assertEqual([row[0] for row in persisted], [1, 2, 3])
        self.assertEqual([row[1] for row in persisted], [1, 1, 1])
        self.assertEqual([row[2] for row in persisted], expected)
        self.assertEqual([row[0] for row in freight_events], expected)
        self.assertEqual(delivery_state, ("allocated", 101))

    def test_freight_allocation_uses_actual_value_weights_across_partial_receipts(self):
        suffix = str(time.time_ns())[-12:]
        material_name = "Материал для взвешенного фрахта " + suffix
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": material_name, "unit": "шт"})
        self.assertEqual(st, 201, material)

        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "purchase-weight-" + suffix,
            "need_by": "2027-02-01", "comment": "Проверка весового распределения фрахта",
            "items": [{"material_id": material["id"], "qty": "3"}]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line = created["request"]["lines"][0]

        st, approved = self.owner.json(
            "POST", f"/api/purchase-requests/{request_id}/decision",
            {"action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json(
            "PATCH", f"/api/purchase-requests/{request_id}/order",
            {"supplier": "ООО Проверка весов", "order_number": "WGT-" + suffix,
             "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        # Три частичные приёмки одной позиции имеют разную фактическую стоимость:
        # 100, 200 и 400 рублей. Фрахт 10 рублей распределяется пропорционально
        # стоимости приёмок, а остаточные копейки — методом наибольших остатков.
        receipts = []
        for index, price in enumerate(("100", "200", "400"), start=1):
            st, received = self.owner.json(
                "POST", f"/api/purchase-requests/{request_id}/receive",
                {"line_id": line["id"], "qty": "1", "price": price,
                 "request_id": f"weight-receipt-{index}-{suffix}",
                 "delivery_ref": "WEIGHTED-TRUCK-" + suffix})
            self.assertEqual(st, 201, received)
            receipts.append(received)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(row for row in listed["requests"] if row["id"] == request_id)
        self.assertEqual(len(request["deliveries"]), 1)
        delivery = request["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 3)

        st, allocated = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "10.00"})
        self.assertEqual(st, 200, allocated)
        self.assertEqual(
            [row["transport_cost_kop"] for row in allocated["allocations"]],
            [143, 286, 571])
        self.assertEqual(
            sum(row["transport_cost_kop"] for row in allocated["allocations"]),
            1000)

        with sqlite3.connect(self.db) as db:
            persisted = db.execute(
                "SELECT receipt_id, transport_cost_kop FROM purchase_delivery_allocations "
                "WHERE delivery_id=? ORDER BY receipt_id", (delivery["id"],)).fetchall()
            freight_events = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery["id"],)).fetchall()
            delivery_state = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery["id"],)).fetchone()
        self.assertEqual([row[1] for row in persisted], [143, 286, 571])
        self.assertEqual([row[0] for row in freight_events], [143, 286, 571])
        self.assertEqual(delivery_state, ("allocated", 1000))

    def test_versioned_schema_migration_journal_is_created_once_and_rejects_future_version(self):
        db_path = Path(self.tmp) / "schema_migration_journal.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            # Старый формат: актуальные на тот момент таблицы, но журнала версий ещё нет.
            conn.executescript(server.SCHEMA)
            server.ensure_columns(conn)
            conn.execute("INSERT INTO companies (id, name) VALUES (1, 'Test company')")
            conn.execute(
                "INSERT INTO users (id, company_id, username, name, role, salt, password_hash) "
                "VALUES (1, 1, 'migration-owner', 'Owner', 'owner', 'salt', 'hash')")
            conn.execute(
                "INSERT INTO projects (id, company_id, name) VALUES (1, 1, 'Test project')")
            conn.execute(
                "INSERT INTO materials (id, company_id, project_id, name, unit, created_at) "
                "VALUES (1, 1, 1, 'Cement', 'bag', '2026-01-01')")
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) "
                "VALUES ('legacy-plaintext-session', 1, '2026-01-01', '2999-01-01')")
            conn.commit()
            self.assertIsNone(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='project_expenses'"
            ).fetchone())

            server.apply_schema_migrations(conn)
            rows = conn.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
            self.assertEqual([(row["version"], row["name"]) for row in rows],
                             [(1, "legacy_schema_baseline"), (2, "project_expenses_ledger"),
                              (3, "customer_advance_ledger"),
                              (4, "customer_advance_allocation_reversals"),
                              (5, "session_token_hash"), (6, "stock_cost_events"),
                              (7, "stock_inventory_adjustments"),
                              (8, "executive_documents"), (9, "executive_document_versions"),
                              (10, "aook_structured_payload"), (11, "construction_journals"),
                              (12, "construction_journal_title_versions"),
                              (13, "normative_rate_codes"),
                              (14, "c13_4_stable_identifiers"),
                              (15, "construction_journal_participants"),
                              (16, "journal_participant_authority_files"),
                              (17, "executive_document_internal_uuid"),
                              (18, "section6_import_storage")])
            self.assertIsNotNone(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='project_expenses'"
            ).fetchone())
            for table in ("customer_advances", "customer_advance_allocations", "customer_advance_refunds",
                          "customer_advance_allocation_reversals", "stock_cost_events",
                          "stock_inventory_adjustments", "executive_documents",
                          "executive_document_events", "executive_document_versions",
                          "construction_object_identifier_versions",
                          "construction_journal_participants", "section6_imports",
                          "section6_import_events"):
                self.assertIsNotNone(conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone())

            session_columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
            self.assertIn("token_hash", session_columns)
            self.assertNotIn("token", session_columns)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

            participant_columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(construction_journal_participants)")}
            self.assertIn("authority_file_id", participant_columns)
            self.assertIn("authority_file_snapshot_json", participant_columns)
            executive_document_columns = {row["name"] for row in conn.execute(
                "PRAGMA table_info(executive_documents)")}
            self.assertIn("internal_uuid", executive_document_columns)

            # Стоимостной регистр пуст после миграции: историческая себестоимость
            # не реконструируется и не подставляется автоматически.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_cost_events").fetchone()[0], 0)
            event_id = conn.execute(
                "INSERT INTO stock_cost_events (company_id, project_id, material_id, event_type, "
                "qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop, effective_at, recorded_at, "
                "source_type, source_id, request_key, actor_id, actor_name_snapshot) "
                "VALUES (1, 1, 1, 'receipt', 1000, 0, 2500, '2026-01-02T00:00:00Z', "
                "'2026-01-03T00:00:00Z', 'test_receipt', 1, 'migration-test-receipt', 1, 'Owner')"
            ).lastrowid
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE stock_cost_events SET cost_delta_kop=0 WHERE id=?", (event_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM stock_cost_events WHERE id=?", (event_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO stock_cost_events (company_id, project_id, material_id, event_type, "
                    "qty_delta_milli, unknown_qty_delta_milli, cost_delta_kop, effective_at, recorded_at, "
                    "source_type, source_id, request_key) "
                    "VALUES (1, 1, 1, 'receipt', 1000, 1500, NULL, '2026-01-02', '2026-01-03', "
                    "'invalid', 2, 'migration-test-invalid')"
                )
            adjustment_id = conn.execute(
                "INSERT INTO stock_inventory_adjustments "
                "(company_id, project_id, material_id, balance_before_milli, counted_qty_milli, "
                "qty_delta_milli, known_cost_delta_kop, unknown_qty_delta_milli, reason, request_id, "
                "request_fingerprint, actor_id, actor_name_snapshot, created_at) "
                "VALUES (1, 1, 1, 0, 1000, 1000, NULL, 1000, 'migration test', "
                "'migration-inventory-01', 'fingerprint', 1, 'Owner', '2026-01-03T00:00:00Z')"
            ).lastrowid
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE stock_inventory_adjustments SET reason='changed' WHERE id=?",
                    (adjustment_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "DELETE FROM stock_inventory_adjustments WHERE id=?", (adjustment_id,))

            # Повторный запуск не добавляет повторные записи и не меняет даты применения.
            applied_at = conn.execute(
                "SELECT applied_at FROM schema_migrations WHERE version=2").fetchone()[0]
            server.apply_schema_migrations(conn)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM schema_migrations").fetchone()[0],
                len(server.SCHEMA_MIGRATIONS))
            self.assertEqual(conn.execute(
                "SELECT applied_at FROM schema_migrations WHERE version=2").fetchone()[0],
                applied_at)

            # Нельзя молча открыть базу, мигрированную более новой версией приложения.
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (99,'future','2026-12-29')")
            conn.commit()
            with self.assertRaises(RuntimeError):
                server.apply_schema_migrations(conn)
        finally:
            conn.close()



    def test_customer_advance_receipt_allocation_refund_and_invoice_reconciliation(self):
        st, baseline_project = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(st, 200, baseline_project)
        baseline_paid_kop = baseline_project["paid_kop"]
        baseline_debt_kop = baseline_project["debt_kop"]
        st, baseline_payment_ledger = self.owner.json("GET", "/api/projects/1/payment-ledger")
        self.assertEqual(st, 200, baseline_payment_ledger)
        baseline_ledger_totals = baseline_payment_ledger["totals"]
        report_id, doc_ids, docs = self._accepted_report_and_docs("advance-ledger")
        invoice = next(d for d in docs if d["kind"] == "invoice")
        self.assertEqual(invoice["total_kop"], 100000)
        for invalid_amount in (1000.9, True, 1000000000001):
            st, invalid = self.owner.json("POST", "/api/projects/1/customer-advances", {
                "request_id": "advance-invalid-" + str((1, 2, 3)[(1000.9, True, 1000000000001).index(invalid_amount)]),
                "amount_kop": invalid_amount, "receipt_date": "2027-03-10"})
            self.assertEqual(st, 400, invalid)

        receipt_body = {
            "request_id": "advance-receipt-0001", "amount": "700",
            "receipt_date": "2027-03-10", "method": "bank", "comment": "Аванс по договору",
        }
        st, receipt = self.owner.json("POST", "/api/projects/1/customer-advances", receipt_body)
        self.assertEqual(st, 201, receipt)
        advance_id = receipt["id"]
        self.assertEqual(receipt["available_kop"], 70000)

        # Даже в пределах одной компании аванс нельзя зачесть в счёт другого объекта.
        st, other_project = self.owner.json("POST", "/api/projects", {
            "name": "Другой объект для проверки аванса", "address": "Тестовый адрес"})
        self.assertEqual(st, 201, other_project)
        db_scope = sqlite3.connect(self.db)
        try:
            cur_batch = db_scope.execute(
                "INSERT INTO doc_batches (project_id, request_id, created_at) VALUES (?,?,?)",
                (other_project["id"], "advance-cross-project-batch", "2027-03-10T00:00:00Z"))
            cur_invoice = db_scope.execute(
                "INSERT INTO documents (batch_id, company_id, project_id, kind, number, total_kop, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (cur_batch.lastrowid, 1, other_project["id"], "invoice",
                 "CROSS-PROJECT-ADVANCE-001", 10000, "2027-03-10T00:00:00Z"))
            foreign_project_invoice_id = cur_invoice.lastrowid
            db_scope.commit()
        finally:
            db_scope.close()
        st, cross_project = self.owner.json(
            "POST", f"/api/customer-advances/{advance_id}/allocations", {
                "request_id": "advance-cross-proj-01",
                "invoice_document_id": foreign_project_invoice_id,
                "amount": "1", "allocated_date": "2027-03-10"})
        self.assertEqual(st, 404, cross_project)
        st, after_receipt = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(st, 200, after_receipt)
        self.assertEqual(after_receipt["paid_kop"], baseline_paid_kop)
        self.assertEqual(after_receipt["customer_advance_available_kop"], 70000)
        st, archive_blocked = self.owner.json("POST", "/api/projects/1/archive", {
            "reason": "Проверка незачтённого аванса"})
        self.assertEqual(st, 409, archive_blocked)
        self.assertIn("unallocated_customer_advance",
                      [item["code"] for item in archive_blocked.get("blockers", [])])

        # Потерянный ответ не должен создавать повторное поступление.
        st, duplicate = self.owner.json("POST", "/api/projects/1/customer-advances", receipt_body)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        st, conflict = self.owner.json("POST", "/api/projects/1/customer-advances", {
            **receipt_body, "amount": "701"})
        self.assertEqual(st, 409, conflict)

        st, ledger = self.owner.json("GET", "/api/projects/1/customer-advances")
        self.assertEqual(st, 200, ledger)
        self.assertEqual(ledger["received_total_kop"], 70000)
        self.assertEqual(ledger["available_total_kop"], 70000)

        allocation_body = {
            "request_id": "advance-alloc-0001", "invoice_document_id": invoice["id"],
            "amount": "400", "allocated_date": "2027-03-11", "comment": "Частичный зачёт",
        }
        st, allocation = self.owner.json(
            "POST", f"/api/customer-advances/{advance_id}/allocations", allocation_body)
        self.assertEqual(st, 201, allocation)
        self.assertEqual(allocation["paid_kop"], 40000)
        self.assertEqual(allocation["debt_kop"], 60000)
        self.assertEqual(allocation["advance_available_kop"], 30000)
        st, void_allocated_invoice = self.owner.json(
            "POST", f"/api/documents/{invoice['id']}/void", {"reason": "Проверка зачтённого аванса"})
        self.assertEqual(st, 409, void_allocated_invoice)

        st, duplicate_allocation = self.owner.json(
            "POST", f"/api/customer-advances/{advance_id}/allocations", allocation_body)
        self.assertEqual(st, 200, duplicate_allocation)
        self.assertTrue(duplicate_allocation["idempotent"])
        st, conflict_allocation = self.owner.json(
            "POST", f"/api/customer-advances/{advance_id}/allocations", {
                **allocation_body, "amount": "401"})
        self.assertEqual(st, 409, conflict_allocation)

        # Сторно может быть частичным; исходный зачёт остаётся неизменным.
        reversal_body = {
            "request_id": "advance-reversal-0001", "amount": "100",
            "reversal_date": "2027-03-12", "reason": "Ошибочно указан размер зачёта",
        }
        st, reversal = self.owner.json(
            "POST", f"/api/customer-advance-allocations/{allocation['id']}/reverse", reversal_body)
        self.assertEqual(st, 201, reversal)
        self.assertEqual(reversal["paid_kop"], 30000)
        self.assertEqual(reversal["debt_kop"], 70000)
        self.assertEqual(reversal["advance_available_kop"], 40000)
        st, invoice_history = self.owner.json("GET", f"/api/documents/{invoice['id']}/payments")
        self.assertEqual(st, 200, invoice_history)
        self.assertEqual(invoice_history["advance_allocated_kop"], 30000)
        self.assertEqual(invoice_history["advance_allocations"][0]["reversed_kop"], 10000)
        self.assertEqual(invoice_history["advance_allocations"][0]["reversals"], [{
            "amount_kop": 10000, "reversal_date": "2027-03-12",
            "reason": "Ошибочно указан размер зачёта",
        }])
        st, duplicate_reversal = self.owner.json(
            "POST", f"/api/customer-advance-allocations/{allocation['id']}/reverse", reversal_body)
        self.assertEqual(st, 200, duplicate_reversal)
        self.assertTrue(duplicate_reversal["idempotent"])
        st, conflict_reversal = self.owner.json(
            "POST", f"/api/customer-advance-allocations/{allocation['id']}/reverse",
            {**reversal_body, "amount": "101"})
        self.assertEqual(st, 409, conflict_reversal)
        st, excessive_reversal = self.owner.json(
            "POST", f"/api/customer-advance-allocations/{allocation['id']}/reverse", {
                **reversal_body, "request_id": "advance-reversal-0002", "amount": "301"})
        self.assertEqual(st, 400, excessive_reversal)
        st, ledger_after_reversal = self.owner.json("GET", "/api/projects/1/customer-advances")
        self.assertEqual(st, 200, ledger_after_reversal)
        self.assertEqual(ledger_after_reversal["allocated_total_kop"], 30000)
        self.assertEqual(len(ledger_after_reversal["allocation_reversals"]), 1)
        self.assertEqual(ledger_after_reversal["allocations"][0]["amount_kop"], 40000)
        self.assertEqual(ledger_after_reversal["allocations"][0]["net_amount_kop"], 30000)
        st, immutable = self.owner.json("POST", f"/api/customer-advance-allocations/{allocation['id']}/reverse", {
            **reversal_body, "request_id": "advance-reversal-0003", "amount": "1", "reason": ""})
        self.assertEqual(st, 400, immutable)

        # Регистр сторно защищён от физического изменения и удаления на уровне SQLite.
        db_reversal = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                db_reversal.execute(
                    "UPDATE customer_advance_allocation_reversals SET reason='подмена' WHERE id=?",
                    (reversal["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db_reversal.execute(
                    "DELETE FROM customer_advance_allocation_reversals WHERE id=?",
                    (reversal["id"],))
        finally:
            db_reversal.close()

        # SQLite самостоятельно запрещает сумму сторно выше первоначального зачёта.
        db_over_reversal = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                db_over_reversal.execute(
                    "INSERT INTO customer_advance_allocation_reversals "
                    "(company_id, project_id, allocation_id, amount_kop, reversal_date, reason, "
                    "created_by, created_by_name, created_at, request_id, request_fingerprint) "
                    "VALUES (1,1,?,30001,'2027-03-12','Прямой обход API',1,'Владелец',"
                    "'2027-03-12T00:00:00Z','db-over-reversal-0001','fingerprint')",
                    (allocation["id"],))
        finally:
            db_over_reversal.close()

        # Сторно доступно только владельцу.
        st, denied_reversal = self.foreman.json(
            "POST", f"/api/customer-advance-allocations/{allocation['id']}/reverse", {
                **reversal_body, "request_id": "foreman-reversal-0001"})
        self.assertEqual(st, 403, denied_reversal)

        # Обычный платёж учитывает только чистый зачёт после сторно.
        st, payment = self.owner.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "request_id": "advance-direct-pay-01", "amount": "700",
            "paid_date": "2027-03-12", "method": "bank"})
        self.assertEqual(st, 201, payment)
        self.assertEqual(payment["paid_kop"], 100000)
        self.assertEqual(payment["debt_kop"], 0)
        st, overpay = self.owner.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "request_id": "advance-direct-pay-02", "amount": "0.01",
            "paid_date": "2027-03-12", "method": "bank"})
        self.assertEqual(st, 400, overpay)

        st, payment_list = self.owner.json("GET", f"/api/documents/{invoice['id']}/payments")
        self.assertEqual(st, 200, payment_list)
        self.assertEqual(payment_list["direct_paid_kop"], 70000)
        self.assertEqual(payment_list["advance_allocated_kop"], 30000)
        self.assertEqual(payment_list["advance_allocations"][0]["reversed_kop"], 10000)
        self.assertEqual(payment_list["paid_kop"], 100000)
        self.assertEqual(payment_list["debt_kop"], 0)


        # После частичного сторно свободный остаток снова доступен к возврату.
        refund_body = {
            "request_id": "advance-refund-0001", "amount": "400",
            "refund_date": "2027-03-13", "method": "bank", "comment": "Возврат остатка",
        }
        st, refund = self.owner.json(
            "POST", f"/api/customer-advances/{advance_id}/refunds", refund_body)
        self.assertEqual(st, 201, refund)
        self.assertEqual(refund["available_kop"], 0)
        st, excess_refund = self.owner.json(
            "POST", f"/api/customer-advances/{advance_id}/refunds", {
                **refund_body, "request_id": "advance-refund-0002", "amount": "0.01"})
        self.assertEqual(st, 400, excess_refund)

        st, ledger = self.owner.json("GET", "/api/projects/1/customer-advances")
        self.assertEqual(st, 200, ledger)
        self.assertEqual(ledger["received_total_kop"], 70000)
        self.assertEqual(ledger["allocated_total_kop"], 30000)
        self.assertEqual(ledger["refunded_total_kop"], 40000)
        self.assertEqual(ledger["available_total_kop"], 0)

        # Общий журнал разделяет реальные движения денег и внутренние зачёты.
        st, csv_data, csv_headers = self.owner.raw("GET", "/api/projects/1/payment-ledger/export.csv")
        self.assertEqual(st, 200)
        self.assertIn("text/csv", csv_headers.get("Content-Type", ""))
        self.assertIn("attachment;", csv_headers.get("Content-Disposition", ""))
        csv_text = csv_data.decode("utf-8-sig")
        self.assertIn("Поступил аванс заказчика", csv_text)
        self.assertIn("Возврат аванса заказчику", csv_text)
        self.assertIn("Зачёт аванса в счёт", csv_text)
        self.assertIn("Денежное движение", csv_text)
        st, filtered_csv, _ = self.owner.raw(
            "GET", "/api/projects/1/payment-ledger/export.csv?from=2027-03-10&to=2027-03-10")
        self.assertEqual(st, 200)
        self.assertTrue(all(line.startswith("2027-03-10;") for line in
                            filtered_csv.decode("utf-8-sig").splitlines()[1:]))
        st, typed_csv, _ = self.owner.raw(
            "GET", "/api/projects/1/payment-ledger/export.csv?type=advance_allocation")
        self.assertEqual(st, 200)
        typed_rows = typed_csv.decode("utf-8-sig").splitlines()[1:]
        self.assertTrue(typed_rows)
        self.assertTrue(all(line.split(";")[2] == "advance_allocation" for line in typed_rows))
        st, invalid_type, _ = self.owner.raw(
            "GET", "/api/projects/1/payment-ledger/export.csv?type=unknown")
        self.assertEqual(st, 400, invalid_type.decode("utf-8", errors="replace"))
        st, invalid_csv, _ = self.owner.raw(
            "GET", "/api/projects/1/payment-ledger/export.csv?from=2027-03-11&to=2027-03-10")
        self.assertEqual(st, 400, invalid_csv.decode("utf-8", errors="replace"))
        st, _ = self.foreman.json("GET", "/api/projects/1/payment-ledger/export.csv")
        self.assertEqual(st, 403)

        st, payment_ledger = self.owner.json("GET", "/api/projects/1/payment-ledger")
        self.assertEqual(st, 200, payment_ledger)
        totals = payment_ledger["totals"]
        self.assertEqual(totals["direct_paid_kop"],
                         baseline_ledger_totals["direct_paid_kop"] + 70000)
        self.assertEqual(totals["advance_received_kop"],
                         baseline_ledger_totals["advance_received_kop"] + 70000)
        self.assertEqual(totals["cash_received_kop"],
                         baseline_ledger_totals["cash_received_kop"] + 140000)
        self.assertEqual(totals["advance_refunded_kop"],
                         baseline_ledger_totals["advance_refunded_kop"] + 40000)
        self.assertEqual(totals["cash_net_kop"],
                         totals["cash_received_kop"] - totals["advance_refunded_kop"])
        self.assertEqual(totals["advance_allocated_net_kop"],
                         baseline_ledger_totals["advance_allocated_net_kop"] + 30000)
        self.assertEqual(totals["invoice_applied_kop"],
                         baseline_ledger_totals["invoice_applied_kop"] + 100000)
        event_types = {row["event_type"] for row in payment_ledger["rows"]}
        self.assertTrue({"direct_payment", "advance_received", "advance_refund",
                         "advance_allocation", "allocation_reversal"}.issubset(event_types))
        allocation_rows = [row for row in payment_ledger["rows"]
                           if row["event_type"] == "advance_allocation" and row["advance_id"] == advance_id]
        reversal_rows = [row for row in payment_ledger["rows"]
                         if row["event_type"] == "allocation_reversal" and row["advance_id"] == advance_id]
        refund_rows = [row for row in payment_ledger["rows"]
                       if row["event_type"] == "advance_refund" and row["advance_id"] == advance_id]
        self.assertEqual([(row["amount_kop"], row["cash_flow"]) for row in allocation_rows],
                         [(40000, False)])
        self.assertEqual([(row["amount_kop"], row["cash_flow"]) for row in reversal_rows],
                         [(-10000, False)])
        self.assertEqual([(row["amount_kop"], row["cash_flow"]) for row in refund_rows],
                         [(-40000, True)])
        self.assertTrue(all(row["invoice_id"] == invoice["id"] for row in allocation_rows + reversal_rows))

        st, project = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(st, 200, project)
        self.assertEqual(project["paid_kop"], baseline_paid_kop + 100000)
        self.assertEqual(project["debt_kop"], baseline_debt_kop)
        self.assertEqual(project["customer_advance_received_kop"], 70000)
        self.assertEqual(project["customer_advance_allocated_kop"], 30000)
        self.assertEqual(project["customer_advance_refunded_kop"], 40000)
        self.assertEqual(project["customer_advance_available_kop"], 0)

        # Аванс не становится прямой оплатой: это отдельный регистр и отдельный зачёт.
        db = sqlite3.connect(self.db)
        try:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM invoice_payments WHERE document_id=?", (invoice["id"],)
            ).fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM customer_advance_allocations WHERE invoice_document_id=?",
                (invoice["id"],)).fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM customer_advances WHERE id=?", (advance_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE customer_advance_allocations SET amount_kop=1 WHERE advance_id=?",
                           (advance_id,))
            db.rollback()
        finally:
            db.close()

        # Ни гость, ни прораб не могут управлять авансами.
        st, _ = self.foreman.json("GET", "/api/projects/1/customer-advances")
        self.assertEqual(st, 403)
        st, _ = self.foreman.json("POST", "/api/projects/1/customer-advances", {
            "request_id": "advance-foreman-01", "amount": "1", "receipt_date": "2027-03-10"})
        self.assertEqual(st, 403)

    def test_doc_batch_fingerprint_migration_preserves_existing_batches(self):
        # Имитируем базу предыдущей версии: doc_batches существует, но нового
        # столбца request_fingerprint ещё нет. Миграция должна сохранить строки.
        db_path = Path(self.tmp) / "legacy_doc_batches.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(server.SCHEMA)
            conn.execute(
                "INSERT INTO companies (id, name) VALUES (1, 'Старая компания')")
            conn.execute(
                "INSERT INTO projects (id, company_id, name) VALUES (1, 1, 'Старый объект')")
            conn.execute(
                "INSERT INTO doc_batches (id, project_id, request_id, created_at) "
                "VALUES (7, 1, 'legacy-batch-0001', '2026-01-01T00:00:00Z')")
            conn.commit()

            server.ensure_columns(conn)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(doc_batches)")}
            self.assertIn("request_fingerprint", columns)
            migrated = conn.execute(
                "SELECT id, project_id, request_id, created_at, request_fingerprint "
                "FROM doc_batches WHERE id=7").fetchone()
            self.assertEqual(
                tuple(migrated[:4]),
                (7, 1, "legacy-batch-0001", "2026-01-01T00:00:00Z"))
            self.assertIsNone(migrated["request_fingerprint"])

            # Повторный запуск миграции безопасен и не меняет историческую запись.
            server.ensure_columns(conn)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM doc_batches").fetchone()[0], 1)
            self.assertIsNone(conn.execute(
                "SELECT request_fingerprint FROM doc_batches WHERE id=7"
            ).fetchone()["request_fingerprint"])
        finally:
            conn.close()

    def test_legacy_project_files_migrate_for_report_photos_without_data_loss(self):
        db_path = Path(self.tmp) / "legacy_project_files.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(server.SCHEMA)
            conn.execute("INSERT INTO companies (id, name) VALUES (1, 'Старая компания')")
            conn.execute("INSERT INTO projects (id, company_id, name) VALUES (1, 1, 'Старый объект')")
            # Восстанавливаем структуру project_files до привязки фото к отчётам.
            conn.execute("DROP TABLE project_files")
            conn.execute("""
                CREATE TABLE project_files (
                    id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES projects(id),
                    company_id INTEGER NOT NULL REFERENCES companies(id),
                    kind TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL, data BLOB NOT NULL,
                    created_by INTEGER, created_at TEXT NOT NULL
                )
            """)
            conn.execute(
                "INSERT INTO project_files (id, project_id, company_id, kind, name, mime, "
                "size_bytes, data, created_by, created_at) "
                "VALUES (9, 1, 1, 'photo', 'old.jpg', 'image/jpeg', 3, ?, 1, '2026-01-01T00:00:00Z')",
                (b"old",))
            conn.commit()

            server.ensure_columns(conn)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(project_files)")}
            self.assertIn("report_id", columns)
            self.assertIn("upload_request_id", columns)
            migrated = conn.execute(
                "SELECT id, project_id, company_id, name, size_bytes, data, report_id, upload_request_id "
                "FROM project_files WHERE id=9").fetchone()
            self.assertEqual(tuple(migrated[:5]), (9, 1, 1, "old.jpg", 3))
            self.assertEqual(migrated["data"], b"old")
            self.assertIsNone(migrated["report_id"])
            self.assertIsNone(migrated["upload_request_id"])
            index = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='ix_project_files_report'"
            ).fetchone()
            self.assertIsNotNone(index)

            server.ensure_columns(conn)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM project_files").fetchone()[0], 1)
        finally:
            conn.close()

    def test_accepted_report_keeps_estimate_snapshot_after_item_edit(self):
        st, item = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Исходная работа для снимка", "unit": "шт", "qty": "10", "price": "100"})
        self.assertEqual(st, 201, item)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item["id"], "assignee_id": 2,
            "due_date": "2027-03-01", "plan_qty": "10"})
        self.assertEqual(st, 200, task)
        st, report = self.foreman.json("POST", "/api/reports", {
            "task_id": task["id"], "qty": "5", "comment": "Выполнено"})
        self.assertEqual(st, 200, report)
        st, decision = self.owner.json("POST", f"/api/reports/{report['id']}/decision", {
            "action": "accept", "comment": "Принято"})
        self.assertEqual(st, 200, decision)

        # Текущая смета меняется, но уже принятая работа должна остаться
        # с историческими реквизитами и ставкой на дату приёмки.
        st, edited = self.owner.json("PATCH", f"/api/estimate-items/{item['id']}", {
            "name": "Новое наименование", "unit": "м2", "price": "200"})
        self.assertEqual(st, 200, edited)
        st, batch = self.owner.json("POST", "/api/projects/1/documents", {
            "request_id": "snapshot-docs-0001",
            "lines": [{"report_id": report["id"]}]})
        self.assertEqual(st, 200, batch)
        invoice = next(d for d in batch["documents"] if d["kind"] == "invoice")
        self.assertEqual(invoice["total_kop"], 50000)
        st, payload = self.owner.json("GET", f"/api/documents/{invoice['id']}")
        self.assertEqual(st, 200, payload)
        self.assertEqual(len(payload["lines"]), 1)
        line = payload["lines"][0]
        self.assertEqual(line["description"], "Исходная работа для снимка")
        self.assertEqual(line["unit"], "шт")
        self.assertEqual(line["price_kop"], 10000)
        self.assertEqual(line["qty_milli"], 5000)
        self.assertEqual(line["amount_kop"], 50000)

    def test_document_batch_idempotency_rejects_changed_payload(self):
        rid, doc_ids, docs = self._accepted_report_and_docs("idemdoc")
        original = {"request_id": "req- idemdoc-0001".replace(" ", ""),
                    "lines": [{"report_id": rid, "price": "100"}]}
        # Точный повтор возвращает исходную партию без создания новых документов.
        st, repeated = self.owner.json("POST", "/api/projects/1/documents", original)
        self.assertEqual(st, 200, repeated)
        self.assertTrue(repeated["idempotent"])
        self.assertEqual([d["id"] for d in repeated["documents"]], doc_ids)
        # Тот же ключ с другой ставкой не должен маскироваться под успешный повтор.
        changed = {**original, "lines": [{"report_id": rid, "price": "101"}]}
        st, conflict = self.owner.json("POST", "/api/projects/1/documents", changed)
        self.assertEqual(st, 409, conflict)
        self.assertIn("request_id", conflict["error"])
        st, project = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(st, 200, project)
        self.assertEqual(len([d for d in project["documents"] if d["id"] in doc_ids]), 2)

    def test_01_payments_partial_paid_and_overpay_blocked(self):
        rid, doc_ids, docs = self._accepted_report_and_docs("pay")
        invoice = [d for d in docs if d["kind"] == "invoice"][0]
        self.assertEqual(invoice["total_kop"], 100000)  # 10 * 100 ₽
        # Дробные JSON-числа и bool нельзя молча усекать до целых копеек.
        for bad_amount in (1000.9, True):
            st, rejected = self.owner.json(
                "POST", f"/api/documents/{invoice['id']}/payments", {
                    "request_id": "pay-invalid-kop-01" if bad_amount is not True else "pay-invalid-kop-02",
                    "amount_kop": bad_amount, "paid_date": "2027-03-02", "method": "bank",
                })
            self.assertEqual(st, 400, rejected)
        st, untouched = self.owner.json("GET", f"/api/documents/{invoice['id']}/payments")
        self.assertEqual(st, 200, untouched)
        self.assertEqual(untouched["paid_kop"], 0)
        self.assertEqual(untouched["payments"], [])

        # Частичная оплата 400 ₽
        payment_body = {"request_id": "pay-request-0001", "amount": "400",
                        "paid_date": "2027-03-02", "method": "bank"}
        st, data = self.owner.json("POST", f"/api/documents/{invoice['id']}/payments", payment_body)
        self.assertEqual(st, 201, data)
        self.assertEqual(data["payment_status"], "partial")
        self.assertEqual(data["debt_kop"], 60000)

        # Потерянный ответ и повторная отправка с тем же ключом не создают вторую оплату.
        st, duplicate = self.owner.json("POST", f"/api/documents/{invoice['id']}/payments", payment_body)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["paid_kop"], 40000)
        self.assertEqual(duplicate["debt_kop"], 60000)

        # Один request_id нельзя использовать для другой суммы.
        conflict_body = {**payment_body, "amount": "401"}
        st, conflict = self.owner.json("POST", f"/api/documents/{invoice['id']}/payments", conflict_body)
        self.assertEqual(st, 409)
        self.assertIn("request_id", conflict["error"])

        # Переплата запрещена
        st, _ = self.owner.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "request_id": "pay-request-0002", "amount": "700", "paid_date": "2027-03-03"})
        self.assertEqual(st, 400)
        # Доплата остатка — полностью оплачен
        st, data = self.owner.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "request_id": "pay-request-0003", "amount": "600",
            "paid_date": "2027-03-04", "method": "cash"})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["payment_status"], "paid")
        self.assertEqual(data["debt_kop"], 0)
        # Прораб оплаты не вносит
        st, _ = self.foreman.json("POST", f"/api/documents/{invoice['id']}/payments", {
            "request_id": "pay-request-0004", "amount": "1", "paid_date": "2027-03-04"})
        self.assertEqual(st, 403)
        # Оплата по акту запрещена
        act = [d for d in docs if d["kind"] == "act"][0]
        st, _ = self.owner.json("POST", f"/api/documents/{act['id']}/payments", {
            "request_id": "pay-request-0005", "amount": "1", "paid_date": "2027-03-04"})
        self.assertEqual(st, 400)
        type(self).paid_invoice_id = invoice["id"]

    def test_02_void_frees_volume_and_blocks_paid_invoice(self):
        # Счёт с оплатой аннулировать нельзя
        st, _ = self.owner.json("POST", f"/api/documents/{self.paid_invoice_id}/void",
                                {"reason": "ошибка"})
        self.assertEqual(st, 409)
        # Сохраняем исходные сводки: в этом тестовом классе уже есть ранее
        # выставленный и полностью оплаченный счёт из test_01.
        st, before = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(st, 200, before)
        baseline_invoiced = before["invoiced_total_kop"]
        baseline_paid = before["paid_kop"]
        baseline_debt = before["debt_kop"]

        # Свежий пакет без оплат аннулируется целиком, объём освобождается
        rid, doc_ids, docs = self._accepted_report_and_docs("void")
        st, data = self.owner.json("POST", f"/api/documents/{doc_ids[0]}/void",
                                   {"reason": "Неверная ставка"})
        self.assertEqual(st, 200, data)
        st, proj = self.owner.json("GET", "/api/projects/1")
        report = [r for r in proj["reports"] if r["id"] == rid][0]
        self.assertEqual(report["invoiced_milli"], 0)
        voided = [d for d in proj["documents"] if d["id"] in doc_ids]
        self.assertTrue(all(d["status"] == "voided" for d in voided))
        # Аннулирование не меняет агрегаты ранее существовавших действующих документов.
        self.assertEqual(proj["invoiced_total_kop"], baseline_invoiced)
        self.assertEqual(proj["paid_kop"], baseline_paid)
        self.assertEqual(proj["debt_kop"], baseline_debt)
        st, overview = self.owner.json("GET", "/api/overview")
        self.assertEqual(st, 200, overview)
        overview_project = next(p for p in overview["projects"] if p["id"] == 1)
        self.assertEqual(overview_project["invoiced_total_kop"], baseline_invoiced)
        self.assertEqual(overview_project["paid_kop"], baseline_paid)
        self.assertEqual(overview_project["debt_kop"], baseline_debt)
        # Повторное выставление теперь возможно новым запросом
        st, data = self.owner.json("POST", "/api/projects/1/documents", {
            "request_id": "req-void-0002",
            "lines": [{"report_id": rid, "price": "100"}]})
        self.assertEqual(st, 200, data)
        # Новый действующий счёт увеличивает начисления и долг ровно на свою сумму.
        st, reissued = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(st, 200, reissued)
        self.assertEqual(reissued["invoiced_total_kop"], baseline_invoiced + 100000)
        self.assertEqual(reissued["paid_kop"], baseline_paid)
        self.assertEqual(reissued["debt_kop"], baseline_debt + 100000)
        st, overview = self.owner.json("GET", "/api/overview")
        self.assertEqual(st, 200, overview)
        overview_project = next(p for p in overview["projects"] if p["id"] == 1)
        self.assertEqual(overview_project["invoiced_total_kop"], baseline_invoiced + 100000)
        self.assertEqual(overview_project["paid_kop"], baseline_paid)
        self.assertEqual(overview_project["debt_kop"], baseline_debt + 100000)
        # Повторное аннулирование уже аннулированного — конфликт
        st, _ = self.owner.json("POST", f"/api/documents/{doc_ids[0]}/void",
                                {"reason": "ещё раз"})
        self.assertEqual(st, 409)

    def test_03_stock_journal_and_negative_balance_blocked(self):
        st, data = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Цемент М400", "unit": "мешок", "min_qty": "5"})
        self.assertEqual(st, 201, data)
        mid = data["id"]
        # Неверный минимальный остаток — ошибка, а не молчаливый ноль
        st, _ = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Песок", "unit": "т", "min_qty": "abc"})
        self.assertEqual(st, 400)
        # Приход только владельцем
        st, _ = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "move_type": "in", "qty": "10"})
        self.assertEqual(st, 403)
        inbound_body = {"request_id": "stock-in-request-01", "move_type": "in",
                        "qty": "20", "price": "350"}
        st, data = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", inbound_body)
        self.assertEqual(st, 201, data)
        self.assertEqual(data["balance_milli"], 20000)

        # Повторный приход не увеличивает остаток второй раз.
        st, duplicate = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", inbound_body)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["balance_milli"], 20000)
        conflict_body = {**inbound_body, "qty": "21"}
        st, conflict = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", conflict_body)
        self.assertEqual(st, 409)
        self.assertIn("request_id", conflict["error"])

        # Прораб списывает со склада объекта.
        issue_body = {"request_id": "stock-out-request-01", "move_type": "out",
                      "qty": "7", "comment": "фундамент"}
        st, data = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", issue_body)
        self.assertEqual(st, 201, data)
        self.assertEqual(data["balance_milli"], 13000)
        # Повторная отправка расхода не списывает материал второй раз.
        st, duplicate = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", issue_body)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["balance_milli"], 13000)

        # Расход больше остатка запрещён.
        st, _ = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "stock-out-request-02", "move_type": "out", "qty": "99"})
        self.assertEqual(st, 400)

        # Возврат нельзя оформить больше ранее выданного количества.
        st, _ = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "stock-return-request-01", "move_type": "return", "qty": "99"})
        self.assertEqual(st, 400)
        return_body = {"request_id": "stock-return-request-02", "move_type": "return",
                       "qty": "7", "comment": "Возврат остатка"}
        st, data = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", return_body)
        self.assertEqual(st, 201, data)
        self.assertEqual(data["balance_milli"], 20000)
        st, duplicate = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", return_body)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(duplicate["balance_milli"], 20000)
        st, _ = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "stock-return-request-03", "move_type": "return", "qty": "0,001"})
        self.assertEqual(st, 400)

        # Владелец выдаёт материал второму прорабу — получатель фиксируется отдельно.
        st, created = self.owner.json("POST", "/api/users", {
            "username": "stockmate", "name": "Пётр Складской",
            "role": "foreman", "password": "stock123"})
        self.assertEqual(st, 201, created)
        second_foreman_id = created["id"]
        second_foreman = Client(self.base)
        st, _ = second_foreman.login("stockmate", "stock123")
        self.assertEqual(st, 200)

        issue_to_second = {"request_id": "stock-out-other-01", "move_type": "out",
                           "qty": "5", "issued_to_user_id": second_foreman_id,
                           "comment": "Выдача Петру"}
        st, data = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", issue_to_second)
        self.assertEqual(st, 201, data)
        self.assertEqual(data["issued_to_user_id"], second_foreman_id)
        self.assertEqual(data["balance_milli"], 15000)

        # Повтор той же выдачи остаётся идемпотентным; изменение получателя с тем же ключом — конфликт.
        st, duplicate = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", issue_to_second)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        changed_recipient = {**issue_to_second, "issued_to_user_id": self.owner.json("GET", "/api/me")[1]["user"]["id"]}
        st, conflict = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", changed_recipient)
        self.assertEqual(st, 409)

        # Первый прораб не может вернуть выдачу второго, даже если у склада в целом есть остаток.
        forged_return = {"request_id": "stock-return-forged-01", "move_type": "return",
                         "qty": "1", "issued_to_user_id": second_foreman_id}
        st, denied = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", forged_return)
        self.assertEqual(st, 403, denied)

        st, info = second_foreman.json("GET", f"/api/projects/1/materials/{mid}/moves")
        self.assertEqual(st, 200, info)
        self.assertEqual(len(info["open_issues"]), 1)
        self.assertEqual(info["open_issues"][0]["outstanding_milli"], 5000)
        self.assertEqual(info["open_issues"][0]["issued_to_user_id"], second_foreman_id)

        # Нельзя вернуть больше конкретной выдачи; частичный возврат и остаток считаются раздельно.
        st, denied = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "stock-return-other-01", "move_type": "return",
            "qty": "6", "issued_to_user_id": second_foreman_id})
        self.assertEqual(st, 400, denied)
        return_three = {"request_id": "stock-return-other-02", "move_type": "return",
                        "qty": "3", "issued_to_user_id": second_foreman_id}
        st, data = second_foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", return_three)
        self.assertEqual(st, 201, data)
        self.assertEqual(data["balance_milli"], 18000)
        st, duplicate = second_foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", return_three)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        st, info = second_foreman.json("GET", f"/api/projects/1/materials/{mid}/moves")
        self.assertEqual(info["open_issues"][0]["outstanding_milli"], 2000)

        st, data = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "stock-return-other-03", "move_type": "return",
            "qty": "2", "issued_to_user_id": second_foreman_id})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["balance_milli"], 20000)

        # Старые операции без получателя мигрируют в отдельный пул. Его сверяет только владелец.
        db = sqlite3.connect(self.db)
        try:
            db.execute(
                "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, qty_milli, "
                "price_kop, comment, created_by, created_at, request_id, issued_to_user_id) "
                "VALUES (1,1,?,'out',2000,0,'legacy issue',1,'2026-01-01T00:00:00Z',NULL,NULL)",
                (mid,))
            db.commit()
        finally:
            db.close()
        st, info = self.foreman.json("GET", f"/api/projects/1/materials/{mid}/moves")
        self.assertEqual(st, 200, info)
        self.assertEqual(info["open_issues"], [])
        st, denied = self.foreman.json("POST", f"/api/projects/1/materials/{mid}/moves", {
            "request_id": "stock-return-legacy-foreman", "move_type": "return",
            "qty": "1", "issued_to_user_id": "legacy"})
        self.assertEqual(st, 403, denied)

        st, info = self.owner.json("GET", f"/api/projects/1/materials/{mid}/moves")
        self.assertEqual(st, 200, info)
        legacy = next(x for x in info["open_issues"] if x["legacy"])
        self.assertEqual(legacy["outstanding_milli"], 2000)
        legacy_return = {"request_id": "stock-return-legacy-owner", "move_type": "return",
                         "qty": "2", "issued_to_user_id": "legacy"}
        st, data = self.owner.json("POST", f"/api/projects/1/materials/{mid}/moves", legacy_return)
        self.assertEqual(st, 201, data)
        self.assertEqual(data["balance_milli"], 20000)

        st, data = self.owner.json("GET", "/api/projects/1/materials")
        self.assertEqual(st, 200)
        mat = [m for m in data["materials"] if m["id"] == mid][0]
        self.assertEqual(mat["balance_milli"], 20000)
        self.assertFalse(mat["low_stock"])

    def test_stock_reservation_issue_return_release_cycle_preserves_other_reservations(self):
        st, material_data = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал для сквозного теста резервов", "unit": "шт"})
        self.assertEqual(st, 201, material_data)
        material_id = material_data["id"]
        material_path = f"/api/projects/1/materials/{material_id}"

        inbound = {"request_id": "res-cycle-in-01", "move_type": "in",
                   "qty": "12", "price": "100"}
        st, received = self.owner.json("POST", material_path + "/moves", inbound)
        self.assertEqual(st, 201, received)
        self.assertEqual(received["balance_milli"], 12000)

        # Резервирование и выдача из резерва доступны только владельцу.
        st, denied = self.foreman.json("POST", material_path + "/reservations", {
            "request_id": "res-cycle-forbid", "qty": "1"})
        self.assertEqual(st, 403, denied)

        st, reserve_a = self.owner.json("POST", material_path + "/reservations", {
            "request_id": "res-cycle-res-a", "qty": "8", "comment": "Резерв А"})
        self.assertEqual(st, 201, reserve_a)
        st, reserve_b = self.owner.json("POST", material_path + "/reservations", {
            "request_id": "res-cycle-res-b", "qty": "4", "comment": "Резерв Б"})
        self.assertEqual(st, 201, reserve_b)
        reservation_a_id = reserve_a["id"]
        reservation_b_id = reserve_b["id"]

        st, ledger = self.foreman.json("GET", material_path + "/reservations")
        self.assertEqual(st, 200, ledger)
        self.assertEqual(ledger["reserved_milli"], 12000)
        self.assertEqual(ledger["available_milli"], 0)

        # Обычная выдача не может забрать материал, закреплённый за резервами.
        st, blocked = self.foreman.json("POST", material_path + "/moves", {
            "request_id": "res-cycle-ordinary-block", "move_type": "out", "qty": "1"})
        self.assertEqual(st, 400, blocked)
        foreman_id = self.foreman.json("GET", "/api/me")[1]["user"]["id"]
        st, denied = self.foreman.json("POST", f"/api/stock-reservations/{reservation_a_id}/consume", {
            "request_id": "res-cycle-consume-forbid", "qty": "1",
            "issued_to_user_id": foreman_id})
        self.assertEqual(st, 403, denied)

        consume_body = {"request_id": "res-cycle-consume-a1", "qty": "3",
                        "issued_to_user_id": foreman_id, "comment": "Частичная выдача"}
        st, consumed = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation_a_id}/consume", consume_body)
        self.assertEqual(st, 201, consumed)
        self.assertEqual(consumed["consumed_milli"], 3000)
        self.assertEqual(consumed["remaining_milli"], 5000)
        self.assertEqual(consumed["available_milli"], 0)

        # Повтор той же операции идемпотентен; повторное использование ключа с иным payload запрещено.
        st, duplicate = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation_a_id}/consume", consume_body)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["id"], consumed["id"])
        changed_consume = {**consume_body, "qty": "4"}
        st, conflict = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation_a_id}/consume", changed_consume)
        self.assertEqual(st, 409, conflict)

        # Возврат привязан к конкретной выдаче и восстанавливает физический остаток,
        # но не превращает выдачу обратно в фактический расход или новый резерв.
        st, issues = self.foreman.json("GET", material_path + "/moves")
        self.assertEqual(st, 200, issues)
        self.assertEqual(len(issues["open_issues"]), 1)
        issue_id = issues["open_issues"][0]["issue_move_id"]
        return_body = {"request_id": "res-cycle-return-a1", "move_type": "return",
                       "qty": "1", "return_of_move_id": issue_id}
        st, returned = self.foreman.json("POST", material_path + "/moves", return_body)
        self.assertEqual(st, 201, returned)
        self.assertEqual(returned["balance_milli"], 10000)
        st, issues = self.foreman.json("GET", material_path + "/moves")
        self.assertEqual(issues["open_issues"][0]["outstanding_milli"], 2000)

        st, ledger = self.owner.json("GET", material_path + "/reservations")
        self.assertEqual(st, 200, ledger)
        self.assertEqual(ledger["reserved_milli"], 9000)
        self.assertEqual(ledger["available_milli"], 1000)
        reservation_a = next(x for x in ledger["reservations"] if x["id"] == reservation_a_id)
        self.assertEqual(reservation_a["consumed_milli"], 3000)

        # Инвентаризация не может уменьшить физический остаток ниже суммы активных резервов.
        st, blocked = self.owner.json("POST", material_path + "/inventory-adjustments", {
            "request_id": "res-cycle-count-block", "counted_qty": "8",
            "reason": "Проверка ограничения", "comment": "Ниже зарезервированного объёма"})
        self.assertEqual(st, 409, blocked)
        st, ledger = self.owner.json("GET", material_path + "/reservations")
        self.assertEqual(ledger["reserved_milli"], 9000)
        self.assertEqual(ledger["available_milli"], 1000)

        # Освобождение выдаёт свободный остаток обратно в общий пул; операция идемпотентна.
        st, released_a = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation_a_id}/release", {})
        self.assertEqual(st, 200, released_a)
        self.assertEqual(released_a["released_milli"], 5000)
        self.assertEqual(released_a["available_milli"], 6000)
        st, duplicate_release = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation_a_id}/release", {})
        self.assertEqual(st, 200, duplicate_release)
        self.assertTrue(duplicate_release["idempotent"])

        st, issued_from_free = self.foreman.json("POST", material_path + "/moves", {
            "request_id": "res-cycle-ordinary-01", "move_type": "out", "qty": "6"})
        self.assertEqual(st, 201, issued_from_free)
        self.assertEqual(issued_from_free["balance_milli"], 4000)
        st, ledger = self.owner.json("GET", material_path + "/reservations")
        self.assertEqual(ledger["reserved_milli"], 4000)
        self.assertEqual(ledger["available_milli"], 0)

        st, released_b = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation_b_id}/release", {})
        self.assertEqual(st, 200, released_b)
        self.assertEqual(released_b["released_milli"], 4000)
        self.assertEqual(released_b["available_milli"], 4000)
        st, duplicate_release_b = self.owner.json(
            "POST", f"/api/stock-reservations/{reservation_b_id}/release", {})
        self.assertEqual(st, 200, duplicate_release_b)
        self.assertTrue(duplicate_release_b["idempotent"])

        # Полная выдача закрывает резерв, но статус не следует трактовать как фактическое потребление.
        st, reserve_c = self.owner.json("POST", material_path + "/reservations", {
            "request_id": "res-cycle-res-c", "qty": "4"})
        self.assertEqual(st, 201, reserve_c)
        st, consumed_c = self.owner.json(
            "POST", f"/api/stock-reservations/{reserve_c['id']}/consume", {
                "request_id": "res-cycle-consume-c", "qty": "4",
                "issued_to_user_id": foreman_id})
        self.assertEqual(st, 201, consumed_c)
        self.assertEqual(consumed_c["status"], "consumed")
        self.assertEqual(consumed_c["remaining_milli"], 0)
        st, final_ledger = self.owner.json("GET", material_path + "/reservations")
        self.assertEqual(st, 200, final_ledger)
        closed_c = next(x for x in final_ledger["reservations"] if x["id"] == reserve_c["id"])
        self.assertEqual(closed_c["close_reason"], "consumed")
        self.assertEqual(closed_c["consumed_milli"], 4000)
        self.assertEqual(final_ledger["reserved_milli"], 0)
        self.assertEqual(final_ledger["available_milli"], 0)

    def test_stock_purchase_cost_rounds_each_receipt_separately(self):
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Микрозакупка для проверки округления", "unit": "шт"})
        self.assertEqual(st, 201, material)
        mid = material["id"]

        # Каждая строка: 0,001 ед. × 5,00 ₽ = 0,5 копейки,
        # округляется до 1 копейки по правилу half up.
        for index in range(3):
            st, result = self.owner.json(
                "POST", f"/api/projects/1/materials/{mid}/moves", {
                    "request_id": f"stock-rounding-{index:02d}",
                    "move_type": "in", "qty": "0,001", "price": "5,00"})
            self.assertEqual(st, 201, result)

        st, listed = self.owner.json("GET", "/api/projects/1/materials")
        self.assertEqual(st, 200, listed)
        row = next(item for item in listed["materials"] if item["id"] == mid)
        self.assertEqual(row["balance_milli"], 3)
        self.assertEqual(row["purchased_kop"], 3)

    def test_04_legacy_stock_issue_migrates_to_owner_reconciliation_pool(self):
        # Имитируем базу предыдущей версии: stock_moves уже имеет request_id,
        # но ещё не знает получателя. Историческая выдача должна получить NULL,
        # а не быть приписана автору операции задним числом.
        db_path = Path(self.tmp) / "legacy-stock.sqlite3"
        legacy_schema = server.SCHEMA.replace(
            "request_id TEXT, issued_to_user_id INTEGER REFERENCES users(id)",
            "request_id TEXT")
        self.assertNotEqual(legacy_schema, server.SCHEMA)

        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(legacy_schema)
            server.seed(conn)
            cur = conn.execute(
                "INSERT INTO materials (company_id, project_id, name, unit, min_qty_milli, created_at) "
                "VALUES (1,1,'Старый цемент','мешок',0,'2026-01-01T00:00:00Z')")
            material_id = cur.lastrowid
            conn.execute(
                "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, qty_milli, "
                "price_kop, comment, created_by, created_at, request_id) "
                "VALUES (1,1,?,'out',2000,0,'legacy issue',1,'2026-01-02T00:00:00Z',NULL)",
                (material_id,))
            conn.commit()
        finally:
            conn.close()

        proc, base = start_server(db_path, 8892)
        try:
            owner = Client(base)
            st, _ = owner.login("owner", "owner123")
            self.assertEqual(st, 200)
            st, info = owner.json("GET", f"/api/projects/1/materials/{material_id}/moves")
            self.assertEqual(st, 200, info)
            self.assertEqual(len(info["open_issues"]), 1)
            self.assertTrue(info["open_issues"][0]["legacy"])
            self.assertEqual(info["open_issues"][0]["outstanding_milli"], 2000)

            # Только владелец сверяет безымянный старый остаток.
            st, result = owner.json("POST", f"/api/projects/1/materials/{material_id}/moves", {
                "request_id": "legacy-owner-return-01", "move_type": "return",
                "qty": "2", "issued_to_user_id": "legacy"})
            self.assertEqual(st, 201, result)
            self.assertEqual(result["balance_milli"], 0)

            # Сначала назначаем прораба на объект, чтобы проверка возврата
            # дошла до контроля получателя, а не остановилась на членстве.
            st, item = owner.json("POST", "/api/projects/1/estimate/manual", {
                "name": "Проверка старой выдачи", "unit": "шт", "qty": "1", "price": "1"})
            self.assertEqual(st, 201, item)
            st, task = owner.json("POST", "/api/projects/1/tasks", {
                "estimate_item_id": item["id"], "assignee_id": 2,
                "due_date": "2027-01-15", "plan_qty": "1"})
            self.assertEqual(st, 200, task)

            foreman = Client(base)
            st, _ = foreman.login("prorab", "prorab123")
            self.assertEqual(st, 200)
            st, denied = foreman.json("POST", f"/api/projects/1/materials/{material_id}/moves", {
                "request_id": "legacy-foreman-01", "move_type": "return",
                "qty": "1", "issued_to_user_id": "legacy"})
            self.assertEqual(st, 403, denied)

            # После старта новая колонка реально присутствует в старой базе.
            check = sqlite3.connect(db_path)
            try:
                cols = {row[1] for row in check.execute("PRAGMA table_info(stock_moves)")}
                self.assertIn("issued_to_user_id", cols)
                recipient = check.execute(
                    "SELECT issued_to_user_id FROM stock_moves WHERE material_id=? AND move_type='out'",
                    (material_id,)).fetchone()[0]
                self.assertIsNone(recipient)
            finally:
                check.close()
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_stock_return_issue_link_migrates_existing_stock_moves_without_losing_legacy_returns(self):
        # Имитируем базу до появления return_of_move_id, сохраняя выданные и возвращённые объёмы.
        legacy_schema = server.SCHEMA.replace(
            "  reservation_id INTEGER REFERENCES stock_reservations(id),\n"
            "  return_of_move_id INTEGER REFERENCES stock_moves(id)",
            "  reservation_id INTEGER REFERENCES stock_reservations(id)")
        self.assertNotEqual(legacy_schema, server.SCHEMA)

        db_path = Path(self.tmp) / "legacy-return-issue.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(legacy_schema)
            server.seed(conn)
            material = conn.execute(
                "INSERT INTO materials (company_id, project_id, name, unit, min_qty_milli, created_at) "
                "VALUES (1,1,'Материал со старым возвратом','шт',0,'2026-01-01T00:00:00Z')")
            material_id = material.lastrowid
            issue = conn.execute(
                "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, qty_milli, "
                "price_kop, comment, created_by, created_at, request_id, issued_to_user_id) "
                "VALUES (1,1,?,'out',5000,0,'legacy issue',1,'2026-01-02T00:00:00Z',NULL,2)",
                (material_id,))
            issue_id = issue.lastrowid
            conn.execute(
                "INSERT INTO stock_moves (company_id, project_id, material_id, move_type, qty_milli, "
                "price_kop, comment, created_by, created_at, request_id, issued_to_user_id) "
                "VALUES (1,1,?,'return',2000,0,'legacy return',1,'2026-01-03T00:00:00Z',NULL,2)",
                (material_id,))
            conn.commit()
        finally:
            conn.close()

        proc, base = start_server(db_path, 8893)
        try:
            owner = Client(base)
            status, _ = owner.login("owner", "owner123")
            self.assertEqual(status, 200)
            status, ledger = owner.json(
                "GET", f"/api/projects/1/materials/{material_id}/moves")
            self.assertEqual(status, 200, ledger)
            self.assertEqual(len(ledger["open_issues"]), 1)
            self.assertEqual(ledger["open_issues"][0]["issue_move_id"], issue_id)
            self.assertEqual(ledger["open_issues"][0]["returned_milli"], 2000)
            self.assertEqual(ledger["open_issues"][0]["outstanding_milli"], 3000)

            exact_return = owner.json("POST",
                f"/api/projects/1/materials/{material_id}/moves", {
                    "move_type": "return", "qty": "3",
                    "return_of_move_id": issue_id,
                    "request_id": "migrated-exact-return-01",
                })
            self.assertEqual(exact_return[0], 201, exact_return)
            self.assertEqual(exact_return[1]["return_of_move_id"], issue_id)

            check = sqlite3.connect(db_path)
            try:
                columns = {row[1] for row in check.execute("PRAGMA table_info(stock_moves)")}
                self.assertIn("return_of_move_id", columns)
                indexes = {row[1] for row in check.execute("PRAGMA index_list(stock_moves)")}
                self.assertIn("ix_stock_moves_return_issue", indexes)
                stored = check.execute(
                    "SELECT return_of_move_id FROM stock_moves WHERE id=?",
                    (exact_return[1]["id"],)).fetchone()[0]
                self.assertEqual(stored, issue_id)
            finally:
                check.close()
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_05_exports_timesheet_registry_xlsx(self):
        st, data = self.owner.json("POST", "/api/projects/1/time-entries", {
            "user_id": 2, "work_date": "2027-03-05", "minutes": 480, "kind": "vacation"})
        self.assertEqual(st, 201, data)
        st, data = self.owner.json("POST", "/api/projects/1/time-entries", {
            "user_id": 2, "work_date": "2027-03-06", "minutes": 480, "kind": "sick"})
        self.assertEqual(st, 201, data)
        st, raw, headers = self.owner.raw("GET", "/api/projects/1/timesheet/export.csv")
        self.assertEqual(st, 200)
        text = raw.decode("utf-8-sig")
        self.assertIn("Отпуск", text)
        self.assertIn("Больничный", text)
        st, raw, _ = self.owner.raw("GET", "/api/projects/1/documents/export.csv")
        self.assertEqual(st, 200)
        self.assertIn("Аннулирован", raw.decode("utf-8-sig"))
        # XLSX документа (первый выданный акт)
        st, proj = self.owner.json("GET", "/api/projects/1")
        did = [d for d in proj["documents"] if d["status"] == "issued"][0]["id"]
        st, raw, headers = self.owner.raw("GET", f"/api/documents/{did}/export.xlsx")
        self.assertEqual(st, 200)
        self.assertEqual(raw[:2], b"PK")

        # DOCX — редактируемая форма с теми же неизменяемыми снимками документа.
        st, raw, headers = self.owner.raw("GET", f"/api/documents/{did}/export.docx")
        self.assertEqual(st, 200)
        self.assertEqual(raw[:2], b"PK")
        self.assertIn("wordprocessingml.document", headers.get("Content-Type", ""))
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            document_xml = archive.read("word/document.xml").decode("utf-8")
        self.assertIn("АКТ ВЫПОЛНЕННЫХ РАБОТ", document_xml)
        self.assertIn("Сумма прописью", document_xml)
        self.assertIn("ИТОГО", document_xml)

        invoice_id = next(d["id"] for d in proj["documents"]
                          if d["kind"] == "invoice" and d["status"] == "issued")
        st, invoice_raw, _ = self.owner.raw("GET", f"/api/documents/{invoice_id}/export.docx")
        self.assertEqual(st, 200)
        with zipfile.ZipFile(io.BytesIO(invoice_raw)) as archive:
            invoice_xml = archive.read("word/document.xml").decode("utf-8")
        self.assertIn("СЧЁТ НА ОПЛАТУ", invoice_xml)

    def test_05_password_change_and_session_invalidation(self):
        # Отдельный пользователь, чтобы не ломать owner-сессию класса
        st, data = self.owner.json("POST", "/api/users", {
            "username": "v5temp", "name": "Временный", "role": "foreman",
            "password": "temp123"})
        self.assertEqual(st, 201, data)
        tmp = Client(self.base)
        st, _ = tmp.login("v5temp", "temp123")
        self.assertEqual(st, 200)
        st, _ = tmp.json("PATCH", "/api/me/password", {
            "current_password": "wrong", "new_password": "newpass1"})
        self.assertEqual(st, 401)
        old_cookie = tmp.cookie
        st, data = tmp.json("PATCH", "/api/me/password", {
            "current_password": "temp123", "new_password": "newpass1"})
        self.assertEqual(st, 200, data)
        tmp.cookie = old_cookie  # старая сессия должна быть мертва, даже если клиент подставит её снова
        # Старая сессия завершена: /api/me больше не возвращает пользователя
        st, data = tmp.json("GET", "/api/me")
        self.assertEqual(st, 200)
        self.assertIsNone(data.get("user"))
        st, _ = tmp.json("GET", "/api/overview")
        self.assertEqual(st, 401)
        # Вход новым паролем работает, старым — нет
        st, _ = Client(self.base).login("v5temp", "temp123")
        self.assertEqual(st, 401)
        st, _ = Client(self.base).login("v5temp", "newpass1")
        self.assertEqual(st, 200)

    def test_06_host_guard_and_glb_ifc_metadata(self):
        # Чужой Host отклоняется
        st, _, _ = self.owner.raw("GET", "/api/health", headers_extra={"Host": "evil.example.com"})
        self.assertEqual(st, 403)
        # GLB: метаданные без рендера
        st, data = self.owner.json("POST", "/api/projects/1/files", {
            "filename": "house.glb", "mime": "model/gltf-binary",
            "content_b64": base64.b64encode(make_glb()).decode()})
        self.assertEqual(st, 201, data)
        st, info = self.owner.json("GET", f"/api/files/{data['id']}/mesh-info")
        self.assertEqual(st, 200, info)
        self.assertEqual(info["format"], "GLB")
        self.assertFalse(info["rendered"])
        self.assertEqual(info["meshes"], 1)
        self.assertEqual(info["accessors"], 2)
        # IFC: заголовок и счётчики, без рендера
        st, data = self.owner.json("POST", "/api/projects/1/files", {
            "filename": "house.ifc", "mime": "application/octet-stream",
            "content_b64": base64.b64encode(IFC_SAMPLE).decode()})
        self.assertEqual(st, 201, data)
        st, info = self.owner.json("GET", f"/api/files/{data['id']}/mesh-info")
        self.assertEqual(st, 200, info)
        self.assertEqual(info["format"], "IFC")
        self.assertFalse(info["rendered"])
        self.assertEqual(info["ifc_wall"], 1)
        self.assertIn("IFC4", info["file_schema"])

    def test_08_role_access_matrix_core_boundaries(self):
        guest = Client(self.base)
        protected = [
            ("GET", "/api/overview", None),
            ("GET", "/api/projects/1", None),
            ("GET", "/api/team", None),
            ("POST", "/api/projects", {"name": "guest project"}),
            ("POST", "/api/projects/1/estimate/manual",
             {"name": "guest item", "unit": "шт", "qty": "1", "price": "1"}),
            ("POST", "/api/projects/1/tasks",
             {"estimate_item_id": 1, "assignee_id": 2, "due_date": "2027-01-15", "plan_qty": "1"}),
            ("POST", "/api/projects/1/documents", {"request_id": "guest-doc-0001", "lines": []}),
            ("GET", "/api/admin/backup.zip", None),
        ]
        for method, path, body in protected:
            with self.subTest(role="guest", method=method, path=path):
                status, _ = guest.json(method, path, body)
                self.assertEqual(status, 401)

        foreman_denied = [
            ("GET", "/api/overview", None),
            ("GET", "/api/projects/1", None),
            ("GET", "/api/team", None),
            ("POST", "/api/projects", {"name": "foreman project"}),
            ("POST", "/api/projects/1/estimate/manual",
             {"name": "foreman item", "unit": "шт", "qty": "1", "price": "1"}),
            ("POST", "/api/projects/1/tasks",
             {"estimate_item_id": 1, "assignee_id": 2, "due_date": "2027-01-15", "plan_qty": "1"}),
            ("POST", "/api/projects/1/documents", {"request_id": "foreman-doc-0001", "lines": []}),
            ("GET", "/api/admin/backup.zip", None),
        ]
        for method, path, body in foreman_denied:
            with self.subTest(role="foreman", method=method, path=path):
                status, _ = self.foreman.json(method, path, body)
                self.assertEqual(status, 403)

        # Новый сотрудник той же компании, но не назначенный на объект,
        # не получает доступ к scoped endpoints только из-за знания project_id.
        status, created = self.owner.json("POST", "/api/users", {
            "username": "outsider", "name": "Не назначен", "role": "foreman", "password": "outsider123"})
        self.assertEqual(status, 201, created)
        outsider = Client(self.base)
        status, _ = outsider.login("outsider", "outsider123")
        self.assertEqual(status, 200)
        for path in ("/api/projects/1/materials", "/api/projects/1/files",
                     "/api/projects/1/snags", "/api/projects/1/shifts",
                     "/api/projects/1/time-entries"):
            with self.subTest(role="unassigned_foreman", path=path):
                status, _ = outsider.json("GET", path)
                self.assertEqual(status, 403)

        # Назначенный прораб сохраняет доступ к своему рабочему контуру.
        for path in ("/api/projects/1/materials", "/api/projects/1/files",
                     "/api/projects/1/snags", "/api/projects/1/shifts",
                     "/api/projects/1/time-entries"):
            with self.subTest(role="assigned_foreman", path=path):
                status, _ = self.foreman.json("GET", path)
                self.assertEqual(status, 200)

    def test_07_backup_zip_owner_only(self):
        # Файлы объекта хранятся BLOB в SQLite и должны попадать в резервную копию.
        attachment = b"backup attachment payload"
        st, uploaded = self.owner.json("POST", "/api/projects/1/files", {
            "filename": "backup-check.txt", "mime": "text/plain",
            "content_b64": base64.b64encode(attachment).decode("ascii"),
        })
        self.assertEqual(st, 201, uploaded)

        st, raw, headers = self.owner.raw("GET", "/api/admin/backup.zip")
        self.assertEqual(st, 200)
        self.assertEqual(raw[:2], b"PK")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            self.assertIn("crm.sqlite3", archive.namelist())
            self.assertIn("README-BACKUP.txt", archive.namelist())
            restored_path = Path(self.tmp) / "backup-restored.sqlite3"
            restored_path.write_bytes(archive.read("crm.sqlite3"))

        restored = sqlite3.connect(restored_path)
        try:
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(restored.execute("PRAGMA foreign_key_check").fetchall(), [])
            row = restored.execute(
                "SELECT data, size_bytes FROM project_files WHERE id=?", (uploaded["id"],)
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], attachment)
            self.assertEqual(row[1], len(attachment))
        finally:
            restored.close()

        st, _, _ = self.foreman.raw("GET", "/api/admin/backup.zip")
        self.assertEqual(st, 403)


    def test_work_material_norms_are_project_scoped_and_owner_managed(self):
        st, item = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Нормативная работа", "unit": "м2", "qty": "50", "price": "250"})
        self.assertEqual(st, 201, item)
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Цемент для норматива", "unit": "кг"})
        self.assertEqual(st, 201, material)
        path = "/api/projects/1/work-material-norms"
        st, saved = self.owner.json("POST", path, {
            "estimate_item_id": item["id"], "material_id": material["id"],
            "qty_per_unit": "3.25"})
        self.assertEqual(st, 200, saved)
        self.assertEqual(saved["qty_per_unit_milli"], 3250)

        # Повторное сохранение обновляет тот же норматив, а не создаёт дубль.
        st, updated = self.owner.json("POST", path, {
            "estimate_item_id": item["id"], "material_id": material["id"],
            "qty_per_unit": "3.5"})
        self.assertEqual(st, 200, updated)
        self.assertEqual(updated["id"], saved["id"])
        self.assertEqual(updated["qty_per_unit_milli"], 3500)

        st, listing = self.owner.json("GET", path)
        self.assertEqual(st, 200, listing)
        rows = [row for row in listing["norms"] if row["id"] == saved["id"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["work_name"], "Нормативная работа")
        self.assertEqual(rows[0]["material_name"], "Цемент для норматива")
        self.assertEqual(rows[0]["qty_per_unit_milli"], 3500)

        # Прораб может читать нормативы своего объекта, но не менять их.
        st, listing = self.foreman.json("GET", path)
        self.assertEqual(st, 200, listing)
        st, _ = self.foreman.json("POST", path, {
            "estimate_item_id": item["id"], "material_id": material["id"],
            "qty_per_unit": "4"})
        self.assertEqual(st, 403)

        # Нельзя связать работу или материал с другого объекта.
        st, _ = self.owner.json("POST", path, {
            "estimate_item_id": 999999, "material_id": material["id"],
            "qty_per_unit": "1"})
        self.assertEqual(st, 400)
        st, _ = self.owner.json("POST", path, {
            "estimate_item_id": item["id"], "material_id": 999999,
            "qty_per_unit": "1"})
        self.assertEqual(st, 400)
        st, _ = self.owner.json("POST", path, {
            "estimate_item_id": item["id"], "material_id": material["id"],
            "qty_per_unit": "0"})
        self.assertEqual(st, 400)

        st, deleted = self.owner.json("DELETE", f"{path}/{saved['id']}")
        self.assertEqual(st, 200, deleted)
        st, listing = self.owner.json("GET", path)
        self.assertEqual(st, 200)
        self.assertFalse(any(row["id"] == saved["id"] for row in listing["norms"]))


    def test_report_captures_work_date_and_material_usage_snapshot_idempotently(self):
        suffix = str(time.time_ns())[-10:]
        st, item = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Работа с фактическим расходом " + suffix,
            "unit": "м2", "qty": "100", "price": "250"})
        self.assertEqual(st, 201, item)
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Смесь для отчёта " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material)
        norm_path = "/api/projects/1/work-material-norms"
        st, norm = self.owner.json("POST", norm_path, {
            "estimate_item_id": item["id"], "material_id": material["id"],
            "qty_per_unit": "2.5"})
        self.assertEqual(st, 200, norm)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item["id"], "assignee_id": 2,
            "due_date": "2027-03-01", "plan_qty": "100"})
        self.assertEqual(st, 200, task)

        task_status, task_data = self.foreman.json("GET", "/api/my/tasks")
        self.assertEqual(task_status, 200, task_data)
        task_row = next(x for x in task_data["tasks"] if x["id"] == task["id"])
        self.assertEqual(task_row["material_norms"][0]["qty_per_unit_milli"], 2500)

        # Фиксация расхода в отчёте — аналитический факт, а не второе складское списание.
        ledger_status, ledger_before = self.owner.json(
            "GET", f"/api/projects/1/materials/{material['id']}/cost-ledger")
        self.assertEqual(ledger_status, 200, ledger_before)

        payload = {
            "task_id": task["id"], "qty": "10", "comment": "фактический расход",
            "work_date": "2026-12-29", "request_id": "r-mat-" + suffix,
            "material_consumption": [{"material_id": material["id"], "qty": "21.75"}],
        }
        st, report = self.foreman.json("POST", "/api/reports", payload)
        self.assertIn(st, (200, 201), report)
        self.assertFalse(report.get("idempotent", False))

        ledger_status, ledger_after = self.owner.json(
            "GET", f"/api/projects/1/materials/{material['id']}/cost-ledger")
        self.assertEqual(ledger_status, 200, ledger_after)
        self.assertEqual(ledger_after["physical_balance_milli"], ledger_before["physical_balance_milli"])
        self.assertEqual(ledger_after["ledger_balance_milli"], ledger_before["ledger_balance_milli"])
        self.assertEqual(len(ledger_after["events"]), len(ledger_before["events"]))

        # Норма фиксируется на дату сдачи отчёта и не переписывается поздним изменением справочника.
        st, changed = self.owner.json("POST", norm_path, {
            "estimate_item_id": item["id"], "material_id": material["id"],
            "qty_per_unit": "3"})
        self.assertEqual(st, 200, changed)
        project_status, project = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(project_status, 200, project)
        saved = next(x for x in project["reports"] if x["id"] == report["id"])
        self.assertEqual(saved["work_date"], "2026-12-29")
        usage = next(x for x in saved["material_consumption"] if x["material_id"] == material["id"])
        self.assertEqual(usage["norm_qty_per_unit_milli_snapshot"], 2500)
        self.assertEqual(usage["actual_qty_milli"], 21750)

        # Прораб видит тот же снимок в своей истории.
        st, history = self.foreman.json("GET", "/api/my/reports")
        self.assertEqual(st, 200, history)
        mine = next(x for x in history["reports"] if x["id"] == report["id"])
        self.assertEqual(mine["work_date"], "2026-12-29")
        self.assertEqual(mine["material_consumption"][0]["actual_qty_milli"], 21750)

        # Повтор с тем же ключом и тем же составом безопасен; другой состав даёт конфликт.
        st, duplicate = self.foreman.json("POST", "/api/reports", payload)
        self.assertEqual(st, 200, duplicate)
        self.assertTrue(duplicate["idempotent"])
        changed_payload = {**payload, "material_consumption": [
            {"material_id": material["id"], "qty": "22"}]}
        st, error = self.foreman.json("POST", "/api/reports", changed_payload)
        self.assertEqual(st, 409, error)

        bad_date = {**payload, "request_id": "r-date-" + suffix, "work_date": "29.12.2026"}
        st, error = self.foreman.json("POST", "/api/reports", bad_date)
        self.assertEqual(st, 400, error)


    def test_stock_transfer_dispatch_and_receive_retries_are_idempotent(self):
        suffix = str(time.time_ns())[-12:]
        material_name = "Материал повторного перемещения " + suffix
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": material_name, "unit": "кг"})
        self.assertEqual(st, 201, material)
        material_id = material["id"]

        st, inbound = self.owner.json("POST",
            f"/api/projects/1/materials/{material_id}/moves", {
                "request_id": "transfer-in-" + suffix,
                "move_type": "in", "qty": "10", "price": "100"})
        self.assertEqual(st, 201, inbound)

        st, destination = self.owner.json("POST", "/api/projects", {
            "name": "Получатель перемещения " + suffix,
            "address": "Тестовый адрес"})
        self.assertIn(st, (200, 201), destination)
        body = {
            "destination_project_id": destination["id"],
            "material_id": material_id, "qty": "5",
            "request_id": "transfer-retry-" + suffix,
            "comment": "Проверка безопасного повтора",
        }
        st, dispatched = self.owner.json(
            "POST", "/api/projects/1/stock-transfers", body)
        self.assertEqual(st, 201, dispatched)
        transfer_id = dispatched["id"]
        self.assertEqual(dispatched["status"], "in_transit")

        # Потерянный ответ на отправку не создаёт второе перемещение.
        st, duplicate_dispatch = self.owner.json(
            "POST", "/api/projects/1/stock-transfers", body)
        self.assertEqual(st, 200, duplicate_dispatch)
        self.assertTrue(duplicate_dispatch["duplicate"])
        self.assertEqual(duplicate_dispatch["id"], transfer_id)

        st, source_stock = self.owner.json("GET", "/api/projects/1/materials")
        self.assertEqual(st, 200, source_stock)
        source_row = next(x for x in source_stock["materials"] if x["id"] == material_id)
        self.assertEqual(source_row["balance_milli"], 5000)
        st, destination_stock = self.owner.json(
            "GET", f"/api/projects/{destination['id']}/materials")
        self.assertEqual(st, 200, destination_stock)
        destination_row = next(
            x for x in destination_stock["materials"] if x["name"] == material_name)
        self.assertEqual(destination_row["balance_milli"], 0)

        receive_path = f"/api/stock-transfers/{transfer_id}/receive"
        st, received = self.owner.json("POST", receive_path)
        self.assertEqual(st, 200, received)
        self.assertEqual(received["status"], "received")
        self.assertEqual(received["balance_milli"], 5000)

        with sqlite3.connect(self.db) as db:
            events_after_first_receive = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events "
                "WHERE source_type='stock_transfer' AND source_id=?",
                (transfer_id,)).fetchone()[0]
        self.assertEqual(events_after_first_receive, 2)

        # Повторный приём после потерянного ответа подтверждает прежний результат,
        # но не добавляет второй приход или повторную стоимостную запись.
        st, duplicate_receive = self.owner.json("POST", receive_path)
        self.assertEqual(st, 200, duplicate_receive)
        self.assertTrue(duplicate_receive["idempotent"])
        self.assertEqual(duplicate_receive["balance_milli"], 5000)
        with sqlite3.connect(self.db) as db:
            events_after_retry = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events "
                "WHERE source_type='stock_transfer' AND source_id=?",
                (transfer_id,)).fetchone()[0]
        self.assertEqual(events_after_retry, events_after_first_receive)

        # Повтор отправки после завершённого перемещения возвращает итоговый статус.
        st, duplicate_dispatch_after_receive = self.owner.json(
            "POST", "/api/projects/1/stock-transfers", body)
        self.assertEqual(st, 200, duplicate_dispatch_after_receive)
        self.assertTrue(duplicate_dispatch_after_receive["duplicate"])
        self.assertEqual(duplicate_dispatch_after_receive["status"], "received")

    def test_purchase_receipt_idempotency_payload_and_concurrent_quantity_limit(self):
        import concurrent.futures
        import threading

        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Проверка идемпотентности приёмки " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material)
        st, created = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "receipt-concurrency-pr-" + suffix,
            "need_by": "2027-03-10", "comment": "Регрессионная проверка частичной приёмки",
            "items": [{"material_id": material["id"], "qty": "10"}],
        })
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line_id = created["request"]["lines"][0]["id"]
        st, approved = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/decision", {
                "action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH",
            f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Тест конкурентной приёмки",
                "order_number": "RCPT-" + suffix,
                "expected_delivery": "2027-03-11",
            })
        self.assertEqual(st, 200, ordered)

        receive_path = f"/api/purchase-requests/{request_id}/receive"
        original = {
            "line_id": line_id, "qty": "6", "price": "125.50",
            "request_id": "receipt-idempotency-" + suffix,
            "delivery_ref": "RCPT-TRUCK-" + suffix,
        }
        st, first = self.owner.json("POST", receive_path, original)
        self.assertEqual(st, 201, first)
        st, repeated = self.owner.json("POST", receive_path, original)
        self.assertEqual(st, 200, repeated)
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(repeated["stock_move_id"], first["stock_move_id"])

        changed_payload = {**original, "qty": "5"}
        st, conflict = self.owner.json("POST", receive_path, changed_payload)
        self.assertEqual(st, 409, conflict)

        barrier = threading.Barrier(2)
        def concurrent_receive(key):
            client = Client(self.base)
            client.cookie = self.owner.cookie
            barrier.wait(timeout=10)
            return client.json("POST", receive_path, {
                "line_id": line_id, "qty": "3", "price": "125.50",
                "request_id": key, "delivery_ref": "RCPT-TRUCK-" + suffix,
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(concurrent_receive, "receipt-race-a-" + suffix),
                pool.submit(concurrent_receive, "receipt-race-b-" + suffix),
            ]
            race_results = [future.result(timeout=30) for future in futures]

        self.assertEqual(sorted(status for status, _ in race_results), [201, 400])
        st, excess = self.owner.json("POST", receive_path, {
            "line_id": line_id, "qty": "2", "price": "125.50",
            "request_id": "receipt-excess-" + suffix,
            "delivery_ref": "RCPT-TRUCK-" + suffix,
        })
        self.assertEqual(st, 400, excess)

        with sqlite3.connect(self.db) as db:
            receipt_rows = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(qty_milli),0) "
                "FROM purchase_receipts WHERE purchase_request_id=?",
                (request_id,)).fetchone()
            move_count = db.execute(
                "SELECT COUNT(*) FROM stock_moves WHERE id IN "
                "(SELECT stock_move_id FROM purchase_receipts WHERE purchase_request_id=?)",
                (request_id,)).fetchone()[0]
            receipt_event_count = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events "
                "WHERE source_type='stock_move' AND source_id IN "
                "(SELECT stock_move_id FROM purchase_receipts WHERE purchase_request_id=?) "
                "AND event_type='receipt'",
                (request_id,)).fetchone()[0]
            line_received = db.execute(
                "SELECT received_milli FROM purchase_request_lines WHERE id=?",
                (line_id,)).fetchone()[0]
        self.assertEqual(receipt_rows[0], 2)
        self.assertEqual(receipt_rows[1], 9000)
        self.assertEqual(line_received, 9000)
        self.assertEqual(receipt_event_count, 2)
        self.assertEqual(move_count, 2)

    def test_late_freight_allocation_after_issue_rolls_back_everything(self):
        suffix = str(time.time_ns())[-12:]
        material_name = "Материал поздней доставки " + suffix
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": material_name, "unit": "кг"})
        self.assertEqual(st, 201, material)
        material_id = material["id"]

        st, created = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "late-fr-pr-" + suffix, "need_by": "2027-03-10",
            "comment": "Проверка запрета позднего распределения",
            "items": [{"material_id": material_id, "qty": "5"}],
        })
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line_id = created["request"]["lines"][0]["id"]
        st, approved = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/decision", {"action": "approve"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH",
            f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Поздняя доставка", "order_number": "LATE-" + suffix,
                "expected_delivery": "2027-03-11"})
        self.assertEqual(st, 200, ordered)
        st, receipt = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/receive", {
                "line_id": line_id, "qty": "5", "price": "100",
                "request_id": "late-fr-rc-" + suffix, "delivery_ref": "LATE-TRUCK-" + suffix})
        self.assertEqual(st, 201, receipt)
        delivery_id = receipt["delivery_id"]

        # Физическая выдача до распределения фрахта должна блокировать операцию.
        st, estimate = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Работа поздней доставки " + suffix,
            "unit": "м2", "qty": "5", "price": "100"})
        self.assertEqual(st, 201, estimate)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": estimate["id"], "assignee_id": 2,
            "due_date": "2027-03-12", "plan_qty": "5"})
        self.assertEqual(st, 200, task)
        st, reservation = self.owner.json("POST",
            f"/api/projects/1/materials/{material_id}/reservations", {
                "request_id": "late-fr-rsv-" + suffix, "qty": "2",
                "task_id": task["id"], "comment": "Для проверки позднего фрахта"})
        self.assertEqual(st, 201, reservation)
        foreman_id = self.foreman.json("GET", "/api/me")[1]["user"]["id"]
        st, issued = self.owner.json("POST",
            f"/api/stock-reservations/{reservation['id']}/consume", {
                "request_id": "late-fr-iss-" + suffix, "qty": "1",
                "issued_to_user_id": foreman_id, "comment": "Выдача до фрахта"})
        self.assertEqual(st, 201, issued)

        with sqlite3.connect(self.db) as db:
            before_allocations = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(transport_cost_kop),0) "
                "FROM purchase_delivery_allocations WHERE delivery_id=?", (delivery_id,)).fetchone()
            before_freight_events = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?)",
                (delivery_id,)).fetchone()[0]
            before_delivery = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery_id,)).fetchone()
        self.assertEqual(before_allocations, (0, 0))
        self.assertEqual(before_freight_events, 0)
        self.assertEqual(before_delivery, ("open", 0))

        st, rejected = self.owner.json("POST",
            f"/api/purchase-deliveries/{delivery_id}/allocate", {"transport_cost": "12.00"})
        self.assertEqual(st, 409, rejected)

        # Проверяем полный rollback: ни строки распределения, ни cost event,
        # ни смены статуса/суммы доставки после отказа.
        with sqlite3.connect(self.db) as db:
            after_allocations = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(transport_cost_kop),0) "
                "FROM purchase_delivery_allocations WHERE delivery_id=?", (delivery_id,)).fetchone()
            after_freight_events = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?)",
                (delivery_id,)).fetchone()[0]
            after_delivery = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery_id,)).fetchone()
        self.assertEqual(after_allocations, (0, 0))
        self.assertEqual(after_freight_events, 0)
        self.assertEqual(after_delivery, ("open", 0))


    def test_partial_receipt_is_rejected_after_delivery_freight_allocation(self):
        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал закрытой доставки " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material)
        st, created = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "closed-del-pr-" + suffix, "need_by": "2027-03-10",
            "comment": "Проверка запрета приёмки после распределения фрахта",
            "items": [{"material_id": material["id"], "qty": "5"}],
        })
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line_id = created["request"]["lines"][0]["id"]
        st, approved = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/decision", {"action": "approve"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH",
            f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Закрытая доставка", "order_number": "CLOSED-" + suffix,
                "expected_delivery": "2027-03-11"})
        self.assertEqual(st, 200, ordered)

        delivery_ref = "CLOSED-TRUCK-" + suffix
        receive_path = f"/api/purchase-requests/{request_id}/receive"
        st, first = self.owner.json("POST", receive_path, {
            "line_id": line_id, "qty": "2", "price": "100",
            "request_id": "closed-del-rc1-" + suffix, "delivery_ref": delivery_ref})
        self.assertEqual(st, 201, first)
        delivery_id = first["delivery_id"]

        st, allocation = self.owner.json("POST",
            f"/api/purchase-deliveries/{delivery_id}/allocate", {"transport_cost": "12.00"})
        self.assertEqual(st, 200, allocation)
        # API response intentionally exposes the allocation result without a status field;
        # verify the persisted delivery state as the source of truth.
        with sqlite3.connect(self.db) as db:
            allocated_delivery = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery_id,)).fetchone()
        self.assertEqual(allocated_delivery, ("allocated", 1200))

        with sqlite3.connect(self.db) as db:
            before = {
                "receipts": db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(qty_milli),0) FROM purchase_receipts "
                    "WHERE purchase_request_id=?", (request_id,)).fetchone(),
                "moves": db.execute(
                    "SELECT COUNT(*) FROM stock_moves WHERE project_id=1 AND material_id=?",
                    (material["id"],)).fetchone()[0],
                "receipt_events": db.execute(
                    "SELECT COUNT(*) FROM stock_cost_events WHERE event_type='receipt' "
                    "AND source_type='stock_move' AND source_id IN "
                    "(SELECT stock_move_id FROM purchase_receipts WHERE purchase_request_id=?)",
                    (request_id,)).fetchone()[0],
                "line_received": db.execute(
                    "SELECT received_milli FROM purchase_request_lines WHERE id=?",
                    (line_id,)).fetchone()[0],
                "delivery": db.execute(
                    "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                    (delivery_id,)).fetchone(),
            }

        st, rejected = self.owner.json("POST", receive_path, {
            "line_id": line_id, "qty": "3", "price": "100",
            "request_id": "closed-del-rc2-" + suffix, "delivery_ref": delivery_ref})
        self.assertEqual(st, 409, rejected)

        with sqlite3.connect(self.db) as db:
            after = {
                "receipts": db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(qty_milli),0) FROM purchase_receipts "
                    "WHERE purchase_request_id=?", (request_id,)).fetchone(),
                "moves": db.execute(
                    "SELECT COUNT(*) FROM stock_moves WHERE project_id=1 AND material_id=?",
                    (material["id"],)).fetchone()[0],
                "receipt_events": db.execute(
                    "SELECT COUNT(*) FROM stock_cost_events WHERE event_type='receipt' "
                    "AND source_type='stock_move' AND source_id IN "
                    "(SELECT stock_move_id FROM purchase_receipts WHERE purchase_request_id=?)",
                    (request_id,)).fetchone()[0],
                "line_received": db.execute(
                    "SELECT received_milli FROM purchase_request_lines WHERE id=?",
                    (line_id,)).fetchone()[0],
                "delivery": db.execute(
                    "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                    (delivery_id,)).fetchone(),
            }
        self.assertEqual(after, before)
        self.assertEqual(after["receipts"], (1, 2000))
        self.assertEqual(after["line_received"], 2000)
        self.assertEqual(after["delivery"], ("allocated", 1200))

    def test_late_freight_allocation_after_transfer_rolls_back_everything(self):
        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал позднего перемещения " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material)
        material_id = material["id"]

        st, created = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "late-tr-pr-" + suffix, "need_by": "2027-03-10",
            "comment": "Проверка распределения после перемещения",
            "items": [{"material_id": material_id, "qty": "5"}],
        })
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line_id = created["request"]["lines"][0]["id"]
        st, approved = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/decision", {"action": "approve"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH",
            f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Позднее перемещение", "order_number": "LATE-TR-" + suffix,
                "expected_delivery": "2027-03-11"})
        self.assertEqual(st, 200, ordered)
        delivery_ref = "LATE-TRUCK-" + suffix
        st, receipt = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/receive", {
                "line_id": line_id, "qty": "5", "price": "100",
                "request_id": "late-tr-rc-" + suffix, "delivery_ref": delivery_ref})
        self.assertEqual(st, 201, receipt)
        delivery_id = receipt["delivery_id"]

        st, destination = self.owner.json("POST", "/api/projects", {
            "name": "Получатель позднего перемещения " + suffix,
            "address": "Тестовый адрес"})
        self.assertIn(st, (200, 201), destination)
        st, transfer = self.owner.json("POST", "/api/projects/1/stock-transfers", {
            "destination_project_id": destination["id"],
            "material_id": material_id, "qty": "1",
            "request_id": "late-tr-xfer-" + suffix,
            "comment": "Перемещение до распределения фрахта"})
        self.assertEqual(st, 201, transfer)

        with sqlite3.connect(self.db) as db:
            before_allocations = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(transport_cost_kop),0) "
                "FROM purchase_delivery_allocations WHERE delivery_id=?", (delivery_id,)).fetchone()
            before_freight_events = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?)",
                (delivery_id,)).fetchone()[0]
            before_delivery = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery_id,)).fetchone()
        self.assertEqual(before_allocations, (0, 0))
        self.assertEqual(before_freight_events, 0)
        self.assertEqual(before_delivery, ("open", 0))

        st, rejected = self.owner.json("POST",
            f"/api/purchase-deliveries/{delivery_id}/allocate", {"transport_cost": "12.00"})
        self.assertEqual(st, 409, rejected)

        # Отказ после межобъектного перемещения не должен оставлять фрахт,
        # стоимостные события или менять состояние исходной доставки.
        with sqlite3.connect(self.db) as db:
            after_allocations = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(transport_cost_kop),0) "
                "FROM purchase_delivery_allocations WHERE delivery_id=?", (delivery_id,)).fetchone()
            after_freight_events = db.execute(
                "SELECT COUNT(*) FROM stock_cost_events WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?)",
                (delivery_id,)).fetchone()[0]
            after_delivery = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery_id,)).fetchone()
        self.assertEqual(after_allocations, (0, 0))
        self.assertEqual(after_freight_events, 0)
        self.assertEqual(after_delivery, ("open", 0))

    def test_purchase_receipt_reservation_return_and_m29_actual_usage_chain(self):
        import openpyxl

        suffix = str(time.time_ns())[-12:]
        material_name = "Материал сквозного снабжения " + suffix
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": material_name, "unit": "кг"})
        self.assertEqual(st, 201, material)
        material_id = material["id"]

        # Заявка прораба, согласование владельцем и заказ поставщику.
        st, created = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "chain-pr-" + suffix,
            "need_by": "2027-03-10", "comment": "Сквозной тест до М-29",
            "items": [{"material_id": material_id, "qty": "10"}],
        })
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line_id = created["request"]["lines"][0]["id"]

        st, approved = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/decision", {
                "action": "approve", "comment": "Согласовано для сквозного теста"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH",
            f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Сквозной тест снабжения",
                "order_number": "CHAIN-" + suffix,
                "expected_delivery": "2027-03-11",
            })
        self.assertEqual(st, 200, ordered)

        # Два частичных прихода одной физической доставки должны создать ровно
        # два складских прихода и одну запись доставки.
        receipt_keys = ["chain-rc-a-" + suffix, "chain-rc-b-" + suffix]
        for qty, request_key in (("6", receipt_keys[0]), ("4", receipt_keys[1])):
            st, receipt = self.owner.json("POST",
                f"/api/purchase-requests/{request_id}/receive", {
                    "line_id": line_id, "qty": qty, "price": "120",
                    "request_id": request_key, "delivery_ref": "CHAIN-TRUCK-" + suffix,
                })
            self.assertEqual(st, 201, receipt)

        st, requests = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, requests)
        request = next(row for row in requests["requests"] if row["id"] == request_id)
        self.assertEqual(request["status"], "received")
        self.assertEqual(request["deliveries"][0]["receipt_count"], 2)
        delivery_id = request["deliveries"][0]["id"]
        st, allocated = self.owner.json("POST",
            f"/api/purchase-deliveries/{delivery_id}/allocate", {"transport_cost": "8.00"})
        self.assertEqual(st, 200, allocated)
        self.assertEqual(sum(row["transport_cost_kop"] for row in allocated["allocations"]), 800)

        # Повтор того же распределения идемпотентен; изменение суммы запрещено.
        st, repeated_allocation = self.owner.json("POST",
            f"/api/purchase-deliveries/{delivery_id}/allocate", {"transport_cost": "8.00"})
        self.assertEqual(st, 200, repeated_allocation)
        self.assertTrue(repeated_allocation["idempotent"])
        self.assertEqual(repeated_allocation["transport_cost_kop"], 800)
        st, changed_allocation = self.owner.json("POST",
            f"/api/purchase-deliveries/{delivery_id}/allocate", {"transport_cost": "9.00"})
        self.assertEqual(st, 409, changed_allocation)
        with sqlite3.connect(self.db) as db:
            allocation_rows = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(transport_cost_kop),0) "
                "FROM purchase_delivery_allocations WHERE delivery_id=?",
                (delivery_id,)).fetchone()
        self.assertEqual(allocation_rows, (2, 800))

        st, stock = self.owner.json("GET", "/api/projects/1/materials")
        self.assertEqual(st, 200, stock)
        stock_row = next(row for row in stock["materials"] if row["id"] == material_id)
        self.assertEqual(stock_row["balance_milli"], 10000)
        self.assertEqual(stock_row["transport_kop"], 800)

        # Связываем резерв с работой, выдаём часть зарезервированного материала,
        # затем возвращаем единицу по конкретной исходной выдаче.
        st, estimate_item = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Монтаж для сквозного М-29 " + suffix,
            "unit": "м2", "qty": "10", "price": "250"})
        self.assertEqual(st, 201, estimate_item)
        st, norm = self.owner.json("POST", "/api/projects/1/work-material-norms", {
            "estimate_item_id": estimate_item["id"], "material_id": material_id,
            "qty_per_unit": "1.25"})
        self.assertEqual(st, 200, norm)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": estimate_item["id"], "assignee_id": 2,
            "due_date": "2027-03-12", "plan_qty": "10"})
        self.assertEqual(st, 200, task)

        st, reservation = self.owner.json("POST",
            f"/api/projects/1/materials/{material_id}/reservations", {
                "request_id": "chain-rsv-" + suffix, "qty": "6",
                "task_id": task["id"], "comment": "Под работу для М-29"})
        self.assertEqual(st, 201, reservation)
        reservation_id = reservation["id"]
        foreman_id = self.foreman.json("GET", "/api/me")[1]["user"]["id"]
        st, issued = self.owner.json("POST",
            f"/api/stock-reservations/{reservation_id}/consume", {
                "request_id": "chain-iss-" + suffix, "qty": "5",
                "issued_to_user_id": foreman_id, "comment": "Выдано на работу"})
        self.assertEqual(st, 201, issued)
        st, move_history = self.foreman.json("GET",
            f"/api/projects/1/materials/{material_id}/moves")
        self.assertEqual(st, 200, move_history)
        issue = next(row for row in move_history["open_issues"]
                     if row["reservation_id"] == reservation_id)
        st, returned = self.foreman.json("POST",
            f"/api/projects/1/materials/{material_id}/moves", {
                "request_id": "chain-ret-" + suffix, "move_type": "return",
                "qty": "1", "return_of_move_id": issue["issue_move_id"],
            })
        self.assertEqual(st, 201, returned)

        st, release = self.owner.json("POST",
            f"/api/stock-reservations/{reservation_id}/release", {})
        self.assertEqual(st, 200, release)
        self.assertEqual(release["released_milli"], 1000)
        st, stock = self.owner.json("GET", "/api/projects/1/materials")
        self.assertEqual(st, 200, stock)
        stock_row = next(row for row in stock["materials"] if row["id"] == material_id)
        self.assertEqual(stock_row["balance_milli"], 6000)
        self.assertEqual(stock_row["reserved_milli"], 0)
        self.assertEqual(stock_row["available_milli"], 6000)

        # Фактический расход отчёта намеренно отличается от чистой выдачи
        # (5 выдано - 1 возвращено = 4 кг). Отчёт не создаёт второе списание со склада.
        ledger_before_status, ledger_before = self.owner.json(
            "GET", f"/api/projects/1/materials/{material_id}/cost-ledger")
        self.assertEqual(ledger_before_status, 200, ledger_before)
        report_payload = {
            "task_id": task["id"], "qty": "4", "comment": "Фактический расход по выполненной работе",
            "work_date": "2026-12-29", "request_id": "chain-rpt-" + suffix,
            "material_consumption": [{"material_id": material_id, "qty": "4.25"}],
        }
        st, report = self.foreman.json("POST", "/api/reports", report_payload)
        self.assertIn(st, (200, 201), report)
        st, decision = self.owner.json("POST", f"/api/reports/{report['id']}/decision", {
            "action": "accept", "accepted_qty": "4"})
        self.assertEqual(st, 200, decision)

        ledger_after_status, ledger_after = self.owner.json(
            "GET", f"/api/projects/1/materials/{material_id}/cost-ledger")
        self.assertEqual(ledger_after_status, 200, ledger_after)
        self.assertEqual(ledger_after["physical_balance_milli"], ledger_before["physical_balance_milli"])
        self.assertEqual(len(ledger_after["events"]), len(ledger_before["events"]))

        st, project = self.owner.json("GET", "/api/projects/1")
        self.assertEqual(st, 200, project)
        saved_report = next(row for row in project["reports"] if row["id"] == report["id"])
        saved_usage = next(row for row in saved_report["material_consumption"]
                           if row["material_id"] == material_id)
        self.assertEqual(saved_usage["actual_qty_milli"], 4250)

        status, xlsx, headers = self.owner.raw(
            "GET", "/api/projects/1/m29.xlsx?start=2026-12-01&end=2026-12-31")
        self.assertEqual(status, 200)
        self.assertIn("spreadsheetml", headers.get("Content-Type", ""))
        workbook = openpyxl.load_workbook(io.BytesIO(xlsx), data_only=True)
        detail = workbook["М-29"]
        detail_row = next(row for row in range(9, detail.max_row + 1)
                          if detail.cell(row, 2).value == report["id"])
        self.assertEqual(detail.cell(detail_row, 11).value, 4.25)
        summary = workbook["Свод по материалам"]
        summary_row = next(row for row in range(5, summary.max_row + 1)
                           if summary.cell(row, 1).value == material_name)
        self.assertEqual(summary.cell(summary_row, 4).value, 4.25)
        # Чистая складская выдача равна 4 кг, но М-29 показывает фактические 4,25 кг.
        self.assertNotEqual(detail.cell(detail_row, 11).value, 4.0)

    def test_m29_xlsx_uses_accepted_report_material_snapshots_and_shows_partial_acceptance(self):
        import openpyxl

        suffix = str(time.time_ns())[-10:]
        st, item = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Кладка для М-29 " + suffix, "unit": "м2", "qty": "100", "price": "250"})
        self.assertEqual(st, 201, item)
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Раствор М-29 " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material)
        st, receipt = self.owner.json(
            "POST", f"/api/projects/1/materials/{material['id']}/moves", {
                "move_type": "in", "qty": "100", "price": "12.50",
                "comment": "Поступление для проверки разделения выдачи и расхода",
                "request_id": "m29-in-" + suffix})
        self.assertIn(st, (200, 201), receipt)
        st, issue = self.foreman.json(
            "POST", f"/api/projects/1/materials/{material['id']}/moves", {
                "move_type": "out", "qty": "40",
                "comment": "Выдача прорабу — не фактический расход",
                "request_id": "m29-out-" + suffix})
        self.assertIn(st, (200, 201), issue)
        st, norm = self.owner.json("POST", "/api/projects/1/work-material-norms", {
            "estimate_item_id": item["id"], "material_id": material["id"], "qty_per_unit": "2.5"})
        self.assertEqual(st, 200, norm)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item["id"], "assignee_id": 2,
            "due_date": "2027-03-01", "plan_qty": "100"})
        self.assertEqual(st, 200, task)
        report_payload = {
            "task_id": task["id"], "qty": "10", "comment": "кладка выполнена",
            "work_date": "2026-12-29", "request_id": "r-m29-" + suffix,
            "material_consumption": [{"material_id": material["id"], "qty": "21.75"}],
        }
        st, report = self.foreman.json("POST", "/api/reports", report_payload)
        self.assertIn(st, (200, 201), report)
        st, decision = self.owner.json("POST", f"/api/reports/{report['id']}/decision", {
            "action": "accept", "accepted_qty": "8"})
        self.assertEqual(st, 200, decision)

        status, payload, headers = self.owner.raw(
            "GET", "/api/projects/1/m29.xlsx?start=2026-12-01&end=2026-12-31")
        self.assertEqual(status, 200)
        self.assertIn("spreadsheetml", headers.get("Content-Type", ""))
        self.assertIn("M-29-working-", headers.get("Content-Disposition", ""))
        workbook = openpyxl.load_workbook(io.BytesIO(payload), data_only=True)
        sheet = workbook["М-29"]
        self.assertIn("РАБОЧАЯ ФОРМА М-29", sheet["A1"].value)
        detail_row = next(
            row for row in range(9, sheet.max_row + 1)
            if sheet.cell(row, 2).value == report["id"])
        self.assertEqual(sheet.cell(detail_row, 1).value, "2026-12-29")
        self.assertEqual(sheet.cell(detail_row, 5).value, 10)
        self.assertEqual(sheet.cell(detail_row, 6).value, 8)
        self.assertEqual(sheet.cell(detail_row, 9).value, 2.5)
        self.assertEqual(sheet.cell(detail_row, 10).value, 25)
        self.assertEqual(sheet.cell(detail_row, 11).value, 21.75)
        self.assertEqual(sheet.cell(detail_row, 12).value, -3.25)
        summary = workbook["Свод по материалам"]
        summary_row = next(
            row for row in range(5, summary.max_row + 1)
            if summary.cell(row, 1).value == "Раствор М-29 " + suffix)
        self.assertEqual(summary.cell(summary_row, 3).value, 25)
        self.assertEqual(summary.cell(summary_row, 4).value, 21.75)
        self.assertEqual(summary.cell(summary_row, 5).value, -3.25)

        st, _, _ = self.foreman.raw(
            "GET", "/api/projects/1/m29.xlsx?start=2026-12-01&end=2026-12-31")
        self.assertEqual(st, 403)
        st, error = self.owner.json(
            "GET", "/api/projects/1/m29.xlsx?start=2026-12-31&end=2026-12-01")
        self.assertEqual(st, 400, error)


    def test_m29_excludes_submitted_and_returned_reports(self):
        import openpyxl

        suffix = str(time.time_ns())[-10:]
        st, item = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Проверка статусов М-29 " + suffix,
            "unit": "м2", "qty": "20", "price": "100"})
        self.assertEqual(st, 201, item)
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал статусов М-29 " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material)
        st, norm = self.owner.json("POST", "/api/projects/1/work-material-norms", {
            "estimate_item_id": item["id"], "material_id": material["id"],
            "qty_per_unit": "1.5"})
        self.assertEqual(st, 200, norm)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": item["id"], "assignee_id": 2,
            "due_date": "2027-03-01", "plan_qty": "20"})
        self.assertEqual(st, 200, task)

        report_ids = []
        for suffix_part in ("submitted", "returned"):
            request_id = "m29-" + suffix_part + "-" + suffix
            st, report = self.foreman.json("POST", "/api/reports", {
                "task_id": task["id"], "qty": "2", "comment": suffix_part,
                "work_date": "2026-12-30", "request_id": request_id,
                "material_consumption": [{"material_id": material["id"], "qty": "3"}],
            })
            self.assertIn(st, (200, 201), report)
            report_ids.append(report["id"])
            if suffix_part == "returned":
                st, decision = self.owner.json(
                    "POST", f"/api/reports/{report['id']}/decision", {
                        "action": "return", "comment": "Требуется уточнить данные"})
                self.assertEqual(st, 200, decision)

        status, payload, _headers = self.owner.raw(
            "GET", "/api/projects/1/m29.xlsx?start=2026-12-30&end=2026-12-30")
        self.assertEqual(status, 200)
        workbook = openpyxl.load_workbook(io.BytesIO(payload), data_only=True)
        self.assertEqual(workbook["Источники"].max_row, 1)
        self.assertFalse(any(
            workbook["Источники"].cell(row, 1).value in report_ids
            for row in range(2, workbook["Источники"].max_row + 1)))
        self.assertEqual(workbook["М-29"].max_row, 8)

    def test_c13_4_identifier_migration_backfills_legacy_rows_stably(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript("""
                CREATE TABLE projects (id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL);
                CREATE TABLE construction_journals (id INTEGER PRIMARY KEY);
                CREATE TABLE construction_journal_entries (id INTEGER PRIMARY KEY);
                INSERT INTO projects (id, company_id) VALUES (7, 1);
                INSERT INTO construction_journals (id) VALUES (11), (12);
                INSERT INTO construction_journal_entries (id) VALUES (21), (22);
            """)
            server._migration_014_c13_4_stable_identifiers(conn)
            journal_ids = [row[0] for row in conn.execute(
                "SELECT c13_4_document_uuid FROM construction_journals ORDER BY id")]
            record_ids = [row[0] for row in conn.execute(
                "SELECT c13_4_record_uuid FROM construction_journal_entries ORDER BY id")]
            self.assertEqual(len(set(journal_ids)), 2)
            self.assertEqual(len(set(record_ids)), 2)
            self.assertTrue(set(journal_ids).isdisjoint(record_ids))
            for value in journal_ids + record_ids:
                self.assertEqual(str(uuid.UUID(value)), value)
            project = conn.execute("SELECT * FROM projects WHERE id=7").fetchone()
            self.assertEqual(project["c13_4_permanent_object_id"], "")
            self.assertEqual(project["c13_4_permanent_object_uuid"], "")
            self.assertEqual(project["c13_4_identifiers_version"], 0)
            before = (journal_ids, record_ids)
            server._migration_014_c13_4_stable_identifiers(conn)
            after = (
                [row[0] for row in conn.execute(
                    "SELECT c13_4_document_uuid FROM construction_journals ORDER BY id")],
                [row[0] for row in conn.execute(
                    "SELECT c13_4_record_uuid FROM construction_journal_entries ORDER BY id")],
            )
            self.assertEqual(after, before)
        finally:
            conn.close()


    def test_executive_document_internal_uuid_migration_backfills_stably(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript("""
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL);
                CREATE TABLE executive_documents (
                    id INTEGER PRIMARY KEY, doc_number TEXT NOT NULL, status TEXT NOT NULL);
                INSERT INTO executive_documents (id, doc_number, status)
                    VALUES (41, 'АОСР-legacy-41', 'draft'), (73, 'АООК-legacy-73', 'voided');
            """)
            for version in range(1, 17):
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?,?,?)",
                    (version, f"legacy_{version}", "legacy"))
            conn.commit()

            server.apply_schema_migrations(conn)
            rows = conn.execute(
                "SELECT id, doc_number, status, internal_uuid FROM executive_documents ORDER BY id"
            ).fetchall()
            values = [row["internal_uuid"] for row in rows]
            self.assertEqual([row["id"] for row in rows], [41, 73])
            self.assertEqual([row["doc_number"] for row in rows], ["АОСР-legacy-41", "АООК-legacy-73"])
            self.assertEqual([row["status"] for row in rows], ["draft", "voided"])
            self.assertEqual(len(set(values)), 2)
            for value in values:
                self.assertEqual(str(uuid.UUID(value)), value)
                self.assertEqual(uuid.UUID(value).version, 4)
            self.assertEqual(conn.execute(
                "SELECT name FROM schema_migrations WHERE version=17").fetchone()["name"],
                "executive_document_internal_uuid")

            server.apply_schema_migrations(conn)
            stable_values = [row[0] for row in conn.execute(
                "SELECT internal_uuid FROM executive_documents ORDER BY id")]
            self.assertEqual(stable_values, values)
            server._migration_017_executive_document_internal_uuid(conn)
            self.assertEqual([row[0] for row in conn.execute(
                "SELECT internal_uuid FROM executive_documents ORDER BY id")], values)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO executive_documents (id, doc_number, status, internal_uuid) "
                    "VALUES (99, 'duplicate', 'draft', ?)", (values[0],))
        finally:
            conn.close()


    def test_zero_freight_allocation_is_idempotent_and_closes_delivery(self):
        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал нулевого фрахта " + suffix, "unit": "шт"})
        self.assertEqual(st, 201, material)

        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "zero-freight-" + suffix,
            "need_by": "2027-02-01", "comment": "Проверка нулевого фрахта",
            "items": [{"material_id": material["id"], "qty": "2"}]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line = created["request"]["lines"][0]

        st, approved = self.owner.json(
            "POST", f"/api/purchase-requests/{request_id}/decision",
            {"action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json(
            "PATCH", f"/api/purchase-requests/{request_id}/order",
            {"supplier": "ООО Нулевой фрахт", "order_number": "ZERO-" + suffix,
             "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        for index in range(1, 3):
            st, received = self.owner.json(
                "POST", f"/api/purchase-requests/{request_id}/receive",
                {"line_id": line["id"], "qty": "1", "price": "1.00",
                 "request_id": f"zero-freight-receipt-{index}-{suffix}",
                 "delivery_ref": "ZERO-FREIGHT-TRUCK-" + suffix})
            self.assertEqual(st, 201, received)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(row for row in listed["requests"] if row["id"] == request_id)
        delivery = request["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 2)

        st, allocated = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.00"})
        self.assertEqual(st, 200, allocated)
        self.assertEqual(
            [row["transport_cost_kop"] for row in allocated["allocations"]],
            [0, 0])

        with sqlite3.connect(self.db) as db:
            persisted = db.execute(
                "SELECT transport_cost_kop FROM purchase_delivery_allocations "
                "WHERE delivery_id=? ORDER BY receipt_id", (delivery["id"],)).fetchall()
            freight_events = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery["id"],)).fetchall()
            delivery_state = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery["id"],)).fetchone()
        self.assertEqual([row[0] for row in persisted], [0, 0])
        self.assertEqual([row[0] for row in freight_events], [0, 0])
        self.assertEqual(delivery_state, ("allocated", 0))

        st, repeated = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.00"})
        self.assertEqual(st, 200, repeated)
        self.assertTrue(repeated["idempotent"])
        st, changed = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.01"})
        self.assertEqual(st, 409, changed)

    def test_freight_allocation_scales_to_64_equal_partial_receipts(self):
        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал 64 частичных приёмок " + suffix, "unit": "шт"})
        self.assertEqual(st, 201, material)

        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "many-freight-" + suffix,
            "need_by": "2027-02-01", "comment": "Проверка большого числа приёмок",
            "items": [{"material_id": material["id"], "qty": "64"}]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line = created["request"]["lines"][0]

        st, approved = self.owner.json(
            "POST", f"/api/purchase-requests/{request_id}/decision",
            {"action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json(
            "PATCH", f"/api/purchase-requests/{request_id}/order",
            {"supplier": "ООО Много приёмок", "order_number": "MANY-" + suffix,
             "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        for index in range(1, 65):
            st, received = self.owner.json(
                "POST", f"/api/purchase-requests/{request_id}/receive",
                {"line_id": line["id"], "qty": "1", "price": "1.00",
                 "request_id": f"many-freight-{index}-{suffix}",
                 "delivery_ref": "MANY-RECEIPTS-TRUCK-" + suffix})
            self.assertEqual(st, 201, received)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(row for row in listed["requests"] if row["id"] == request_id)
        self.assertEqual(len(request["deliveries"]), 1)
        delivery = request["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 64)

        st, allocated = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.01"})
        self.assertEqual(st, 200, allocated)
        allocations = allocated["allocations"]
        self.assertEqual(len(allocations), 64)
        receipt_ids = [row["receipt_id"] for row in allocations]
        self.assertEqual(receipt_ids, sorted(receipt_ids))
        self.assertEqual(
            [row["transport_cost_kop"] for row in allocations],
            [1] + [0] * 63)
        self.assertEqual(sum(row["transport_cost_kop"] for row in allocations), 1)

        with sqlite3.connect(self.db) as db:
            persisted = db.execute(
                "SELECT receipt_id, transport_cost_kop FROM purchase_delivery_allocations "
                "WHERE delivery_id=? ORDER BY receipt_id", (delivery["id"],)).fetchall()
            freight_events = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery["id"],)).fetchall()
            delivery_state = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery["id"],)).fetchone()
        self.assertEqual(len(persisted), 64)
        self.assertEqual([row[1] for row in persisted], [1] + [0] * 63)
        self.assertEqual(len(freight_events), 64)
        self.assertEqual(sum(row[0] for row in freight_events), 1)
        self.assertEqual(delivery_state, ("allocated", 1))


    def test_freight_allocation_is_isolated_across_multiple_lines_and_deliveries(self):
        suffix = str(time.time_ns())[-12:]
        st, material_a = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал доставка A/B 1 " + suffix, "unit": "шт"})
        self.assertEqual(st, 201, material_a)
        st, material_b = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал доставка A/B 2 " + suffix, "unit": "шт"})
        self.assertEqual(st, 201, material_b)

        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "multi-delivery-freight-" + suffix,
            "need_by": "2027-02-01",
            "comment": "Проверка изоляции фрахта по нескольким строкам и доставкам",
            "items": [
                {"material_id": material_a["id"], "qty": "2"},
                {"material_id": material_b["id"], "qty": "2"},
            ]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        lines = created["request"]["lines"]
        self.assertEqual(len(lines), 2)

        st, approved = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/decision",
            {"action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH",
            f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Проверка нескольких доставок",
                "order_number": "MULTI-" + suffix,
                "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        receipts = {}
        for line, price, delivery_ref, key in (
            (lines[0], "1.00", "MULTI-DELIVERY-A-" + suffix, "a1"),
            (lines[1], "3.00", "MULTI-DELIVERY-A-" + suffix, "a2"),
            (lines[0], "2.00", "MULTI-DELIVERY-B-" + suffix, "b1"),
            (lines[1], "1.00", "MULTI-DELIVERY-B-" + suffix, "b2"),
        ):
            st, received = self.owner.json(
                "POST", f"/api/purchase-requests/{request_id}/receive",
                {"line_id": line["id"], "qty": "1", "price": price,
                 "request_id": "multi-freight-" + key + "-" + suffix,
                 "delivery_ref": delivery_ref})
            self.assertEqual(st, 201, received)
            receipts[key] = received

        delivery_a_id = receipts["a1"]["delivery_id"]
        delivery_b_id = receipts["b1"]["delivery_id"]
        self.assertNotEqual(delivery_a_id, delivery_b_id)
        self.assertEqual(receipts["a2"]["delivery_id"], delivery_a_id)
        self.assertEqual(receipts["b2"]["delivery_id"], delivery_b_id)

        st, allocated_a = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery_a_id}/allocate",
            {"transport_cost": "1.00"})
        self.assertEqual(st, 200, allocated_a)
        st, allocated_b = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery_b_id}/allocate",
            {"transport_cost": "2.00"})
        self.assertEqual(st, 200, allocated_b)

        rows_a = allocated_a["allocations"]
        rows_b = allocated_b["allocations"]
        self.assertEqual(len(rows_a), 2)
        self.assertEqual(len(rows_b), 2)
        self.assertEqual(
            {row["receipt_id"] for row in rows_a},
            {receipts["a1"]["id"], receipts["a2"]["id"]})
        self.assertEqual(
            {row["receipt_id"] for row in rows_b},
            {receipts["b1"]["id"], receipts["b2"]["id"]})
        self.assertEqual(
            [row["transport_cost_kop"] for row in rows_a], [25, 75])
        self.assertEqual(
            [row["transport_cost_kop"] for row in rows_b], [133, 67])
        self.assertEqual(sum(row["transport_cost_kop"] for row in rows_a), 100)
        self.assertEqual(sum(row["transport_cost_kop"] for row in rows_b), 200)

        with sqlite3.connect(self.db) as db:
            persisted_a = db.execute(
                "SELECT receipt_id, transport_cost_kop FROM purchase_delivery_allocations "
                "WHERE delivery_id=? ORDER BY receipt_id", (delivery_a_id,)).fetchall()
            persisted_b = db.execute(
                "SELECT receipt_id, transport_cost_kop FROM purchase_delivery_allocations "
                "WHERE delivery_id=? ORDER BY receipt_id", (delivery_b_id,)).fetchall()
            events_a = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery_a_id,)).fetchall()
            events_b = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery_b_id,)).fetchall()
            states = db.execute(
                "SELECT id, status, transport_cost_kop FROM purchase_deliveries "
                "WHERE id IN (?,?) ORDER BY id", (delivery_a_id, delivery_b_id)).fetchall()

        self.assertEqual(sum(row[1] for row in persisted_a), 100)
        self.assertEqual(sum(row[1] for row in persisted_b), 200)
        self.assertEqual([row[0] for row in events_a], [25, 75])
        self.assertEqual([row[0] for row in events_b], [133, 67])
        self.assertEqual(
            {row[0]: (row[1], row[2]) for row in states},
            {delivery_a_id: ("allocated", 100), delivery_b_id: ("allocated", 200)})


    def test_freight_positive_value_weights_do_not_fall_back_for_zero_value_receipts(self):
        suffix = str(time.time_ns())[-12:]
        st, material = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал смешанных стоимостей фрахта " + suffix, "unit": "шт"})
        self.assertEqual(st, 201, material)

        st, created = self.owner.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "mixed-freight-values-" + suffix,
            "need_by": "2027-02-01",
            "comment": "Нулевой и положительные округлённые веса в одной доставке",
            "items": [{"material_id": material["id"], "qty": "1.999"}]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line = created["request"]["lines"][0]

        st, approved = self.owner.json(
            "POST", f"/api/purchase-requests/{request_id}/decision",
            {"action": "approve", "comment": "Согласовано"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json(
            "PATCH", f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Смешанные стоимости",
                "order_number": "MIXED-" + suffix,
                "expected_delivery": "2027-02-02"})
        self.assertEqual(st, 200, ordered)

        receipts = []
        for index, qty in enumerate(("0.499", "0.500", "1.000"), start=1):
            st, received = self.owner.json(
                "POST", f"/api/purchase-requests/{request_id}/receive", {
                    "line_id": line["id"], "qty": qty, "price": "0.01",
                    "request_id": f"mixed-freight-value-{index}-{suffix}",
                    "delivery_ref": "MIXED-VALUES-TRUCK-" + suffix})
            self.assertEqual(st, 201, received)
            receipts.append(received)

        st, listed = self.owner.json("GET", "/api/projects/1/purchase-requests")
        self.assertEqual(st, 200, listed)
        request = next(row for row in listed["requests"] if row["id"] == request_id)
        self.assertEqual(len(request["deliveries"]), 1)
        delivery = request["deliveries"][0]
        self.assertEqual(delivery["receipt_count"], 3)

        # The receipt line values round to [0, 1, 1] kopecks:
        # (499 * 1 + 500) // 1000 = 0; the other two round to 1.
        # Since total value weight is positive, quantity fallback must not apply.
        st, allocated = self.owner.json(
            "POST", f"/api/purchase-deliveries/{delivery['id']}/allocate",
            {"transport_cost": "0.04"})
        self.assertEqual(st, 200, allocated)
        allocations = allocated["allocations"]
        self.assertEqual(
            [row["receipt_id"] for row in allocations],
            sorted(receipt["id"] for receipt in receipts))
        self.assertEqual(
            [row["transport_cost_kop"] for row in allocations], [0, 2, 2])
        self.assertEqual(sum(row["transport_cost_kop"] for row in allocations), 4)

        with sqlite3.connect(self.db) as db:
            persisted = db.execute(
                "SELECT receipt_id, transport_cost_kop FROM purchase_delivery_allocations "
                "WHERE delivery_id=? ORDER BY receipt_id", (delivery["id"],)).fetchall()
            freight_events = db.execute(
                "SELECT cost_delta_kop FROM stock_cost_events "
                "WHERE event_type='freight_adjustment' "
                "AND source_type='purchase_delivery_allocation' "
                "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?) "
                "ORDER BY id", (delivery["id"],)).fetchall()
            delivery_state = db.execute(
                "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                (delivery["id"],)).fetchone()
        self.assertEqual(
            [(row[0], row[1]) for row in persisted],
            [(receipt["id"], expected)
             for receipt, expected in zip(receipts, (0, 2, 2))])
        self.assertEqual([row[0] for row in freight_events], [0, 2, 2])
        self.assertEqual(sum(row[0] for row in freight_events), 4)
        self.assertEqual(delivery_state, ("allocated", 4))


    def test_late_freight_allocation_rolls_back_prior_receipts_in_multi_material_delivery(self):
        suffix = str(time.time_ns())[-12:]
        st, material_a = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал без выдачи для rollback " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material_a)
        st, material_b = self.owner.json("POST", "/api/projects/1/materials", {
            "name": "Материал с выдачей для rollback " + suffix, "unit": "кг"})
        self.assertEqual(st, 201, material_b)

        st, created = self.foreman.json("POST", "/api/projects/1/purchase-requests", {
            "request_id": "multi-rollback-pr-" + suffix,
            "need_by": "2027-03-10",
            "comment": "Атомарный rollback нескольких приёмок одной доставки",
            "items": [
                {"material_id": material_a["id"], "qty": "5"},
                {"material_id": material_b["id"], "qty": "5"},
            ]})
        self.assertEqual(st, 201, created)
        request_id = created["request"]["id"]
        line_a, line_b = created["request"]["lines"]
        st, approved = self.owner.json("POST",
            f"/api/purchase-requests/{request_id}/decision", {"action": "approve"})
        self.assertEqual(st, 200, approved)
        st, ordered = self.owner.json("PATCH",
            f"/api/purchase-requests/{request_id}/order", {
                "supplier": "ООО Атомарный rollback",
                "order_number": "MULTI-ROLLBACK-" + suffix,
                "expected_delivery": "2027-03-11"})
        self.assertEqual(st, 200, ordered)

        delivery_ref = "MULTI-ROLLBACK-TRUCK-" + suffix
        receive_path = f"/api/purchase-requests/{request_id}/receive"
        st, receipt_a = self.owner.json("POST", receive_path, {
            "line_id": line_a["id"], "qty": "5", "price": "100",
            "request_id": "multi-rollback-rc-a-" + suffix,
            "delivery_ref": delivery_ref})
        self.assertEqual(st, 201, receipt_a)
        st, receipt_b = self.owner.json("POST", receive_path, {
            "line_id": line_b["id"], "qty": "5", "price": "100",
            "request_id": "multi-rollback-rc-b-" + suffix,
            "delivery_ref": delivery_ref})
        self.assertEqual(st, 201, receipt_b)
        self.assertEqual(receipt_a["delivery_id"], receipt_b["delivery_id"])
        delivery_id = receipt_a["delivery_id"]

        # Выдаём только второй материал. При распределении первая приёмка
        # успеет получить allocation row/event, а вторая должна вызвать 409.
        st, estimate = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Работа для атомарного rollback " + suffix,
            "unit": "м2", "qty": "5", "price": "100"})
        self.assertEqual(st, 201, estimate)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": estimate["id"], "assignee_id": 2,
            "due_date": "2027-03-12", "plan_qty": "5"})
        self.assertEqual(st, 200, task)
        st, reservation = self.owner.json("POST",
            f"/api/projects/1/materials/{material_b['id']}/reservations", {
                "request_id": "multi-rollback-rsv-" + suffix,
                "qty": "2", "task_id": task["id"],
                "comment": "Выдача второго материала до фрахта"})
        self.assertEqual(st, 201, reservation)
        foreman_id = self.foreman.json("GET", "/api/me")[1]["user"]["id"]
        st, issued = self.owner.json("POST",
            f"/api/stock-reservations/{reservation['id']}/consume", {
                "request_id": "multi-rollback-issue-" + suffix,
                "qty": "1", "issued_to_user_id": foreman_id,
                "comment": "Выдача второго материала до фрахта"})
        self.assertEqual(st, 201, issued)

        with sqlite3.connect(self.db) as db:
            before = {
                "allocations": db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(transport_cost_kop),0) "
                    "FROM purchase_delivery_allocations WHERE delivery_id=?",
                    (delivery_id,)).fetchone(),
                "freight_events": db.execute(
                    "SELECT COUNT(*) FROM stock_cost_events "
                    "WHERE event_type='freight_adjustment' "
                    "AND source_type='purchase_delivery_allocation' "
                    "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?)",
                    (delivery_id,)).fetchone()[0],
                "delivery": db.execute(
                    "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                    (delivery_id,)).fetchone(),
            }
        self.assertEqual(before, {
            "allocations": (0, 0), "freight_events": 0, "delivery": ("open", 0)})

        st, rejected = self.owner.json("POST",
            f"/api/purchase-deliveries/{delivery_id}/allocate",
            {"transport_cost": "10.00"})
        self.assertEqual(st, 409, rejected)

        # Ошибка на второй приёмке обязана откатить уже обработанную первую.
        with sqlite3.connect(self.db) as db:
            after = {
                "allocations": db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(transport_cost_kop),0) "
                    "FROM purchase_delivery_allocations WHERE delivery_id=?",
                    (delivery_id,)).fetchone(),
                "freight_events": db.execute(
                    "SELECT COUNT(*) FROM stock_cost_events "
                    "WHERE event_type='freight_adjustment' "
                    "AND source_type='purchase_delivery_allocation' "
                    "AND source_id IN (SELECT id FROM purchase_delivery_allocations WHERE delivery_id=?)",
                    (delivery_id,)).fetchone()[0],
                "delivery": db.execute(
                    "SELECT status, transport_cost_kop FROM purchase_deliveries WHERE id=?",
                    (delivery_id,)).fetchone(),
            }
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
