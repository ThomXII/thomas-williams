"""Detección local y determinista: reglas puras, sin LLM, sin red.

Límites:

- **Sensores** (`planta/sensores/#`): solo los de `GET /api/planta` (`planta.yaml`: `alarma_alta`, `alarma_baja`,
  `disparo`). No se usan los manuales: la revisión C del TX-350 tiene límites viejos (aceite 85/95 °C) que la D y el
  inventario reemplazaron (80/90 °C).
- **Lecturas locales del parte** que no tienen sensor ni límite en el inventario (temperatura IR, goteo): la revisión
  vigente del manual de la bomba, TX350-D (2023), tabla de valores de operación. Están en `LIMITES_LOCALES`, con su
  fuente; ninguna sale de la revisión C.

Clasificación:

- Un equipo de un parte es **Escalado** si alguna lectura pasa un límite o si el operador informó una observación
  anómala (goteo, aceite bajo, correas, ruido, disparo, rebalse...). "Parada, en reserva" y "parada por
  mantenimiento" son estados normales, no anomalías. Un valor atípico frente al historial no escala por sí solo.
- Un sensor es **Escalado** solo si la anomalía es **sostenida**: fuera de límite en varias muestras seguidas y
  durante un tiempo mínimo de planta. Un pico aislado (una muestra afuera y la siguiente adentro) no escala.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from .parte import Fila
from .variables import VARIABLES, a_base

SinNovedad, Escalado = "SinNovedad", "Escalado"

# Estados que el operador informa y no son anomalías.
OBSERVACIONES_NORMALES = frozenset({"parada, en reserva", "parada por mantenimiento", "parada", "en reserva",
                                    "sin novedad", "sin lecturas reconocidas en la nota"})
# Variables que solo dan contexto: su fila no clasifica el equipo.
NO_CLASIFICAN = frozenset({"condicion_insegura", "novedad"})


@dataclass(frozen=True)
class LimiteLocal:
    alarma_alta: float | None = None
    sobre_aceite: float | None = None      # °C por encima del aceite del cárter (sensor) que ya es anomalía
    fuente: str = "TX350-D rev. D (2023), valores de operación"


# Lecturas de recorrida sin sensor: límites de la revisión vigente del manual (TX350-D). La revisión C (rodamiento
# > 90 °C) está vencida y no se usa. El rodamiento normal está 6 a 8 °C sobre el aceite: más de 15 °C sobre el aceite
# ya es un rodamiento caliente aunque no llegue a la alarma absoluta.
LIMITES_LOCALES: dict[str, LimiteLocal] = {
    "temperatura_rodamiento_ir": LimiteLocal(alarma_alta=85.0, sobre_aceite=15.0),
    "temperatura_motor_ir": LimiteLocal(alarma_alta=80.0),
    "goteo_empaquetadura": LimiteLocal(alarma_alta=30.0),
}

# Variables de sensor que dependen de que la bomba esté en marcha (parada: descarga = succión, vibración ~0).
DEPENDEN_DE_MARCHA = frozenset({"presion_descarga", "vibracion"})
MARCHA_DESCARGA_MIN = 20.0     # kg/cm²: por debajo, la bomba no está bombeando
MARCHA_VIBRACION_MIN = 0.5     # mm/s


def fuera_de_limite(valor: float, limite: dict) -> Literal["alta", "baja"] | None:
    """Mismo criterio que la planta: alarma si llega o pasa el límite (≥ alta, ≤ baja). El disparo es más alto."""
    alta = limite.get("alarma_alta", limite.get("disparo"))
    if alta is not None and valor >= alta:
        return "alta"
    if limite.get("alarma_baja") is not None and valor <= limite["alarma_baja"]:
        return "baja"
    return None


# ---------------------------------------------------------------------------------------------- partes

@dataclass
class Clasificacion:
    equipo: str | None
    tipo: str
    motivos: list[str]
    filas: list[Fila]


def motivos_fila(f: Fila, limites: dict[tuple[str, str], dict], aceite: float | None = None) -> list[str]:
    """Por qué una fila del parte es una anomalía (vacío si no lo es)."""
    if f.variable in NO_CLASIFICAN:
        return []
    motivos = []
    if f.observacion and f.observacion.strip().lower() not in OBSERVACIONES_NORMALES:
        motivos.append(f"el operador informó: {f.observacion}")
    if f.valor is None:
        return motivos
    var = VARIABLES.get(f.variable)
    base = a_base(f.valor, f.unidad)
    lim = limites.get((f.tag, var.sensor)) if var and var.sensor else None
    if lim:
        sentido = fuera_de_limite(base, lim)
        if sentido:
            umbral = lim.get("alarma_alta") if sentido == "alta" else lim.get("alarma_baja")
            motivos.append(f"{var.legible} {_num(base)} {_u(var)} en alarma {sentido} (límite {_num(umbral)}, "
                           "inventario de la planta)")
    local = LIMITES_LOCALES.get(f.variable)
    if local:
        if local.alarma_alta is not None and f.valor > local.alarma_alta:
            motivos.append(f"{var.legible} {_num(f.valor)} sobre {_num(local.alarma_alta)} ({local.fuente})")
        elif local.sobre_aceite is not None and aceite is not None and f.valor - aceite > local.sobre_aceite:
            motivos.append(f"{var.legible} {_num(f.valor)} °C, {_num(f.valor - aceite)} °C sobre el aceite del cárter "
                           f"({_num(aceite)} °C); lo normal es 6 a 8 °C ({local.fuente})")
    return motivos


def clasificar_parte(filas: list[Fila], limites: dict[tuple[str, str], dict],
                     aceite_por_equipo: dict[str, float] | None = None) -> list[Clasificacion]:
    """Una clasificación por equipo del parte, en el orden en que aparecen.

    Sin equipos (nota sin novedad) da una sola clasificación de planta (`equipo=None`), SinNovedad. Si el parte tiene
    una condición insegura, la alerta ya la cubre: no se publica SinNovedad para esa nota."""
    aceite_por_equipo = aceite_por_equipo or {}
    insegura = any(f.variable == "condicion_insegura" for f in filas)
    por_equipo: dict[str, list[Fila]] = {}
    for f in filas:
        if f.variable not in NO_CLASIFICAN and f.tag != "PLANTA":
            por_equipo.setdefault(f.tag, []).append(f)
    salida = []
    for tag, fs in por_equipo.items():
        motivos = [m for f in fs for m in motivos_fila(f, limites, aceite_por_equipo.get(tag))]
        if motivos or not insegura:
            salida.append(Clasificacion(tag, Escalado if motivos else SinNovedad, motivos, fs))
    if not salida and not insegura:
        salida.append(Clasificacion(None, SinNovedad, [], []))
    return salida


def _num(v: float | None) -> str:
    if v is None:
        return "?"
    return f"{v:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _u(var) -> str:
    return "kg/cm²" if var.magnitud == "presion" else (var.unidad or "")


# ---------------------------------------------------------------------------------------------- sensores

@dataclass
class Episodio:
    """Un tramo de lecturas fuera de límite de un sensor."""
    tag: str
    variable: str
    sentido: Literal["alta", "baja"]
    inicio: datetime
    ultimo: datetime
    muestras: int = 1
    extremo: float = 0.0
    escalado: bool = False
    evento_id: str | None = None
    dentro: int = 0                       # muestras normales seguidas desde que se escaló (para cerrarlo)
    dentro_desde: datetime | None = None


@dataclass
class Decision:
    """Lo que pasó con una lectura: nada, un pico descartado, una anomalía sostenida nueva o un episodio cerrado."""
    tipo: Literal["normal", "fuera", "pico", "escalar", "reabrir", "cerrar", "ignorada"]
    episodio: Episodio | None = None


@dataclass
class ReglaSostenida:
    min_muestras: int = 3                       # lecturas fuera de límite seguidas
    min_duracion: timedelta = timedelta(minutes=10)   # tiempo de planta entre la primera y la última
    max_hueco: timedelta = timedelta(minutes=30)  # sin lecturas por más que esto, el tramo se corta
    histeresis: float = 0.02                    # para dar por terminado un episodio escalado: 2 % adentro del límite
    min_normales_cierre: int = 3
    # Una variable que oscila alrededor del límite no publica un evento cada vez que vuelve a pasarlo: si la misma
    # anomalía reaparece dentro de este plazo después de cerrarse, se reabre el mismo episodio (mismo evento).
    rearme: timedelta = timedelta(hours=6)


@dataclass
class DetectorSostenido:
    """Máquina de estados por sensor. Pura: recibe lecturas en orden de `ts` y devuelve qué decidir."""
    limite: dict
    tag: str
    variable: str
    regla: ReglaSostenida = field(default_factory=ReglaSostenida)
    episodio: Episodio | None = None
    picos: int = 0
    ultimo_cierre: Episodio | None = None      # el último episodio escalado que se cerró (para el rearme)

    def _adentro_con_histeresis(self, valor: float, sentido: str) -> bool:
        if sentido == "alta":
            umbral = self.limite.get("alarma_alta", self.limite.get("disparo"))
            return valor < umbral - abs(umbral) * self.regla.histeresis
        umbral = self.limite["alarma_baja"]
        return valor > umbral + abs(umbral) * self.regla.histeresis

    def lectura(self, ts: datetime, valor: float | None) -> Decision:
        ep = self.episodio
        if valor is None:
            # Sin dato (equipo parado, corte de luz): corta lo que no llegó a escalar.
            if ep and not ep.escalado:
                self.episodio = None
            return Decision("ignorada")
        if ep and ts - ep.ultimo > self.regla.max_hueco and not ep.escalado:
            self.episodio = ep = None
        sentido = fuera_de_limite(valor, self.limite)

        if ep is None:
            if sentido is None:
                return Decision("normal")
            self.episodio = Episodio(self.tag, self.variable, sentido, ts, ts, 1, valor)
            return self._quizas_escalar()

        if sentido == ep.sentido:
            ep.ultimo, ep.muestras, ep.dentro, ep.dentro_desde = ts, ep.muestras + 1, 0, None
            ep.extremo = max(ep.extremo, valor) if sentido == "alta" else min(ep.extremo, valor)
            return self._quizas_escalar()

        if not ep.escalado:
            # Volvió adentro (o saltó al otro lado) antes de sostenerse: fue un pico aislado.
            self.picos += 1
            self.episodio = None
            if sentido is not None:
                self.episodio = Episodio(self.tag, self.variable, sentido, ts, ts, 1, valor)
            return Decision("pico", ep)

        # Episodio ya escalado: se cierra cuando vuelve claramente adentro y se mantiene.
        if self._adentro_con_histeresis(valor, ep.sentido):
            ep.dentro += 1
            ep.dentro_desde = ep.dentro_desde or ts
            if ep.dentro >= self.regla.min_normales_cierre:
                self.episodio = None
                self.ultimo_cierre = ep
                return Decision("cerrar", ep)
        return Decision("fuera", ep)

    def _quizas_escalar(self) -> Decision:
        ep = self.episodio
        if not ep.escalado and ep.muestras >= self.regla.min_muestras \
                and ep.ultimo - ep.inicio >= self.regla.min_duracion:
            ep.escalado = True
            previo = self.ultimo_cierre
            if previo and previo.sentido == ep.sentido \
                    and ep.inicio - (previo.dentro_desde or previo.ultimo) <= self.regla.rearme:
                # La misma anomalía que volvió: sigue siendo el evento que ya se publicó.
                ep.evento_id, ep.inicio = previo.evento_id, previo.inicio
                ep.extremo = max(ep.extremo, previo.extremo) if ep.sentido == "alta" else min(ep.extremo,
                                                                                             previo.extremo)
                ep.muestras += previo.muestras
                return Decision("reabrir", ep)
            return Decision("escalar", ep)
        return Decision("fuera", ep)


# ---------------------------------------------------------------------------------------------- tendencia

def tendencia(serie: list[tuple[datetime, float]]) -> dict | None:
    """Resumen de una serie reciente: primero, último, mínimo, máximo y pendiente por hora (mínimos cuadrados)."""
    puntos = [(t, v) for t, v in serie if v is not None]
    if len(puntos) < 2:
        return None
    t0 = puntos[0][0]
    xs = [(t - t0).total_seconds() / 3600 for t, _ in puntos]
    ys = [v for _, v in puntos]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    pendiente = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else 0.0
    return {"desde": puntos[0][0].isoformat(), "hasta": puntos[-1][0].isoformat(), "muestras": len(puntos),
            "primero": ys[0], "ultimo": ys[-1], "minimo": min(ys), "maximo": max(ys),
            "pendiente_por_hora": round(pendiente, 4)}
