"""Logs estructurados: una línea JSON por evento, con correlation ID y span.

```json
{"ts": "2026-12-08T13:02:11.204Z", "nivel": "INFO", "logger": "sistema.procesamiento.notas",
 "msg": "Alerta de seguridad publicada", "servicio": "agente", "version": "pia3@3.0.0",
 "correlacion_id": "COR-N-0042", "span_id": "a1b2c3d4e5f6", "datos": {"nota_id": "N-0042", "demora_s": 4.1}}
```

`LOG_FORMATO=texto` deja el formato legible de antes (para desarrollar). Lo estructurado va en
`extra={"datos": {...}}`. El texto de la nota del operador no se loguea entero (es dato de campo y puede traer
cualquier cosa): queda en la base.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

from .contexto import correlacion, span_actual

_ESTANDAR = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "taskName"}


class FormatoJson(logging.Formatter):
    def __init__(self, servicio: str = "agente", version: str | None = None):
        super().__init__()
        self.servicio, self.version = servicio, version

    def format(self, record: logging.LogRecord) -> str:
        linea = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "nivel": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "servicio": self.servicio,
        }
        if self.version:
            linea["version"] = self.version
        cid = getattr(record, "correlacion_id", None) or correlacion()
        if cid:
            linea["correlacion_id"] = cid
        sid = span_actual()
        if sid:
            linea["span_id"] = sid
        datos = dict(getattr(record, "datos", None) or {})
        datos.update({k: v for k, v in record.__dict__.items()
                      if k not in _ESTANDAR and k not in ("datos", "correlacion_id")})
        if datos:
            linea["datos"] = datos
        if record.exc_info:
            linea["error"] = self.formatException(record.exc_info)
        return json.dumps(linea, ensure_ascii=False, default=str)


class FormatoTexto(logging.Formatter):
    def __init__(self):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        texto = super().format(record)
        cid = getattr(record, "correlacion_id", None) or correlacion()
        return f"{texto} [{cid}]" if cid else texto


def configurar(nivel: str = "INFO", formato: str = "json", servicio: str = "agente",
               version: str | None = None, stream=None) -> None:
    manejador = logging.StreamHandler(stream or sys.stdout)
    manejador.setFormatter(FormatoJson(servicio, version) if formato == "json" else FormatoTexto())
    raiz = logging.getLogger()
    raiz.handlers[:] = [manejador]
    raiz.setLevel(nivel)
    logging.getLogger("httpx").setLevel(logging.WARNING)   # la sonda del enlace y la API ensucian el log
    logging.getLogger("httpcore").setLevel(logging.WARNING)
