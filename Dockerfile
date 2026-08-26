# task-app: единый Dockerfile с OCR (Tesseract + poppler).
# Режимы:
#   docker build .                          → с OCR (default)
#   docker build --build-arg INSTALL_OCR=0  → без OCR (offline/no-apt)
#
# При INSTALL_OCR=0 OCR-функции (загрузка сканов PDF) будут недоступны.

FROM python:3.10-slim

ARG INSTALL_OCR=1
ARG PIP_INDEX_URL=

RUN if [ "$INSTALL_OCR" = "1" ]; then \
        apt-get update && apt-get install -y --no-install-recommends \
            tesseract-ocr \
            tesseract-ocr-rus \
            poppler-utils \
            libpoppler-cpp-dev \
            gcc \
        && rm -rf /var/lib/apt/lists/*; \
    fi

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --default-timeout=300 -r requirements.txt supervisor

COPY app/ /app/
RUN mkdir -p /data /app/logs

COPY app/supervisord.conf /app/supervisord.conf

CMD ["supervisord", "-c", "/app/supervisord.conf"]
