import asyncio
import io
import socket
import sys
import types
import unittest
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _ensure_optional_stubs() -> None:
    if "httpx" not in sys.modules:
        try:
            import httpx  # noqa: F401
        except ImportError:
            httpx_stub = types.ModuleType("httpx")
            httpx_stub.Headers = dict
            httpx_stub.AsyncClient = object
            httpx_stub.URL = str
            sys.modules["httpx"] = httpx_stub
    for mod_name in ("bs4", "pypdf", "docx", "pptx", "openpyxl"):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ImportError:
                stub = types.ModuleType(mod_name)
                if mod_name == "bs4":
                    stub.BeautifulSoup = object
                elif mod_name == "pypdf":
                    stub.PdfReader = object
                sys.modules[mod_name] = stub


_ensure_optional_stubs()
import ingestion  # noqa: E402


class _FakeHeaders(dict):
    def get(self, key, default=None):
        return super().get(key.lower(), default)


class _FakeResponse:
    def __init__(self, status_code, headers=None, chunks=None, url="https://example.org/doc"):
        self.status_code = status_code
        self.headers = _FakeHeaders({k.lower(): v for k, v in (headers or {}).items()})
        self._chunks = chunks or []
        self.url = url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class TestIngestionSecurity(unittest.TestCase):
    def test_validate_public_url_rejects_unsafe_targets(self):
        unsafe = [
            "http://127.0.0.1:8000/secret",
            "http://localhost/admin",
            "http://sub.localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://172.16.5.4/internal",
            "http://192.168.0.1/router",
            "http://[::1]/loopback",
            "http://[::ffff:127.0.0.1]/mapped",
            "https://user:pass@example.com/file.pdf",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ]
        for url in unsafe:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    ingestion.validate_public_url(url)

    def test_host_matches_prevents_subdomain_spoofing(self):
        self.assertTrue(ingestion._host_matches("www.youtube.com", "youtube.com"))
        self.assertTrue(ingestion._host_matches("youtube.com", "youtube.com"))
        self.assertFalse(ingestion._host_matches("evil-youtube.com", "youtube.com"))
        self.assertFalse(ingestion._host_matches("drive.google.com.attacker.test", "drive.google.com"))
        self.assertIsNone(ingestion.extract_youtube_video_id("https://evil-youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertEqual(
            ingestion.extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            "dQw4w9WgXcQ",
        )

    def test_redirect_to_metadata_ip_is_blocked(self):
        def fake_dns(host, port, type=0):
            ip = "169.254.169.254" if host == "meta.test" else "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            @asynccontextmanager
            async def stream(self, method, url, headers=None, follow_redirects=False):
                self.assert_false = follow_redirects
                yield _FakeResponse(302, headers={"location": "http://meta.test/latest/meta-data/"}, url=url)

        with mock.patch.object(socket, "getaddrinfo", fake_dns), mock.patch.object(
            ingestion.httpx, "AsyncClient", FakeClient
        ):
            items = asyncio.run(ingestion.ingest_web_url("https://public.example.org/doc", Path(".")))
        self.assertEqual(len(items), 1)
        self.assertIn("Blocked non-public address", items[0].extracted_text)

    def test_streaming_download_cap_enforced(self):
        fake_dns = lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        class FakeClient:
            @asynccontextmanager
            async def stream(self, method, url, headers=None, follow_redirects=False):
                yield _FakeResponse(200, headers={"content-type": "text/plain"}, chunks=[b"a" * 64, b"b" * 64], url=url)

        with mock.patch.object(socket, "getaddrinfo", fake_dns):
            with self.assertRaises(ValueError):
                asyncio.run(ingestion._fetch_public_url(FakeClient(), "https://example.org/big.txt", max_bytes=100))

    def test_zip_entry_count_limit(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for i in range(ingestion.MAX_ZIP_ENTRIES + 5):
                zf.writestr(f"note_{i}.txt", f"hello {i}")
        items = ingestion.extract_single_file_bytes(buf.getvalue(), "many.zip", Path("."))
        self.assertTrue(any("exceeded" in item.extracted_text for item in items))
        self.assertLessEqual(len(items), ingestion.MAX_ZIP_ENTRIES + 1)

    def test_zip_nesting_depth_limit(self):
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as zf:
            zf.writestr("leaf.txt", "deep payload")
        mid = io.BytesIO()
        with zipfile.ZipFile(mid, "w") as zf:
            zf.writestr("inner.zip", inner.getvalue())
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w") as zf:
            zf.writestr("mid.zip", mid.getvalue())
        items = ingestion.extract_single_file_bytes(outer.getvalue(), "outer.zip", Path("."))
        self.assertTrue(any("max nesting depth" in item.extracted_text for item in items))


if __name__ == "__main__":
    unittest.main()
