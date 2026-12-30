"""Integrity and offline compilation checks for the official OZHR C13.4 schemas."""
from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from lxml import etree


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

EXPECTED_XSD_PATHS = {
    "gsn/gsn35.xsd",
    "idCommon/BuildingInfo.xsd",
    "idJournals/GeneralWorkJournal.xsd",
    "idJournals/WorkInfo.xsd",
    "idJournals/generalWorkJournalTitlePage.xsd",
    "participants/BuildingParticipants.xsd",
    "participants/Participants.xsd",
    "participants/idConstructionControlRepresentative.xsd",
    "participants/idDesignerSupervisionRepresentative.xsd",
    "sk/sk5111.xsd",
    "types/BaseDocument.xsd",
    "types/BaseTypes.xsd",
    "types/CommonTypes.xsd",
    "types/Xmldsig.xsd",
}

ENTRYPOINT_PATHS = {
    "gsn/gsn35.xsd",
    "idCommon/BuildingInfo.xsd",
    "idJournals/GeneralWorkJournal.xsd",
    "idJournals/WorkInfo.xsd",
    "idJournals/generalWorkJournalTitlePage.xsd",
    "participants/BuildingParticipants.xsd",
    "participants/Participants.xsd",
    "participants/idConstructionControlRepresentative.xsd",
    "participants/idDesignerSupervisionRepresentative.xsd",
    "sk/sk5111.xsd",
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
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        recorded = {item["path"]: item["sha256"] for item in manifest["files"]}
        self.assertEqual(len(recorded), len(manifest["files"]))
        for relative_path, expected_hash in recorded.items():
            with self.subTest(path=relative_path):
                file_path = SCHEMA_ROOT / relative_path
                self.assertTrue(file_path.is_file(), f"Missing manifest file: {relative_path}")
                actual_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
                self.assertEqual(expected_hash, actual_hash)

    def test_bundle_has_exactly_the_expected_schema_files(self) -> None:
        actual = {
            path.relative_to(SCHEMA_ROOT).as_posix()
            for path in SCHEMA_ROOT.rglob("*.xsd")
        }
        self.assertEqual(EXPECTED_XSD_PATHS, actual)

    def test_all_schemas_compile_offline_with_local_imports(self) -> None:
        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            huge_tree=False,
        )
        for relative_path in sorted(EXPECTED_XSD_PATHS):
            with self.subTest(path=relative_path):
                schema_document = etree.parse(str(SCHEMA_ROOT / relative_path), parser)
                etree.XMLSchema(schema_document)

    def test_ten_document_schemas_identify_version_4(self) -> None:
        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            load_dtd=False,
            huge_tree=False,
        )
        self.assertEqual(10, len(ENTRYPOINT_PATHS))
        for relative_path in sorted(ENTRYPOINT_PATHS):
            with self.subTest(path=relative_path):
                root = etree.parse(str(SCHEMA_ROOT / relative_path), parser).getroot()
                self.assertEqual("4.0", root.get("version"))
                self.assertTrue(root.get("targetNamespace"))


if __name__ == "__main__":
    unittest.main()
