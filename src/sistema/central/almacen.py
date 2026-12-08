"""Lo que guarda la Central: la última versión de cada orden (la manda la planta) y las decisiones de las personas.

SQLite en un volumen: la Central es una oficina, no la PC de planta, y no comparte la base de la planta. Las decisiones
quedan `enviada` hasta que la planta confirma que las aplicó (o por qué no).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

ACCIONES = {"aprobar": "planificador", "rechazar": "planificador", "cerrar": "supervisor", "certificar": "inspector",
            "observar": "inspector"}
REQUIEREN_MOTIVO = {"rechazar", "observar"}


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


class AlmacenCentral:
    def __init__(self, ruta: str = ":memory:"):
        self._c = sqlite3.connect(ruta, check_same_thread=False, isolation_level=None)
        self._c.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._c.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS ordenes (id TEXT PRIMARY KEY, version INTEGER NOT NULL, datos TEXT NOT NULL,
                                                    actualizada TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS decisiones (id TEXT PRIMARY KEY, orden_id TEXT NOT NULL, accion TEXT NOT NULL,
                    rol TEXT NOT NULL, quien TEXT, motivo TEXT, estado TEXT NOT NULL DEFAULT 'enviada',
                    resultado TEXT, creada TEXT NOT NULL, actualizada TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sync (clave TEXT PRIMARY KEY, valor TEXT);
            """)

    # ------------------------------------------------------------------ lo que manda la planta

    def recibir(self, items: list[dict]) -> int:
        n = 0
        with self._lock:
            for it in items:
                if it.get("tipo") == "orden":
                    o = it["orden"]
                    actual = self._c.execute("SELECT version FROM ordenes WHERE id = ?", (o["id"],)).fetchone()
                    if actual is None or actual["version"] < o["version"]:
                        self._c.execute("INSERT OR REPLACE INTO ordenes (id, version, datos, actualizada) "
                                        "VALUES (?, ?, ?, ?)", (o["id"], o["version"], json.dumps(o), _ahora()))
                        n += 1
                elif it.get("tipo") == "decision":
                    self._c.execute("UPDATE decisiones SET estado = ?, resultado = ?, actualizada = ? WHERE id = ?",
                                    (it["estado"], it.get("resultado"), _ahora(), it["id"]))
                    n += 1
            self._c.execute("INSERT OR REPLACE INTO sync (clave, valor) VALUES ('ultimo_contacto', ?)", (_ahora(),))
        return n

    def contacto(self) -> None:
        with self._lock:
            self._c.execute("INSERT OR REPLACE INTO sync (clave, valor) VALUES ('ultimo_contacto', ?)", (_ahora(),))

    def ultimo_contacto(self) -> datetime | None:
        with self._lock:
            f = self._c.execute("SELECT valor FROM sync WHERE clave = 'ultimo_contacto'").fetchone()
        return datetime.fromisoformat(f["valor"]) if f else None

    # ------------------------------------------------------------------ consultas

    def ordenes(self) -> list[dict]:
        with self._lock:
            filas = self._c.execute("SELECT datos FROM ordenes").fetchall()
        return sorted((json.loads(f["datos"]) for f in filas), key=lambda o: o.get("ts") or "", reverse=True)

    def orden(self, orden_id: str) -> dict | None:
        with self._lock:
            f = self._c.execute("SELECT datos FROM ordenes WHERE id = ?", (orden_id,)).fetchone()
        return json.loads(f["datos"]) if f else None

    def decisiones(self, estado: str | None = None, orden_id: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM decisiones WHERE 1=1", []
        if estado:
            sql, params = sql + " AND estado = ?", [*params, estado]
        if orden_id:
            sql, params = sql + " AND orden_id = ?", [*params, orden_id]
        with self._lock:
            return [dict(f) for f in self._c.execute(sql + " ORDER BY creada", params).fetchall()]

    # ------------------------------------------------------------------ decisiones de personas

    def decidir(self, orden_id: str, accion: str, quien: str | None, motivo: str | None) -> tuple[bool, str, dict | None]:
        """Valida lo que se puede validar acá (rol, motivo, estado conocido) y deja la decisión enviada."""
        if accion not in ACCIONES:
            return False, f"acción desconocida: {accion}", None
        motivo = (motivo or "").strip() or None
        if accion in REQUIEREN_MOTIVO and not motivo:
            return False, f"{accion} requiere un motivo", None
        o = self.orden(orden_id)
        if o is None:
            return False, f"no hay una orden {orden_id}", None
        esperado = {"aprobar": {"PendienteAprobacion"}, "rechazar": {"PendienteAprobacion"}, "cerrar": {"Ejecutada"},
                    "certificar": {"Ejecutada", "Observada"}, "observar": {"Ejecutada"}}[accion]
        if o["estado"] not in esperado:
            return False, f"la orden está {o['estado']}: no se puede {accion}", None
        if accion == "cerrar" and o["ejecutor"] != "propio":
            return False, "el trabajo de una contratista lo certifica u observa el inspector", None
        if accion in ("certificar", "observar") and o["ejecutor"] == "propio":
            return False, "el trabajo propio lo cierra el supervisor", None
        if any(d["estado"] == "enviada" for d in self.decisiones(orden_id=orden_id)):
            return False, "ya hay una decisión enviada para esta orden: esperando a la planta", None
        d = {"id": f"DEC-{uuid.uuid4().hex[:12]}", "orden_id": orden_id, "accion": accion, "rol": ACCIONES[accion],
             "quien": (quien or "").strip() or ACCIONES[accion], "motivo": motivo, "estado": "enviada",
             "resultado": None, "creada": _ahora(), "actualizada": _ahora()}
        with self._lock:
            self._c.execute("INSERT INTO decisiones (id, orden_id, accion, rol, quien, motivo, estado, creada, "
                            "actualizada) VALUES (:id, :orden_id, :accion, :rol, :quien, :motivo, :estado, :creada, "
                            ":actualizada)", d)
        return True, "decisión enviada", d
