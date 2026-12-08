# Central de mantenimiento: la interfaz del planificador, el supervisor y el inspector (web, API y CLI).
# Es la oficina, no la PC de planta: no lleva la etiqueta academia.planta=pc y no se apaga con el corte de luz.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[central]"

ENV CENTRAL_DB=/datos/central.sqlite3
EXPOSE 8200
CMD ["python", "-m", "sistema.central"]
