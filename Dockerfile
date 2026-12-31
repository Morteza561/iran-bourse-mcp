# syntax=docker/dockerfile:1
FROM python:3.12-slim
LABEL org.opencontainers.image.title="iran-bourse-mcp" org.opencontainers.image.description="TSETMC and Codal MCP server" org.opencontainers.image.source="https://github.com/Morteza561/iran-bourse-mcp" org.opencontainers.image.licenses="MIT"
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils util-linux zstd tesseract-ocr tesseract-ocr-fas \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --create-home bourse
RUN install -d -o bourse -g bourse /home/bourse/data
USER bourse
ENTRYPOINT ["iran-bourse-mcp"]
