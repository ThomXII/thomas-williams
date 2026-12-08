"""Ruteo por tipo de mensaje (Entrega 2 · orquestación).

Todo lo que entra por MQTT se registra (`entrada.Despachador`) y se rutea por su tipo a un trabajador propio; lo que
decide el sistema (eventos) se rutea al workflow de órdenes. Ningún manejador espera a otro: una nota de seguridad no
espera a un cierre ni a un análisis.

| Ruta | Mensaje | Quién lo atiende | Qué sale |
| --- | --- | --- | --- |
| seguridad | `NotaRecorrida` con condición insegura (detector S1–S4 sobre la transcripción local) | `ProcesadorNotas` (primero, antes que nada) | aviso en la tablet + `AlertaSeguridad`; S1/S3 sobre un equipo → workflow de órdenes |
| parte | `NotaRecorrida` | `AgenteParte` (diálogo con el operador) → `DetectorPlanta` | borrador, preguntas, parte confirmado, `SinNovedad`/`Escalado` |
| respuesta | `RespuestaOperador` | `AgenteParte` | borrador corregido o parte confirmado |
| sensor | `LecturaSensor` | `IngestaSensores` → `DetectorPlanta` | `Escalado` por anomalía sostenida o colmatación acelerada |
| cierre | `NotaCierre` | `ProcesadorCierres` | parte de cierre, diferencias, orden `Ejecutada` |
| energia | `EstadoEnergia` | registro | (queda en `entradas`; el corte de luz apaga la PC y el arranque retoma todo) |
| escalado | `EventoSistema` Escalado (sensor, parte) o AlertaSeguridad | `FlujoOrdenes` | orden `Aprobada` o `PendienteAprobacion` |
"""

from __future__ import annotations

from planta_contrato import (EstadoEnergia, EventoSistema, LecturaSensor, NotaCierre, NotaRecorrida,
                             RespuestaOperador)

RUTAS: dict[type, str] = {
    NotaRecorrida: "nota",              # seguridad primero, después parte
    RespuestaOperador: "respuesta",
    LecturaSensor: "sensor",
    NotaCierre: "cierre",
    EstadoEnergia: "energia",
}


def ruta_mensaje(m) -> str:
    return RUTAS.get(type(m), "desconocido")


def ruta_evento(e: EventoSistema) -> str | None:
    """Qué eventos del sistema siguen al workflow de órdenes (y por qué ruta)."""
    if e.equipo is None:
        return None
    if e.tipo.value == "AlertaSeguridad":
        return "seguridad"
    if e.tipo.value == "Escalado":
        return e.origen
    return None
