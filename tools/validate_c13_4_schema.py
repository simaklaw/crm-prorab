"""Offline integrity and compilation check for the pinned C13.4 XSD bundle.

This developer tool validates the local schema package only. It does not validate
an XML instance, source data, identifier provenance, authority, or signatures.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from lxml import etree


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMA_ROOT = (
    PROJECT_ROOT / "docs" / "schemas" / "general-work-journal" / "c13_4"
)
EXPECTED_SCHEMA_ID = "C13.4"
EXPECTED_SCHEMA_VERSION = "4.0"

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


class SchemaBundleError(ValueError):
    """Raised when the pinned schema bundle is incomplete or inconsistent."""


def _resolved_bundle_path(root: Path, relative_path: str) -> Path:
    if not isinstance(relative_path, str) or not relative_path:
        raise SchemaBundleError("Manifest contains an empty or non-text path")
    posix_path = PurePosixPath(relative_path)
    if (
        posix_path.is_absolute()
        or ".." in posix_path.parts
        or "\\" in relative_path
        or posix_path.as_posix() != relative_path
    ):
        raise SchemaBundleError(f"Unsafe manifest path: {relative_path!r}")

    root_resolved = root.resolve()
    candidate = (root_resolved / Path(*posix_path.parts)).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise SchemaBundleError(f"Manifest path escapes schema bundle: {relative_path}")
    return candidate


def validate_manifest(schema_root: Path = DEFAULT_SCHEMA_ROOT) -> list[str]:
    """Verify every file recorded in MANIFEST.json and return its path list."""
    root = Path(schema_root).resolve()
    manifest_path = root / "MANIFEST.json"
    try:
        manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SchemaBundleError(f"Cannot read {manifest_path}: {exc}") from exc

    if manifest.get("schema_id") != EXPECTED_SCHEMA_ID:
        raise SchemaBundleError(
            f"Expected schema_id {EXPECTED_SCHEMA_ID!r}, got {manifest.get('schema_id')!r}"
        )
    if manifest.get("schema_version") != EXPECTED_SCHEMA_VERSION:
        raise SchemaBundleError(
            "Expected schema_version "
            f"{EXPECTED_SCHEMA_VERSION!r}, got {manifest.get('schema_version')!r}"
        )

    files = manifest.get("files")
    if not isinstance(files, list):
        raise SchemaBundleError("Manifest field 'files' must be a list")

    recorded_paths: list[str] = []
    seen_paths: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise SchemaBundleError("Each manifest file entry must be an object")
        relative_path = entry.get("path")
        path = _resolved_bundle_path(root, relative_path)
        if relative_path in seen_paths:
            raise SchemaBundleError(f"Duplicate manifest path: {relative_path}")
        seen_paths.add(relative_path)
        recorded_paths.append(relative_path)

        expected_hash = entry.get("sha256")
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise SchemaBundleError(f"Invalid SHA-256 in manifest for {relative_path}")
        if not path.is_file():
            raise SchemaBundleError(f"Missing manifest file: {relative_path}")

        content = path.read_bytes()
        actual_hash = hashlib.sha256(content).hexdigest()
        if actual_hash != expected_hash:
            raise SchemaBundleError(f"SHA-256 mismatch: {relative_path}")
        expected_bytes = entry.get("bytes")
        if expected_bytes is not None and expected_bytes != len(content):
            raise SchemaBundleError(f"Byte-length mismatch: {relative_path}")

    missing_xsd = sorted(EXPECTED_XSD_PATHS - seen_paths)
    if missing_xsd:
        raise SchemaBundleError(f"XSD files missing from manifest: {missing_xsd}")
    if not recorded_paths:
        raise SchemaBundleError("Manifest contains no files")
    return recorded_paths


def compile_schema_bundle(schema_root: Path = DEFAULT_SCHEMA_ROOT) -> dict[str, int]:
    """Compile all pinned XSDs with network access and DTD loading disabled."""
    root = Path(schema_root).resolve()
    actual_paths = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.xsd")
        if path.is_file()
    }
    if actual_paths != EXPECTED_XSD_PATHS:
        missing = sorted(EXPECTED_XSD_PATHS - actual_paths)
        unexpected = sorted(actual_paths - EXPECTED_XSD_PATHS)
        raise SchemaBundleError(
            f"Unexpected XSD inventory; missing={missing}, unexpected={unexpected}"
        )

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
    )
    for relative_path in sorted(EXPECTED_XSD_PATHS):
        try:
            schema_document = etree.parse(str(root / relative_path), parser)
            etree.XMLSchema(schema_document)
        except (OSError, etree.XMLSyntaxError, etree.XMLSchemaParseError) as exc:
            raise SchemaBundleError(f"Cannot compile {relative_path}: {exc}") from exc

    for relative_path in sorted(ENTRYPOINT_PATHS):
        try:
            schema_document = etree.parse(str(root / relative_path), parser)
        except (OSError, etree.XMLSyntaxError) as exc:
            raise SchemaBundleError(f"Cannot parse entrypoint {relative_path}: {exc}") from exc
        schema_root = schema_document.getroot()
        if schema_root.get("version") != EXPECTED_SCHEMA_VERSION:
            raise SchemaBundleError(
                f"Unexpected XSD version in {relative_path}: {schema_root.get('version')!r}"
            )
        if not schema_root.get("targetNamespace"):
            raise SchemaBundleError(f"Missing targetNamespace in {relative_path}")

    return {"xsd_files": len(actual_paths), "entrypoints": len(ENTRYPOINT_PATHS)}


def validate_schema_bundle(schema_root: Path = DEFAULT_SCHEMA_ROOT) -> dict[str, int]:
    """Verify manifest integrity, expected inventory, and offline XSD compilation."""
    manifest_files = validate_manifest(schema_root)
    schema_counts = compile_schema_bundle(schema_root)
    return {"manifest_files": len(manifest_files), **schema_counts}


def main() -> int:
    try:
        summary = validate_schema_bundle()
    except SchemaBundleError as exc:
        print(f"C13.4 schema check failed: {exc}", file=sys.stderr)
        return 1

    print(
        "C13.4 schema bundle OK: "
        f"{summary['manifest_files']} manifest files, "
        f"{summary['xsd_files']} XSDs, "
        f"{summary['entrypoints']} entrypoint schemas compiled offline. "
        "No XML instance was validated."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
