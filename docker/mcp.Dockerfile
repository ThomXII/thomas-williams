# Servidor MCP de datos de planta (solo lectura) e ingesta del RAG.
# El modelo de embeddings se baja en el build: en ejecución el contenedor vive en planta-lan y no baja nada.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Usuario sin privilegios (uid fijo, para dar permisos a volúmenes): el proceso no corre como root.
RUN useradd --system --uid 10001 --user-group --create-home --home-dir /home/app app

# 1. Embeddings locales (ONNX, CPU) con los pesos horneados (capa cacheada: no cambia con el código).
ARG RAG_MODELO=jinaai/jina-embeddings-v2-base-es
RUN pip install "fastembed>=0.5,<1" \
    && python -c "from fastembed import TextEmbedding; TextEmbedding('${RAG_MODELO}', cache_dir='/modelos/fastembed')" \
    && chown -R app:app /modelos

# 2. Dependencias del proyecto (incluye planta-contrato desde el repo oficial, fijado por commit).
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[rag,mcp]"

ENV HF_HUB_OFFLINE=1 \
    RAG_MODELO=${RAG_MODELO} \
    RAG_CACHE_DIR=/modelos/fastembed

USER app
# Ingesta idempotente (catálogo y corpus desde /planta/datos, montado de solo lectura) y después el servidor.
CMD ["sh", "-c", "python -m sistema.ingesta && exec python -m sistema.mcp_datos --transporte http"]
