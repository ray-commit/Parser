from __future__ import annotations

import asyncio
import io
import time
from types import SimpleNamespace

from pdf_parser.completeness_auditor import (
    PageSignals,
    assess_page,
    recover_unmapped_text,
)
from pdf_parser.config import Settings
from pdf_parser.exporters.docx_exporter import export_docx, sanitize_xml
from pdf_parser.exporters.xlsx_exporter import (
    _append_chunked_row,
    _flatten_headers,
    export_xlsx,
)
from pdf_parser.main import InferencePool
from pdf_parser.schemas import (
    ContentBlock,
    DocumentResult,
    PageContent,
    TableCellSpan,
    TableData,
)
from pdf_parser.tree_builder import (
    blocks_from_docling,
    build_tree,
    infer_heading_level,
    stitch_cross_page_tables,
)
from pdf_parser.validators import PdfValidationError, inspect_pdf


def test_mojibake_flags_page_for_escalation() -> None:
    page = PageContent(
        page=1,
        blocks=[
            ContentBlock(
                id="bad-font",
                kind="TextItem",
                text="\ufffd\ufffd\ufffd",
                page=1,
            )
        ],
    )
    assessment = assess_page(PageSignals(1, "", 0), page, Settings())
    assert assessment.should_escalate
    assert "MOJIBAKE_OR_CONTROL_CHARACTERS" in assessment.audit.warnings


def test_ink_without_extracted_text_flags_scan_and_recovers_raw_spans() -> None:
    page = PageContent(page=1)
    assessment = assess_page(PageSignals(1, "margin note", 0.04), page, Settings())
    assert assessment.should_escalate
    assert "VISUAL_INK_WITH_LOW_TEXT" in assessment.audit.warnings
    recovered = recover_unmapped_text(page, "margin note", "")
    assert recovered == len("marginnote")
    assert page.blocks[0].kind == "UnmappedMarginBlock"
    assert page.blocks[0].text == "margin note"


def test_cross_page_tables_stitch_and_preserve_original_pages() -> None:
    first = ContentBlock(
        id="table-1",
        kind="TableItem",
        page=1,
        bbox=[0, 0, 100, 990],
        table=TableData(rows=[["A", "B"], ["1", "2"]], columns=2),
    )
    second = ContentBlock(
        id="table-2",
        kind="TableItem",
        page=2,
        bbox=[0, 10, 100, 200],
        table=TableData(rows=[["3", "4"]], columns=2),
    )
    pages = [
        PageContent(page=1, height=1000, blocks=[first]),
        PageContent(page=2, height=1000, blocks=[second]),
    ]
    stitch_cross_page_tables(pages)
    assert first.table is not None
    assert first.table.is_continued
    assert first.table.page_span == [1, 2]
    assert first.table.original_pages == [1, 2]
    assert first.table.rows[-1] == ["3", "4"]
    assert second not in pages[1].blocks


def test_stitched_table_deduplicates_repeated_headers() -> None:
    first = ContentBlock(
        id="table-1",
        kind="TableItem",
        page=1,
        bbox=[0, 0, 100, 990],
        table=TableData(
            rows=[["Name", "Value"], ["A", "1"]],
            columns=2,
            header_row_count=1,
        ),
    )
    second = ContentBlock(
        id="table-2",
        kind="TableItem",
        page=2,
        bbox=[0, 10, 100, 200],
        table=TableData(
            rows=[["Name", "Value"], ["B", "2"]],
            columns=2,
            header_row_count=1,
        ),
    )
    pages = [
        PageContent(page=1, height=1000, blocks=[first]),
        PageContent(page=2, height=1000, blocks=[second]),
    ]
    stitch_cross_page_tables(pages)
    assert first.table is not None
    assert first.table.rows == [["Name", "Value"], ["A", "1"], ["B", "2"]]


def test_flat_numbered_headings_infer_outline_levels() -> None:
    assert infer_heading_level("1 Introduction", 1, None) == 1
    assert infer_heading_level("1.2 Scope", 1, None) == 2
    assert infer_heading_level("1.2.3 Detail", 1, None) == 3
    pages = [
        PageContent(
            page=1,
            blocks=[
                ContentBlock(id="h1", kind="SectionHeaderItem", text="1 Intro", page=1, level=1),
                ContentBlock(id="p1", kind="TextItem", text="Body", page=1),
                ContentBlock(id="h2", kind="SectionHeaderItem", text="1.1 Scope", page=1, level=1),
                ContentBlock(id="p2", kind="TextItem", text="Details", page=1),
            ],
        )
    ]
    tree = build_tree(pages)
    assert tree[0].title == "1 Intro"
    assert tree[0].children[0].title == "1.1 Scope"
    assert tree[0].children[0].blocks[0].text == "Details"
    skipped = build_tree(
        [
            PageContent(
                page=1,
                blocks=[
                    ContentBlock(
                        id="top",
                        kind="SectionHeaderItem",
                        text="1 Top",
                        page=1,
                    ),
                    ContentBlock(
                        id="deep",
                        kind="SectionHeaderItem",
                        text="1.1.1 Deep",
                        page=1,
                    ),
                ],
            )
        ]
    )
    assert skipped[0].children[0].level == 2


def test_unknown_docling_items_and_page_furniture_are_retained() -> None:
    class UnmappedItem:
        text = "Unmapped but preserved"
        prov = [SimpleNamespace(page_no=1, bbox=None)]

    class PageHeaderItem:
        text = "Running title"
        prov = [SimpleNamespace(page_no=1, bbox=None)]

    document = SimpleNamespace(
        iterate_items=lambda with_groups=True: [
            (UnmappedItem(), 0),
            (PageHeaderItem(), 0),
        ]
    )
    pages = blocks_from_docling(document)
    assert pages[0].blocks[0].kind == "UnmappedItem"
    assert pages[0].blocks[0].text == "Unmapped but preserved"
    assert pages[0].page_furniture[0].text == "Running title"


def test_zero_heading_document_keeps_all_content() -> None:
    pages = [
        PageContent(
            page=1,
            blocks=[ContentBlock(id="body", kind="TextItem", text="All content", page=1)],
        )
    ]
    sections = build_tree(pages)
    assert len(sections) == 1
    assert sections[0].title == "Document Content"
    assert sections[0].blocks[0].text == "All content"


def test_xml_and_excel_cell_sanitization_and_chunking() -> None:
    assert sanitize_xml("a\x00b\x0bc") == "abc"
    assert sanitize_xml("bad\ud800char") == "badchar"
    flattened = _flatten_headers(
        [["Group", "Group"], ["Value", "Value"], ["1", "2"]], header_row_count=2
    )
    assert flattened == [
        ["Group Value", "Group Value_2"],
        ["1", "2"],
    ]
    from openpyxl import Workbook

    sheet = Workbook().active
    _append_chunked_row(sheet, ["x" * 32768, "ok"])
    assert sheet.max_row == 2
    assert len(sheet.cell(1, 1).value) == 32767
    assert sheet.cell(2, 1).value == "x"
    assert sheet.cell(2, 2).value == ""


def test_exports_include_tables_and_safe_xml() -> None:
    table = ContentBlock(
        id="table",
        kind="TableItem",
        page=1,
        table=TableData(
            rows=[["Header", ""], ["=1+1", "safe"]],
            columns=2,
            merged_cells=[TableCellSpan(row=0, column=0, row_span=1, column_span=2)],
        ),
    )
    page = PageContent(
        page=1,
        blocks=[ContentBlock(id="p", kind="TextItem", text="Body\x00text", page=1), table],
        page_furniture=[ContentBlock(id="head", kind="PageHeaderItem", text="Header", page=1)],
    )
    sections = build_tree([page])
    result = DocumentResult(
        filename="doc.pdf",
        sha256="abc",
        page_count=1,
        pages=[page],
        sections=sections,
        audit=[],
    )
    docx = export_docx(result, include_page_furniture=True)
    xlsx = export_xlsx(result, include_page_furniture=True)
    assert docx.startswith(b"PK")
    assert xlsx.startswith(b"PK")
    from io import BytesIO

    from openpyxl import load_workbook

    workbook = load_workbook(BytesIO(xlsx), data_only=False)
    assert workbook["Audit_&_Metadata"]["A6"].value == "Page furniture"
    assert workbook["Table_001"]["A2"].value == "'=1+1"
    from docx import Document

    word = Document(BytesIO(docx))
    assert word.tables[0].cell(0, 0).grid_span == 2


def test_rotated_pdf_is_normalized_before_processing() -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792).rotate(90)
    source = io.BytesIO()
    writer.write(source)
    preflight = inspect_pdf(source.getvalue(), max_pages=10)
    assert preflight.page_count == 1
    assert preflight.rotations == [90]
    assert preflight.normalized_pdf


def test_encrypted_pdf_returns_actionable_validation_error() -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("secret")
    source = io.BytesIO()
    writer.write(source)
    try:
        inspect_pdf(source.getvalue(), max_pages=10)
    except PdfValidationError as error:
        assert error.code == "PASSWORD_PROTECTED_PDF"
    else:
        raise AssertionError("encrypted PDF was accepted")


def test_pdf_with_attachments_is_rejected_before_parsing() -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.add_attachment("appendix.txt", b"embedded content")
    source = io.BytesIO()
    writer.write(source)
    try:
        inspect_pdf(source.getvalue(), max_pages=10)
    except PdfValidationError as error:
        assert error.code == "PDF_ATTACHMENTS_UNSUPPORTED"
    else:
        raise AssertionError("PDF attachment was not detected")


def test_timed_out_inference_keeps_its_bounded_worker_slot() -> None:
    async def scenario() -> None:
        pool = InferencePool(workers=1, concurrency=1)
        try:
            try:
                await pool.run(lambda: time.sleep(0.05), timeout=0.001)
            except TimeoutError:
                pass
            else:
                raise AssertionError("slow inference did not time out")
            await asyncio.sleep(0.06)
            assert await pool.run(lambda: "done", timeout=1) == "done"
        finally:
            pool.close()

    asyncio.run(scenario())
