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

    def test_existing_database_gets_archive_columns_and_write_guards(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            old_schema = server.SCHEMA.replace(
                "  archived_at TEXT, archived_by INTEGER REFERENCES users(id),\n"
                "  archive_reason TEXT NOT NULL DEFAULT '',\n", "")
            self.assertNotEqual(old_schema, server.SCHEMA)
            conn.executescript(old_schema)
            conn.execute(
                "INSERT INTO companies (id, name, inn, customer_name) VALUES (1,'Legacy','', '')")
            conn.execute(
                "INSERT INTO projects (id, company_id, name, address) VALUES (1,1,'Старый объект','')")
            conn.commit()

            server.ensure_columns(conn)
            server.ensure_project_archive_triggers(conn)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(projects)")}
            self.assertTrue({"archived_at", "archived_by", "archive_reason"}.issubset(columns))
            project = conn.execute("SELECT * FROM projects WHERE id=1").fetchone()
            self.assertEqual(project["name"], "Старый объект")
            self.assertIsNone(project["archived_at"])

            conn.execute("UPDATE projects SET archived_at='2026-12-28T00:00:00+00:00' WHERE id=1")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "PROJECT_ARCHIVED"):
                conn.execute(
                    "INSERT INTO estimate_items (project_id, name, unit, qty_milli, price_kop, created_at) "
                    "VALUES (1,'Нельзя добавить','шт',1000,100,'2026-12-28')")
        finally:
            conn.close()

    def test_missing_database_path_is_rejected(self):
        with self.assertRaises(ValueError):
            db.connect(None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
