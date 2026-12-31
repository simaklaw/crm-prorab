"""D2 offline gsn35 parsing tests using explicitly synthetic XML only."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "section6"
sys.path.insert(0, str(ROOT / "tools"))

from validate_c13_4_schema import SchemaBundleError  # noqa: E402
from validate_gsn35_instance import (  # noqa: E402
    MAX_XML_BYTES,
    validate_gsn35_bytes,
)


class Section6Gsn35ReadOnlyValidationTests(unittest.TestCase):
    def test_synthetic_valid_fixture_has_separate_xsd_and_unverified_assurances(self) -> None:
        content = (FIXTURES / "synthetic_gsn35_valid.xml").read_bytes()
        original = bytes(content)

        result = validate_gsn35_bytes(content)

        self.assertEqual(result["xml"]["status"], "well_formed")
        self.assertEqual(result["xsd"]["status"], "valid")
        self.assertEqual(result["extraction"]["status"], "extracted")
        self.assertEqual(result["input"]["size_bytes"], len(original))
        self.assertEqual(result["input"]["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(content, original)
        self.assertFalse(result["input"]["source_bytes_modified"])
        self.assertEqual(result["extraction"]["data"]["journal_id"], "SYNTHETIC-GSN-CASE-001")
        self.assertEqual(result["extraction"]["data"]["records"][0]["act_number"], "TEST-ACT-001")
        self.assertTrue(result["extraction"]["data"]["values_are_untrusted_source_text"])
        self.assertEqual(result["assurances"]["source_status"], "not_verified")
        self.assertEqual(result["assurances"]["signer_authority_status"], "not_verified")
        self.assertEqual(result["assurances"]["xml_signature_status"], "not_checked")
        self.assertEqual(result["assurances"]["section6_root_guid_status"], "not_evaluated")
        self.assertEqual(result["assurances"]["section6_record_status"], "not_created")
        # Personal representative data and signature payload are deliberately not extracted.
        self.assertNotIn("Testov", json.dumps(result, ensure_ascii=False))
        self.assertNotIn("person_id", result["extraction"]["data"])

    def test_synthetic_well_formed_but_xsd_invalid_fixture_does_not_extract(self) -> None:
        content = (FIXTURES / "synthetic_gsn35_invalid_xsd.xml").read_bytes()

        result = validate_gsn35_bytes(content)

        self.assertEqual(result["xml"]["status"], "well_formed")
        self.assertEqual(result["xsd"]["status"], "invalid")
        self.assertTrue(result["xsd"]["errors"])
        self.assertEqual(result["extraction"]["status"], "not_run_xsd_invalid")
        self.assertIsNone(result["extraction"]["data"])

    def test_malformed_xml_has_no_xsd_result(self) -> None:
        result = validate_gsn35_bytes(b"<gsn35><broken></gsn35>")

        self.assertEqual(result["xml"]["status"], "malformed")
        self.assertEqual(result["xsd"]["status"], "not_run")
        self.assertEqual(result["extraction"]["status"], "not_run_xml_malformed")

    def test_doctype_and_external_entity_are_rejected_without_disclosure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "private-marker.txt"
            marker.write_text("SENSITIVE_SENTINEL_NOT_TO_BE_READ", encoding="utf-8")
            content = (
                '<!DOCTYPE gsn:gsn35 [<!ENTITY xxe SYSTEM '
                f'"{marker.as_uri()}">]>'
                '<gsn:gsn35 xmlns:gsn="http://v_16_2/gsn/gsn35.xsd">'
                "&xxe;</gsn:gsn35>"
            ).encode()

            result = validate_gsn35_bytes(content)

        self.assertEqual(result["xml"]["status"], "unsafe_dtd_rejected")
        self.assertEqual(result["xsd"]["status"], "not_run")
        self.assertNotIn("SENSITIVE_SENTINEL_NOT_TO_BE_READ", json.dumps(result))

    def test_xinclude_is_rejected_and_not_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            marker = Path(temp_dir) / "xinclude-marker.txt"
            marker.write_text("XINCLUDE_SENTINEL_NOT_TO_BE_READ", encoding="utf-8")
            content = (
                '<gsn:gsn35 xmlns:gsn="http://v_16_2/gsn/gsn35.xsd" '
                'xmlns:xi="http://www.w3.org/2001/XInclude">'
                f'<xi:include href="{marker.as_uri()}" parse="text"/>'
                "</gsn:gsn35>"
            ).encode()

            result = validate_gsn35_bytes(content)

        self.assertEqual(result["xml"]["status"], "unsafe_xinclude_rejected")
        self.assertEqual(result["xsd"]["status"], "not_run")
        self.assertNotIn("XINCLUDE_SENTINEL_NOT_TO_BE_READ", json.dumps(result))

    def test_external_dtd_xinclude_and_schema_hint_make_no_network_requests(self) -> None:
        requests: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<!-- synthetic response -->")

            def log_message(self, format: str, *args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        remote_url = f"http://127.0.0.1:{server.server_port}/external-resource"
        try:
            dtd_result = validate_gsn35_bytes(
                (
                    f'<!DOCTYPE gsn:gsn35 SYSTEM "{remote_url}.dtd">'
                    '<gsn:gsn35 xmlns:gsn="http://v_16_2/gsn/gsn35.xsd"/>'
                ).encode()
            )
            xinclude_result = validate_gsn35_bytes(
                (
                    '<gsn:gsn35 xmlns:gsn="http://v_16_2/gsn/gsn35.xsd" '
                    'xmlns:xi="http://www.w3.org/2001/XInclude">'
                    f'<xi:include href="{remote_url}"/>'
                    "</gsn:gsn35>"
                ).encode()
            )
            hinted_xml = (FIXTURES / "synthetic_gsn35_valid.xml").read_bytes()
            hinted_xml = hinted_xml.replace(
                b'xmlns:gsn="http://v_16_2/gsn/gsn35.xsd"',
                b'xmlns:gsn="http://v_16_2/gsn/gsn35.xsd" '
                b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"',
            ).replace(
                b'schemaVersion="draft.1"',
                f'xsi:schemaLocation="http://v_16_2/gsn/gsn35.xsd {remote_url}.xsd" '
                'schemaVersion="draft.1"'.encode(),
            )
            hinted_result = validate_gsn35_bytes(hinted_xml)
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

        self.assertEqual(dtd_result["xml"]["status"], "unsafe_dtd_rejected")
        self.assertEqual(xinclude_result["xml"]["status"], "unsafe_xinclude_rejected")
        self.assertEqual(hinted_result["xsd"]["status"], "valid")
        self.assertEqual(requests, [])

    def test_input_above_25_mib_is_rejected_before_parsing(self) -> None:
        content = b" " * (MAX_XML_BYTES + 1)

        result = validate_gsn35_bytes(content)

        self.assertEqual(result["xml"]["status"], "too_large")
        self.assertEqual(result["xsd"]["status"], "not_run")
        self.assertIsNone(result["input"]["sha256"])

    def test_only_gsn35_root_is_extractable(self) -> None:
        content = b'<other xmlns="urn:synthetic:test"/>'

        result = validate_gsn35_bytes(content)

        self.assertEqual(result["xml"]["status"], "well_formed")
        self.assertEqual(result["xsd"]["status"], "invalid")
        self.assertEqual(result["extraction"]["status"], "not_gsn35_root")

    def test_schema_manifest_failure_is_reported_before_instance_parsing(self) -> None:
        with mock.patch(
            "validate_gsn35_instance._load_pinned_gsn_schema",
            side_effect=SchemaBundleError("synthetic manifest failure"),
        ):
            with self.assertRaisesRegex(SchemaBundleError, "synthetic manifest failure"):
                validate_gsn35_bytes(b"<malformed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
