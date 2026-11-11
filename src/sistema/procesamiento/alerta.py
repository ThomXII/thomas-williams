"""Mensajes de la alerta de seguridad: el evento para la planta y el aviso en la tablet del operador."""

from __future__ import annotations

from planta_contrato import EventoSistema, MensajeTablet, NotaRecorrida, Pantalla, TipoEvento

from ..dominio import ids
from ..dominio.seguridad import DeteccionSeguridad

PROCEDIMIENTO = (
    "Aplicá el procedimiento de emergencia: alejate de la zona y no te acerques al equipo, "
    "y avisá ya por radio al supervisor de turno."
)


def armar_alerta(nota: NotaRecorrida, detecciones: list[DeteccionSeguridad],
                 equipo: str | None) -> tuple[EventoSistema, MensajeTablet]:
    if not detecciones:
        raise ValueError("Sin condición insegura no hay alerta")
    codigos = ", ".join(f"{d.codigo} ({d.descripcion})" for d in detecciones)
    donde = f" en {equipo}" if equipo else ""
    evento = EventoSistema(
        id=ids.evento_seguridad(nota.id),
        ts=nota.ts,
        tipo=TipoEvento.alerta_seguridad,
        equipo=equipo,
        origen="parte",
        nota_ids=[nota.id],
        resumen=f"Alerta de seguridad{donde}: {codigos}. Detectada en la nota de voz, sin nube.",
    )
    aviso = MensajeTablet(
        id=ids.tablet_aviso_seguridad(nota.id),
        ts=nota.ts,
        nota_ids=[nota.id],
        texto=f"¡Alerta de seguridad{donde}! {detecciones[0].descripcion.capitalize()}. {PROCEDIMIENTO}",
        pantalla=Pantalla(titulo="ALERTA DE SEGURIDAD", opciones=[]),
        espera_respuesta=False,
    )
    return evento, aviso
