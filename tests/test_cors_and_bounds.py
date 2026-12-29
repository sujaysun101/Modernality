import unittest
from pathlib import Path

MAIN_PY = Path(__file__).resolve().parents[1] / "backend" / "main.py"


class TestCorsAndUploadBounds(unittest.TestCase):
    def test_no_wildcard_run_app_cors_regex_with_credentials(self):
        source = MAIN_PY.read_text(encoding="utf-8")
        self.assertNotIn(r'r"https://.*\.run\.app"', source)
        self.assertIn("ALLOWED_ORIGIN_REGEX", source)

    def test_upload_limit_configurable_and_bounded_by_default(self):
        source = MAIN_PY.read_text(encoding="utf-8")
        self.assertIn("MAX_UPLOAD_FILE_BYTES", source)
        self.assertNotIn("2 * 1024 * 1024 * 1024", source)
        self.assertIn("200 * 1024 * 1024", source)


if __name__ == "__main__":
    unittest.main()
