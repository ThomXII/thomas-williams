"""Bus MQTT con la planta.

- Entrada: se suscribe a los tópicos de la planta apenas conecta (y de nuevo en cada reconexión). Cada mensaje se
  valida contra `planta_contrato` y se entrega como una `Recepcion`, válida o no: los inválidos también se registran.
  Los sensores van a su propia cola acotada (son el grueso del tráfico); el resto, a la cola de entrada.
  La recepción nunca se bloquea con el procesamiento.
- Salida: todo lo que publica el sistema pasa por `publicar`, que valida contra el contrato (ida y vuelta por JSON)
  antes de encolarlo. Un mensaje que no valida no sale: es un bug y se registra como tal.
- Reconexión automática con espera exponencial. Las publicaciones esperan a que haya conexión y no se pierden,
  salvo las descartables (el latido): un latido viejo no sirve, sale el próximo.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

import aiomqtt
from planta_contrato import (
    EstadoEnergia,
    EstadoSistema,
    EventoSistema,
    LecturaSensor,
    MensajeTablet,
    NotaCierre,
    NotaRecorrida,
    OrdenSistema,
    RespuestaOperador,
    Topicos,
)
from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)

# Comodín de los sensores, armado desde el contrato: planta/sensores/{tag}/{variable} -> planta/sensores/#
PREFIJO_SENSORES = Topicos.SENSORES.split("{", 1)[0]          # "planta/sensores/"
TOPICO_SENSORES = PREFIJO_SENSORES + "#"

# Lo que escucha el sistema: tópico exacto -> modelo del contrato.
ENTRADA: dict[str, type[BaseModel]] = {
    Topicos.RECORRIDAS: NotaRecorrida,
    Topicos.RESPUESTAS: RespuestaOperador,
    Topicos.CIERRES: NotaCierre,
    Topicos.ENERGIA: EstadoEnergia,
}

# Suscripciones (tópico, QoS). Los sensores van en QoS 0: llega una muestra nueva cada medio segundo real.
SUSCRIPCIONES: list[tuple[str, int]] = [(t, 1) for t in ENTRADA] + [(TOPICO_SENSORES, 0)]

# Qué modelo del contrato corresponde a cada tópico de salida.
SALIDA: dict[str, type[BaseModel]] = {
    Topicos.EVENTOS: EventoSistema,
    Topicos.ORDENES: OrdenSistema,
    Topicos.ESTADO: EstadoSistema,
    Topicos.TABLET: MensajeTablet,
}


class MensajeInvalido(ValueError):
    """Un mensaje del sistema que no valida contra el contrato."""


def serializar(topico: str, modelo: BaseModel) -> str:
    """Valida el mensaje contra el modelo del contrato del tópico y devuelve el JSON que se publica."""
    esperado = SALIDA.get(topico)
    if esperado is None:
        raise MensajeInvalido(f"El sistema no publica en {topico!r}")
    if not isinstance(modelo, esperado):
        raise MensajeInvalido(f"{topico} espera {esperado.__name__}, no {type(modelo).__name__}")
    texto = modelo.model_dump_json()
    try:
        esperado.model_validate_json(texto)   # ida y vuelta: lo que sale es exactamente lo que la planta valida
    except ValidationError as e:
        raise MensajeInvalido(str(e)) from e
    return texto


# ---------------------------------------------------------------------------------------------------- entrada

@dataclass(frozen=True)
class Recepcion:
    """Un mensaje recibido de la planta, ya interpretado. `modelo` es None si no validó (ver `error`)."""

    topico: str
    payload: bytes
    modelo: BaseModel | None
    error: str | None = None
    recibido_en: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    recibido_mono: float = field(default_factory=time.monotonic)

    @property
    def valido(self) -> bool:
        return self.modelo is not None

    @property
    def es_sensor(self) -> bool:
        return self.topico.startswith(PREFIJO_SENSORES)

    @property
    def tipo(self) -> str:
        """Nombre del modelo esperado para el tópico (aunque el mensaje no haya validado)."""
        if self.es_sensor:
            return LecturaSensor.__name__
        m = ENTRADA.get(self.topico)
        return m.__name__ if m else "desconocido"

    @property
    def mensaje_id(self) -> str | None:
        return getattr(self.modelo, "id", None)

    @property
    def ts_planta(self) -> datetime | None:
        return getattr(self.modelo, "ts", None)

    def payload_json(self) -> dict | list | str:
        """El payload como JSON si se puede (para guardarlo en jsonb); si no, el texto crudo."""
        try:
            return json.loads(self.payload)
        except (ValueError, UnicodeDecodeError):
            return {"_crudo": self.payload.decode("utf-8", errors="replace")}


def _errores(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, x['loc'])) or '<raíz>'}: {x['msg']}" for x in e.errors()[:5])


def interpretar(topico: str, payload: bytes) -> Recepcion:
    """Valida un mensaje entrante contra el modelo del contrato que le corresponde a su tópico."""
    if topico.startswith(PREFIJO_SENSORES):
        try:
            lectura = LecturaSensor.model_validate_json(payload)
        except ValidationError as e:
            return Recepcion(topico, payload, None, _errores(e))
        # El tópico y el payload tienen que decir lo mismo: planta/sensores/{tag}/{variable}.
        esperado = Topicos.SENSORES.format(tag=lectura.tag, variable=lectura.variable)
        if topico != esperado:
            return Recepcion(topico, payload, None, f"El tópico no coincide con el payload (esperado {esperado})")
        return Recepcion(topico, payload, lectura)

    modelo = ENTRADA.get(topico)
    if modelo is None:
        return Recepcion(topico, payload, None, "Tópico sin modelo en el contrato")
    try:
        return Recepcion(topico, payload, modelo.model_validate_json(payload))
    except ValidationError as e:
        return Recepcion(topico, payload, None, _errores(e))


# ---------------------------------------------------------------------------------------------------- salida

class RegistroPublicaciones(Protocol):
    """Persistencia opcional de lo publicado (para reintentar después de un reinicio y para auditoría)."""

    async def registrar(self, clave: str, topico: str, mensaje_id: str | None, payload: str) -> bool: ...
    async def marcar_enviada(self, clave: str) -> None: ...


@dataclass
class _Salida:
    topico: str
    payload: str
    clave: str | None = None
    retener: bool = False


def _poner_descartando_viejo(cola: asyncio.Queue, item) -> bool:
    """Encola; si la cola está llena descarta el elemento más viejo. Devuelve True si descartó algo."""
    try:
        cola.put_nowait(item)
        return False
    except asyncio.QueueFull:
        cola.get_nowait()
        cola.put_nowait(item)
        return True


@dataclass
class BusPlanta:
    host: str
    port: int
    client_id: str
    keepalive_s: int = 30
    reconexion_max_s: float = 10.0
    entrada: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=10_000))
    sensores: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=20_000))
    registro: RegistroPublicaciones | None = None
    ultimo_ts_planta: datetime | None = None

    def __post_init__(self) -> None:
        self._salida: asyncio.Queue[_Salida] = asyncio.Queue()
        self._cliente: aiomqtt.Client | None = None
        self.conectado = asyncio.Event()
        self.reconexiones = 0
        self.descartados = 0

    # ------------------------------------------------------------------ salida

    async def publicar(self, topico: str, modelo: BaseModel, clave: str | None = None,
                       descartable: bool = False) -> bool:
        """Valida y encola. Con `clave`, se persiste y no se publica dos veces lo mismo (idempotencia).

        `descartable`: si no hay conexión no se encola (el latido: uno viejo no sirve).
        Devuelve False si no se encoló (clave ya registrada, o descartable sin conexión)."""
        payload = serializar(topico, modelo)
        if descartable and not self.conectado.is_set():
            log.info("Sin conexión MQTT: se omite %s", topico)
            return False
        if clave and self.registro is not None:
            nuevo = await self.registro.registrar(clave, topico, getattr(modelo, "id", None), payload)
            if not nuevo:
                return False
        await self._salida.put(_Salida(topico, payload, clave))
        return True

    async def reencolar(self, clave: str, topico: str, payload: str) -> None:
        """Vuelve a encolar una publicación persistida que no llegó a salir antes de un reinicio."""
        await self._salida.put(_Salida(topico, payload, clave))

    async def _publicador(self) -> None:
        while True:
            item = await self._salida.get()
            while True:
                await self.conectado.wait()
                cliente = self._cliente
                if cliente is None:
                    await asyncio.sleep(0.5)
                    continue
                try:
                    await cliente.publish(item.topico, item.payload, qos=1, retain=item.retener)
                    log.debug("Publicado en %s", item.topico)
                    break
                except aiomqtt.MqttError as e:
                    log.warning("No se pudo publicar en %s (%s); reintento", item.topico, e)
                    await asyncio.sleep(1)
            if item.clave and self.registro is not None:
                try:
                    await self.registro.marcar_enviada(item.clave)
                except Exception:  # noqa: BLE001 - la publicación ya salió; la marca es auditoría
                    log.exception("No se pudo marcar enviada %s", item.clave)

    # ------------------------------------------------------------------ entrada

    def _recibir(self, topico: str, payload: bytes) -> None:
        rec = interpretar(topico, payload)
        if rec.valido:
            ts = rec.ts_planta
            if ts is not None and (self.ultimo_ts_planta is None or ts > self.ultimo_ts_planta):
                self.ultimo_ts_planta = ts
        else:
            log.warning("Mensaje inválido en %s: %s", topico, rec.error)
        if rec.es_sensor:
            if _poner_descartando_viejo(self.sensores, rec):
                self.descartados += 1
                if self.descartados % 1000 == 1:
                    log.error("Cola de sensores llena: se descartan las lecturas más viejas (%s)", self.descartados)
            return
        try:
            self.entrada.put_nowait(rec)
        except asyncio.QueueFull:
            self.descartados += 1
            log.error("Cola de entrada llena: se descarta %s", topico)

    async def _sesion(self) -> None:
        # Sesión limpia: al arrancar no se reciben mensajes viejos de otra corrida (el broker no persiste).
        async with aiomqtt.Client(self.host, self.port, identifier=self.client_id, clean_session=True,
                                  keepalive=self.keepalive_s) as cliente:
            await cliente.subscribe(SUSCRIPCIONES)
            self._cliente = cliente
            self.conectado.set()
            log.info("MQTT conectado a %s:%s; suscripto a %s", self.host, self.port,
                     ", ".join(t for t, _ in SUSCRIPCIONES))
            async for msg in cliente.messages:
                try:
                    p = msg.payload
                    payload = bytes(p) if isinstance(p, (bytes, bytearray)) else str(p or "").encode()
                    self._recibir(msg.topic.value, payload)
                except Exception:  # noqa: BLE001 - un mensaje raro no corta la sesión
                    log.exception("Error recibiendo en %s", msg.topic.value)

    async def _escuchar(self) -> None:
        espera = 1.0
        while True:
            try:
                await self._sesion()
                motivo = "el broker cerró la sesión"
            except aiomqtt.MqttError as e:
                motivo = str(e)
            except Exception as e:  # noqa: BLE001 - nunca dejar de reconectar
                log.exception("Error inesperado en la sesión MQTT")
                motivo = repr(e)
            fue_conectado = self.conectado.is_set()
            self.conectado.clear()
            self._cliente = None
            if fue_conectado:
                self.reconexiones += 1
                espera = 1.0
            log.warning("MQTT desconectado (%s); reconecto en %.0f s", motivo, espera)
            await asyncio.sleep(espera)
            espera = min(espera * 2, self.reconexion_max_s)

    def tareas(self) -> list[asyncio.Task]:
        return [asyncio.create_task(self._escuchar(), name="mqtt-escuchar"),
                asyncio.create_task(self._publicador(), name="mqtt-publicar")]
