"""Repuestos, stock, lista de materiales y catálogo de tareas en PostgreSQL.

`cargar_materiales` valida `datos/materiales.yaml` de la planta oficial; `RepoCatalogo.cargar` lo escribe (solo lo usa
`python -m sistema.ingesta`). Las lecturas (`repuestos`, `tareas`) son las que usan las tools, con una conexión de
solo lectura.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ConfigDict, Field

# MBP-4 §14.1: "Lo que está en el central tarda de 3 a 5 días en llegar a la planta (más en invierno)".
ALMACENES = [
    {"codigo": "yacimiento", "descripcion": "Almacén de la planta (el único que cuenta para aprobar, MBP-4 §14.1)",
     "demora_dias_min": 0, "demora_dias_max": 0},
    {"codigo": "central", "descripcion": "Almacén central en Comodoro Rivadavia (MBP-4 §14.1; más en invierno)",
     "demora_dias_min": 3, "demora_dias_max": 5},
]


class _Yaml(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepuestoYaml(_Yaml):
    codigo: str = Field(pattern=r"^[A-Z0-9-]+$")
    nombre: str
    unidad: str
    costo_usd: float = Field(ge=0)
    stock: dict[Literal["yacimiento", "central"], float]


class RepuestoTareaYaml(_Yaml):
    codigo: str
    cantidad: float = Field(gt=0)


class TareaYaml(_Yaml):
    codigo: str = Field(pattern=r"^[A-Z]+(-[A-Z]+)+$")
    nombre: str
    equipos: list[str] = Field(default_factory=list)
    detiene: bool
    horas: float = Field(gt=0)
    ejecutor: Literal["propio", "contratista"]
    repuestos: list[RepuestoTareaYaml] = Field(default_factory=list)


class Materiales(_Yaml):
    repuestos: list[RepuestoYaml]
    lista_materiales: dict[str, list[str]]
    tareas_estandar: list[TareaYaml]
    tareas_no_estandar: list[TareaYaml]


def cargar_materiales(ruta: Path) -> Materiales:
    m = Materiales.model_validate(yaml.safe_load(ruta.read_text(encoding="utf-8")))
    codigos = {r.codigo for r in m.repuestos}
    faltan = {c for lista in m.lista_materiales.values() for c in lista} - codigos
    faltan |= {r.codigo for t in m.tareas_estandar + m.tareas_no_estandar for r in t.repuestos} - codigos
    if faltan:
        raise ValueError(f"materiales.yaml nombra repuestos que no existen: {sorted(faltan)}")
    return m


class RepoCatalogo:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def cargar(self, m: Materiales, fuente: str = "materiales.yaml") -> dict[str, int]:
        """Reemplaza el catálogo con el del archivo, en una transacción."""
        async with self.pool.connection() as c, c.transaction():
            for a in ALMACENES:
                await c.execute(
                    """INSERT INTO almacenes (codigo, descripcion, demora_dias_min, demora_dias_max)
                       VALUES (%(codigo)s, %(descripcion)s, %(demora_dias_min)s, %(demora_dias_max)s)
                       ON CONFLICT (codigo) DO UPDATE SET descripcion = EXCLUDED.descripcion,
                           demora_dias_min = EXCLUDED.demora_dias_min, demora_dias_max = EXCLUDED.demora_dias_max""",
                    a)
            await c.execute("DELETE FROM tareas_repuestos")
            await c.execute("DELETE FROM tareas_catalogo")
            await c.execute("DELETE FROM lista_materiales")
            await c.execute("DELETE FROM stock_repuestos")
            await c.execute("DELETE FROM repuestos")
            for r in m.repuestos:
                await c.execute("INSERT INTO repuestos (codigo, nombre, unidad, costo_usd) VALUES (%s, %s, %s, %s)",
                                (r.codigo, r.nombre, r.unidad, r.costo_usd))
                for almacen, cantidad in r.stock.items():
                    await c.execute(
                        "INSERT INTO stock_repuestos (codigo, almacen, cantidad, fuente) VALUES (%s, %s, %s, %s)",
                        (r.codigo, almacen, cantidad, fuente))
            for equipo, codigos in m.lista_materiales.items():
                for codigo in codigos:
                    await c.execute("INSERT INTO lista_materiales (equipo, codigo) VALUES (%s, %s)", (equipo, codigo))
            n_tareas = 0
            for estandar, tareas in ((True, m.tareas_estandar), (False, m.tareas_no_estandar)):
                for t in tareas:
                    for equipo in t.equipos or ["*"]:
                        await c.execute(
                            """INSERT INTO tareas_catalogo (codigo, equipo, nombre, estandar, detiene, horas, ejecutor)
                               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                            (t.codigo, equipo, t.nombre, estandar, t.detiene, t.horas, t.ejecutor))
                        n_tareas += 1
                        for r in t.repuestos:
                            await c.execute(
                                """INSERT INTO tareas_repuestos (codigo, equipo, repuesto, cantidad)
                                   VALUES (%s, %s, %s, %s)""", (t.codigo, equipo, r.codigo, r.cantidad))
        return {"repuestos": len(m.repuestos), "tareas": n_tareas}

    # ------------------------------------------------------------------ lecturas (tools)

    async def repuestos(self, codigos: list[str] | None = None, equipo: str | None = None) -> list[dict]:
        sql = """SELECT r.codigo, r.nombre, r.unidad, r.costo_usd::float8 AS costo_usd,
                        coalesce(jsonb_object_agg(s.almacen, s.cantidad::float8)
                                 FILTER (WHERE s.almacen IS NOT NULL), '{}') AS stock,
                        coalesce((SELECT array_agg(lm.equipo ORDER BY lm.equipo) FROM lista_materiales lm
                                  WHERE lm.codigo = r.codigo), '{}') AS equipos
                 FROM repuestos r LEFT JOIN stock_repuestos s ON s.codigo = r.codigo
                 WHERE (%(codigos)s::text[] IS NULL OR r.codigo = ANY(%(codigos)s::text[]))
                   AND (%(equipo)s::text IS NULL OR EXISTS (SELECT 1 FROM lista_materiales lm
                                                            WHERE lm.codigo = r.codigo AND lm.equipo = %(equipo)s))
                 GROUP BY r.codigo ORDER BY r.codigo"""
        async with self.pool.connection() as c:
            return await (await c.execute(sql, {"codigos": codigos, "equipo": equipo})).fetchall()

    async def almacenes(self) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM almacenes ORDER BY demora_dias_max")).fetchall()

    async def tareas(self, equipo: str | None = None, codigo: str | None = None,
                     estandar: bool | None = None) -> list[dict]:
        sql = """SELECT t.codigo, t.nombre, t.estandar, t.detiene, t.horas::float8 AS horas, t.ejecutor,
                        array_agg(DISTINCT t.equipo ORDER BY t.equipo) AS equipos,
                        coalesce(jsonb_agg(DISTINCT jsonb_build_object(
                            'equipo', tr.equipo, 'codigo', tr.repuesto, 'nombre', r.nombre,
                            'cantidad', tr.cantidad::float8, 'costo_usd_unitario', r.costo_usd::float8))
                            FILTER (WHERE tr.repuesto IS NOT NULL), '[]') AS repuestos
                 FROM tareas_catalogo t
                 LEFT JOIN tareas_repuestos tr ON tr.codigo = t.codigo AND tr.equipo = t.equipo
                 LEFT JOIN repuestos r ON r.codigo = tr.repuesto
                 WHERE (%(equipo)s::text IS NULL OR t.equipo = %(equipo)s OR t.equipo = '*')
                   AND (%(codigo)s::text IS NULL OR t.codigo = %(codigo)s)
                   AND (%(estandar)s::boolean IS NULL OR t.estandar = %(estandar)s)
                 GROUP BY t.codigo, t.nombre, t.estandar, t.detiene, t.horas, t.ejecutor
                 ORDER BY t.estandar DESC, t.codigo"""
        async with self.pool.connection() as c:
            return await (await c.execute(sql, {"equipo": equipo, "codigo": codigo, "estandar": estandar})).fetchall()
