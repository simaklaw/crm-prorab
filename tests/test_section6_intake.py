"""Tests for the disabled Section 6 intake storage foundation (no upload API)."""
from __future__ import annotations

import hashlib
import sqlite3
import unittest

import server


class Section6ImportStorageMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(server.SCHEMA)
        server.ensure_columns(self.conn)
        server.apply_schema_migrations(self.conn)
        server.ensure_project_archive_triggers(self.conn)

        self.conn.execute(
            "INSERT INTO companies (id,name,inn,customer_name) VALUES (1,'Company A','','')")
        self.conn.execute(
            "INSERT INTO companies (id,name,inn,customer_name) VALUES (2,'Company B','','')")
        self.conn.execute(
            "INSERT INTO users (id,company_id,username,name,role,salt,password_hash) "
            "VALUES (1,1,'owner-a','Owner A','owner','salt','hash')")
        self.conn.execute(
            "INSERT INTO users (id,company_id,username,name,role,salt,password_hash) "
            "VALUES (2,2,'owner-b','Owner B','owner','salt','hash')")
        self.conn.execute(
            "INSERT INTO projects (id,company_id,name,address) VALUES (1,1,'Project A1','')")
        self.conn.execute(
            "INSERT INTO projects (id,company_id,name,address) VALUES (2,1,'Project A2','')")
        self._insert_journal(1, 1, 1, "journal-a1")
        self._insert_journal(2, 1, 2, "journal-a2")

    def tearDown(self) -> None:
        self.conn.close()

    def _insert_journal(self, journal_id: int, company_id: int, project_id: int, request_id: str) -> None:
        self.conn.execute(
            "INSERT INTO construction_journals "
            "(id,company_id,project_id,journal_number,construction_type,start_date,"
            "request_id,request_fingerprint,created_by,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (journal_id, company_id, project_id, f"J-{journal_id}", "construction",
             "2026-01-01", request_id, "f" * 64, 1, "2026-12-31T00:00:00Z"),
        )

    def _insert_import(self, **overrides) -> int:
        content = overrides.pop("content", b"<gsn35/>\n")
        values = {
            "company_id": 1,
            "project_id": 1,
            "journal_id": 1,
            "request_id": "intake-request-1",
            "request_fingerprint": "a" * 64,
            "source_filename": "gsn35.xml",
            "declared_mime": "application/xml",
            "detected_mime": "application/xml",
            "source_claim": "Declared source",
            "channel_claim": "manual_upload",
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "content": content,
            "imported_by": 1,
            "imported_by_name": "Owner A",
            "received_at": "2026-12-31T00:00:00Z",
            "replacement_of_id": None,
        }
        values.update(overrides)
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        cursor = self.conn.execute(
            f"INSERT INTO section6_imports ({columns}) VALUES ({placeholders})",
            tuple(values.values()),
        )
        return int(cursor.lastrowid)

    def _insert_event(self, import_id: int, **overrides) -> int:
        values = {
            "import_id": import_id,
            "company_id": 1,
            "project_id": 1,
            "journal_id": 1,
            "event_type": "received",
            "details": "{}",
            "actor_id": 1,
            "actor_name": "Owner A",
            "created_at": "2026-12-31T00:00:01Z",
        }
        values.update(overrides)
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        cursor = self.conn.execute(
            f"INSERT INTO section6_import_events ({columns}) VALUES ({placeholders})",
            tuple(values.values()),
        )
        return int(cursor.lastrowid)

    def test_migration_18_is_registered_and_idempotent(self) -> None:
        row = self.conn.execute(
            "SELECT name FROM schema_migrations WHERE version=18").fetchone()
        self.assertEqual(row["name"], "section6_import_storage")
        server.apply_schema_migrations(self.conn)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=18").fetchone()[0],
            1,
        )
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='section6_imports'"
        ).fetchone())
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='section6_import_events'"
        ).fetchone())

    def test_import_preserves_bytelength_hash_and_scoped_duplicate_rules(self) -> None:
        content = b"<test-source>unchanged</test-source>\x00"
        import_id = self._insert_import(content=content)
        row = self.conn.execute(
            "SELECT content,size_bytes,sha256 FROM section6_imports WHERE id=?", (import_id,)
        ).fetchone()
        self.assertEqual(bytes(row["content"]), content)
        self.assertEqual(row["size_bytes"], len(content))
        self.assertEqual(row["sha256"], hashlib.sha256(content).hexdigest())

        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_import(request_id="different-request", content=content)
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_import(request_fingerprint="b" * 64, content=b"<different/>")

        # Identical bytes can be attached to another journal only by a separate explicit import.
        second_id = self._insert_import(
            company_id=1, project_id=2, journal_id=2, request_id="journal-two",
            request_fingerprint="c" * 64, content=content,
        )
        self.assertNotEqual(import_id, second_id)

    def test_database_checks_hash_content_size_and_initial_size_limit(self) -> None:
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_import(request_id="bad-size", size_bytes=99)
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_import(request_id="bad-hash", sha256="z" * 64)
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_import(request_id="empty-content", content=b"")
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_import(request_id="oversized", size_bytes=26214401,
                                content=b"x" * 26214401)

    def test_insert_requires_matching_active_journal_and_unarchived_project(self) -> None:
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_SCOPE_MISMATCH"):
            self._insert_import(request_id="foreign-company", company_id=2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_SCOPE_MISMATCH"):
            self._insert_import(request_id="foreign-actor", imported_by=2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_SCOPE_MISMATCH"):
            self._insert_import(request_id="foreign-project", project_id=2)

        self.conn.execute("UPDATE construction_journals SET status='closed' WHERE id=1")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_SCOPE_MISMATCH"):
            self._insert_import(request_id="closed-journal")

        self.conn.execute("UPDATE construction_journals SET status='active' WHERE id=1")
        self.conn.execute(
            "UPDATE projects SET archived_at='2026-12-31T00:00:00Z',archived_by=1 WHERE id=1")
        with self.assertRaises(sqlite3.IntegrityError):
            self._insert_import(request_id="archived-project")

    def test_replacement_must_stay_in_same_company_project_and_journal(self) -> None:
        prior_id = self._insert_import()
        replacement_id = self._insert_import(
            request_id="replacement", request_fingerprint="b" * 64,
            content=b"<replacement/>", replacement_of_id=prior_id,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT replacement_of_id FROM section6_imports WHERE id=?", (replacement_id,)
            ).fetchone()[0],
            prior_id,
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_SCOPE_MISMATCH"):
            self._insert_import(
                company_id=1, project_id=2, journal_id=2,
                request_id="foreign-replacement", request_fingerprint="c" * 64,
                content=b"<foreign-replacement/>", replacement_of_id=prior_id,
            )

    def test_import_and_event_rows_are_append_only(self) -> None:
        import_id = self._insert_import()
        event_id = self._insert_event(import_id)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_IMPORT_IMMUTABLE"):
            self.conn.execute("UPDATE section6_imports SET source_claim='changed' WHERE id=?",
                              (import_id,))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_IMPORT_IMMUTABLE"):
            self.conn.execute("DELETE FROM section6_imports WHERE id=?", (import_id,))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_IMPORT_EVENT_IMMUTABLE"):
            self.conn.execute("UPDATE section6_import_events SET details='changed' WHERE id=?",
                              (event_id,))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_IMPORT_EVENT_IMMUTABLE"):
            self.conn.execute("DELETE FROM section6_import_events WHERE id=?", (event_id,))

    def test_insert_or_replace_cannot_bypass_append_only_guards(self) -> None:
        import_id = self._insert_import()
        event_id = self._insert_event(import_id)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_IMPORT_IMMUTABLE"):
            self.conn.execute(
                "INSERT OR REPLACE INTO section6_imports "
                "(company_id,project_id,journal_id,request_id,request_fingerprint,source_filename,"
                "detected_mime,size_bytes,sha256,content,imported_by,received_at) "
                "VALUES (1,1,1,'intake-request-1',?,'replacement.xml','application/xml',"
                "?,?,?,1,'2026-12-31T00:01:00Z')",
                ("b" * 64, len(b"<replacement/>"),
                 hashlib.sha256(b"<replacement/>").hexdigest(), b"<replacement/>"),
            )
        stored = self.conn.execute(
            "SELECT content,request_fingerprint FROM section6_imports WHERE id=?",
            (import_id,),
        ).fetchone()
        self.assertEqual(bytes(stored["content"]), b"<gsn35/>\n")
        self.assertEqual(stored["request_fingerprint"], "a" * 64)

        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_IMPORT_EVENT_IMMUTABLE"):
            self.conn.execute(
                "INSERT OR REPLACE INTO section6_import_events "
                "(id,import_id,company_id,project_id,journal_id,event_type,details,created_at) "
                "VALUES (?, ?, 1, 1, 1, 'received', 'replaced', '2026-12-31T00:02:00Z')",
                (event_id, import_id),
            )
        self.assertEqual(
            self.conn.execute(
                "SELECT details FROM section6_import_events WHERE id=?", (event_id,)
            ).fetchone()[0],
            "{}",
        )

    def test_event_must_match_import_scope_and_actor_company(self) -> None:
        import_id = self._insert_import()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_EVENT_SCOPE_MISMATCH"):
            self._insert_event(import_id, project_id=2, journal_id=2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "SECTION6_EVENT_SCOPE_MISMATCH"):
            self._insert_event(import_id, actor_id=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
