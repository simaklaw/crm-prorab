"""Тесты захода 2: анализ 3D-мешей (trimesh/встроенный парсер) и смены/время.

Запуск: python -B -m unittest tests.test_mesh_time -v
"""
import base64
import json
import struct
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

OBJ_CUBE = """v -1 -1 -1
v 1 -1 -1
v 1 1 -1
v -1 1 -1
v -1 -1 1
v 1 -1 1
v 1 1 1
v -1 1 1
f 1 2 3
f 1 3 4
f 8 7 6
f 8 6 5
f 2 1 5
f 2 5 6
f 3 2 6
f 3 6 7
f 4 3 7
f 4 7 8
f 4 8 5
f 4 5 1
"""

STL_ASCII = """solid cube
facet normal 0 0 1
outer loop
vertex 0 0 0
vertex 1 0 0
vertex 1 1 0
endloop
endfacet
endsolid cube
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

    def login(self, u, p):
        return self.json("POST", "/api/login", {"username": u, "password": p})


class MeshTimeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="crm_mesh_")
        cls.db = Path(cls.tmp) / "mesh.sqlite3"
        cls.proc, cls.base = start_server(cls.db, 8896)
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

    def _upload(self, name, data_bytes):
        st, body = self.owner.json("POST", "/api/projects/1/files", {
            "filename": name, "mime": "model/obj",
            "content_b64": base64.b64encode(data_bytes).decode()})
        self.assertEqual(st, 201, body)
        return body["id"]

    def test_01_mesh_info_obj_and_stl(self):
        fid = self._upload("cube.obj", OBJ_CUBE.encode())
        st, info = self.owner.json("GET", f"/api/files/{fid}/mesh-info")
        self.assertEqual(st, 200, info)
        self.assertEqual(info["triangles"], 12)
        self.assertEqual(info["dimensions"], [2.0, 2.0, 2.0])
        self.assertAlmostEqual(info["volume"], 8.0, places=3)
        self.assertAlmostEqual(info["surface_area"], 24.0, places=3)
        self.assertIn(info["engine"], ("trimesh", "builtin"))

        fid2 = self._upload("tri.stl", STL_ASCII.encode())
        st, info = self.owner.json("GET", f"/api/files/{fid2}/mesh-info")
        self.assertEqual(st, 200, info)
        self.assertEqual(info["triangles"], 1)

    def test_02_mesh_info_rejects_non_model_and_glb(self):
        fid = self._upload("notes.txt", b"hello")
        st, _ = self.owner.json("GET", f"/api/files/{fid}/mesh-info")
        # txt попадает в kind=plan/photo по расширению, но не model3d
        self.assertIn(st, (400, 404))

        fid = self._upload("model.glb", b"glTF\x02\x00\x00\x00fake")
        st, body = self.owner.json("GET", f"/api/files/{fid}/mesh-info")
        self.assertEqual(st, 400, body)
        self.assertIn("GLB", str(body))

        st, _ = Client(self.base).json("GET", f"/api/files/{fid}/mesh-info")
        self.assertEqual(st, 401)

    def test_03_shifts_and_time(self):
        # Смены и табель доступны прорабу только после назначения на объект.
        st, estimate = self.owner.json("POST", "/api/projects/1/estimate/manual", {
            "name": "Подготовительные работы", "unit": "смена",
            "qty": "10", "price": "1000"})
        self.assertEqual(st, 201, estimate)
        st, task = self.owner.json("POST", "/api/projects/1/tasks", {
            "estimate_item_id": estimate["id"], "assignee_id": 2,
            "due_date": "2027-02-10", "plan_qty": "10"})
        self.assertEqual(st, 200, task)

        st, data = self.owner.json("POST", "/api/projects/1/shifts", {
            "user_id": 2, "work_date": "2027-02-01",
            "start_time": "08:00", "end_time": "17:00", "note": "Бригада А"})
        self.assertEqual(st, 201, data)
        shift_id = data["id"]

        # Конец раньше начала = ночная смена через полночь (17:00–08:00 = 15 часов).
        st, data = self.owner.json("POST", "/api/projects/1/shifts", {
            "user_id": 2, "work_date": "2027-02-02",
            "start_time": "17:00", "end_time": "08:00"})
        self.assertEqual(st, 201, data)
        self.assertEqual(data["duration_minutes"], 900)
        self.assertTrue(data["is_night"])
        # Совпадение начала и конца по-прежнему запрещено.
        st, _ = self.owner.json("POST", "/api/projects/1/shifts", {
            "user_id": 2, "work_date": "2027-02-03",
            "start_time": "08:00", "end_time": "08:00"})
        self.assertEqual(st, 400)
        # Несуществующая дата запрещена.
        st, _ = self.owner.json("POST", "/api/projects/1/shifts", {
            "user_id": 2, "work_date": "2027-02-30",
            "start_time": "08:00", "end_time": "17:00"})
        self.assertEqual(st, 400)
        # Прораб смены не создаёт.
        st, _ = self.foreman.json("POST", "/api/projects/1/shifts", {
            "user_id": 2, "work_date": "2027-02-01",
            "start_time": "08:00", "end_time": "17:00"})
        self.assertEqual(st, 403)

        st, data = self.owner.json("GET", "/api/projects/1/shifts")
        self.assertEqual(st, 200)
        self.assertEqual(len(data["shifts"]), 2)
        self.assertEqual(data["shifts"][0]["user_name"], "Иван Петров")

        # Время: владелец ведёт за прораба, прораб — только за себя.
        st, data = self.owner.json("POST", "/api/projects/1/time-entries", {
            "user_id": 2, "work_date": "2027-02-01", "minutes": 480, "kind": "work"})
        self.assertEqual(st, 201, data)
        tid = data["id"]

        st, data = self.foreman.json("POST", "/api/projects/1/time-entries", {
            "user_id": 1, "work_date": "2027-02-01", "minutes": 60, "kind": "work"})
        self.assertEqual(st, 201, data)  # user_id игнорируется: записан на прораба

        st, data = self.foreman.json("GET", "/api/projects/1/time-entries")
        self.assertEqual(st, 200)
        self.assertEqual(data["total_minutes"], 540)

        # Границы минут и вида записи.
        st, _ = self.owner.json("POST", "/api/projects/1/time-entries", {
            "user_id": 2, "work_date": "2027-02-01", "minutes": 0})
        self.assertEqual(st, 400)
        st, _ = self.owner.json("POST", "/api/projects/1/time-entries", {
            "user_id": 2, "work_date": "2027-02-01", "minutes": 99999})
        self.assertEqual(st, 400)
        st, _ = self.owner.json("POST", "/api/projects/1/time-entries", {
            "user_id": 2, "work_date": "2027-02-01", "minutes": 30, "kind": "party"})
        self.assertEqual(st, 400)

        # Прораб время не удаляет; владелец удаляет смену и запись.
        st, _ = self.foreman.json("DELETE", f"/api/time-entries/{tid}")
        self.assertEqual(st, 403)
        st, _ = self.owner.json("DELETE", f"/api/time-entries/{tid}")
        self.assertEqual(st, 200)
        st, _ = self.owner.json("DELETE", f"/api/shifts/{shift_id}")
        self.assertEqual(st, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
