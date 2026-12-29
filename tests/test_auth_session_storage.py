"""Unit tests for SQLite-backed authentication session operations."""
import hashlib
import sqlite3
import unittest

from auth_sessions import (
    create_session,
    load_session_user,
    revoke_session,
    revoke_user_sessions,
)


class AuthSessionStorageTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                name TEXT NOT NULL,
                role TEXT NOT NULL,
                company_id INTEGER NOT NULL
            );
            CREATE TABLE sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO users VALUES (1, 'owner', 'Owner', 'owner', 10);
        """)

    def tearDown(self):
        self.conn.close()

    def test_create_and_load_session_returns_joined_user(self):
        create_session(self.conn, 1, "token-valid", "2026-01-01T00:00:00+00:00",
                       "2999-01-01T00:00:00+00:00")
        self.conn.commit()
        user = load_session_user(self.conn, "token-valid")
        self.assertEqual(user["id"], 1)
        self.assertEqual(user["username"], "owner")
        self.assertEqual(user["session_expires_at"], "2999-01-01T00:00:00+00:00")
        stored = self.conn.execute("SELECT token_hash FROM sessions").fetchone()[0]
        self.assertEqual(stored, hashlib.sha256(b"token-valid").hexdigest())
        self.assertNotEqual(stored, "token-valid")

    def test_expired_session_is_deleted_and_committed(self):
        create_session(self.conn, 1, "token-expired", "2000-01-01T00:00:00+00:00",
                       "2000-01-02T00:00:00+00:00")
        self.conn.commit()
        self.assertIsNone(load_session_user(self.conn, "token-expired"))
        # The helper commits expiry cleanup before returning.
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE token_hash=?", (hashlib.sha256(b"token-expired").hexdigest(),)
        ).fetchone()[0], 0)

    def test_missing_session_returns_none(self):
        self.assertIsNone(load_session_user(self.conn, "missing"))

    def test_revoke_one_session(self):
        create_session(self.conn, 1, "token-a", "2026-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00")
        create_session(self.conn, 1, "token-b", "2026-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00")
        revoke_session(self.conn, "token-a")
        self.conn.commit()
        self.assertIsNone(load_session_user(self.conn, "token-a"))
        self.assertIsNotNone(load_session_user(self.conn, "token-b"))

    def test_revoke_all_user_sessions(self):
        create_session(self.conn, 1, "token-a", "2026-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00")
        create_session(self.conn, 1, "token-b", "2026-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00")
        revoke_user_sessions(self.conn, 1)
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
