# syntax=docker/dockerfile:1
# One Dockerfile, two images (targets):
#   server  everything except the LLM (Tesseract for lab reports, docs/LABOR.md)
#   llm     services that talk to the LLM (Node and the Claude Code CLI, docs/KI.md)
# Layers are ordered from rarely to often changing: system packages, Python dependencies,
# then the code. A code change only rebuilds the last, small layer (seconds instead of
# minutes); dependencies are installed again only when pyproject.toml changes.

FROM python:3.12-slim AS base
WORKDIR /app
COPY pyproject.toml ./
# Dependencies only, from pyproject.toml, without the code. Pip's cache survives builds.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && useradd --system --uid 10001 --no-create-home vanta

FROM base AS server
# Local text recognition for lab reports: Tesseract with the German language pack.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-deu \
    && rm -rf /var/lib/apt/lists/*
# Local embedding model of the semantic search (docs/SUCHE.md). The model itself is downloaded
# on first use into the volume VANTA_EMBED_CACHE_DIR, not into the image.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install "fastembed>=0.4,<1"
# Folder for the model files (a named volume in docker-compose.yml takes over this ownership).
RUN mkdir /models && chown vanta /models
COPY server ./server
RUN pip install --no-cache-dir --no-deps .
USER vanta
CMD ["uvicorn", "server.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS llm
# Pin the CLI version at build time for reproducible images:
#   docker compose build --build-arg CLAUDE_CODE_VERSION=<version> llm
ARG CLAUDE_CODE_VERSION=latest
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force
COPY server ./server
RUN pip install --no-cache-dir --no-deps .
USER vanta
CMD ["python", "-m", "server.processing.llm_cli", "status"]
