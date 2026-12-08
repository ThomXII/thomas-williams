# Agente de planta: ingesta MQTT, STT local, detector de seguridad, latido.
# Todo lo que necesita internet (dependencias y pesos del modelo) se resuelve en el build:
# en ejecución el contenedor vive en planta-lan, sin salida salvo por el proxy del enlace.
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

# 1. STT y pesos del modelo horneados (capa cacheada: no cambia con el código).
ARG STT_MODELO=small
RUN pip install "faster-whisper==1.1.1" "huggingface-hub>=0.23,<1" "requests>=2.31" \
    && python -c "from faster_whisper import WhisperModel; WhisperModel('${STT_MODELO}', device='cpu', compute_type='int8', download_root='/modelos/whisper')" \
    && chown -R app:app /modelos

# 2. Dependencias del proyecto (incluye planta-contrato desde el repo oficial, fijado por commit).
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[stt]"

# En ejecución no se baja nada.
ENV HF_HUB_OFFLINE=1 \
    STT_MODELO=${STT_MODELO} \
    STT_DIR=/modelos/whisper

USER app
CMD ["python", "-m", "sistema.agente"]
