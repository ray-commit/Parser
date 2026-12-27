"""Convert Docling's native item stream into a loss-preserving section tree."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from .schemas import ContentBlock, PageContent, Section, TableCellSpan, TableData

_NUMBERING = re.compile(
    r"^\s*(?:(\d+(?:\.\d+)*)\.?|(?:CHAPTER|ARTICLE)\s+\w+|Section\s+[A-Z])\b", re.I
)
_FURNITURE = {"PageHeaderItem", "PageFooterItem"}
_HEADING = {"Title", "SectionHeaderItem"}


def infer_heading_level(text: str, level: int | None, font_size: float | None) -> int:
    """Use numbering first, then supplied layout level and font size as a fallback."""
    match = _NUMBERING.match(text)
    if match and match.group(1):
        return min(6, max(1, match.group(1).count(".") + 1))
    if match:
        return 1
    if level is not None:
        return min(6, max(1, level))
    if font_size is not None:
        if font_size >= 24:
            return 1
        if font_size >= 19:
            return 2
        if font_size >= 16:
            return 3
    return 1


def merge_split_headings(blocks: list[ContentBlock]) -> list[ContentBlock]:
    merged: list[ContentBlock] = []
    for block in blocks:
        if (
            merged
            and block.kind in _HEADING
            and merged[-1].kind in _HEADING
            and block.page == merged[-1].page
            and block.level == merged[-1].level
            and block.metadata.get("style") == merged[-1].metadata.get("style")
            and _vertical_gap(merged[-1], block) < 1.5 * _line_height(merged[-1])
        ):
            merged[-1].text = f"{merged[-1].text.rstrip()} {block.text.lstrip()}".strip()
            merged[-1].metadata.setdefault("merged_item_ids", []).append(block.id)
        else:
            merged.append(block)
    return merged


def stitch_cross_page_tables(pages: list[PageContent]) -> None:
    """Join adjacent-page tables at page edges while retaining original page markers."""
    for index in range(len(pages) - 1):
        current = [b for b in pages[index].blocks if b.kind == "TableItem" and b.table]
        following = [b for b in pages[index + 1].blocks if b.kind == "TableItem" and b.table]
        if not current or not following:
            continue
        first, second = current[-1], following[0]
        assert first.table is not None and second.table is not None
        if _column_count(first.table.rows) != _column_count(second.table.rows):
            continue
        if not _at_page_edge(first, pages[index], bottom=True) or not _at_page_edge(
            second, pages[index + 1], bottom=False
        ):
            continue
        if any(
            block.kind in _HEADING
            for block in pages[index + 1].blocks[: pages[index + 1].blocks.index(second)]
        ):
            continue
        first_length = len(first.table.rows)
        repeated_header = _same_repeated_header(first.table, second.table)
        repeated_rows = min(first.table.header_row_count, second.table.header_row_count)
        first.table.rows.extend(second.table.rows)
        if repeated_header:
            del first.table.rows[first_length : first_length + repeated_rows]
        first.table.is_continued = True
        first.table.page_span = sorted(set([pages[index].page, pages[index + 1].page]))
        first.table.original_pages = list(first.table.page_span)
        first.metadata["continued_end_page"] = pages[index + 1].page
        pages[index + 1].blocks.remove(second)


def build_tree(pages: list[PageContent]) -> list[Section]:
    """Create sections in stream order, retaining every item under a logical parent."""
    all_blocks: list[ContentBlock] = []
    for page in pages:
        page.blocks = merge_split_headings(page.blocks)
        all_blocks.extend(page.blocks)
    stitch_cross_page_tables(pages)
    all_blocks = [block for page in pages for block in page.blocks]

    if not any(block.kind in _HEADING for block in all_blocks):
        if len(pages) > 20:
            return [
                Section(
                    id=f"section-page-{page.page}",
                    title=f"Page {page.page}",
                    level=1,
                    start_page=page.page,
                    end_page=page.page,
                    blocks=page.blocks,
                )
                for page in pages
            ]
        return [
            Section(
                id="section-document-content",
                title="Document Content",
                level=1,
                start_page=pages[0].page if pages else 1,
                end_page=pages[-1].page if pages else 1,
                blocks=all_blocks,
            )
        ]

    roots: list[Section] = []
    stack: list[Section] = []
    sequence = 0
    for block in all_blocks:
        if block.kind in _HEADING:
            sequence += 1
            level = infer_heading_level(
                block.text, block.level, _optional_float(block.metadata.get("font_size"))
            )
            block.level = level
            section = Section(
                id=f"section-{sequence}",
                title=block.text or "Untitled Section",
                level=level,
                start_page=block.page,
                end_page=block.page,
            )
            while stack and stack[-1].level >= level:
                stack.pop()
            if stack:
                section.level = min(6, stack[-1].level + 1)
                stack[-1].children.append(section)
                stack[-1].order.append(f"section:{section.id}")
            else:
                section.level = 1 if level > 1 else level
                roots.append(section)
            stack.append(section)
            block.section_id = section.id
        else:
            if not stack:
                sequence += 1
                section = Section(
                    id=f"section-preamble-{sequence}",
                    title="Document Content",
                    level=1,
                    start_page=block.page,
                    end_page=block.page,
                )
                roots.append(section)
                stack.append(section)
            block.section_id = stack[-1].id
            stack[-1].blocks.append(block)
            stack[-1].order.append(f"block:{block.id}")
            stack[-1].end_page = max(
                stack[-1].end_page,
                block.page,
                int(block.metadata.get("continued_end_page", block.page)),
            )
    _update_section_end_pages(roots)
    return roots


def blocks_from_docling(doc: Any) -> list[PageContent]:
    """Map known and unknown Docling items without filtering the native item stream."""
    pages: dict[int, PageContent] = {}
    try:
        iterator: Iterable[Any] = doc.iterate_items(with_groups=True)
    except TypeError:
        iterator = doc.iterate_items()
    for index, entry in enumerate(iterator):
        item, group_level = entry if isinstance(entry, tuple) and len(entry) == 2 else (entry, 0)
        class_name = type(item).__name__
        page_no = _page_number(item)
        page = pages.setdefault(page_no, PageContent(page=page_no))
        block = _map_item(item, index, page_no, group_level)
        (page.page_furniture if class_name in _FURNITURE else page.blocks).append(block)
    return [pages[number] for number in sorted(pages)]


def _map_item(item: Any, index: int, page_no: int, group_level: Any) -> ContentBlock:
    kind = type(item).__name__
    text = str(getattr(item, "text", "") or "")
    metadata: dict[str, Any] = {"docling_type": kind, "group_level": str(group_level)}
    prov = getattr(item, "prov", None) or []
    first_prov = prov[0] if prov else None
    bbox_obj = getattr(first_prov, "bbox", None)
    bbox = None
    if bbox_obj is not None:
        try:
            bbox = [float(bbox_obj.l), float(bbox_obj.t), float(bbox_obj.r), float(bbox_obj.b)]
            metadata["font_height"] = abs(bbox[3] - bbox[1])
        except AttributeError:
            bbox = None
    for field in ("label", "orig", "enumerated", "marker", "level"):
        value = getattr(item, field, None)
        if value is not None:
            metadata[field] = _json_safe(value)
    label = str(metadata.get("label", "")).lower()
    if "callout" in label or "sidebar" in label or bool(getattr(item, "floating", False)):
        metadata["callout"] = True
    if getattr(item, "image", None) is not None:
        metadata["image_available"] = True
    table = None
    if kind == "TableItem":
        rows, header_row_count, merged_cells = _table_rows(item)
        table = TableData(
            rows=rows,
            columns=max((len(row) for row in rows), default=0),
            header_row_count=header_row_count,
            merged_cells=merged_cells,
        )
    level = _optional_int(getattr(item, "level", None))
    if kind in _HEADING:
        level = infer_heading_level(
            text,
            level,
            _optional_float(metadata.get("font_size", metadata.get("font_height"))),
        )
    children = []
    child_items = list(getattr(item, "children", []) or [])
    child_items.extend(getattr(item, "captions", []) or [])
    for child_index, child in enumerate(child_items):
        children.append(_map_item(child, child_index, page_no, group_level))
    return ContentBlock(
        id=f"page-{page_no}-item-{index}",
        kind=kind,
        text=text,
        page=page_no,
        level=level,
        marker=str(getattr(item, "marker", "")) or None,
        indentation=_optional_int(getattr(item, "level", None)),
        bbox=bbox,
        table=table,
        metadata=metadata,
        children=children,
    )


def _table_rows(item: Any) -> tuple[list[list[str]], int, list[TableCellSpan]]:
    data = getattr(item, "data", None)
    grid = getattr(data, "table_cells", None) or getattr(item, "table_cells", None) or []
    rows: dict[int, dict[int, str]] = {}
    header_rows: set[int] = set()
    merged_cells: list[TableCellSpan] = []
    for cell in grid:
        row = int(getattr(cell, "start_row_offset_idx", getattr(cell, "row", 0)) or 0)
        column = int(getattr(cell, "start_col_offset_idx", getattr(cell, "col", 0)) or 0)
        row_span = max(1, int(getattr(cell, "row_span", 1) or 1))
        column_span = max(1, int(getattr(cell, "col_span", 1) or 1))
        rows.setdefault(row, {})[column] = str(getattr(cell, "text", "") or "")
        if row_span > 1 or column_span > 1:
            merged_cells.append(
                TableCellSpan(
                    row=row,
                    column=column,
                    row_span=row_span,
                    column_span=column_span,
                )
            )
        if bool(getattr(cell, "column_header", False)):
            header_rows.add(row)
    if not rows:
        return [], 1, []
    width = max((max(cells, default=-1) for cells in rows.values()), default=-1) + 1
    return (
        [[cells.get(column, "") for column in range(width)] for _, cells in sorted(rows.items())],
        max(header_rows, default=0) + 1 if header_rows else 1,
        merged_cells,
    )


def _page_number(item: Any) -> int:
    prov = getattr(item, "prov", None) or []
    if prov:
        return int(getattr(prov[0], "page_no", 1) or 1)
    return 1


def _optional_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if hasattr(value, "value"):
        return _json_safe(value.value)
    text = getattr(value, "text", None)
    if text is not None:
        return {"type": type(value).__name__, "text": str(text)}
    return {"type": type(value).__name__}


def _optional_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _line_height(block: ContentBlock) -> float:
    return max(1.0, abs(block.bbox[3] - block.bbox[1])) if block.bbox else 1.0


def _vertical_gap(first: ContentBlock, second: ContentBlock) -> float:
    if not first.bbox or not second.bbox:
        return float("inf")
    return max(0.0, abs(second.bbox[1] - first.bbox[3]))


def _column_count(rows: list[list[str]]) -> int:
    return max((len(row) for row in rows), default=0)


def _same_repeated_header(first: TableData, second: TableData) -> bool:
    count = min(first.header_row_count, second.header_row_count)
    if count <= 0 or len(first.rows) < count or len(second.rows) < count:
        return False

    def normalize(row: list[str]) -> list[str]:
        return [re.sub(r"\s+", " ", cell).strip().casefold() for cell in row]

    return all(
        normalize(first.rows[index]) == normalize(second.rows[index]) for index in range(count)
    )


def _at_page_edge(block: ContentBlock, page: PageContent, bottom: bool) -> bool:
    if not block.bbox:
        return False
    edge = block.bbox[3] if bottom else block.bbox[1]
    extent = page.height or max(block.bbox[3], 1.0)
    return edge >= extent * 0.9 if bottom else edge <= extent * 0.1


def _update_section_end_pages(sections: list[Section]) -> int:
    latest = 1
    for section in sections:
        child_end = _update_section_end_pages(section.children)
        section.end_page = max(section.end_page, child_end)
        latest = max(latest, section.end_page)
    return latest
