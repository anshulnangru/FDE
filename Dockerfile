# One image for the API, the MCP server and the one-shot init (schema, reference data, sample PDFs).
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable
# No models in the image: OCR, transcription, embeddings and language models are cloud APIs (config/ai.yaml).
COPY scripts ./scripts
COPY config ./config
# Reference files only (see .dockerignore); a local run mounts the full data/ over it.
COPY data ./data
RUN useradd --create-home --uid 1000 app
USER app
RUN mkdir -p /home/app/crm   # CRM stand-in data (named volume; owned by app)
EXPOSE 8000 8765
CMD ["python", "-m", "api.app", "--host", "0.0.0.0", "--port", "8000"]
