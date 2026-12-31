"""
Universal Material Ingestion Engine for Lumina Studio.
Handles:
- PDFs (.pdf) via pypdf & Gemini Files API
- Word Documents (.docx) via python-docx
- PowerPoint Presentations (.pptx) via python-pptx
- Excel Spreadsheets (.xlsx) & CSV/TSV via openpyxl / csv
- ZIP Archives (.zip) — recursively unpacks and ingests all inner files
- Images (.png, .jpg, .jpeg, .webp, .gif) — base64 inline or Gemini Files API
- Audio / Video (.mp3, .wav, .m4a, .mp4, .mov, .webm) — Gemini Files API
- Code, Text, Markdown, JSON, YAML, LaTeX, HTML, Notebooks (.ipynb)
- External Links:
  - YouTube URLs (youtube.com/watch?v=..., youtu.be/...) -> Transcript extraction + metadata fallback
  - Google Drive public links (Docs, Sheets, Slides, or File view links) -> Export/download + parse
  - General Web URLs -> Article & text extraction via BeautifulSoup
"""

import base64
import csv
import io
import ipaddress
import json
import mimetypes
import os
import re
import socket
import tempfile
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader
import docx
import pptx
import openpyxl


MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
MAX_REDIRECT_HOPS = 5
MAX_ZIP_ENTRIES = 100
MAX_ZIP_TOTAL_BYTES = 50 * 1024 * 1024
MAX_ZIP_DEPTH = 2


def _is_disallowed_ip(addr: str) -> bool:
    """Returns True if an IP literal is non-public (loopback, private, link-local, etc.)."""
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """Rejects non-HTTP(S) schemes, credentials, and URLs resolving to non-public IPs."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme or 'none'}")
    if parsed.username or parsed.password:
        raise ValueError("URLs must not contain embedded credentials")
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise ValueError("URL is missing a hostname")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"Blocked internal host: {host}")

    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        resolved_ips = [host]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Could not resolve hostname '{host}': {exc}") from exc
        resolved_ips = list({info[4][0] for info in infos})
        if not resolved_ips:
            raise ValueError(f"Hostname '{host}' did not resolve to any address")

    for ip_str in resolved_ips:
        if _is_disallowed_ip(ip_str):
            raise ValueError(f"Blocked non-public address resolved for '{host}'")
    return url


def _host_matches(netloc_or_host: str, domain: str) -> bool:
    """Exact domain or subdomain match (prevents evil-youtube.com spoofing)."""
    host = urllib.parse.urlsplit(f"//{netloc_or_host}").hostname or ""
    host = host.lower().rstrip(".")
    return host == domain or host.endswith(f".{domain}")


async def _fetch_public_url(
    client: httpx.AsyncClient,
    url: str,
    headers: Dict[str, str] | None = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> Tuple[bytes, httpx.Headers, str]:
    """Fetches a public URL with per-hop SSRF validation and a strict streaming byte cap."""
    current = validate_public_url(url)
    for _ in range(MAX_REDIRECT_HOPS + 1):
        async with client.stream("GET", current, headers=headers, follow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise ValueError("Redirect response missing Location header")
                next_url = urllib.parse.urljoin(current, location)
                current = validate_public_url(next_url)
                continue
            resp.raise_for_status()
            declared_len = resp.headers.get("content-length")
            if declared_len and declared_len.isdigit() and int(declared_len) > max_bytes:
                raise ValueError(f"Remote resource exceeds {max_bytes // (1024 * 1024)} MB limit")
            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Remote resource exceeded {max_bytes // (1024 * 1024)} MB limit during download")
                chunks.append(chunk)
            return b"".join(chunks), resp.headers, str(resp.url)
    raise ValueError(f"Too many redirects (max {MAX_REDIRECT_HOPS})")


TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".py", ".js", ".ts", ".jsx", ".tsx",
    ".html", ".htm", ".css", ".json", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".sh", ".bat", ".ps1", ".c", ".cpp", ".h", ".hpp", ".java",
    ".go", ".rs", ".rb", ".php", ".sql", ".r", ".tex", ".bib", ".xml",
    ".svg", ".log"
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MEDIA_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".mp4", ".mov", ".webm", ".mkv"}


class IngestedItem:
    """Represents a single processed material artifact."""
    def __init__(
        self,
        source_name: str,
        source_type: str,
        extracted_text: str = "",
        media_part: Dict[str, Any] | None = None,
        local_file_path: str | None = None,
        mime_type: str | None = None,
        metadata: Dict[str, Any] | None = None,
    ):
        self.source_name = source_name
        self.source_type = source_type
        self.extracted_text = extracted_text
        self.media_part = media_part  # e.g., {"type": "image", "data": "...", "mime_type": "..."}
        self.local_file_path = local_file_path
        self.mime_type = mime_type
        self.metadata = metadata or {}

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "source_name": self.source_name,
            "source_type": self.source_type,
            "char_count": len(self.extracted_text),
            "has_media": self.media_part is not None or self.local_file_path is not None,
            "mime_type": self.mime_type,
            "preview": self.extracted_text[:280].strip() + ("..." if len(self.extracted_text) > 280 else ""),
            "metadata": self.metadata,
        }


def extract_pdf_bytes(data: bytes, filename: str, upload_dir: Path | None = None) -> IngestedItem:
    text_pages = []
    total_chars = 0
    try:
        reader = PdfReader(io.BytesIO(data))
        num_pages = len(reader.pages)
        for idx, page in enumerate(reader.pages):
            if idx >= 300 or total_chars >= 120_000:
                text_pages.append(f"--- [Remaining pages of {num_pages} total omitted for speed] ---")
                break
            try:
                page_txt = page.extract_text() or ""
            except Exception:
                page_txt = ""
            if page_txt.strip():
                chunk = f"--- [Page {idx + 1}] ---\n{page_txt.strip()}"
                text_pages.append(chunk)
                total_chars += len(chunk)
        full_text = "\n\n".join(text_pages)
    except Exception as e:
        full_text = f"[PDF text extraction note for {filename}: {e}]"
        num_pages = 0

    media_part = None
    local_pdf_path = None
    # If the PDF is scanned/image-heavy (very little selectable text):
    # - < 15 MB: send inline base64 document
    # - >= 15 MB: save to disk and upload via Files API (supports up to 2 GB)
    if len(full_text.strip()) < 300:
        if len(data) < 15 * 1024 * 1024:
            media_part = {
                "type": "document",
                "data": base64.b64encode(data).decode("ascii"),
                "mime_type": "application/pdf",
            }
        elif upload_dir is not None:
            upload_dir.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", filename)
            saved_path = upload_dir / f"large_pdf_{safe_name}"
            saved_path.write_bytes(data)
            local_pdf_path = str(saved_path)

    return IngestedItem(
        source_name=filename,
        source_type="PDF Document",
        extracted_text=full_text,
        media_part=media_part,
        local_file_path=local_pdf_path,
        mime_type="application/pdf",
        metadata={"pages": num_pages, "size_bytes": len(data)},
    )


def extract_docx_bytes(data: bytes, filename: str) -> IngestedItem:
    try:
        doc = docx.Document(io.BytesIO(data))
        paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        # Also extract tables
        table_texts = []
        for t_idx, table in enumerate(doc.tables):
            rows = []
            for row in table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                rows.append(" | ".join(cells))
            if rows:
                table_texts.append(f"[Table {t_idx + 1}]\n" + "\n".join(rows))
        combined = "\n\n".join(paragraphs + table_texts)
    except Exception as e:
        combined = f"[Error parsing DOCX {filename}: {e}]"

    return IngestedItem(
        source_name=filename,
        source_type="Word Document (DOCX)",
        extracted_text=combined,
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        metadata={"size_bytes": len(data)},
    )


def extract_pptx_bytes(data: bytes, filename: str) -> IngestedItem:
    try:
        prs = pptx.Presentation(io.BytesIO(data))
        slides_text = []
        for idx, slide in enumerate(prs.slides):
            shapes_txt = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    for paragraph in shape.text_frame.paragraphs:
                        txt = paragraph.text.strip()
                        if txt:
                            shapes_txt.append(txt)
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = slide.notes_slide.notes_text_frame.text.strip()
                if notes:
                    shapes_txt.append(f"[Speaker Notes]: {notes}")
            if shapes_txt:
                slides_text.append(f"--- [Slide {idx + 1}] ---\n" + "\n".join(shapes_txt))
        combined = "\n\n".join(slides_text)
        slide_count = len(prs.slides)
    except Exception as e:
        combined = f"[Error parsing PPTX {filename}: {e}]"
        slide_count = 0

    return IngestedItem(
        source_name=filename,
        source_type="Presentation (PPTX)",
        extracted_text=combined,
        mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        metadata={"slides": slide_count, "size_bytes": len(data)},
    )


def extract_xlsx_bytes(data: bytes, filename: str) -> IngestedItem:
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
        sheets_out = []
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows_out = []
            for row in list(ws.iter_rows(values_only=True))[:250]:
                if any(cell is not None for cell in row):
                    rows_out.append(" | ".join(str(c) if c is not None else "" for c in row))
            if rows_out:
                sheets_out.append(f"--- [Sheet: {sheet_name}] ---\n" + "\n".join(rows_out))
        combined = "\n\n".join(sheets_out)
    except Exception as e:
        combined = f"[Error parsing XLSX {filename}: {e}]"

    return IngestedItem(
        source_name=filename,
        source_type="Spreadsheet (XLSX)",
        extracted_text=combined,
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        metadata={"size_bytes": len(data)},
    )


def extract_ipynb_bytes(data: bytes, filename: str) -> IngestedItem:
    try:
        nb = json.loads(data.decode("utf-8", errors="replace"))
        cells_out = []
        for idx, cell in enumerate(nb.get("cells", [])):
            ctype = cell.get("cell_type", "code")
            source = "".join(cell.get("source", []))
            if source.strip():
                if ctype == "markdown":
                    cells_out.append(f"--- [Notebook Markdown Cell {idx + 1}] ---\n{source}")
                else:
                    cells_out.append(f"--- [Notebook Code Cell {idx + 1}] ---\n```python\n{source}\n```")
        combined = "\n\n".join(cells_out)
    except Exception as e:
        combined = f"[Error parsing Jupyter Notebook {filename}: {e}]"

    return IngestedItem(
        source_name=filename,
        source_type="Jupyter Notebook (IPYNB)",
        extracted_text=combined,
        mime_type="application/x-ipynb+json",
        metadata={"size_bytes": len(data)},
    )


def extract_image_bytes(data: bytes, filename: str, ext: str) -> IngestedItem:
    mime_map = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }
    mime_type = mime_map.get(ext.lower(), "image/png")
    b64_data = base64.b64encode(data).decode("ascii")
    return IngestedItem(
        source_name=filename,
        source_type="Image / Diagram",
        extracted_text=f"[Visual Image Asset Attached: {filename} ({mime_type}, {len(data) // 1024} KB)]",
        media_part={
            "type": "image",
            "data": b64_data,
            "mime_type": mime_type,
        },
        mime_type=mime_type,
        metadata={"size_bytes": len(data)},
    )


def extract_single_file_bytes(
    data: bytes,
    filename: str,
    upload_dir: Path,
    _depth: int = 0,
    _state: Dict[str, int] | None = None,
) -> List[IngestedItem]:
    """Dispatches a file's raw bytes to the appropriate extractor (including bounded recursive ZIP handling)."""
    ext = Path(filename).suffix.lower()
    state = _state if _state is not None else {"entries": 0, "bytes": 0}

    if ext == ".zip":
        if _depth >= MAX_ZIP_DEPTH:
            return [
                IngestedItem(
                    source_name=filename,
                    source_type="ZIP Archive",
                    extracted_text=f"[Skipped nested ZIP {filename}: max nesting depth {MAX_ZIP_DEPTH} reached]",
                )
            ]
        items: List[IngestedItem] = []
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    inner_name = info.filename
                    # Skip macOS resource forks or hidden git/node_modules
                    if "__MACOSX" in inner_name or "/." in inner_name or inner_name.startswith("."):
                        continue
                    state["entries"] += 1
                    if state["entries"] > MAX_ZIP_ENTRIES:
                        items.append(
                            IngestedItem(
                                source_name=filename,
                                source_type="ZIP Archive",
                                extracted_text=f"[Stopped unpacking ZIP {filename}: exceeded {MAX_ZIP_ENTRIES} file limit]",
                            )
                        )
                        break
                    remaining = MAX_ZIP_TOTAL_BYTES - state["bytes"]
                    if remaining <= 0 or info.file_size > remaining:
                        items.append(
                            IngestedItem(
                                source_name=f"{filename} -> {inner_name}",
                                source_type="ZIP Archive",
                                extracted_text=f"[Skipped {inner_name}: exceeds {MAX_ZIP_TOTAL_BYTES // (1024 * 1024)} MB uncompressed limit]",
                            )
                        )
                        break
                    with zf.open(info, "r") as member:
                        inner_bytes = member.read(remaining + 1)
                    if len(inner_bytes) > remaining:
                        items.append(
                            IngestedItem(
                                source_name=f"{filename} -> {inner_name}",
                                source_type="ZIP Archive",
                                extracted_text=f"[Skipped {inner_name}: uncompressed stream exceeded {MAX_ZIP_TOTAL_BYTES // (1024 * 1024)} MB limit]",
                            )
                        )
                        break
                    state["bytes"] += len(inner_bytes)
                    display_name = f"{filename} -> {inner_name}"
                    items.extend(
                        extract_single_file_bytes(
                            inner_bytes,
                            display_name,
                            upload_dir,
                            _depth=_depth + 1,
                            _state=state,
                        )
                    )
        except Exception as e:
            items.append(
                IngestedItem(
                    source_name=filename,
                    source_type="ZIP Archive",
                    extracted_text=f"[Error unpacking ZIP {filename}: {e}]",
                )
            )
        return items

    if ext == ".pdf":
        return [extract_pdf_bytes(data, filename, upload_dir)]
    if ext == ".docx":
        return [extract_docx_bytes(data, filename)]
    if ext == ".pptx":
        return [extract_pptx_bytes(data, filename)]
    if ext == ".xlsx":
        return [extract_xlsx_bytes(data, filename)]
    if ext == ".ipynb":
        return [extract_ipynb_bytes(data, filename)]
    if ext in {".csv", ".tsv"}:
        text_content = data.decode("utf-8", errors="replace")
        lines = text_content.splitlines()[:300]
        return [
            IngestedItem(
                source_name=filename,
                source_type="Tabular Data (CSV/TSV)",
                extracted_text="\n".join(lines),
                mime_type="text/csv",
                metadata={"total_lines": len(text_content.splitlines()), "size_bytes": len(data)},
            )
        ]
    if ext in IMAGE_EXTENSIONS:
        return [extract_image_bytes(data, filename, ext)]
    if ext in MEDIA_EXTENSIONS:
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(filename).name)
        saved_path = upload_dir / safe_name
        saved_path.write_bytes(data)
        mime_type, _ = mimetypes.guess_type(safe_name)
        mime_type = mime_type or ("audio/mpeg" if ext in {".mp3", ".wav", ".m4a"} else "video/mp4")
        return [
            IngestedItem(
                source_name=filename,
                source_type="Audio / Video Media",
                extracted_text=f"[Media File Attached for Multimodal Analysis: {filename} ({mime_type})]",
                local_file_path=str(saved_path),
                mime_type=mime_type,
                metadata={"size_bytes": len(data)},
            )
        ]

    # Default: treat as text/code/markdown
    decoded = data.decode("utf-8", errors="replace")
    return [
        IngestedItem(
            source_name=filename,
            source_type=f"Text / Code ({ext or 'plain'})",
            extracted_text=decoded[:120000],
            mime_type="text/plain",
            metadata={"size_bytes": len(data)},
        )
    ]


def extract_youtube_video_id(url: str) -> str | None:
    """Extracts the 11-character YouTube video ID from any standard YouTube link."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    if _host_matches(host, "youtu.be"):
        vid = parsed.path.lstrip("/").split("/")[0]
        return vid if len(vid) >= 10 and re.fullmatch(r"[A-Za-z0-9_-]{10,20}", vid) else None
    if _host_matches(host, "youtube.com"):
        if parsed.path == "/watch":
            qs = urllib.parse.parse_qs(parsed.query)
            v_list = qs.get("v")
            if v_list and re.fullmatch(r"[A-Za-z0-9_-]{10,20}", v_list[0]):
                return v_list[0]
        for prefix in ("/embed/", "/shorts/", "/v/", "/live/"):
            if parsed.path.startswith(prefix):
                vid = parsed.path[len(prefix):].split("/")[0].split("?")[0]
                return vid if re.fullmatch(r"[A-Za-z0-9_-]{10,20}", vid) else None
    return None


async def ingest_youtube_url(url: str) -> IngestedItem:
    video_id = extract_youtube_video_id(url)
    if not video_id:
        return IngestedItem(
            source_name=url,
            source_type="YouTube Video",
            extracted_text=f"[Could not parse YouTube Video ID from URL: {url}]",
        )

    title = f"YouTube Video ({video_id})"
    author = ""
    description = ""

    # Fetch oEmbed + page metadata for title and description
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        try:
            obytes, _, _ = await _fetch_public_url(
                client,
                f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json",
                max_bytes=1 * 1024 * 1024,
            )
            odata = json.loads(obytes.decode("utf-8", errors="replace"))
            title = odata.get("title", title)
            author = odata.get("author_name", "")
        except Exception:
            pass

        try:
            pbytes, _, _ = await _fetch_public_url(
                client,
                f"https://www.youtube.com/watch?v={video_id}",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                max_bytes=5 * 1024 * 1024,
            )
            page_text = pbytes.decode("utf-8", errors="replace")
            desc_match = re.search(r'"shortDescription":"((?:\\.|[^"\\])*)"', page_text)
            if desc_match:
                description = bytes(desc_match.group(1), "utf-8").decode("unicode_escape", errors="replace")
        except Exception:
            pass

    # Fetch transcript via youtube-transcript-api
    transcript_lines: List[str] = []
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        ytt_api = YouTubeTranscriptApi()
        if hasattr(ytt_api, "fetch"):
            fetched = ytt_api.fetch(video_id)
            for snippet in fetched:
                start_sec = int(getattr(snippet, "start", 0))
                mins, secs = divmod(start_sec, 60)
                txt = getattr(snippet, "text", "")
                transcript_lines.append(f"[{mins:02d}:{secs:02d}] {txt}")
        else:
            raw_list = YouTubeTranscriptApi.get_transcript(video_id)
            for item in raw_list:
                start_sec = int(item.get("start", 0))
                mins, secs = divmod(start_sec, 60)
                transcript_lines.append(f"[{mins:02d}:{secs:02d}] {item.get('text', '')}")
    except Exception as e:
        transcript_lines.append(f"[Note: Automated closed captions could not be fetched directly: {e}]")

    header = f"YouTube Title: {title}\nChannel: {author}\nURL: https://www.youtube.com/watch?v={video_id}\n"
    if description:
        header += f"\nVideo Description:\n{description[:3000]}\n"
    body = "\n--- [Timestamped Video Transcript] ---\n" + "\n".join(transcript_lines)

    return IngestedItem(
        source_name=f"YouTube: {title}",
        source_type="YouTube Video",
        extracted_text=header + body,
        metadata={"video_id": video_id, "title": title, "author": author, "url": url},
    )


async def ingest_google_drive_url(url: str, upload_dir: Path) -> List[IngestedItem]:
    """Converts public Google Docs/Sheets/Slides/Drive File URLs to export endpoints and parses them."""
    export_url = url
    expected_ext = ".txt"

    doc_match = re.search(r"docs\.google\.com/document/d/([a-zA-Z0-9_-]+)", url)
    sheet_match = re.search(r"docs\.google\.com/spreadsheets/d/([a-zA-Z0-9_-]+)", url)
    slide_match = re.search(r"docs\.google\.com/presentation/d/([a-zA-Z0-9_-]+)", url)
    file_match = re.search(r"drive\.google\.com/file/d/([a-zA-Z0-9_-]+)", url)
    open_match = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", url)

    resource_id = None
    if doc_match:
        resource_id = doc_match.group(1)
        export_url = f"https://docs.google.com/document/d/{resource_id}/export?format=txt"
        expected_ext = ".txt"
    elif sheet_match:
        resource_id = sheet_match.group(1)
        export_url = f"https://docs.google.com/spreadsheets/d/{resource_id}/export?format=csv"
        expected_ext = ".csv"
    elif slide_match:
        resource_id = slide_match.group(1)
        export_url = f"https://docs.google.com/presentation/d/{resource_id}/export/pptx"
        expected_ext = ".pptx"
    elif file_match or open_match:
        resource_id = file_match.group(1) if file_match else open_match.group(1)
        export_url = f"https://drive.google.com/uc?export=download&id={resource_id}"
        expected_ext = ""

    async with httpx.AsyncClient(timeout=25.0, follow_redirects=False) as client:
        try:
            raw_bytes, resp_headers, _ = await _fetch_public_url(
                client,
                export_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            content_type = resp_headers.get("content-type", "").lower()
            content_disp = resp_headers.get("content-disposition", "")

            filename = f"google_drive_{resource_id or 'asset'}{expected_ext}"
            fname_match = re.search(r'filename\*?=["\']?(?:UTF-8\'\')?([^"\';]+)', content_disp)
            if fname_match:
                filename = urllib.parse.unquote(fname_match.group(1))
            elif not expected_ext:
                if "pdf" in content_type:
                    filename += ".pdf"
                elif "presentation" in content_type:
                    filename += ".pptx"
                elif "word" in content_type:
                    filename += ".docx"
                elif "sheet" in content_type or "csv" in content_type:
                    filename += ".csv"
                elif "image/png" in content_type:
                    filename += ".png"
                elif "image/jpeg" in content_type:
                    filename += ".jpg"
                else:
                    filename += ".txt"

            return extract_single_file_bytes(raw_bytes, filename, upload_dir)
        except Exception as e:
            return [
                IngestedItem(
                    source_name=f"Google Drive ({resource_id or url})",
                    source_type="Google Drive Link",
                    extracted_text=f"[Note: Could not directly download Google Drive link '{url}'. Ensure link sharing is set to 'Anyone with the link': {e}]",
                )
            ]


async def ingest_web_url(url: str, upload_dir: Path) -> List[IngestedItem]:
    """Routes URLs to YouTube, Google Drive, or general Web Article extraction."""
    url = url.strip()
    if not url:
        return []
    parsed_initial = urllib.parse.urlparse(url)
    if parsed_initial.scheme and parsed_initial.scheme not in ("http", "https"):
        return [
            IngestedItem(
                source_name=url,
                source_type="Web Link",
                extracted_text=f"[Blocked URL scheme '{parsed_initial.scheme}': only http/https URLs are supported]",
            )
        ]
    if not parsed_initial.scheme:
        url = "https://" + url

    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()

    if _host_matches(host, "youtube.com") or _host_matches(host, "youtu.be"):
        return [await ingest_youtube_url(url)]

    if _host_matches(host, "drive.google.com") or _host_matches(host, "docs.google.com"):
        return await ingest_google_drive_url(url, upload_dir)

    # Check if direct file link (.pdf, .docx, .png, etc.)
    path_ext = Path(parsed.path).suffix.lower()
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        try:
            raw_bytes, resp_headers, _ = await _fetch_public_url(
                client,
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LuminaTutor/1.0"},
            )
            ctype = resp_headers.get("content-type", "").lower()

            if path_ext in {".pdf", ".docx", ".pptx", ".xlsx", ".zip", ".png", ".jpg", ".jpeg"} or "application/pdf" in ctype:
                fname = Path(parsed.path).name or ("downloaded_document.pdf" if "pdf" in ctype else "downloaded_asset")
                return extract_single_file_bytes(raw_bytes, fname, upload_dir)

            # Parse HTML article
            soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="replace"), "html.parser")
            for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside"]):
                tag.decompose()
            page_title = soup.title.string.strip() if (soup.title and soup.title.string) else url
            main_node = soup.find("article") or soup.find("main") or soup.body or soup
            text_blocks = [line.strip() for line in main_node.get_text(separator="\n").splitlines() if line.strip()]
            cleaned_text = f"Web Source Title: {page_title}\nURL: {url}\n\n" + "\n".join(text_blocks)

            return [
                IngestedItem(
                    source_name=f"Web: {page_title[:65]}",
                    source_type="Web Article / Page",
                    extracted_text=cleaned_text[:100000],
                    metadata={"url": url, "title": page_title},
                )
            ]
        except Exception as e:
            return [
                IngestedItem(
                    source_name=url,
                    source_type="Web Link",
                    extracted_text=f"[Could not fetch URL {url}: {e}]",
                )
            ]
