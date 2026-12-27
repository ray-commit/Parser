"""Streaming upload validation and PDF preflight checks."""

from __future__ import annotations

import io
from dataclasses import dataclass

import pypdfium2 as pdfium
from fastapi import UploadFile
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError


@dataclass(slots=True)
class PdfPreflight:
    page_count: int
    rotations: list[int]
    dimensions: list[tuple[float, float]]
    raw_text: list[str]
    warnings: list[str]
    normalized_pdf: bytes | None = None


class PdfValidationError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


async def read_pdf_upload(upload: UploadFile, max_bytes: int) -> bytes:
    """Read an upload incrementally, enforcing the configured cap before buffering."""
    data = bytearray()
    while chunk := await upload.read(1024 * 1024):
        data.extend(chunk)
        if len(data) > max_bytes:
            raise PdfValidationError(
                "UPLOAD_TOO_LARGE",
                f"PDF exceeds the configured {max_bytes}-byte upload limit.",
                413,
            )
    payload = bytes(data)
    if not payload.startswith(b"%PDF-"):
        raise PdfValidationError("INVALID_PDF_MAGIC", "Upload does not start with %PDF-.")
    return payload


def inspect_pdf(payload: bytes, max_pages: int) -> PdfPreflight:
    """Reject unsupported PDF states and collect page geometry and raw text."""
    try:
        reader = PdfReader(io.BytesIO(payload), strict=False)
        if reader.is_encrypted:
            raise PdfValidationError(
                "PASSWORD_PROTECTED_PDF",
                "Encrypted PDFs are not supported; upload an unlocked copy.",
            )
        root = reader.trailer.get("/Root", {})
        if root.get("/Collection") is not None:
            raise PdfValidationError(
                "PDF_PORTFOLIO_UNSUPPORTED",
                "PDF portfolios are not supported; extract the constituent PDFs first.",
            )
        page_count = len(reader.pages)
        if page_count > max_pages:
            raise PdfValidationError(
                "PAGE_LIMIT_EXCEEDED",
                f"PDF contains {page_count} pages; the configured limit is {max_pages}.",
                413,
            )
        rotations = [int(page.get("/Rotate", 0) or 0) % 360 for page in reader.pages]
        warnings: list[str] = []
        if any(rotation not in (0, 90, 180, 270) for rotation in rotations):
            warnings.append("NON_STANDARD_PAGE_ROTATION")
        names = root.get("/Names", {})
        if hasattr(names, "get_object"):
            names = names.get_object()
        if names.get("/EmbeddedFiles") is not None:
            raise PdfValidationError(
                "PDF_ATTACHMENTS_UNSUPPORTED",
                "PDF contains embedded files; extract and submit each attachment separately.",
            )

        normalized_pdf = None
        if any(rotations):
            try:
                writer = PdfWriter()
                for page in reader.pages:
                    page.transfer_rotation_to_content()
                    writer.add_page(page)
                normalized = io.BytesIO()
                writer.write(normalized)
                normalized_pdf = normalized.getvalue()
            except (AttributeError, PdfReadError, ValueError, OSError):
                warnings.append("ROTATION_NORMALIZATION_FAILED")
    except PdfValidationError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise PdfValidationError(
            "CORRUPT_PDF",
            "PDF could not be read. Repair the file or export a fresh PDF.",
        ) from exc

    try:
        document = pdfium.PdfDocument(payload)
        dimensions: list[tuple[float, float]] = []
        raw_text: list[str] = []
        for index, page in enumerate(document):
            width, height = page.get_size()
            dimensions.append((float(width), float(height)))
            text_page = page.get_textpage()
            try:
                raw_text.append(text_page.get_text_range() or "")
            finally:
                text_page.close()
        document.close()
    except Exception as exc:
        raise PdfValidationError("CORRUPT_PDF", "PDF pages could not be rendered.") from exc

    return PdfPreflight(
        page_count,
        rotations,
        dimensions,
        raw_text,
        warnings,
        normalized_pdf,
    )
