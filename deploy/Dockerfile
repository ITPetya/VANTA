FROM python:3.12-slim

# Local text recognition for lab reports (docs/LABOR.md): Tesseract with the German language pack.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-deu \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY server ./server
RUN pip install --no-cache-dir . && useradd --system --uid 10001 --no-create-home vanta
USER vanta

CMD ["uvicorn", "server.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
