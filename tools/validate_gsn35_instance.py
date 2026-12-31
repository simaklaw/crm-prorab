"""Read-only offline inspection of a synthetic or locally supplied gsn35 XML.

This developer tool never writes to the CRM database, creates Section 6 records,
resolves root-list GUIDs, or verifies source, authority, or XMLDSig cryptography.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from lxml import etree

from validate_c13_4_schema import (
    DEFAULT_SCHEMA_ROOT,
    SchemaBundleError,
    validate_manifest,
)


MAX_XML_BYTES = 25 * 1024 * 1024
GSN_XSD_PATH = "gsn/gsn35.xsd"
GSN_NAMESPACE = "http://v_16_2/gsn/gsn35.xsd"
COMMON_NAMESPACE = "http://v_16_2/types/CommonTypes.xsd"
BASE_DOCUMENT_NAMESPACE = "http://v_16_2/types/BaseDocument.xsd"
XINCLUDE_NAMESPACE = "http://www.w3.org/2001/XInclude"


def _secure_parser() -> etree.XMLParser:
    """Build a parser that cannot load DTDs/entities or access network resources."""
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
        recover=False,
    )


def _qname(local_name: str, namespace: str = GSN_NAMESPACE) -> str:
    return f"{{{namespace}}}{local_name}"


def _child_text(
    parent: etree._Element | None,
    local_name: str,
    namespace: str = GSN_NAMESPACE,
) -> str | None:
    if parent is None:
        return None
    child = parent.find(_qname(local_name, namespace))
    return child.text if child is not None else None


def _load_pinned_gsn_schema(schema_root: Path) -> etree.XMLSchema:
    """Load gsn35 only after the complete pinned bundle manifest passes."""
    manifest_paths = validate_manifest(schema_root)
    if GSN_XSD_PATH not in manifest_paths:
        raise SchemaBundleError(f"Pinned manifest does not include {GSN_XSD_PATH}")

    schema_path = Path(schema_root).resolve() / GSN_XSD_PATH
    try:
        document = etree.parse(str(schema_path), _secure_parser())
        return etree.XMLSchema(document)
    except (OSError, etree.XMLSyntaxError, etree.XMLSchemaParseError) as exc:
        raise SchemaBundleError(f"Cannot compile pinned {GSN_XSD_PATH}: {exc}") from exc


def _extract_gsn35(root: etree._Element) -> dict[str, Any]:
    """Extract limited structural metadata; do not expose personal/signature fields."""
    info = root.find(_qname("gsnInfo"))
    supervision_list = (
        info.find(_qname("infoAboutStateSupervisionList")) if info is not None else None
    )
    records: list[dict[str, str | None]] = []
    if supervision_list is not None:
        for item in supervision_list.findall(_qname("infoAboutStateSupervisionListItem")):
            signed_data = item.find(_qname("stateSupervisionSignedData"))
            data = (
                signed_data.find(_qname("infoAboutStateSupervisionSignedData"))
                if signed_data is not None
                else None
            )
            act = data.find(_qname("controlEventActInfo")) if data is not None else None
            records.append(
                {
                    "journal_record_id": _child_text(data, "journalRecordID"),
                    "sequence_number": _child_text(data, "sequenceNumber"),
                    "control_event_registry_number": _child_text(
                        data, "controlEventRegistryNumber"
                    ),
                    "act_name": _child_text(act, "name", COMMON_NAMESPACE),
                    "act_number": _child_text(act, "number", COMMON_NAMESPACE),
                    "act_date": _child_text(act, "date", COMMON_NAMESPACE),
                }
            )

    return {
        "document_uuid": _child_text(root, "uuid", BASE_DOCUMENT_NAMESPACE),
        "permanent_object_uuid": _child_text(
            root, "permanentObjectUUID", BASE_DOCUMENT_NAMESPACE
        ),
        "edition": _child_text(root, "edition", BASE_DOCUMENT_NAMESPACE),
        "journal_id": _child_text(info, "journalID"),
        "permanent_object_id": _child_text(info, "permanentObjectId"),
        "records": records,
        "personal_data_and_signatures_extracted": False,
        "values_are_untrusted_source_text": True,
    }


def validate_gsn35_bytes(
    content: bytes,
    schema_root: Path = DEFAULT_SCHEMA_ROOT,
) -> dict[str, Any]:
    """Inspect XML bytes read-only and report well-formedness/XSD status separately."""
    if not isinstance(content, bytes):
        raise TypeError("content must be bytes; input is never re-serialized")

    result: dict[str, Any] = {
        "input": {
            "size_bytes": len(content),
            "sha256": None,
            "source_bytes_modified": False,
        },
        "xml": {"status": "not_run", "error": None},
        "xsd": {"status": "not_run", "errors": []},
        "extraction": {"status": "not_run", "data": None},
        "assurances": {
            "source_status": "not_verified",
            "signer_authority_status": "not_verified",
            "xml_signature_status": "not_checked",
            "section6_root_guid_status": "not_evaluated",
            "section6_record_status": "not_created",
        },
    }

    if len(content) > MAX_XML_BYTES:
        result["xml"].update(status="too_large", error=f"Input exceeds {MAX_XML_BYTES} bytes")
        result["extraction"]["status"] = "not_run_input_rejected"
        return result

    result["input"]["sha256"] = hashlib.sha256(content).hexdigest()

    # Check every pinned package checksum before any instance XSD validation.
    schema = _load_pinned_gsn_schema(Path(schema_root))

    try:
        root = etree.fromstring(content, parser=_secure_parser())
    except etree.XMLSyntaxError as exc:
        result["xml"].update(status="malformed", error=str(exc))
        result["extraction"]["status"] = "not_run_xml_malformed"
        return result

    tree = root.getroottree()
    if tree.docinfo.doctype:
        result["xml"].update(
            status="unsafe_dtd_rejected",
            error="DOCTYPE declarations are not accepted",
        )
        result["extraction"]["status"] = "not_run_unsafe_xml"
        return result

    if any(
        isinstance(node.tag, str) and node.tag.startswith(f"{{{XINCLUDE_NAMESPACE}}}")
        for node in root.iter()
    ):
        result["xml"].update(
            status="unsafe_xinclude_rejected",
            error="XInclude elements are not accepted",
        )
        result["extraction"]["status"] = "not_run_unsafe_xml"
        return result

    result["xml"]["status"] = "well_formed"
    is_gsn35 = root.tag == _qname("gsn35")
    xsd_valid = schema.validate(tree)
    if xsd_valid:
        result["xsd"]["status"] = "valid"
    else:
        result["xsd"]["status"] = "invalid"
        result["xsd"]["errors"] = [
            {"line": entry.line, "message": entry.message}
            for entry in list(schema.error_log)[:20]
        ]

    if not is_gsn35:
        result["extraction"]["status"] = "not_gsn35_root"
    elif not xsd_valid:
        result["extraction"]["status"] = "not_run_xsd_invalid"
    else:
        result["extraction"].update(status="extracted", data=_extract_gsn35(root))
    return result


def _read_local_file_limited(path: Path) -> bytes:
    """Read at most one byte over the configured limit; never interpret a URL."""
    with Path(path).open("rb") as stream:
        content = stream.read(MAX_XML_BYTES + 1)
    return content


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only offline gsn35 well-formedness/XSD check. This does not verify "
            "source, authority, XMLDSig, or Section 6 linkage."
        )
    )
    parser.add_argument("xml_file", type=Path, help="local XML file path (not a URL)")
    args = parser.parse_args(argv)

    try:
        content = _read_local_file_limited(args.xml_file)
        result = validate_gsn35_bytes(content)
    except (OSError, SchemaBundleError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["xsd"]["status"] == "valid" else 1


if __name__ == "__main__":
    raise SystemExit(main())
