"""`python -m sistema.central`: la Central de mantenimiento en http://0.0.0.0:8200."""

from __future__ import annotations

import logging
import os

import uvicorn

from .almacen import AlmacenCentral
from .app import crear_app


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ruta = os.environ.get("CENTRAL_DB", "/datos/central.sqlite3")
    os.makedirs(os.path.dirname(ruta) or ".", exist_ok=True)
    app = crear_app(AlmacenCentral(ruta), os.environ.get("CENTRAL_TOKEN") or None)
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("CENTRAL_PUERTO", "8200")),
                log_level=os.environ.get("LOG_LEVEL", "INFO").lower())


if __name__ == "__main__":
    main()
