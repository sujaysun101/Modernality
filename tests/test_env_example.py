from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = ROOT / ".env.example"
ENV_CALL_RE = re.compile(
    r"""os\.getenv\(\s*["']([A-Z0-9_]+)["']|os\.environ(?:\.get)?[\(\[]\s*["']([A-Z0-9_]+)["']"""
)


class EnvExampleTests(unittest.TestCase):
    def test_env_example_documents_all_backend_vars_with_empty_values(self) -> None:
        self.assertTrue(ENV_EXAMPLE.is_file(), ".env.example is missing")
        documented: dict[str, str] = {}
        for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            self.assertIn("=", stripped, f"Invalid .env.example line: {stripped}")
            key, value = stripped.split("=", 1)
            documented[key.strip()] = value.strip()

        # Ensure no secret values are committed in .env.example.
        for key, value in documented.items():
            self.assertEqual(value, "", f".env.example must keep '{key}' empty (names only)")

        referenced: set[str] = set()
        targets = list((ROOT / "backend").glob("*.py")) + [ROOT / "main.py"]
        for path in targets:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for m in ENV_CALL_RE.finditer(text):
                name = m.group(1) or m.group(2)
                if name:
                    referenced.add(name)

        missing = sorted(referenced - set(documented))
        self.assertEqual(missing, [], f"Missing in .env.example: {missing}")


if __name__ == "__main__":
    unittest.main()
