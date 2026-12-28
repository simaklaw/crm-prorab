"""Проверки инфраструктурного адаптера SQLite."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import server


class DatabaseConnectionTests(unittest.TestCase):
    def test_connection_applies_required_pragmas(self):
        with tempfile.TemporaryDirectory(prefix="crm_db_") as tmp:
            path = Path(tmp) / "app.sqlite3"
            conn = db.connect(path)
            try:
                self.assertIsInstance(conn, sqlite3.Connection)
                self.assertIsInstance(conn.execute("SELECT 1").fetchone(), sqlite3.Row)
                self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            finally:
                conn.close()

    def test_server_compatibility_wrapper_uses_current_db_path(self):
        with tempfile.TemporaryDirectory(prefix="crm_server_db_") as tmp:
            path = Path(tmp) / "selected.sqlite3"
            with patch.object(server, "DB_PATH", str(path)):
                conn = server.connect()
                try:
                    conn.execute("CREATE TABLE compatibility_probe (value TEXT)")
                    conn.execute("INSERT INTO compatibility_probe VALUES ('ok')")
                    self.assertEqual(
                        conn.execute("SELECT value FROM compatibility_probe").fetchone()["value"],
                        "ok",
                    )
                finally:
                    conn.close()
            self.assertTrue(path.exists())

    def test_missing_database_path_is_rejected(self):
        with self.assertRaises(ValueError):
            db.connect(None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
