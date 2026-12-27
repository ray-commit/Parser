"""Auditable workbook export with safe text chunking and table navigation."""

from __future__ import annotations

import re
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from ..schemas import ContentBlock, DocumentResult, Section
from .docx_exporter import sanitize_xml

_EXCEL_CELL_LIMIT = 32_767
_INVALID_SHEET_CHARS = re.compile(r"[:\\/?*\[\]]")


def export_xlsx(result: DocumentResult, include_page_furniture: bool = False) -> bytes:
    workbook = Workbook()
    metadata = workbook.active
    metadata.title = "Audit_&_Metadata"
    _append_chunked_row(metadata, ["Filename", result.filename])
    metadata.append(["SHA-256", result.sha256])
    metadata.append(["Page count", result.page_count])
    metadata.append(["Latency seconds", result.latency_seconds])
    audit_header_row = metadata.max_row + 1
    metadata.append(
        ["Page", "Tier route", "Completeness (%)", "Warnings", "Raw chars", "Extracted chars"]
    )
    for audit in result.audit:
        _append_chunked_row(
            metadata,
            [
                audit.page,
                audit.route,
                audit.completeness_percent,
                "; ".join(audit.warnings),
                audit.raw_characters,
                audit.extracted_characters,
            ],
        )
    if include_page_furniture:
        metadata.append(["Page furniture", "Page", "Type", "Text"])
        _style_header(metadata, metadata.max_row)
        for page in result.pages:
            for block in page.page_furniture:
                _append_chunked_row(
                    metadata,
                    [None, page.page, block.kind, block.text],
                )
    _style_header(metadata, audit_header_row)

    sections_sheet = workbook.create_sheet("Sections")
    sections_sheet.append(
        [
            "Section ID",
            "Hierarchy Path",
            "Level",
            "Title",
            "Start Page",
            "End Page",
            "Full Section Text",
            "Table Count",
        ]
    )
    _append_sections(sections_sheet, result.sections, [], include_page_furniture)
    _style_header(sections_sheet, 1)

    tables = _collect_tables(result.sections)
    index = workbook.create_sheet("Table_Index")
    index.append(
        ["Table ID", "Parent Section", "Page Span", "Rows", "Columns", "Is Continued", "Sheet Link"]
    )
    for number, (table, parent) in enumerate(tables, start=1):
        sheet_name = _unique_sheet_name(workbook, f"Table_{number:03d}")
        table_sheet = workbook.create_sheet(sheet_name)
        rows = table.table.rows if table.table else []
        flattened = _flatten_headers(rows, table.table.header_row_count if table.table else 1)
        for row in flattened:
            _append_chunked_row(table_sheet, row)
        _style_header(table_sheet, 1)
        table_sheet.freeze_panes = "A2"
        _autosize(table_sheet)
        page_span = table.table.page_span if table.table else [table.page]
        index_row = index.max_row + 1
        _append_chunked_row(
            index,
            [
                table.id,
                parent.title,
                ", ".join(str(page) for page in (page_span or [table.page])),
                len(rows),
                table.table.columns if table.table else 0,
                bool(table.table and table.table.is_continued),
            ],
        )
        index.cell(index_row, 7).value = f'=HYPERLINK("#{sheet_name}!A1","Open")'
        index.cell(index_row, 7).hyperlink = f"#{sheet_name}!A1"
    _style_header(index, 1)
    for sheet in workbook.worksheets:
        _autosize(sheet)
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def _append_sections(
    sheet: Any,
    sections: list[Section],
    path: list[str],
    include_furniture: bool,
) -> None:
    for section in sections:
        current_path = [*path, section.title]
        text = _section_text(section, include_furniture)
        table_count = _section_table_count(section)
        values = [
            section.id,
            " > ".join(current_path),
            min(6, max(1, section.level)),
            section.title,
            section.start_page,
            section.end_page,
            text,
            table_count,
        ]
        _append_chunked_row(sheet, values)
        _append_sections(sheet, section.children, current_path, include_furniture)


def _collect_tables(sections: list[Section]) -> list[tuple[ContentBlock, Section]]:
    result: list[tuple[ContentBlock, Section]] = []
    for section in sections:
        for block in section.blocks:
            result.extend(_nested_tables(block, section))
        result.extend(_collect_tables(section.children))
    return result


def _nested_tables(block: ContentBlock, parent: Section) -> list[tuple[ContentBlock, Section]]:
    result = [(block, parent)] if block.kind == "TableItem" else []
    for child in block.children:
        result.extend(_nested_tables(child, parent))
    return result


def _section_text(section: Section, include_furniture: bool) -> str:
    parts: list[str] = []
    for block in section.blocks:
        if not include_furniture and block.kind in {"PageHeaderItem", "PageFooterItem"}:
            continue
        if block.text:
            parts.append(block.text)
        if block.table:
            parts.extend(" | ".join(row) for row in block.table.rows)
    return "\n".join(parts)


def _section_table_count(section: Section) -> int:
    return sum(len(_nested_tables(block, section)) for block in section.blocks)


def _flatten_headers(rows: list[list[str]], header_row_count: int = 1) -> list[list[str]]:
    if not rows:
        return []
    width = max((len(row) for row in rows), default=0)
    if not width:
        return []
    headers = []
    for column in range(width):
        fragments = [
            row[column].strip()
            for row in rows[: max(1, header_row_count)]
            if column < len(row) and row[column].strip()
        ]
        headers.append(" ".join(dict.fromkeys(fragments)))
    seen: dict[str, int] = {}
    unique: list[str] = []
    for column, value in enumerate(headers, 1):
        name = value or f"Column_{column}"
        seen[name] = seen.get(name, 0) + 1
        unique.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    header_count = min(max(1, header_row_count), len(rows))
    body = rows[header_count:]
    return [
        unique,
        *[[row[column] if column < len(row) else "" for column in range(width)] for row in body],
    ]


def _append_chunked_row(sheet: Any, values: list[Any]) -> None:
    if not values:
        sheet.append([])
        return
    pieces: list[list[Any]] = []
    for value in values:
        if isinstance(value, (bool, int, float)):
            pieces.append([value])
            continue
        text = _excel_safe(value)
        pieces.append(
            [
                text[offset : offset + _EXCEL_CELL_LIMIT]
                for offset in range(0, len(text), _EXCEL_CELL_LIMIT)
            ]
            or [""]
        )
    for chunk_index in range(max(map(len, pieces), default=1)):
        sheet.append(
            [column[chunk_index] if chunk_index < len(column) else "" for column in pieces]
        )


def _style_header(sheet: Any, row_number: int) -> None:
    for cell in sheet[row_number]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(vertical="top", wrap_text=True)


def _autosize(sheet: Any) -> None:
    for column in sheet.columns:
        letter = get_column_letter(column[0].column)
        longest = max(
            (
                max((len(line) for line in str(cell.value or "").splitlines()), default=0)
                for cell in column
            ),
            default=8,
        )
        sheet.column_dimensions[letter].width = min(60, max(10, longest + 2))
    sheet.freeze_panes = sheet.freeze_panes or "A2"


def _unique_sheet_name(workbook: Workbook, value: str) -> str:
    base = _INVALID_SHEET_CHARS.sub("_", value)[:31] or "Table"
    candidate = base
    suffix = 2
    while candidate in workbook.sheetnames:
        tail = f"_{suffix}"
        candidate = f"{base[: 31 - len(tail)]}{tail}"
        suffix += 1
    return candidate


def _excel_safe(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (bool, int, float)):
        return value
    text = sanitize_xml(value)
    if text.startswith(("=", "+", "-", "@")):
        return f"'{text}"
    return text
