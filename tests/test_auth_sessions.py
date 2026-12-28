"""HTTP integration tests for authentication and session lifecycle."""
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class AuthSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="crm_auth_")
        self.db_path = Path(self.tmp.name) / "auth.sqlite3"
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
             "--port", str(self.port), "--db", str(self.db_path)],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                with urllib.request.urlopen(self.base + "/api/health", timeout=1):
                    break
            except Exception:
                time.sleep(0.1)
        else:
            self.proc.kill()
            self.fail("сервер авторизации не запустился")

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(timeout=10)
        self.tmp.cleanup()

    def request(self, method, path, body=None, cookie=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(self.base + path, data=data,
                                     method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else {}, response.headers
        except urllib.error.HTTPError as error:
            raw = error.read()
            return error.code, json.loads(raw) if raw else {}, error.headers

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def login(self, username="owner", password="owner123"):
        return self.request("POST", "/api/login",
                            {"username": username, "password": password})

    def test_bad_password_does_not_create_session(self):
        status, _, _ = self.login(password="incorrect")
        self.assertEqual(status, 401)
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_login_cookie_security_attributes(self):
        status, _, headers = self.login()
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn("crm_session=", cookie)
        self.assertIn("Path=/", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Max-Age=604800", cookie)
        # Secure намеренно не ставится для поддерживаемого локального HTTP-режима.
        self.assertNotIn("Secure", cookie)

    def test_expired_session_is_rejected_and_deleted(self):
        status, _, headers = self.login()
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
        token = cookie.split("=", 1)[1]
        with self.db() as conn:
            conn.execute("UPDATE sessions SET expires_at=? WHERE token=?",
                         ("2000-01-01T00:00:00+00:00", token))
            conn.commit()
        status, _, _ = self.request("GET", "/api/overview", cookie=cookie)
        self.assertEqual(status, 401)
        with self.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE token=?", (token,)).fetchone()[0], 0)

    def test_logout_invalidates_server_side_session(self):
        status, _, headers = self.login()
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
        status, _, logout_headers = self.request("POST", "/api/logout", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", logout_headers.get("Set-Cookie", ""))
        status, _, _ = self.request("GET", "/api/overview", cookie=cookie)
        self.assertEqual(status, 401)

    def test_password_change_invalidates_all_existing_sessions(self):
        status, _, headers = self.login()
        self.assertEqual(status, 200)
        old_cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
        status, _, _ = self.request("PATCH", "/api/me/password", {
            "current_password": "owner123", "new_password": "owner456"
        }, cookie=old_cookie)
        self.assertEqual(status, 200)
        status, _, _ = self.request("GET", "/api/overview", cookie=old_cookie)
        self.assertEqual(status, 401)
        self.assertEqual(self.login(password="owner123")[0], 401)
        self.assertEqual(self.login(password="owner456")[0], 200)

    def test_disabled_user_me_endpoint_does_not_expose_profile(self):
        status, _, headers = self.login("prorab", "prorab123")
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
        with self.db() as conn:
            conn.execute("UPDATE users SET is_active=0 WHERE username='prorab'")
            conn.commit()
        status, data, _ = self.request("GET", "/api/me", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIsNone(data.get("user"))
        with self.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE user_id=("
                "SELECT id FROM users WHERE username='prorab')"
            ).fetchone()[0], 0)

    def test_disabled_user_cannot_login_or_use_existing_session(self):
        status, _, headers = self.login("prorab", "prorab123")
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "").split(";", 1)[0]
        with self.db() as conn:
            conn.execute("UPDATE users SET is_active=0 WHERE username='prorab'")
            conn.commit()
        status, data, _ = self.request("GET", "/api/overview", cookie=cookie)
        self.assertEqual(status, 403)
        self.assertIn("отключена", data.get("error", "").lower())
        status, _, _ = self.login("prorab", "prorab123")
        self.assertEqual(status, 403)
        with self.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM sessions s JOIN users u ON u.id=s.user_id "
                "WHERE u.username='prorab'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
