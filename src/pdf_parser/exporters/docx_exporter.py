"""Reading-order-preserving Word document export."""

from __future__ import annotations

import re
from io import BytesIO

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.shared import Inches, Pt

from ..schemas import ContentBlock, DocumentResult, Section

_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def sanitize_xml(value: object) -> str:
    return _ILLEGAL_XML.sub("", str(value))


def export_docx(result: DocumentResult, include_page_furniture: bool = False) -> bytes:
    document = Document()
    document.core_properties.title = sanitize_xml(result.filename)
    document.add_heading(sanitize_xml(result.filename), level=0)
    _write_sections(document, result.sections)
    if not result.sections:
        for page in result.pages:
            for block in page.blocks:
                _write_block(document, block)
    if include_page_furniture:
        furniture = [(page.page, block) for page in result.pages for block in page.page_furniture]
        if furniture:
            document.add_heading("Page Furniture", level=1)
            for page_number, block in furniture:
                paragraph = document.add_paragraph()
                paragraph.style = "Caption"
                paragraph.add_run(f"Page {page_number} - {sanitize_xml(block.kind)}: ")
                paragraph.add_run(sanitize_xml(block.text))
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def _write_sections(document: Document, sections: list[Section]) -> None:
    for section in sections:
        document.add_heading(sanitize_xml(section.title), level=min(6, max(1, section.level)))
        blocks = {block.id: block for block in section.blocks}
        children = {child.id: child for child in section.children}
        if section.order:
            for entry in section.order:
                kind, _, identifier = entry.partition(":")
                if kind == "block" and identifier in blocks:
                    _write_block(document, blocks[identifier])
                elif kind == "section" and identifier in children:
                    _write_sections(document, [children[identifier]])
        else:
            for block in section.blocks:
                _write_block(document, block)
            _write_sections(document, section.children)


def _write_block(document: Document, block: ContentBlock) -> None:
    text = sanitize_xml(block.text)
    if block.kind == "TableItem" and block.table:
        rows = block.table.rows
        if not rows:
            return
        width = max((len(row) for row in rows), default=0)
        if not width:
            return
        table = document.add_table(rows=0, cols=width)
        table.style = "Light Shading Accent 1"
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.autofit = False
        for row_index, values in enumerate(rows):
            cells = table.add_row().cells
            for column, cell in enumerate(cells):
                cell.text = sanitize_xml(values[column] if column < len(values) else "")
                if row_index == 0:
                    for run in cell.paragraphs[0].runs:
                        run.bold = True
        for span in block.table.merged_cells:
            last_row = span.row + span.row_span - 1
            last_column = span.column + span.column_span - 1
            if last_row < len(rows) and last_column < width:
                table.cell(span.row, span.column).merge(table.cell(last_row, last_column))
        for column in range(width):
            max_length = max(
                (len(row[column]) if column < len(row) else 0 for row in rows), default=8
            )
            table.columns[column].width = Inches(min(4.0, max(0.7, max_length * 0.08)))
        return
    if block.kind == "ListItem":
        paragraph = document.add_paragraph(style="List Bullet")
        paragraph.paragraph_format.left_indent = Inches(0.25 * (block.indentation or 0))
        paragraph.add_run(f"{block.marker} {text}".strip() if block.marker else text)
    elif block.kind in {"FormulaItem"}:
        paragraph = document.add_paragraph()
        run = paragraph.add_run(text)
        run.italic = True
        run.font.name = "Cambria Math"
    elif block.kind == "CodeItem":
        paragraph = document.add_paragraph()
        run = paragraph.add_run(text)
        run.font.name = "Consolas"
        run.font.size = Pt(9)
    elif block.kind in {"PictureItem", "CaptionItem"}:
        if text:
            paragraph = document.add_paragraph(text)
            if block.kind == "CaptionItem":
                paragraph.style = "Caption"
    elif block.metadata.get("callout"):
        paragraph = document.add_paragraph(text, style="Quote")
    elif block.kind in {"PageHeaderItem", "PageFooterItem"}:
        paragraph = document.add_paragraph(text)
        paragraph.style = "Caption"
    elif text:
        paragraph = document.add_paragraph(text)
    for child in block.children:
        _write_block(document, child)
