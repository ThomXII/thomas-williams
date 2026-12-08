"""`python -m sistema.central`: la Central de mantenimiento en http://0.0.0.0:8200."""

from __future__ import annotations

import logging
import os

import uvicorn

from .almacen import AlmacenCentral
from .app import crear_app


def main() -> None:
    from ..observabilidad import logs
    logs.configurar(os.environ.get("LOG_LEVEL", "INFO"), os.environ.get("LOG_FORMATO", "json"), servicio="central")
    ruta = os.environ.get("CENTRAL_DB", "/datos/central.sqlite3")
    os.makedirs(os.path.dirname(ruta) or ".", exist_ok=True)
    token = os.environ.get("CENTRAL_TOKEN") or None
    if not token:
        logging.getLogger("sistema.central").warning(
            "CENTRAL_TOKEN vacío: la API de la Central no pide autenticación (solo para la red de la clase)")
    app = crear_app(AlmacenCentral(ruta), token)
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("CENTRAL_PUERTO", "8200")),
                log_level=os.environ.get("LOG_LEVEL", "INFO").lower())


if __name__ == "__main__":
    main()
