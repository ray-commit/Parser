# Audited PDF Parsing Service

FastAPI service that converts digital, scanned, and mixed-mode PDFs to audited
JSON, DOCX, XLSX, or a ZIP containing all exports. Parsing uses Docling's native
document/item model, a RapidOCR + accurate TableFormer first pass, and selective
Granite-Docling VLM escalation for pages that fail completeness checks.

## Run locally

Python 3.11+ is required. Install the package and start the API:

```sh
python -m pip install '.[dev]'
uvicorn pdf_parser.main:app --reload
```

Docling models are initialized during application startup. The first run may
download model weights. Set `PDF_PARSER_VLM_ENDPOINT` and
`PDF_PARSER_VLM_API_KEY` to route the specialist tier to a compatible service;
otherwise Docling uses the configured local model backend.

## Invoke the API

Start the server, then send the PDF as the multipart field named `file`. This
example saves the JSON response (including `pages`, `sections`, and page-level
`audit` telemetry) to `parsed.json` and prints the HTTP status:

```sh
curl -sS -X POST http://127.0.0.1:8000/api/v1/parse \
  -F 'file=@./sample.pdf;type=application/pdf' \
  -F 'output_format=json' \
  -F 'routing_mode=seamless' \
  -F 'vlm_model=2b' \
  -F 'include_page_furniture=false' \
  -o parsed.json \
  -w 'HTTP %{http_code}\n'
```

For a ZIP containing all exports, change `output_format` to `zip` and save to
`parsed.zip`. To download a Word or Excel file, use `docx` or `xlsx` and save
with the matching extension. Set `include_page_furniture=true` to include
running headers/footers in those exports. `routing_mode` can be `seamless`
(default, with selective VLM recovery), `tier1_only`, or `tier2_vlm_only`;
`vlm_model` accepts `2b` or `500m`.

Check liveness with `curl -i http://127.0.0.1:8000/health`. On validation
errors the endpoint returns JSON such as
`{"detail":{"code":"INVALID_PDF_MAGIC","message":"..."}}`. Oversized uploads
and page-limit violations return 413; malformed, encrypted, portfolio, and
embedded-file PDFs return actionable 422 errors.

Upload size, page count, inference concurrency, and timeouts are configurable
with the `PDF_PARSER_` environment prefix.

For a container image, use `docker build -t pdf-parser .`. Set
`--build-arg WARM_DOCLING_MODELS=1` to initialize both converters at build time;
this downloads/initializes the selected model assets and can make the image
substantially larger.

## Audit and recovery behavior

Each page reports raw PDF text length, extracted length, completeness, estimated
visual ink density, warnings, route, and count of recovered raw text characters.
Pages with low character completeness, visible ink but little text, mojibake,
or suspicious tables are sent to the VLM tier in `seamless` mode. If an
escalation fails, the page warning is retained and extractable text-layer spans
are emitted as `UnmappedMarginBlock` content rather than discarded.
Headers and footers remain in each page's `page_furniture` collection and are
omitted from exports unless explicitly included.

OCR and vision-language models are probabilistic; no parser can honestly
guarantee literal 100% recovery of every glyph, handwritten mark, or visual
artifact. This service therefore exposes audit failures and retained raw text
instead of treating a successful HTTP response as proof of perfect extraction.
Pages with a PDF rotation are normalized before Docling parsing; the source
upload is retained for raw-text auditing and SHA-256 reporting.

## Configuration highlights

| Variable | Default | Description |
| --- | ---: | --- |
| `PDF_PARSER_MAX_UPLOAD_BYTES` | 104857600 | Maximum upload size |
| `PDF_PARSER_MAX_PAGE_COUNT` | 500 | Maximum number of pages |
| `PDF_PARSER_REQUEST_TIMEOUT_SECONDS` | 600 | Per-request inference timeout |
| `PDF_PARSER_MAX_CONCURRENT_INFERENCE` | 2 | Concurrent active model jobs |
| `PDF_PARSER_WORKER_COUNT` | 2 | Bounded inference worker pool |
| `PDF_PARSER_VLM_ENDPOINT` | unset | Optional OpenAI-compatible VLM endpoint |
| `PDF_PARSER_VLM_API_KEY` | unset | Optional remote endpoint bearer token |
| `PDF_PARSER_VLM_API_MODEL` | model preset | Optional model name advertised by the API |
| `PDF_PARSER_VLM_ENGINE` | `auto` | `auto`, `transformers`, `vllm`, `mlx`, or `api` |

Run focused tests with `pytest`.
