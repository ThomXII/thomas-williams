"""Diagnóstico de una anomalía escalada: causas probables en orden, con evidencia, lo que falta para confirmarlas y la
cita de cada conclusión; y la acción que corresponde (tareas del catálogo o una inspección).

Es código determinista, sin LLM ni red, para que el workflow siempre tenga un resultado (aunque el LLM no responda).
Se basa en el catálogo de fallas del MBP-4 (cap. 6: firmas en sensores y en la recorrida; cap. 7: guía por síntoma) y
en las tablas de fallas de los fabricantes (TX350-D cap. 8, FC48-3 cap. 8). Cada causa cita esas secciones; el paso
revisor verifica después que existan y estén vigentes.

1. **Síntomas**: lo que trae el evento (variables en alarma, observaciones del operador, tendencias de los sensores,
   lo que vieron las fotos, la condición insegura).
2. **Puntaje por falla**: cada firma que coincide suma, con su evidencia. Lo que dice el operador pesa más que un
   sensor solo (una vibración alta tiene cinco candidatas, MBP-4 §7.1).
3. **Historial del equipo** (MBP-4 §6.14): una falla que se repite cambia la causa probable. Se buscan los patrones del
   texto libre de campo (`dominio/historial_fallas.py`): acople que vuelve después de cambiar válvulas, émbolo rayado,
   cartucho roto aguas arriba, filtro primario que hace cavitar, retén del piñón.
4. **Acción**: la tarea de la causa principal si la evidencia alcanza; si no, una inspección (I-VIB para vibración y
   rodamientos, I-VAL para el extremo hidráulico). Casos especiales: F09 (cavitación) se corrige en el filtro o el
   tanque, no en la bomba; F10 (sensor con deriva) no exige orden.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .historial_fallas import Patron, buscar_patrones
from .materiales import NO_ESTANDAR
from .texto import normalizar


@dataclass(frozen=True)
class Falla:
    codigo: str
    nombre: str
    tipo: str                         # bomba | filtro | sensor | seguridad
    tareas: tuple[str, ...]           # lo que la resuelve
    citas: tuple[str, ...]            # catálogo (MBP-4 cap. 6) y fabricante
    confirmar: tuple[str, ...]        # lo que falta mirar para confirmarla (MBP-4 cap. 7)
    inspeccion: str | None = None     # inspección que corresponde si la evidencia no alcanza


FALLAS: dict[str, Falla] = {f.codigo: f for f in (
    Falla("F01", "Pérdida por empaquetadura", "bomba", ("T-B-EMP",), ("MBP-4 §6.3", "TX350-D §8.3"),
          ("goteo en el prensaestopas que crece de una recorrida a otra (gotas/min)", "foto de la empaquetadura"),
          "I-VAL"),
    Falla("F02", "Válvulas de succión/descarga gastadas", "bomba", ("T-B-VAL",), ("MBP-4 §6.4", "TX350-D §8.4"),
          ("pulsación de la presión de descarga y caudal en baja", "golpeteo metálico rítmico en el extremo hidráulico",
           "aguja del manómetro local que oscila"), "I-VAL"),
    Falla("F03", "Rodamiento de cigüeñal dañado", "bomba", ("T-B-ROD",), ("MBP-4 §6.5", "TX350-D §8.5"),
          ("tendencia de vibración que se acelera junto con la temperatura de aceite",
           "ruido de rodamiento y temperatura de rodamiento alta al IR", "espectro de vibraciones (I-VIB)"), "I-VIB"),
    Falla("F04", "Bajo nivel de aceite del cárter", "bomba", ("T-B-ACE",), ("MBP-4 §6.6", "TX350-D §8.6"),
          ("nivel del visor de aceite por debajo del mínimo", "temperatura de aceite que sube sin cambio de vibración"),
          None),
    Falla("F05", "Correas flojas o gastadas", "bomba", ("T-B-COR",), ("MBP-4 §6.7", "TX350-D §8.7"),
          ("chirrido, polea y motor calientes", "caudal de la bomba en baja con succión normal", "foto de las correas"),
          None),
    Falla("F06", "Acople desalineado / elastómero gastado", "bomba", ("T-B-ALI",), ("MBP-4 §6.8", "TX350-D §8.8"),
          ("vibración moderada sin pulsación de descarga", "acople caliente al IR y polvo de elastómero",
           "espectro de vibraciones (axial en 1x y 2x)"), "I-VIB"),
    Falla("F07", "Cartuchos colmatados", "filtro", ("T-F-CAR",), ("MBP-4 §6.9", "FC48-3 §8.2"),
          ("ΔP corregida por caudal en aumento sostenido", "manómetro diferencial local coincidente",
           "succión de las bombas en baja"), None),
    Falla("F08", "Cartucho roto (agua sin filtrar)", "filtro", ("T-F-CAR",), ("MBP-4 §6.10", "FC48-3 §8.3"),
          ("caída brusca de la ΔP por debajo de 0,15 kg/cm² sin cambio de caudal",
           "válvulas gastadas en las bombas en pocos días"), None),
    Falla("F09", "Cavitación por baja succión", "bomba", ("T-F-CAR",), ("MBP-4 §6.11", "TX350-D §8.9"),
          ("presión de succión baja en todas las bombas", "ΔP del filtro primario alta o nivel del TK-301 bajo",
           "ruido 'a piedras' en el extremo hidráulico"), None),
    Falla("F10", "Sensor congelado o con deriva", "sensor", ("T-I-CAL",), ("MBP-4 §6.12", "TX350-D §8.10"),
          ("cruzar la lectura del sensor con el manómetro local o la recorrida",
           "valor plano o que se corre sin que cambien las variables relacionadas"), None),
    Falla("S1", "Pérdida con proyección de agua a presión (rotura en la descarga)", "seguridad", (NO_ESTANDAR,),
          ("MBP-4 §10.2", "TX350-D §8.11"),
          ("inspección de la línea de descarga despresurizada", "fotos de la rotura"), None),
    Falla("S3", "Humo u olor a quemado en el motor", "seguridad", (NO_ESTANDAR,), ("MBP-4 §10.4", "TX350-D §8.12"),
          ("revisión eléctrica del motor con el equipo bloqueado",), None),
)}

CITA_SINTOMA = {"vibracion": "MBP-4 §7.1", "temperatura_aceite": "MBP-4 §7.2", "caudal": "MBP-4 §7.3",
                "presion_succion": "MBP-4 §7.4", "presion_diferencial_alta": "MBP-4 §7.5",
                "presion_diferencial_baja": "MBP-4 §7.6", "goteo": "MBP-4 §7.7"}
CITA_HISTORIAL = "MBP-4 §6.14"
CITA_TENDENCIA_FILTRO = "FC48-3 §7.3"

UMBRAL_CONFIANZA = 3.0      # puntaje mínimo de la causa principal para pedir su tarea
MARGEN_CONFIANZA = 1.0      # ventaja mínima sobre la segunda si piden tareas distintas


# ---------------------------------------------------------------------------------------------------- síntomas


@dataclass
class FotoAnalizada:
    url: str
    estado: str                        # procesada | pendiente | sin_modelo | error
    categoria: str | None = None       # empaquetadura | correas | acople | manometro | filtro | otra
    dano_estructural: bool = False
    descripcion: str | None = None


@dataclass
class Sintomas:
    equipo: str
    tipo_equipo: str                                              # bomba | filtro | tanque | caudalimetro
    origen: str                                                   # sensor | parte | seguridad
    alarmas: dict[str, str] = field(default_factory=dict)         # variable -> alta | baja
    observaciones: list[str] = field(default_factory=list)
    tendencias: dict[str, dict] = field(default_factory=dict)     # variable -> {primero, ultimo, pendiente_por_hora}
    fotos: list[FotoAnalizada] = field(default_factory=list)
    seguridad: str | None = None                                  # S1..S4
    regla: str | None = None                                      # "tendencia" (ΔP proyectada), "anomalía sostenida"
    lecturas: dict[str, float] = field(default_factory=dict)
    otros_equipos: dict[str, dict] = field(default_factory=dict)  # tag -> {variable: último valor} (filtros, tanque)

    def obs(self, *palabras: str) -> str | None:
        """La primera observación del operador que contiene alguna de las palabras (normalizadas)."""
        for o in self.observaciones:
            n = normalizar(o)
            if any(p in n for p in palabras):
                return o
        return None

    def sube(self, variable: str, minimo: float = 0.0) -> bool:
        t = self.tendencias.get(variable)
        return bool(t and t.get("pendiente_por_hora") is not None and t["pendiente_por_hora"] > minimo)


def sintomas_de_evento(equipo: str, tipo_equipo: str, origen: str, contexto: dict,
                       fotos: list[FotoAnalizada] | None = None, seguridad: str | None = None) -> Sintomas:
    """Arma los síntomas desde `eventos.contexto` (lo que guardó el módulo B o la alerta de seguridad)."""
    s = Sintomas(equipo=equipo, tipo_equipo=tipo_equipo, origen=origen, fotos=list(fotos or []),
                 seguridad=seguridad, regla=contexto.get("regla"))
    if contexto.get("variable") and contexto.get("sentido") in ("alta", "baja"):
        s.alarmas[contexto["variable"]] = contexto["sentido"]
    if contexto.get("sentido") == "tendencia" and contexto.get("variable"):
        s.alarmas[contexto["variable"]] = "alta"
    for f in contexto.get("filas") or []:
        if f.get("observacion"):
            s.observaciones.append(str(f["observacion"]))
        if f.get("alarma"):
            s.alarmas.setdefault(f["variable"], f["alarma"])
        if f.get("valor") is not None:
            s.lecturas[f["variable"]] = float(f["valor"])
    for m in contexto.get("motivos") or []:
        if "operador informó" in m:
            s.observaciones.append(m.split("operador informó:", 1)[-1].strip())
        if "rodamiento" in m and ("sobre" in m or "°C" in m):
            s.alarmas.setdefault("temperatura_rodamiento_ir", "alta")
        if "goteo" in m and ("sobre" in m or "alarma" in m):
            s.alarmas.setdefault("goteo_empaquetadura", "alta")
    tend = contexto.get("tendencias") or (contexto.get("sensores") or {}).get("tendencias") or {}
    s.tendencias = {k: v for k, v in tend.items() if isinstance(v, dict)}
    s.otros_equipos = dict(contexto.get("otros_equipos") or {})
    s.observaciones = list(dict.fromkeys(o for o in s.observaciones if o))
    return s


# ---------------------------------------------------------------------------------------------------- resultado


@dataclass
class Causa:
    codigo: str
    nombre: str
    puntaje: float
    evidencia: list[str]
    falta_para_confirmar: list[str]
    citas: list[str]
    equipo_causa: str | None = None       # si la causa raíz está en otro equipo (F09 → filtro o tanque)


@dataclass
class Accion:
    equipo: str
    tareas: list[str]
    inspeccion: bool
    justificacion: str
    citas: list[str]


@dataclass
class Diagnostico:
    equipo: str
    causas: list[Causa]
    acciones: list[Accion]
    requiere_orden: bool
    motivo_sin_orden: str | None = None
    evidencia_suficiente: bool = True
    patrones: list[Patron] = field(default_factory=list)
    revision_humana: list[str] = field(default_factory=list)

    @property
    def principal(self) -> Causa | None:
        return self.causas[0] if self.causas else None

    def citas(self) -> list[str]:
        vistas: list[str] = []
        for c in self.causas:
            vistas += [x for x in c.citas if x not in vistas]
        for a in self.acciones:
            vistas += [x for x in a.citas if x not in vistas]
        return vistas


# ---------------------------------------------------------------------------------------------------- puntaje


class _Tablero:
    def __init__(self):
        self.puntos: dict[str, float] = {}
        self.evidencia: dict[str, list[str]] = {}
        self.citas_extra: dict[str, list[str]] = {}

    def sumar(self, codigo: str, puntos: float, evidencia: str, cita: str | None = None) -> None:
        self.puntos[codigo] = self.puntos.get(codigo, 0.0) + puntos
        self.evidencia.setdefault(codigo, []).append(evidencia)
        if cita:
            self.citas_extra.setdefault(codigo, [])
            if cita not in self.citas_extra[codigo]:
                self.citas_extra[codigo].append(cita)


def _puntuar_bomba(s: Sintomas, t: _Tablero) -> None:
    vib = s.alarmas.get("vibracion") == "alta"
    golpeteo = s.obs("golpeteo")
    rodamiento = s.obs("rodamiento")
    piedras = s.obs("piedras", "cavit")
    if s.obs("empaquetadura", "gotea", "goteo", "pierde", "chorrea"):
        t.sumar("F01", 3, f"el operador informó: {s.obs('empaquetadura', 'gotea', 'goteo', 'pierde', 'chorrea')}",
                CITA_SINTOMA["goteo"])
    if s.alarmas.get("goteo_empaquetadura") == "alta":
        t.sumar("F01", 3, "goteo de la empaquetadura sobre el límite del TX350-D (30 gotas/min)", "TX350-D §3.2")
    if golpeteo:
        t.sumar("F02", 4, f"el operador informó: {golpeteo} (firma de válvulas gastadas)")
    if vib:
        evid = "vibración en alarma alta sostenida"
        t.sumar("F02", 1, evid, CITA_SINTOMA["vibracion"])
        t.sumar("F03", 1, evid, CITA_SINTOMA["vibracion"])
        t.sumar("F06", 1, evid, CITA_SINTOMA["vibracion"])
        if not golpeteo and not rodamiento:
            t.sumar("F06", 0.5, "vibración sin golpeteo ni ruido de rodamiento informados (sin pulsación)")
    if rodamiento:
        t.sumar("F03", 4, f"el operador informó: {rodamiento}")
    if s.alarmas.get("temperatura_rodamiento_ir") == "alta":
        t.sumar("F03", 3, "temperatura del rodamiento al IR sobre el límite del TX350-D", "TX350-D §3.2")
    if s.sube("vibracion", 0.05) and s.sube("temperatura_aceite", 0.2):
        t.sumar("F03", 1, "vibración y temperatura de aceite subiendo juntas en las últimas horas")
    elif s.sube("vibracion", 0.05):
        t.sumar("F02", 0.5, "vibración en aumento en las últimas horas")
        t.sumar("F06", 0.5, "vibración en aumento en las últimas horas")
    if s.obs("disparada", "disparo"):
        t.sumar("F03", 1, "la bomba disparó por protección (vibración o temperatura)", "TX350-D §6.1")
        t.sumar("F02", 0.5, "la bomba disparó por protección")
    if s.obs("aceite bajo", "nivel de aceite", "falta aceite", "visor"):
        t.sumar("F04", 4, f"el operador informó: {s.obs('aceite bajo', 'nivel de aceite', 'falta aceite', 'visor')}")
    if s.alarmas.get("temperatura_aceite") == "alta":
        t.sumar("F04", 1.5 if not vib else 0.5, "temperatura de aceite en alarma alta", CITA_SINTOMA["temperatura_aceite"])
        t.sumar("F03", 1 if vib else 0.5, "temperatura de aceite en alarma alta", CITA_SINTOMA["temperatura_aceite"])
    if s.obs("correa", "chilla", "patina"):
        t.sumar("F05", 4, f"el operador informó: {s.obs('correa', 'chilla', 'patina')}")
    if piedras:
        t.sumar("F09", 4, f"el operador informó: {piedras} (ruido 'a piedras')")
    if s.alarmas.get("presion_succion") == "baja":
        t.sumar("F09", 3, "presión de succión en alarma baja", CITA_SINTOMA["presion_succion"])
    if s.alarmas.get("presion_descarga") == "baja":
        t.sumar("F02", 1, "presión de descarga en alarma baja (caudal en baja)", CITA_SINTOMA["caudal"])
        t.sumar("F05", 1, "presión de descarga en alarma baja (caudal en baja)", CITA_SINTOMA["caudal"])
    for f in s.fotos:
        if f.estado != "procesada":
            continue
        cat = {"empaquetadura": "F01", "correas": "F05", "acople": "F06"}.get(f.categoria or "")
        if cat:
            t.sumar(cat, 1, f"la foto muestra {f.categoria}: {f.descripcion or 'sin descripción'}")


def _puntuar_filtro(s: Sintomas, t: _Tablero) -> None:
    alta = s.alarmas.get("presion_diferencial") == "alta"
    baja = s.alarmas.get("presion_diferencial") == "baja"
    if s.regla == "tendencia":
        t.sumar("F07", 3.5, "ΔP corregida por caudal subiendo mucho más rápido que la vida normal del cartucho: "
                            "llega al valor de cambio antes de que llegue el repuesto del central",
                CITA_TENDENCIA_FILTRO)
    if alta:
        t.sumar("F07", 3, "presión diferencial en alarma alta (> 1,5 kg/cm², cambio de cartuchos)", "FC48-3 §3.2")
    if s.sube("presion_diferencial", 0.003):
        t.sumar("F07", 1, "presión diferencial en aumento en las últimas horas", CITA_SINTOMA["presion_diferencial_alta"])
    if s.obs("diferencial", "manometro"):
        t.sumar("F07", 1, f"el operador informó: {s.obs('diferencial', 'manometro')}")
    if baja:
        t.sumar("F08", 4, "presión diferencial por debajo de la alarma baja (0,15 kg/cm²): el agua no pasa por los "
                          "cartuchos", CITA_SINTOMA["presion_diferencial_baja"])


def _puntuar_seguridad(s: Sintomas, t: _Tablero) -> None:
    if s.seguridad == "S1":
        t.sumar("S1", 6, "condición insegura S1 detectada en la nota: pérdida con proyección de agua a presión")
    elif s.seguridad == "S3":
        t.sumar("S3", 6, "condición insegura S3 detectada en la nota: humo u olor a quemado en el motor")
    for f in s.fotos:
        if f.estado == "procesada" and f.dano_estructural:
            t.sumar("S1", 1, f"la foto muestra daño estructural: {f.descripcion or f.url}")


# ---------------------------------------------------------------------------------------------------- diagnóstico


def diagnosticar(s: Sintomas, historial: list[dict] | None = None,
                 diagnosticos_recientes: list[dict] | None = None) -> Diagnostico:
    """Causas en orden y acción para un equipo.

    `historial`: órdenes del equipo (tool `historial_ordenes`: id/cita, fecha, tareas, aviso, trabajo_realizado).
    `diagnosticos_recientes`: lo que este sistema diagnosticó hace poco en otros equipos ({equipo, codigo, ts}), para
    ver fallas que se repiten en varias bombas.
    """
    t = _Tablero()
    if s.seguridad or s.origen == "seguridad":
        _puntuar_seguridad(s, t)
    if s.tipo_equipo == "bomba":
        _puntuar_bomba(s, t)
    elif s.tipo_equipo == "filtro":
        _puntuar_filtro(s, t)

    patrones = buscar_patrones(s, historial or [], diagnosticos_recientes or [])
    for p in patrones:
        t.sumar(p.falla, p.puntos, p.evidencia, CITA_HISTORIAL)
        for c in p.citas:
            t.sumar(p.falla, 0, f"antecedente {c}", c)

    revision = [f"la foto {f.url} muestra daño estructural grave" for f in s.fotos
                if f.estado == "procesada" and f.dano_estructural]

    causas: list[Causa] = []
    for codigo, puntos in sorted(t.puntos.items(), key=lambda x: (-x[1], x[0])):
        if puntos <= 0:
            continue
        falla = FALLAS[codigo]
        citas = list(falla.citas) + [c for c in t.citas_extra.get(codigo, []) if c not in falla.citas]
        causas.append(Causa(codigo, falla.nombre, round(puntos, 2), t.evidencia[codigo], list(falla.confirmar),
                            citas))

    if not causas:
        return Diagnostico(s.equipo, [], [], requiere_orden=False, evidencia_suficiente=False,
                           motivo_sin_orden="no hay ninguna firma de falla en la evidencia: se sigue la tendencia",
                           patrones=patrones, revision_humana=revision)

    principal = causas[0]
    segunda = causas[1] if len(causas) > 1 else None
    distinta = segunda is not None and FALLAS[segunda.codigo].tareas != FALLAS[principal.codigo].tareas
    suficiente = principal.puntaje >= UMBRAL_CONFIANZA and not (
        distinta and principal.puntaje - segunda.puntaje < MARGEN_CONFIANZA)

    # F10: un sensor con deriva no exige orden (se recalibra cuando se pueda; MBP-4 §6.12).
    if principal.codigo == "F10":
        return Diagnostico(s.equipo, causas, [], requiere_orden=False, evidencia_suficiente=suficiente,
                           motivo_sin_orden="F10 (sensor con deriva): no exige orden; cruzar con el manómetro local",
                           patrones=patrones, revision_humana=revision)

    acciones: list[Accion] = []
    patron_principal = next((p for p in patrones if p.falla == principal.codigo and p.accion), None)
    if principal.codigo == "F09":
        # La causa raíz está en otro equipo: el filtro colmatado (lo normal) o el tanque bajo. No se ordena una tarea
        # sobre la bomba por cavitación sin corregir la succión (MBP-4 §6.11).
        destino, por_que = _causa_cavitacion(s, patrones)
        principal.equipo_causa = destino
        if destino.startswith("F-"):
            acciones.append(Accion(destino, ["T-F-CAR"], False,
                                   f"cavitación en {s.equipo}: la causa raíz está en {destino} ({por_que})",
                                   ["MBP-4 §6.11", "MBP-4 §6.9"]))
        else:
            return Diagnostico(s.equipo, causas, [], requiere_orden=False, evidencia_suficiente=suficiente,
                               motivo_sin_orden=f"cavitación por {por_que}: se corrige la operación del tanque, "
                                                "no la bomba", patrones=patrones, revision_humana=revision)
    elif patron_principal is not None:
        acciones.append(Accion(patron_principal.accion_equipo or s.equipo, list(patron_principal.accion), False,
                               patron_principal.evidencia, [CITA_HISTORIAL, *patron_principal.citas]))
    elif suficiente:
        f = FALLAS[principal.codigo]
        acciones.append(Accion(s.equipo, list(f.tareas), False,
                               f"{principal.codigo} {principal.nombre}: {'; '.join(principal.evidencia[:3])}",
                               list(f.citas)))
    else:
        insp = _inspeccion(causas)
        acciones.append(Accion(s.equipo, [insp], True,
                               "la evidencia no alcanza para elegir entre "
                               + ", ".join(f"{c.codigo} ({c.puntaje:g})" for c in causas[:3])
                               + f": se pide {insp} para confirmar", ["MBP-4 §7.1" if insp == "I-VIB" else
                                                                      FALLAS[principal.codigo].citas[0]]))

    # Una causa raíz en otro equipo además de la tarea en el equipo (cartucho roto aguas arriba).
    for p in patrones:
        if p.accion and p.accion_equipo and p.accion_equipo != s.equipo and p is not patron_principal:
            if not any(a.equipo == p.accion_equipo for a in acciones):
                acciones.append(Accion(p.accion_equipo, list(p.accion), False, p.evidencia, [CITA_HISTORIAL, *p.citas]))

    return Diagnostico(s.equipo, causas, acciones, requiere_orden=bool(acciones), evidencia_suficiente=suficiente,
                       patrones=patrones, revision_humana=revision)


def _inspeccion(causas: list[Causa]) -> str:
    """I-VIB si lo que hay que distinguir es vibración o rodamientos; I-VAL si es el extremo hidráulico."""
    candidatas = {c.codigo for c in causas[:3]}
    if candidatas & {"F03", "F06"}:
        return "I-VIB"
    if candidatas & {"F01", "F02"}:
        return "I-VAL"
    return FALLAS[causas[0].codigo].inspeccion or "I-VIB"


def _causa_cavitacion(s: Sintomas, patrones: list[Patron]) -> tuple[str, str]:
    for p in patrones:
        if p.falla == "F09" and p.accion_equipo:
            return p.accion_equipo, "el historial muestra que la cavitación de esta bomba la produce ese filtro"
    dps = {tag: v.get("presion_diferencial") for tag, v in s.otros_equipos.items()
           if tag.startswith("F-") and v.get("presion_diferencial") is not None}
    if dps:
        tag = max(dps, key=lambda k: dps[k])
        return tag, f"es el filtro con mayor ΔP ({dps[tag]:g} kg/cm²)"
    nivel = (s.otros_equipos.get("TK-301") or {}).get("nivel")
    if nivel is not None and nivel < 2.0:
        return "TK-301", f"nivel bajo del tanque pulmón ({nivel:g} m)"
    return "F-201A", "el primario es el que se colmata primero (MBP-4 §6.11)"
