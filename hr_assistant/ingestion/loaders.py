"""File loaders ported and adapted from Code B's ingestion service.

The synchronous parsers are isolated behind ``load_file_async`` so the event
loop never blocks. Page numbers are normalised to start at 1 (PyPDF reports
0-based pages), so citations show the page a reader would see.
"""

from __future__ import annotations

from pathlib import Path

import anyio
from langchain_core.documents import Document

SUPPORTED_SUFFIXES = frozenset({".pdf", ".txt", ".md", ".docx"})


def load_file(path: Path) -> list[Document]:
    """Load one supported file into documents with a 1-based ``page`` (None for text)."""
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError(f"unsupported document type: {suffix or '<none>'}")
    if suffix == ".pdf":
        from langchain_community.document_loaders import PyPDFLoader

        pages = PyPDFLoader(str(path)).load()
        return [
            Document(page_content=page.page_content, metadata={"page": int(page.metadata.get("page", 0)) + 1})
            for page in pages
        ]
    if suffix in {".txt", ".md"}:
        return [Document(page_content=path.read_text(encoding="utf-8"), metadata={"page": None})]

    from docx import Document as DocxDocument

    document = DocxDocument(str(path))
    lines = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    for table in document.tables:  # entitlement tables often hold the key figures
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                lines.append(" | ".join(dict.fromkeys(cells)))  # merged cells repeat; keep each once
    return [Document(page_content="\n".join(lines), metadata={"page": None})]


async def load_file_async(path: Path) -> list[Document]:
    return await anyio.to_thread.run_sync(load_file, path)
