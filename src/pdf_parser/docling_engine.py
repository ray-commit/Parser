"""Docling converter lifecycle, page auditing, and selective VLM escalation."""

from __future__ import annotations

import asyncio
import io
import logging
import threading
from typing import Any, Literal

import pypdfium2 as pdfium

from .completeness_auditor import (
    PageSignals,
    assess_page,
    audit_tables,
    normalize_text,
    page_text,
    recover_unmapped_text,
    visual_ink_density,
)
from .config import Settings
from .schemas import DocumentResult, PageAudit, PageContent
from .tree_builder import blocks_from_docling, build_tree
from .validators import PdfPreflight

logger = logging.getLogger(__name__)


class DoclingUnavailableError(RuntimeError):
    """Raised when Docling or one of its configured model backends is unavailable."""


class DoclingEngine:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._tier1: dict[tuple[float, bool], Any] = {}
        self._tier2: dict[tuple[str, float], Any] = {}
        self._converter_lock = threading.RLock()

    async def startup(self) -> None:
        """Construct converters once during application startup."""
        try:
            await asyncio.to_thread(self._get_tier1_converter, self.settings.images_scale, True)
            await asyncio.to_thread(self._get_tier2_converter, "2b", self.settings.images_scale)
        except Exception as exc:
            raise DoclingUnavailableError(
                "Could not initialize Docling converters; verify model dependencies and settings."
            ) from exc

    def parse(
        self,
        payload: bytes,
        preflight: PdfPreflight,
        filename: str,
        sha256: str,
        routing_mode: Literal["seamless", "tier1_only", "tier2_vlm_only"],
        vlm_model: Literal["2b", "500m"],
    ) -> DocumentResult:
        scale = self._scale_for_document(preflight)
        signals = self._page_signals(payload, preflight)
        warnings = list(preflight.warnings)
        parse_payload = preflight.normalized_pdf or payload

        if routing_mode == "tier2_vlm_only":
            pages = self._convert_range(
                parse_payload,
                1,
                preflight.page_count,
                "tier2",
                vlm_model,
                scale,
            )
            pages = _complete_page_list(pages, preflight.page_count)
            _set_page_dimensions(pages, preflight)
            audits = [
                PageAudit(
                    page=number,
                    route="tier2_vlm_only",
                    raw_characters=len("".join(signals[number - 1].raw_text.split())),
                    extracted_characters=len("".join(page_text(pages[number - 1]).split())),
                    ink_density=signals[number - 1].ink_density,
                )
                for number in range(1, preflight.page_count + 1)
            ]
            for index, page in enumerate(pages):
                assessment = assess_page(
                    signals[index],
                    page,
                    self.settings,
                    [*page.warnings, *audit_tables(page, signals[index].raw_text)],
                )
                audits[index].warnings.extend(assessment.audit.warnings)
            for index, page in enumerate(pages):
                recovered_count = recover_unmapped_text(
                    page, signals[index].raw_text, page_text(page)
                )
                audits[index].recovered_characters = recovered_count
                audits[index].extracted_characters = len(normalize_text(page_text(page)))
                _set_completeness(audits[index])
                if recovered_count:
                    audits[index].warnings.append("UNMAPPED_TEXT_RECOVERED")
        else:
            first_pass = self._convert_range(parse_payload, 1, preflight.page_count, "tier1", scale)
            pages = _complete_page_list(first_pass, preflight.page_count)
            _set_page_dimensions(pages, preflight)
            assessments = []
            for index, page in enumerate(pages):
                assessments.append(
                    assess_page(
                        signals[index],
                        page,
                        self.settings,
                        [*page.warnings, *audit_tables(page, signals[index].raw_text)],
                    )
                )

            if routing_mode == "tier1_only":
                audits = [assessment.audit for assessment in assessments]
                for audit in audits:
                    audit.route = "tier1_only"
            else:
                # Table matching can hide text in cell grids; retry those pages before VLM.
                table_retry_pages = [
                    index + 1
                    for index, assessment in enumerate(assessments)
                    if any(warning.startswith("TABLE_") for warning in assessment.audit.warnings)
                ]
                for page_number in table_retry_pages:
                    retry = self._convert_range(
                        parse_payload,
                        page_number,
                        page_number,
                        "tier1_unmatched",
                        scale,
                    )
                    candidate = retry.get(page_number)
                    if candidate and len(page_text(candidate)) > len(
                        page_text(pages[page_number - 1])
                    ):
                        pages[page_number - 1] = candidate
                        assessments[page_number - 1] = assess_page(
                            signals[page_number - 1],
                            candidate,
                            self.settings,
                            [
                                *candidate.warnings,
                                *audit_tables(candidate, signals[page_number - 1].raw_text),
                            ],
                        )

                escalated = [
                    index + 1
                    for index, assessment in enumerate(assessments)
                    if assessment.should_escalate
                ]
                audits = [assessment.audit for assessment in assessments]
                for page_number in escalated:
                    try:
                        recovered = self._convert_range(
                            parse_payload,
                            page_number,
                            page_number,
                            "tier2",
                            vlm_model,
                            scale,
                        )
                        if page_number in recovered:
                            page = recovered[page_number]
                            _set_page_dimensions([page], preflight, page_number - 1)
                            pages[page_number - 1] = page
                            audits[page_number - 1].route = "tier2"
                    except Exception:
                        warning = f"TIER2_FAILED_PAGE_{page_number}"
                        warnings.append(warning)
                        audits[page_number - 1].warnings.append(warning)
                        logger.exception("Tier 2 recovery failed for page %d", page_number)

                for index, page in enumerate(pages):
                    if signals[index].raw_text:
                        recovered_count = recover_unmapped_text(
                            page, signals[index].raw_text, page_text(page)
                        )
                        audits[index].recovered_characters = recovered_count
                        audits[index].extracted_characters = len(normalize_text(page_text(page)))
                        _set_completeness(audits[index])
                        if recovered_count:
                            audits[index].warnings.append("UNMAPPED_TEXT_RECOVERED")

        sections = build_tree(pages)
        return DocumentResult(
            filename=filename,
            sha256=sha256,
            page_count=preflight.page_count,
            pages=pages,
            sections=sections,
            audit=audits,
            warnings=warnings,
        )

    def _convert_range(
        self,
        payload: bytes,
        start_page: int,
        end_page: int,
        tier: Literal["tier1", "tier1_unmatched", "tier2"],
        option: float | str,
        images_scale: float | None = None,
    ) -> dict[int, PageContent]:
        if tier == "tier1":
            converter = self._get_tier1_converter(float(option), True)
        elif tier == "tier1_unmatched":
            converter = self._get_tier1_converter(float(option), False)
        else:
            converter = self._get_tier2_converter(
                str(option), images_scale or self.settings.images_scale
            )
        from docling.datamodel.base_models import DocumentStream

        source = DocumentStream(name="upload.pdf", stream=io.BytesIO(payload))
        result = converter.convert(source, page_range=(start_page, end_page))
        document = getattr(result, "document", result)
        return {page.page: page for page in blocks_from_docling(document)}

    def _get_tier1_converter(self, scale: float, cell_matching: bool) -> Any:
        key = (round(scale, 4), cell_matching)
        with self._converter_lock:
            if key not in self._tier1:
                self._tier1[key] = _make_tier1_converter(scale, cell_matching)
            return self._tier1[key]

    def _get_tier2_converter(self, model: str, scale: float) -> Any:
        key = (model, round(scale, 4))
        with self._converter_lock:
            if key not in self._tier2:
                self._tier2[key] = _make_tier2_converter(self.settings, model, scale)
            return self._tier2[key]

    def _scale_for_document(self, preflight: PdfPreflight) -> float:
        max_allowed_scale = self.settings.images_scale
        for width, height in preflight.dimensions:
            longest = max(width, height)
            if longest > 0:
                max_allowed_scale = min(
                    max_allowed_scale,
                    self.settings.max_page_pixels / longest,
                )
        return min(
            max_allowed_scale,
            max(self.settings.min_images_scale, self.settings.images_scale),
        )

    def _page_signals(self, payload: bytes, preflight: PdfPreflight) -> list[PageSignals]:
        document = pdfium.PdfDocument(payload)
        signals: list[PageSignals] = []
        try:
            for index, raw_text in enumerate(preflight.raw_text):
                page = document[index]
                signal_warnings: list[str] = []
                try:
                    density = visual_ink_density(page)
                except Exception:
                    density = 0.0
                    signal_warnings.append("VISUAL_AUDIT_FAILED")
                signals.append(
                    PageSignals(
                        page=index + 1,
                        raw_text=raw_text,
                        ink_density=density,
                        rotation=preflight.rotations[index],
                        warnings=signal_warnings,
                    )
                )
        finally:
            document.close()
        return signals


def _make_tier1_converter(scale: float, cell_matching: bool) -> Any:
    try:
        from docling.backend.docling_parse_v4_backend import DoclingParseV4DocumentBackend
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import (
            PdfPipelineOptions,
            RapidOcrOptions,
            TableFormerMode,
            TableStructureOptions,
        )
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline
    except ImportError as exc:
        raise DoclingUnavailableError("Install the Docling PDF pipeline dependencies.") from exc

    options = PdfPipelineOptions()
    options.do_ocr = True
    options.ocr_options = RapidOcrOptions(
        force_full_page_ocr=False,
        bitmap_area_threshold=0.02,
    )
    options.do_table_structure = True
    options.table_structure_options = TableStructureOptions(
        mode=TableFormerMode.ACCURATE,
        do_cell_matching=cell_matching,
    )
    options.images_scale = scale
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={
            InputFormat.PDF: PdfFormatOption(
                backend=DoclingParseV4DocumentBackend,
                pipeline_cls=StandardPdfPipeline,
                pipeline_options=options,
            )
        },
    )


def _make_tier2_converter(settings: Settings, model: str, scale: float) -> Any:
    try:
        from docling.backend.docling_parse_v4_backend import DoclingParseV4DocumentBackend
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import VlmPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from docling.pipeline.vlm_pipeline import VlmPipeline
    except ImportError as exc:
        raise DoclingUnavailableError("Install Docling's VLM dependencies (docling[vlm]).") from exc

    preset = f"granite_docling_v2_{model}"
    try:
        from docling.datamodel.pipeline_options import VlmConvertOptions
    except ImportError:
        return _make_legacy_tier2_converter(
            settings,
            model,
            scale,
            DoclingParseV4DocumentBackend,
            InputFormat,
            VlmPipeline,
            VlmPipelineOptions,
            DocumentConverter,
            PdfFormatOption,
        )

    engine_options = _make_vlm_engine_options(settings, model)
    vlm_options = VlmConvertOptions.from_preset(preset, engine_options=engine_options)
    vlm_options.scale = scale
    pipeline_options = VlmPipelineOptions()
    pipeline_options.vlm_options = vlm_options
    pipeline_options.images_scale = scale

    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={
            InputFormat.PDF: PdfFormatOption(
                backend=DoclingParseV4DocumentBackend,
                pipeline_cls=VlmPipeline,
                pipeline_options=pipeline_options,
            )
        },
    )


def _make_vlm_engine_options(settings: Settings, model: str) -> Any:
    try:
        from docling.datamodel.vlm_engine_options import (
            ApiVlmEngineOptions,
            AutoInlineVlmEngineOptions,
            MlxVlmEngineOptions,
            TransformersVlmEngineOptions,
            VllmVlmEngineOptions,
        )
    except ImportError as exc:
        raise DoclingUnavailableError(
            "Docling lacks the VLM engine options required for Granite Docling V2."
        ) from exc

    selected = "api" if settings.vlm_endpoint else settings.vlm_engine
    if selected == "api":
        if not settings.vlm_endpoint:
            raise DoclingUnavailableError(
                "PDF_PARSER_VLM_ENDPOINT is required when PDF_PARSER_VLM_ENGINE=api."
            )
        return ApiVlmEngineOptions(
            url=settings.vlm_endpoint,
            headers={"Authorization": f"Bearer {settings.vlm_api_key}"}
            if settings.vlm_api_key
            else {},
            params={
                "model": settings.vlm_api_model or f"ibm-granite/granite-docling-v2-{model}",
            },
            timeout=settings.vlm_timeout_seconds,
            concurrency=settings.vlm_concurrency,
        )
    if selected == "vllm":
        return VllmVlmEngineOptions()
    if selected == "mlx":
        return MlxVlmEngineOptions()
    if selected == "transformers":
        return TransformersVlmEngineOptions()
    return AutoInlineVlmEngineOptions(prefer_vllm=True)


def _make_legacy_tier2_converter(
    settings: Settings,
    model: str,
    scale: float,
    backend: Any,
    input_format: Any,
    pipeline_class: Any,
    options_class: Any,
    converter_class: Any,
    format_option_class: Any,
) -> Any:
    try:
        from docling.datamodel import vlm_model_specs
    except ImportError as exc:
        raise DoclingUnavailableError(
            "Docling does not provide Granite Docling V2 model presets."
        ) from exc
    spec_name = f"GRANITEDOCLING_V2_{model.upper()}"
    model_spec = getattr(vlm_model_specs, spec_name, None)
    if model_spec is None:
        raise DoclingUnavailableError(
            f"Installed Docling lacks {spec_name}; upgrade Docling for Granite Docling V2."
        )
    model_spec = model_spec.model_copy(deep=True)
    model_spec.scale = scale
    pipeline_options = options_class()
    pipeline_options.vlm_options = model_spec
    pipeline_options.images_scale = scale
    if settings.vlm_endpoint:
        try:
            from docling.datamodel.pipeline_options_vlm_model import (
                ApiVlmOptions,
                ResponseFormat,
            )
            from docling.datamodel.vlm_prompts import DOCLING_BASE_PAGE_PROMPT
        except ImportError as exc:
            raise DoclingUnavailableError(
                "Installed Docling lacks API VLM options for the configured remote endpoint."
            ) from exc
        pipeline_options.vlm_options = ApiVlmOptions(
            url=settings.vlm_endpoint,
            headers={"Authorization": f"Bearer {settings.vlm_api_key}"}
            if settings.vlm_api_key
            else {},
            params={
                "model": settings.vlm_api_model or f"ibm-granite/granite-docling-v2-{model}",
            },
            timeout=settings.vlm_timeout_seconds,
            concurrency=settings.vlm_concurrency,
            prompt=DOCLING_BASE_PAGE_PROMPT,
            response_format=ResponseFormat.DOCTAGS,
        )
    return converter_class(
        allowed_formats=[input_format.PDF],
        format_options={
            input_format.PDF: format_option_class(
                backend=backend,
                pipeline_cls=pipeline_class,
                pipeline_options=pipeline_options,
            )
        },
    )


def _complete_page_list(pages: dict[int, PageContent], page_count: int) -> list[PageContent]:
    return [
        pages.get(
            number,
            PageContent(page=number, warnings=["NO_PAGE_ITEMS_EXTRACTED"]),
        )
        for number in range(1, page_count + 1)
    ]


def _set_page_dimensions(
    pages: list[PageContent], preflight: PdfPreflight, offset: int = 0
) -> None:
    for index, page in enumerate(pages):
        source_index = offset + index
        if source_index < len(preflight.dimensions):
            page.width, page.height = preflight.dimensions[source_index]


def _set_completeness(audit: PageAudit) -> None:
    if audit.raw_characters:
        audit.completeness_percent = round(
            min(100.0, 100.0 * audit.extracted_characters / audit.raw_characters), 2
        )
