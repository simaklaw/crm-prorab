"""Integrity and offline compilation checks for the official OZHR C13.4 schemas."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.validate_c13_4_schema import (
    EXPECTED_XSD_PATHS,
    SchemaBundleError,
    compile_schema_bundle,
    validate_manifest,
    validate_schema_bundle,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_ROOT = PROJECT_ROOT / "docs" / "schemas" / "general-work-journal" / "c13_4"
MANIFEST_PATH = SCHEMA_ROOT / "MANIFEST.json"
MAPPING_PATH = SCHEMA_ROOT / "CRM_XSD_MAPPING.md"
REPORTS_ROOT = SCHEMA_ROOT / "mapping" / "reports"

EXPECTED_MAPPING_REPORTS = {
    "01-gsn35.md",
    "02-BuildingInfo.md",
    "03-GeneralWorkJournal.md",
    "04-WorkInfo.md",
    "05-generalWorkJournalTitlePage.md",
    "06-BuildingParticipants.md",
    "07-Participants.md",
    "08-idConstructionControlRepresentative.md",
    "09-idDesignerSupervisionRepresentative.md",
    "10-sk5111.md",
}


class OfficialOZHRSchemaBundleTest(unittest.TestCase):
    def test_completed_analytical_mapping_has_exactly_ten_reports(self) -> None:
        self.assertTrue(MAPPING_PATH.is_file(), "Missing C13.4 CRM mapping master document")
        mapping_text = MAPPING_PATH.read_text(encoding="utf-8")
        self.assertIn("**Статус аналитической карты:** составлена", mapping_text)

        actual_reports = {
            path.name for path in REPORTS_ROOT.glob("*.md") if path.is_file()
        }
        self.assertEqual(EXPECTED_MAPPING_REPORTS, actual_reports)

    def test_manifest_checksums_match_all_preserved_source_files(self) -> None:
        recorded_paths = validate_manifest(SCHEMA_ROOT)
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["files"]), len(recorded_paths))
        self.assertTrue(EXPECTED_XSD_PATHS.issubset(set(recorded_paths)))

    def test_manifest_checker_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            schema_root = base / "schemas"
            schema_root.mkdir()
            outside_file = base / "outside.txt"
            outside_file.write_text("not part of the schema bundle", encoding="utf-8")
            manifest = {
                "schema_id": "C13.4",
                "schema_version": "4.0",
                "files": [{"path": "../outside.txt", "sha256": "0" * 64}],
            }
            (schema_root / "MANIFEST.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
            with self.assertRaisesRegex(SchemaBundleError, "Unsafe manifest path"):
                validate_manifest(schema_root)

    def test_manifest_checker_rejects_hash_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            schema_root = Path(temp_dir)
            (schema_root / "source.txt").write_text("actual content", encoding="utf-8")
            manifest = {
                "schema_id": "C13.4",
                "schema_version": "4.0",
                "files": [{
                    "path": "source.txt",
                    "sha256": "0" * 64,
                    "bytes": len("actual content"),
                }],
            }
            (schema_root / "MANIFEST.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
            with self.assertRaisesRegex(SchemaBundleError, "SHA-256 mismatch"):
                validate_manifest(schema_root)

    def test_bundle_has_exactly_the_expected_schema_files(self) -> None:
        actual = {
            path.relative_to(SCHEMA_ROOT).as_posix()
            for path in SCHEMA_ROOT.rglob("*.xsd")
        }
        self.assertEqual(EXPECTED_XSD_PATHS, actual)

    def test_all_schemas_compile_offline_with_local_imports(self) -> None:
        result = compile_schema_bundle(SCHEMA_ROOT)
        self.assertEqual(14, result["xsd_files"])
        self.assertEqual(10, result["entrypoints"])

    def test_complete_schema_bundle_check_passes(self) -> None:
        result = validate_schema_bundle(SCHEMA_ROOT)
        self.assertEqual(14, result["xsd_files"])
        self.assertEqual(10, result["entrypoints"])
        self.assertGreater(result["manifest_files"], result["xsd_files"])


if __name__ == "__main__":
    unittest.main()
