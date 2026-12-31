# syntax=docker/dockerfile:1
FROM python:3.12-slim
LABEL org.opencontainers.image.title="iran-bourse-mcp" org.opencontainers.image.description="TSETMC and Codal MCP server" org.opencontainers.image.source="https://github.com/Morteza561/iran-bourse-mcp" org.opencontainers.image.licenses="MIT"
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils util-linux zstd libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV IRAN_BOURSE_OCR_DIR=/opt/ocr
RUN pip install --no-cache-dir ketab-ocr==1.8.1 rapidocr==3.10.1 onnxruntime==1.32.0 \
    && mkdir /opt/ocr && cd /opt/ocr \
    && pip download --no-cache-dir --no-deps --only-binary=:all: parisaocr==0.8.0 \
    && python -c "import glob,zipfile,urllib.request; open('det.onnx','wb').write(zipfile.ZipFile(glob.glob('*.whl')[0]).read('parisaocr/models/ppocrv6-det-small.onnx')); urllib.request.urlretrieve('https://huggingface.co/iw4p/ketab-ocr/resolve/main/models/v10.onnx','ketab.onnx')" \
    && echo '98208e30cc78d10baa4db833f6152904b70ff36d9690fb96dc310ae23e15d144  ketab.onnx' | sha256sum -c - \
    && echo '090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f  det.onnx' | sha256sum -c - \
    && rm *.whl
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --create-home bourse
RUN install -d -o bourse -g bourse /home/bourse/data
USER bourse
ENTRYPOINT ["iran-bourse-mcp"]
