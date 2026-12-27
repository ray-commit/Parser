"""Page-level extraction quality checks and residual text recovery."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field

from .config import Settings
from .schemas import ContentBlock, PageAudit, PageContent


@dataclass(slots=True)
class PageSignals:
    page: int
    raw_text: str
    ink_density: float
    rotation: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PageAssessment:
    audit: PageAudit
    should_escalate: bool
    raw_text: str


_PRIVATE_USE = re.compile(r"[\ue000-\uf8ff]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def normalize_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    return "".join(character for character in normalized if not character.isspace())


def page_text(page: PageContent) -> str:
    return "\n".join(
        text
        for block in [*page.blocks, *page.page_furniture]
        for text in _block_text(block)
        if text
    )


def _block_text(block: ContentBlock) -> list[str]:
    parts = [block.text] if block.text else []
    if block.kind == "TableItem" and block.table:
        parts.extend(cell for row in block.table.rows for cell in row if cell)
    if block.marker and block.marker not in block.text:
        parts.append(block.marker)
    for child in block.children:
        parts.extend(_block_text(child))
    return parts


def assess_page(
    signals: PageSignals,
    page: PageContent,
    settings: Settings,
    table_warnings: Iterable[str] = (),
) -> PageAssessment:
    raw_count = len(normalize_text(signals.raw_text))
    extracted = page_text(page)
    extracted_count = len(normalize_text(extracted))
    warnings = [*signals.warnings, *table_warnings]
    should_escalate = any(
        warning in {"VISUAL_AUDIT_FAILED", "NO_PAGE_ITEMS_EXTRACTED"} for warning in warnings
    )
    if signals.rotation:
        warnings.append(f"PAGE_ROTATION_{signals.rotation}")

    if raw_count and extracted_count < raw_count * (1 - settings.character_loss_threshold):
        warnings.append("CHARACTER_COMPLETENESS_BELOW_THRESHOLD")
        should_escalate = True
    if (
        signals.ink_density > settings.minimum_ink_density
        and extracted_count < settings.minimum_scan_characters
    ):
        warnings.append("VISUAL_INK_WITH_LOW_TEXT")
        should_escalate = True

    suspicious = sum(
        character == "\ufffd"
        or bool(_PRIVATE_USE.fullmatch(character))
        or bool(_CONTROL.fullmatch(character))
        or unicodedata.category(character) == "Cc"
        for character in extracted
    )
    if extracted and suspicious / len(extracted) > settings.mojibake_ratio_threshold:
        warnings.append("MOJIBAKE_OR_CONTROL_CHARACTERS")
        should_escalate = True

    if any(warning.startswith("TABLE_") for warning in warnings):
        should_escalate = True

    completeness = min(100.0, 100.0 * extracted_count / raw_count) if raw_count else None
    audit = PageAudit(
        page=signals.page,
        route="tier1",
        raw_characters=raw_count,
        extracted_characters=extracted_count,
        completeness_percent=round(completeness, 2) if completeness is not None else None,
        ink_density=round(signals.ink_density, 5),
        warnings=warnings,
    )
    return PageAssessment(audit, should_escalate, signals.raw_text)


def recover_unmapped_text(page: PageContent, raw_text: str, existing_text: str) -> int:
    """Append raw stream text not represented in OCR/layout output, without deleting content."""
    normalized_existing = normalize_text(existing_text)
    if not raw_text or not normalized_existing:
        remainder = raw_text.strip()
    else:
        remainder = _unmatched_tokens(raw_text, existing_text)
    if not remainder.strip():
        return 0
    page.blocks.append(
        ContentBlock(
            id=f"page-{page.page}-unmapped-margin",
            kind="UnmappedMarginBlock",
            text=remainder.strip(),
            page=page.page,
            metadata={"source": "raw_pdf_text_layer", "tag": "unmapped_margin"},
        )
    )
    return len(normalize_text(remainder))


def _unmatched_tokens(raw_text: str, extracted_text: str) -> str:
    """Preserve unmatched token runs; avoid claiming full recovery for partial overlaps."""
    remaining = normalize_text(extracted_text)
    missing: list[str] = []
    for token in re.findall(r"\S+", raw_text):
        normalized = normalize_text(token)
        if not normalized:
            continue
        offset = remaining.find(normalized)
        if offset < 0:
            missing.append(token)
        else:
            remaining = remaining[:offset] + remaining[offset + len(normalized) :]
    return " ".join(missing)


def visual_ink_density(page: object) -> float:
    """Render a low-resolution grayscale thumbnail and estimate non-white pixel density."""
    bitmap = page.render(scale=0.15, grayscale=True)  # type: ignore[attr-defined]
    image = bitmap.to_pil()
    grayscale = image.convert("L")
    histogram = grayscale.histogram()
    pixels = sum(histogram)
    if not pixels:
        return 0.0
    # Values below 245 count antialiased glyph edges as ink without treating white as content.
    return sum(histogram[:245]) / pixels


def audit_tables(page: PageContent, raw_text: str) -> list[str]:
    warnings: list[str] = []
    for block in page.blocks:
        if block.kind != "TableItem" or block.table is None:
            continue
        table = block.table
        row_count = len(table.rows)
        column_count = max((len(row) for row in table.rows), default=0)
        if not row_count or not column_count:
            warnings.append("TABLE_EMPTY_GRID")
            continue
        total_cells = row_count * column_count
        empty_cells = sum(
            1 for row in table.rows for cell in row[:column_count] if not cell.strip()
        ) + sum(max(0, column_count - len(row)) for row in table.rows)
        if total_cells >= 4 and empty_cells / total_cells > 0.6:
            warnings.append("TABLE_EXCESSIVE_EMPTY_CELLS")
        table_text = normalize_text(" ".join(cell for row in table.rows for cell in row))
        page_body_text = normalize_text(
            " ".join(
                item.text
                for item in page.blocks
                if item.id != block.id and item.kind != "TableItem"
            )
        )
        if raw_text.strip() and not table_text and not page_body_text and block.bbox:
            warnings.append("TABLE_MATCHING_MISSED_TEXT")
    return warnings


def empty_page_signals(page_number: int, raw_text: str) -> PageSignals:
    return PageSignals(page=page_number, raw_text=raw_text, ink_density=0.0)
