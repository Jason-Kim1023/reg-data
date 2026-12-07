"""Text from docx, rtf, txt, and (when LibreOffice is installed) legacy doc.

Each chunk gets a whole-document locator. These files have no page box.
"""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from regintel.extract.locators import nonpaged_locator
from regintel.extract.pdf import ChunkDraft, Extraction, PageText, _split

_W_P = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"
_W_T = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"

MEDIA = {
    ".txt": "text/plain",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".rtf": "application/rtf",
    ".doc": "application/msword",
}


UNSUPPORTED_SUFFIXES = frozenset({".zip", ".mdb", ".bin"})


def sniff_suffix(body: bytes) -> str | None:
    """The type the bytes actually are. A file extension is not evidence."""
    if body.startswith(b"%PDF"):
        return ".pdf"
    if body.startswith(b"{\\rtf"):
        return ".rtf"
    if body.startswith(b"PK"):
        if b"word/" in body[:8192]:
            return ".docx"
        return ".zip"
    if body.startswith(b"\xd0\xcf\x11\xe0"):
        head = body[:8192]
        if b"Standard Jet" in head or b"Standard ACE" in head:
            return ".mdb"
        return ".doc"
    return None


def suffix_for(url: str, body: bytes) -> str:
    sniffed = sniff_suffix(body)
    if sniffed:
        return sniffed
    path = url.split("?", 1)[0].lower()
    for ext in (".docx", ".doc", ".rtf", ".txt", ".pdf"):
        if path.endswith(ext):
            return ext
    sample = body[:512]
    if sample and sum(1 for b in sample if b in b"\t\r\n" or 32 <= b < 127) / len(sample) > 0.9:
        return ".txt"
    return ".bin"


def media_type_for(suffix: str) -> str:
    return MEDIA.get(suffix.lower(), "application/octet-stream")


def docx_to_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        xml = archive.read("word/document.xml")
    root = ElementTree.fromstring(xml)
    paragraphs: list[str] = []
    for paragraph in root.iter(_W_P):
        paragraphs.append("".join((node.text or "") for node in paragraph.iter(_W_T)))
    return "\n".join(paragraphs).strip()


def rtf_to_text(data: bytes) -> str:
    text = data.decode("latin-1", errors="replace")
    text = text.replace("\\par", "\n").replace("\\tab", "\t")
    text = re.sub(
        r"\\'([0-9a-fA-F]{2})",
        lambda match: bytes.fromhex(match.group(1)).decode("latin-1"),
        text,
    )
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", text)
    text = text.replace("{", "").replace("}", "")
    return text.strip()


def _libreoffice_to_docx(path: Path) -> bytes | None:
    if shutil.which("soffice") is None:
        return None
    with tempfile.TemporaryDirectory() as td:
        completed = subprocess.run(
            ["soffice", "--headless", "--convert-to", "docx", "--outdir", td, str(path)],
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            return None
        converted = list(Path(td).glob("*.docx"))
        if not converted:
            return None
        return converted[0].read_bytes()


def read_office_text(path: Path) -> str | None:
    suffix = path.suffix.lower()
    data = path.read_bytes()
    if suffix == ".txt":
        return data.decode("utf-8", errors="replace").replace("\x00", "").strip()
    if suffix == ".docx":
        return docx_to_text(data)
    if suffix == ".rtf":
        return rtf_to_text(data)
    if suffix == ".doc":
        converted = _libreoffice_to_docx(path)
        if converted is None:
            return None
        return docx_to_text(converted)
    return None


def extraction_from_text(text: str, *, target_chars: int = 2000, overlap: int = 200) -> Extraction:
    cleaned = (text or "").replace("\x00", "")
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    page = PageText(page=1, text=cleaned, char_count=len(cleaned.strip()), x0=0, y0=0, x1=0, y1=0)
    parts = _split(cleaned, target_chars, overlap) if cleaned else [""]
    chunks: list[ChunkDraft] = []
    local = 0
    for ordinal, part in enumerate(parts, start=1):
        chunks.append(
            ChunkDraft(
                ordinal=ordinal,
                page_start=1,
                page_end=1,
                char_start=local,
                char_end=local + len(part),
                markdown=part if part else " ",
                locators=[nonpaged_locator(1)],
            )
        )
        local += max(len(part) - overlap, 1) if len(parts) > 1 else len(part)
    return Extraction(
        markdown=cleaned,
        markdown_sha256=digest,
        char_count=len(cleaned),
        native_char_count=len(cleaned.strip()),
        page_count=1,
        pages=[page],
        chunks=chunks,
        quality_score=0.9 if cleaned.strip() else 0.1,
        method="native",
    )


def extract_office(path: Path) -> Extraction | None:
    text = read_office_text(path)
    if text is None:
        return None
    return extraction_from_text(text)
