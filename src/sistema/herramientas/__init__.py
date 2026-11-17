"""Tools de solo lectura del sistema de planta (Entrega 1): las expone el servidor MCP y las usará el agente.

| Tool | Fuente | Qué devuelve |
| --- | --- | --- |
| `equipos_planta` | API `GET /api/planta` | equipos, nombres informales, sensores y límites |
| `historial_sensor` | API historiador (respaldo: `lecturas_sensor`) | muestras agregadas, resumen y tendencia |
| `historial_ordenes` | API `GET /api/historial-ordenes` | órdenes filtradas, con cita y conteos por tarea/falla |
| `inventario` | PostgreSQL | repuestos, costo, stock por almacén, lista de materiales |
| `catalogo_tareas` | PostgreSQL | tareas estándar y no estándar con repuestos y costo |
| `buscar_documentos` | PostgreSQL + pgvector | fragmentos con cita, revisión y página, filtrados por vigencia |
| `verificar_cita` | PostgreSQL | si una cita existe, contiene el extracto y vale a la fecha |
"""

from __future__ import annotations

from ..rag.modelos import CitaVerificada, ConsultaDocumentos, RespuestaDocumentos, VerificarCita
from .almacen import CatalogoTareas, ConsultaInventario, ConsultaTareas, Inventario, catalogo_tareas, inventario
from .base import Ejecutor, Fuentes, Herramienta, ResultadoHerramienta
from .documentos import buscar_documentos, verificar_cita
from .planta import (ConsultaEquipos, ConsultaOrdenes, ConsultaSensor, EquiposPlanta, HistorialOrdenes,
                     HistorialSensor, equipos_planta, historial_ordenes, historial_sensor)

HERRAMIENTAS: tuple[Herramienta, ...] = (
    Herramienta("equipos_planta", "Equipos de planta",
                "Equipos de PIA-3 (bombas, filtros, tanque, caudalímetro) con nombres informales, fabricante, "
                "modelo, sensores y límites de alarma y disparo. Solo lectura.",
                ConsultaEquipos, EquiposPlanta, equipos_planta, timeout_s=10),
    Herramienta("historial_sensor", "Historial de un sensor",
                "Muestras de un sensor entre dos fechas (hasta 45 días), agregadas si son muchas, con resumen "
                "(mínimo, máximo, promedio, pendiente por hora) y cuántas muestras pasaron cada límite. Solo lectura.",
                ConsultaSensor, HistorialSensor, historial_sensor, timeout_s=20),
    Herramienta("historial_ordenes", "Historial de órdenes",
                "Órdenes de trabajo de PIA-3 (archivo de dos años y simulador) filtradas por equipo, fechas, tarea, "
                "código de falla o palabras del texto de campo, con su cita y conteos. Solo lectura.",
                ConsultaOrdenes, HistorialOrdenes, historial_ordenes, timeout_s=15),
    Herramienta("inventario", "Inventario y stock",
                "Repuestos con costo unitario, stock en el almacén del yacimiento y en el central, demoras de "
                "reposición y equipos en cuya lista de materiales están. Solo lectura.",
                ConsultaInventario, Inventario, inventario, timeout_s=5),
    Herramienta("catalogo_tareas", "Catálogo de tareas",
                "Tareas del plan de mantenimiento (estándar y no estándar) con horas, si detienen el equipo, "
                "ejecutor, repuestos y costo de repuestos por equipo. Solo lectura.",
                ConsultaTareas, CatalogoTareas, catalogo_tareas, timeout_s=5),
    Herramienta("buscar_documentos", "Búsqueda documental",
                "Busca en los manuales (TX-350 Rev. D, FC-48), el manual de buenas prácticas MBP-4, el contrato con "
                "Servipat y el historial de órdenes. Devuelve fragmentos con cita verificable ('TX350-D §3.2'), "
                "revisión y página. Excluye revisiones reemplazadas y secciones que no aplican a PIA-3. Solo lectura.",
                ConsultaDocumentos, RespuestaDocumentos, buscar_documentos, timeout_s=30, intentos=2),
    Herramienta("verificar_cita", "Verificar cita",
                "Comprueba que una cita exista, que el extracto esté literalmente en esa sección, que valga a la "
                "fecha y que aplique al equipo. Solo lectura.",
                VerificarCita, CitaVerificada, verificar_cita, timeout_s=10),
)


def registro() -> dict[str, Herramienta]:
    return {h.nombre: h for h in HERRAMIENTAS}


__all__ = ["HERRAMIENTAS", "Ejecutor", "Fuentes", "Herramienta", "ResultadoHerramienta", "registro"]
