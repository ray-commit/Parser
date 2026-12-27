"""Stable API and audit data models."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class TableData(BaseModel):
    rows: list[list[str]] = Field(default_factory=list)
    columns: int = 0
    header_row_count: int = 1
    merged_cells: list["TableCellSpan"] = Field(default_factory=list)
    is_continued: bool = False
    page_span: list[int] = Field(default_factory=list)
    original_pages: list[int] = Field(default_factory=list)


class TableCellSpan(BaseModel):
    row: int
    column: int
    row_span: int
    column_span: int


class ContentBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    kind: str
    text: str = ""
    page: int
    section_id: str | None = None
    level: int | None = None
    marker: str | None = None
    indentation: int | None = None
    bbox: list[float] | None = None
    table: TableData | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    children: list["ContentBlock"] = Field(default_factory=list)


class PageAudit(BaseModel):
    page: int
    route: Literal["tier1", "tier2", "tier1_only", "tier2_vlm_only"]
    raw_characters: int = 0
    extracted_characters: int = 0
    completeness_percent: float | None = None
    ink_density: float = 0.0
    warnings: list[str] = Field(default_factory=list)
    recovered_characters: int = 0


class PageContent(BaseModel):
    page: int
    width: float | None = None
    height: float | None = None
    blocks: list[ContentBlock] = Field(default_factory=list)
    page_furniture: list[ContentBlock] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class Section(BaseModel):
    id: str
    title: str
    level: int
    start_page: int
    end_page: int
    blocks: list[ContentBlock] = Field(default_factory=list)
    children: list["Section"] = Field(default_factory=list)
    order: list[str] = Field(default_factory=list)


class DocumentResult(BaseModel):
    filename: str
    sha256: str
    page_count: int
    pages: list[PageContent]
    sections: list[Section]
    audit: list[PageAudit]
    warnings: list[str] = Field(default_factory=list)
    latency_seconds: float = 0.0
