import gzip
import unittest
from pathlib import Path

import server


ROOT = Path(__file__).resolve().parents[1]
OCR = ROOT / "static" / "ocr"


class OcrAssetTests(unittest.TestCase):
    def test_local_ocr_runtime_and_russian_model_are_pinned(self):
        versions = (OCR / "VERSIONS.txt").read_text(encoding="utf-8")
        self.assertIn("tesseract.js: 7.0.0", versions)
        self.assertIn("tesseract.js-core: 7.0.0", versions)
        self.assertIn("88169441a5a6de8aa40939d709b3db1ab4270774", versions)
        self.assertGreater((OCR / "tesseract.esm.min.js").stat().st_size, 10_000)
        self.assertGreater((OCR / "worker.min.js").stat().st_size, 10_000)
        for core in (
            "tesseract-core-relaxedsimd-lstm.wasm.js",
            "tesseract-core-simd-lstm.wasm.js",
            "tesseract-core-lstm.wasm.js",
        ):
            self.assertGreater((OCR / "core" / core).stat().st_size, 1_000_000)
        with gzip.open(OCR / "lang" / "rus.traineddata.gz", "rb") as model:
            self.assertEqual(len(model.read()), 3_861_738)

    def test_upstream_apache_licenses_are_included(self):
        for license_file in (
            "LICENSE_TESSERACT_JS.md",
            "LICENSE_TESSERACT_CORE.md",
            "LICENSE_TESSDATA_FAST.md",
        ):
            license_text = (OCR / license_file).read_text(encoding="utf-8")
            self.assertIn("Apache License", license_text)
            self.assertIn("Version 2.0", license_text)

    def test_static_route_rejects_paths_outside_ocr_directory(self):
        with self.assertRaises(server.ApiError) as raised:
            server.ocr_static_file(None, None, "../app.js")
        self.assertEqual(raised.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
