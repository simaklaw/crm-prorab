import unittest
from pathlib import Path

import server


ROOT = Path(__file__).resolve().parents[1]
PDFJS = ROOT / "static" / "pdfjs"


class PdfJsAssetTests(unittest.TestCase):
    def test_vendored_distribution_is_pinned_and_complete(self):
        version = (PDFJS / "VERSION.txt").read_text(encoding="utf-8").strip()
        self.assertEqual(version, "6.5.438")
        self.assertIn("Apache License", (PDFJS / "LICENSE").read_text(encoding="utf-8"))
        self.assertGreater((PDFJS / "pdf.min.mjs").stat().st_size, 100_000)
        self.assertGreater((PDFJS / "pdf.worker.min.mjs").stat().st_size, 500_000)
        self.assertTrue((PDFJS / "cmaps" / "UniJIS-UCS2-H.bcmap").is_file())
        self.assertTrue((PDFJS / "standard_fonts" / "LiberationSans-Regular.ttf").is_file())
        self.assertTrue((PDFJS / "wasm" / "openjpeg.wasm").is_file())

    def test_static_route_rejects_paths_outside_pdfjs_directory(self):
        with self.assertRaises(server.ApiError) as raised:
            server.pdfjs_static_file(None, None, "../app.js")
        self.assertEqual(raised.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
