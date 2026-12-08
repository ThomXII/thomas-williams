"""CLI de la Central de mantenimiento (la misma API que usa la web).

    python -m sistema.central.cli listar
    python -m sistema.central.cli ver OT-SIS-0002
    python -m sistema.central.cli aprobar OT-SIS-0002 --quien "Juan Pablo" --motivo "hay reserva desde las 14"
    python -m sistema.central.cli rechazar OT-SIS-0002 --motivo "se hace en la parada programada"
    python -m sistema.central.cli cerrar OT-SIS-0001 --quien supervisor
    python -m sistema.central.cli certificar OT-SIS-0003
    python -m sistema.central.cli observar OT-SIS-0003 --motivo "declara sellos que no estaban en la orden"

`--url` (o `CENTRAL_URL`, por defecto http://localhost:8200). Si la Central tiene token, `CENTRAL_TOKEN` (o `--token`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import quote

import httpx

from .almacen import ACCIONES


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Central de mantenimiento")
    ap.add_argument("--url", default=os.environ.get("CENTRAL_URL", "http://localhost:8200"))
    ap.add_argument("--token", default=os.environ.get("CENTRAL_TOKEN") or None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("listar")
    v = sub.add_parser("ver")
    v.add_argument("orden")
    for accion in ACCIONES:
        p = sub.add_parser(accion)
        p.add_argument("orden")
        p.add_argument("--quien")
        p.add_argument("--motivo")
    a = ap.parse_args(argv)
    cabeceras = {"Authorization": f"Bearer {a.token}"} if a.token else {}
    with httpx.Client(base_url=a.url, timeout=10, trust_env=False, headers=cabeceras) as http:
        if a.cmd == "listar":
            r = http.get("/api/ordenes")
            if r.status_code != 200:
                print(f"error {r.status_code}: {r.json().get('error')}")
                return 1
            datos = r.json()
            print(f"Último contacto con la planta: {datos.get('ultimo_contacto') or 'nunca'}")
            for o in datos["ordenes"]:
                print(f"{o['id']:12} {o['estado']:20} {o['equipo']:7} {','.join(o['tareas']):22} {o['ejecutor']:9} "
                      f"USD {o.get('costo_usd') or 0:>8,.2f}  {o.get('motivo') or ''}")
            return 0
        if a.cmd == "ver":
            r = http.get(f"/api/ordenes/{quote(a.orden, safe='')}")
            print(json.dumps(r.json(), ensure_ascii=False, indent=2))
            return 0 if r.status_code == 200 else 1
        r = http.post(f"/api/ordenes/{quote(a.orden, safe='')}/{a.cmd}", json={"quien": a.quien, "motivo": a.motivo})
        cuerpo = r.json()
        print(cuerpo.get("mensaje") or f"error {r.status_code}: {cuerpo.get('error')}")
        return 0 if r.status_code == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
