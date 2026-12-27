"""FastAPI application for audited Docling PDF extraction."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from io import BytesIO
from typing import Annotated, Literal

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response

from .config import get_settings
from .docling_engine import DoclingEngine
from .exporters.docx_exporter import export_docx
from .exporters.xlsx_exporter import export_xlsx
from .schemas import DocumentResult
from .validators import PdfValidationError, inspect_pdf, read_pdf_upload

logger = logging.getLogger(__name__)
settings = get_settings()


class InferencePool:
    """Bound active model work, including jobs that outlive an HTTP timeout."""

    def __init__(self, workers: int, concurrency: int) -> None:
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="docling")
        self.semaphore = asyncio.Semaphore(concurrency)

    async def run(self, function: Callable[..., object], *args: object, timeout: float) -> object:
        await self.semaphore.acquire()
        loop = asyncio.get_running_loop()
        timed_out = False
        try:
            future = loop.run_in_executor(self.executor, function, *args)
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except TimeoutError:
            timed_out = True
            future.add_done_callback(
                lambda completed: self._release_after_completion(completed, loop)
            )
            raise
        except asyncio.CancelledError:
            timed_out = True
            future.add_done_callback(
                lambda completed: self._release_after_completion(completed, loop)
            )
            raise
        finally:
            if not timed_out:
                self.semaphore.release()

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)

    def _release_after_completion(
        self, future: asyncio.Future[object], loop: asyncio.AbstractEventLoop
    ) -> None:
        try:
            future.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Timed-out PDF inference worker failed after response closed")
        if not loop.is_closed():
            loop.call_soon_threadsafe(self.semaphore.release)


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = DoclingEngine(settings)
    await engine.startup()
    app.state.engine = engine
    app.state.inference = InferencePool(settings.worker_count, settings.max_concurrent_inference)
    try:
        yield
    finally:
        app.state.inference.close()


app = FastAPI(
    title="Audited PDF Parsing Service",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/parse")
async def parse_pdf(
    file: Annotated[UploadFile, File(description="PDF file")],
    output_format: Annotated[Literal["json", "docx", "xlsx", "zip"], Form()] = "json",
    routing_mode: Annotated[
        Literal["seamless", "tier1_only", "tier2_vlm_only"], Form()
    ] = "seamless",
    vlm_model: Annotated[Literal["2b", "500m"], Form()] = "2b",
    include_page_furniture: Annotated[bool, Form()] = False,
) -> Response:
    started = time.monotonic()
    try:
        payload = await read_pdf_upload(file, settings.max_upload_bytes)
        preflight = await asyncio.to_thread(inspect_pdf, payload, settings.max_page_count)
    except PdfValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc

    filename = file.filename or "document.pdf"
    digest = hashlib.sha256(payload).hexdigest()
    pool: InferencePool = app.state.inference
    engine: DoclingEngine = app.state.engine
    try:
        result = await pool.run(
            engine.parse,
            payload,
            preflight,
            filename,
            digest,
            routing_mode,
            vlm_model,
            timeout=settings.request_timeout_seconds,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail={
                "code": "PARSING_TIMEOUT",
                "message": "PDF parsing exceeded the configured request timeout.",
            },
        ) from exc
    except Exception as exc:
        logger.exception("PDF parsing failed for %s", filename)
        raise HTTPException(
            status_code=500,
            detail={"code": "PARSING_FAILED", "message": "PDF parsing failed."},
        ) from exc

    assert isinstance(result, DocumentResult)
    result.latency_seconds = round(time.monotonic() - started, 3)
    try:
        if output_format == "json":
            return JSONResponse(result.model_dump(mode="json"))
        if output_format == "docx":
            content = export_docx(result, include_page_furniture)
            return _file_response(
                content,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                _filename(filename, ".docx"),
            )
        if output_format == "xlsx":
            content = export_xlsx(result, include_page_furniture)
            return _file_response(
                content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                _filename(filename, ".xlsx"),
            )
        return _zip_response(result, include_page_furniture, filename)
    except Exception as exc:
        logger.exception("Export failed for %s as %s", filename, output_format)
        raise HTTPException(
            status_code=500,
            detail={"code": "EXPORT_FAILED", "message": "Requested export failed."},
        ) from exc


def _zip_response(result: DocumentResult, include_page_furniture: bool, filename: str) -> Response:
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr(
            "parsed.json",
            json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2),
        )
        bundle.writestr("document.docx", export_docx(result, include_page_furniture))
        bundle.writestr("tables_and_sections.xlsx", export_xlsx(result, include_page_furniture))
        bundle.writestr(
            "audit_report.json",
            json.dumps(
                {
                    "filename": result.filename,
                    "sha256": result.sha256,
                    "page_count": result.page_count,
                    "latency_seconds": result.latency_seconds,
                    "warnings": result.warnings,
                    "pages": [audit.model_dump(mode="json") for audit in result.audit],
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
    return _file_response(archive.getvalue(), "application/zip", _filename(filename, ".zip"))


def _filename(original: str, suffix: str) -> str:
    base = original.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    safe = "".join(character for character in stem if character.isalnum() or character in "-_.")
    return f"{safe or 'document'}{suffix}"


def _file_response(content: bytes, media_type: str, filename: str) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
