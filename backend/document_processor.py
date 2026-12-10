"""Text extraction from DOCX and PDF.

The extracted text keeps light structure markers that the requirement extractor
relies on:  '#', '##' ... for headings, '- ' for list items and
[TABLE START] / [TABLE END] around tables (cells separated by ' | ').
"""
import re
from pathlib import Path

from docx import Document
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph


def extract_text_from_pdf(file_path: Path) -> str:
    try:
        import pymupdf  # imported lazily so DOCX processing works without PyMuPDF
    except ImportError as exc:
        raise RuntimeError("PyMuPDF is required for PDF input. Run: py -m pip install -r requirements.txt") from exc
    pages = []
    with pymupdf.open(file_path) as pdf:
        for number, page in enumerate(pdf, start=1):
            text = page.get_text("text").strip()
            if text:
                pages.append(f"\n--- PAGE {number} ---\n{text}")
    extracted = "\n".join(pages)
    if len(extracted.strip()) < 40:
        raise ValueError("The PDF contains little or no selectable text. It may be scanned; "
                         "OCR is not included in this version.")
    return extracted


def _heading_level(style_name: str) -> int:
    match = re.match(r"Heading\s*(\d+)", style_name or "", flags=re.IGNORECASE)
    return int(match.group(1)) if match else 0


def _is_list_item(paragraph: Paragraph) -> bool:
    style = paragraph.style.name if paragraph.style else ""
    if style.lower().startswith("list"):
        return True
    properties = paragraph._p.pPr
    return properties is not None and properties.numPr is not None


def extract_text_from_docx(file_path: Path) -> str:
    document = Document(file_path)
    parts = []
    for element in document.element.body.iterchildren():
        if isinstance(element, CT_P):
            paragraph = Paragraph(element, document)
            value = paragraph.text.strip()
            if not value:
                continue
            style = paragraph.style.name if paragraph.style else ""
            level = _heading_level(style)
            if level:
                parts.append("#" * level + " " + value)
            elif _is_list_item(paragraph):
                parts.append("- " + value)
            else:
                parts.append(value)
        elif isinstance(element, CT_Tbl):
            table = Table(element, document)
            parts.append("[TABLE START]")
            for row in table.rows:
                cells, seen = [], set()
                for cell in row.cells:
                    if id(cell._tc) in seen:   # merged cells repeat in python-docx
                        continue
                    seen.add(id(cell._tc))
                    cells.append(" ".join(cell.text.split()))
                parts.append(" | ".join(cells))
            parts.append("[TABLE END]")
    return "\n".join(parts)


def extract_document_text(file_path: str) -> str:
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Document not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        result = extract_text_from_pdf(path)
    elif suffix == ".docx":
        result = extract_text_from_docx(path)
    else:
        raise ValueError("Supported document formats are PDF and DOCX.")
    if not result.strip():
        raise ValueError("No readable text was extracted from the document.")
    return result
