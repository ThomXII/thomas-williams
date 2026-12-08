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

# Usuario sin privilegios (uid fijo, para dar permisos a volúmenes): el proceso no corre como root.
RUN useradd --system --uid 10001 --user-group --create-home --home-dir /home/app app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[central]"

# /datos es el volumen de la Central: creado acá con dueño app, un volumen nuevo hereda ese dueño. Un volumen
# creado por una versión anterior (que corría como root) se pasa una vez: ver docs/produccion.md.
RUN mkdir -p /datos && chown app:app /datos
ENV CENTRAL_DB=/datos/central.sqlite3
EXPOSE 8200
USER app
HEALTHCHECK --interval=15s --timeout=3s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8200/salud', timeout=2)"]
CMD ["python", "-m", "sistema.central"]
