FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PDF_PARSER_MAX_CONCURRENT_INFERENCE=1 \
    PDF_PARSER_WORKER_COUNT=1

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 libgomp1 && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

ARG WARM_DOCLING_MODELS=0
RUN if [ "$WARM_DOCLING_MODELS" = "1" ]; then python -m pdf_parser.warm_models; fi

EXPOSE 8000
CMD ["uvicorn", "pdf_parser.main:app", "--host", "0.0.0.0", "--port", "8000"]
