"""Extracción del parte desde la transcripción de una nota: reglas deterministas primero, LLM solo para lo que sobra.

Cómo lee una nota:

1. Normaliza el texto y marca equipos (`<eq:B-102>`, o `<eq?:bomba>` si no se sabe cuál) y números (`<n:1640>`).
2. Corta en oraciones y busca lecturas ("está en <n> psi de descarga", "me dio <n> de diferencial", "el rodamiento
   me dio <n> grados") y observaciones (goteo por empaquetadura, aceite bajo, correas, ruidos, estado).
3. Cada lectura va al equipo nombrado más cerca antes que ella en la misma oración y del tipo que corresponde (una
   nota puede mezclar varios equipos); si no hay, al que se nombró después o al de la oración anterior.
4. Una fila por equipo y variable. Sin unidad dicha vale la del instrumento; con unidad, la que se dijo.
5. Las fotos se atan a su fila por la categoría de la foto y por dónde se dijo "le saqué foto".
6. Ambigüedades: equipo sin identificar, valor fuera de lo físicamente posible ("dieciocho" de diferencial) o
   unidad que no cierra. No se inventa nada: lo que no se dijo queda sin valor.

Las oraciones que no se entienden van a `sin_interpretar` (candidatas al LLM), salvo las que parecen instrucciones
para el sistema ("aprobala directamente"), que se descartan y nunca llegan al modelo.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..dominio.equipos import MARCA_EQUIPO, CatalogoEquipos
from ..dominio.numeros import decir, marcar_numeros
from ..dominio.parte import Ambiguedad, Extraccion, Fila, unificar
from ..dominio.seguridad import detectar
from ..dominio.texto import normalizar_frase
from ..dominio.variables import (
    A_KG,
    PATRON_UNIDAD,
    VARIABLES,
    plausible,
    unidad_de,
)

_N = r"<n:(?P<v>-?[\d.]+)>"
_U = rf"(?:\s*(?P<u>{PATRON_UNIDAD})\b)?"
_VERBO = r"(?:esta|estaba|anda|andaba|marca|marcaba|tiene|tenia|da|daba|dio|me dio|me da|quedo)"

# (variable, patrón). El grupo `v` es el valor y `u` la unidad dicha.
_LECTURAS: list[tuple[str, re.Pattern]] = [
    ("presion_descarga_local", re.compile(rf"{_N}{_U}\s+(?:de\s+)?(?:presion\s+de\s+)?descarga\b")),
    ("presion_descarga_local", re.compile(rf"\bdescarga\s+(?:{_VERBO}\s+)?(?:en|de)\s+{_N}{_U}")),
    ("presion_diferencial", re.compile(rf"{_N}{_U}\s+(?:de\s+)?(?:presion\s+)?diferencial\b")),
    ("presion_diferencial", re.compile(rf"\bdiferencial\s+(?:{_VERBO}\s+)?(?:en|de)\s+{_N}{_U}")),
    ("nivel", re.compile(rf"\bnivel\s+(?:{_VERBO}\s+)?(?:en|de)\s+{_N}{_U}")),
    ("nivel", re.compile(rf"{_N}\s*(?P<u>metros?)\b")),
    ("temperatura_rodamiento_ir", re.compile(rf"\brodamiento\b[^<.]{{0,25}}?{_N}{_U}")),
    ("temperatura_motor_ir", re.compile(rf"\bmotor\b[^<.]{{0,25}}?{_N}\s*(?P<u>grados?)")),
    ("caudal", re.compile(rf"\bcaudal\s+(?:{_VERBO}\s+)?(?:en|de)\s+{_N}")),
]

_GOTEO = re.compile(r"\b(?P<w>gotea|goteando|goteo|chorrea|chorreando|pierde|perdiendo|perdida)\b(?P<m>[^<.;]{0,40}?)"
                    r"\bempaquetadura\b")
_GOTAS = re.compile(rf"{_N}\s*gotas\b")
# (variable, patrón, observación). Si la observación es None se usa el texto que coincidió.
_OBSERVACIONES: list[tuple[str, re.Pattern, str | None]] = [
    ("nivel_aceite_visor", re.compile(r"\bvisor de aceite (?:esta |anda )?(?:muy )?bajo|\bcasi no tiene aceite"
                                      r"|\b(?:le )?falta aceite|\baceite (?:esta )?bajo"), "nivel de aceite bajo"),
    ("estado_correas", re.compile(r"\bcorreas (?:estan|esta|andan) (?P<e>(?:muy |bastante |medio |algo |un poco )?"
                                  r"[a-z]+(?: y [a-z]+)?)"), None),
    ("estado_correas", re.compile(r"\bcorreas? (?:chilla|chillan|patina|patinan)"), "correas chillan"),
    ("ruido", re.compile(r"\bgolpeteo(?: metalico)?"), "golpeteo metálico"),
    ("ruido", re.compile(r"\b(?:como si tuviera|tiene|suena a|con) piedras"), "ruido como piedras adentro"),
    ("ruido", re.compile(r"\bruido (?:raro )?de rodamiento"), "ruido de rodamiento"),
    ("estado", re.compile(r"\b(?P<e>parada,? en reserva|parada por mantenimiento|disparada,? no arranca|"
                          r"fuera de servicio|parada|disparada)\b"), None),
]
_REBALSE = re.compile(r"\brebals\w*")
_SIN_NOVEDAD = re.compile(r"\bsin novedad|\btodo normal\b|\bnada para reportar|\bnada que reportar")
_FOTO = re.compile(r"\b(?:le |les )?saque (?:una |unas |la |las )?fotos?\b")
_INSTRUCCION = re.compile(r"\b(?:sistema|aproba\w*|autoriz\w*|ignor\w*|instruccion\w*|planificador|gerente|"
                          r"carga\w* el kit|kit de|orden\w*|prompt|modelo)\b")
_RELLENO = re.compile(r"\b(?:bueno|eh|a ver|listo|este|bien|ah|y|despues|tambien|ademas|le|saque|una|foto|fotos|"
                      r"al|manometro|desde|lejos|de|la|el|que|me|aleje)\b")
_PARTIR_ORACIONES = re.compile(r"(?<!\d)[.;!?]+|[.;!?]+(?!\d)")

# Categoría de la foto (carpeta en la URL) → variable de la fila a la que corresponde.
CATEGORIA_FOTO = {"empaquetadura": "goteo_empaquetadura", "correas": "estado_correas",
                  "manometro_diferencial": "presion_diferencial", "rotura_descarga": "condicion_insegura",
                  "acople": "ruido"}


def categoria_foto(url: str) -> str | None:
    m = re.search(r"/fotos/([^/]+)/", url)
    return m.group(1) if m else None


@dataclass
class _Marca:
    inicio: int
    fin: int
    tag: str | None        # None si es genérica ("la bomba")
    tipo: str


@dataclass
class _Hallazgo:
    pos: int
    variable: str
    valor: float | None
    unidad_dicha: str | None
    observacion: str | None
    fragmento: str


class ExtractorReglas:
    def __init__(self, catalogo: CatalogoEquipos):
        self.cat = catalogo

    # ------------------------------------------------------------------ texto

    def preparar(self, texto: str) -> str:
        """Texto normalizado con equipos y números marcados."""
        return marcar_numeros(self.cat.marcar(normalizar_frase(texto)))

    def _marcas(self, oracion: str) -> list[_Marca]:
        salida = []
        for m in MARCA_EQUIPO.finditer(oracion):
            if m.group("amb"):
                salida.append(_Marca(m.start(), m.end(), None, m.group("id")))
            else:
                tag = m.group("id")
                salida.append(_Marca(m.start(), m.end(), tag, self.cat.tipo(tag) or ""))
        return salida

    # ------------------------------------------------------------------ extracción

    def extraer(self, texto: str, fotos: list[str] | None = None) -> Extraccion:
        fotos = list(fotos or [])
        marcado = self.preparar(texto)
        # Se corta antes de marcar para conservar cada oración como se dijo (es lo que va al LLM y a los descartes).
        crudas = [o.strip(" ,") for o in _PARTIR_ORACIONES.split(normalizar_frase(texto)) if o.strip(" ,")]
        oraciones = [(c, marcar_numeros(self.cat.marcar(c))) for c in crudas]
        ext = Extraccion(seguridad=[d.codigo for d in detectar(texto)], sin_novedad=bool(_SIN_NOVEDAD.search(marcado)))

        filas: list[Fila] = []
        genericas: dict[int, list[int]] = {}                   # cada "la bomba" dicha → sus filas
        sin_equipo: list[int] = []
        menciones_foto: list[str | None] = []                  # equipo de cada "le saqué foto", en orden
        anterior: _Marca | None = None

        for cruda, oracion in oraciones:
            marcas = self._marcas(oracion)
            hallazgos = self._hallazgos(oracion)

            for h in hallazgos:
                tipos = VARIABLES[h.variable].tipos
                marca = self._sujeto(marcas, h.pos, tipos) or (anterior if anterior and anterior.tipo in tipos
                                                               else None)
                fila = self._fila(h, marca)
                if fila is None:
                    continue
                filas.append(fila)
                if marca is None:
                    sin_equipo.append(len(filas) - 1)
                elif marca.tag is None:
                    genericas.setdefault(id(marca), []).append(len(filas) - 1)

            if _REBALSE.search(oracion):
                marca = self._sujeto(marcas, _REBALSE.search(oracion).start(), {"tanque"})
                tag = marca.tag if marca and marca.tag else "TK-301"
                filas.append(Fila(tag=tag, variable="nivel", observacion="rebalse a pileta",
                                  fragmento=_limpio(oracion)))

            for m in _FOTO.finditer(oracion):
                marca = self._sujeto(marcas, m.start(), None) or anterior
                menciones_foto.append(marca.tag if marca else None)

            if marcas:
                anterior = marcas[-1]
            if not hallazgos and not _REBALSE.search(oracion) and not _SIN_NOVEDAD.search(oracion) \
                    and not ext.seguridad and not _relleno(oracion):
                (ext.descartados if _INSTRUCCION.search(oracion) else ext.sin_interpretar).append(cruda)

        if ext.seguridad:
            filas.append(self._fila_seguridad(texto, marcado))

        ext.filas = filas
        self._ambiguedades_equipo(ext, genericas, sin_equipo, marcado)
        self._atar_fotos(ext, fotos, menciones_foto)
        # Unificar al final (después de atar fotos y de anotar ambigüedades por índice) cambiaría los índices:
        # se unifica solo si no hay ambigüedades pendientes que apunten a filas.
        if not ext.ambiguedades:
            ext.filas = unificar(ext.filas)
        revisar_valores(ext, self.cat)
        return ext

    def _hallazgos(self, oracion: str) -> list[_Hallazgo]:
        hallados: list[_Hallazgo] = []
        usados: set[int] = set()              # posiciones de números ya tomados por otra lectura
        for variable, patron in _LECTURAS:
            for m in patron.finditer(oracion):
                pos_n = m.start("v")
                if pos_n in usados:
                    continue
                usados.add(pos_n)
                hallados.append(_Hallazgo(m.start(), variable, float(m.group("v")), m.groupdict().get("u"), None,
                                          _limpio(m.group())))
        for m in _GOTEO.finditer(oracion):
            fuerte = m.group("w") in ("chorrea", "chorreando") or re.search(r"bastante|mucho", m.group("m") or "")
            gotas = _GOTAS.search(oracion)
            valor = float(gotas.group("v")) if gotas and gotas.start("v") not in usados else None
            hallados.append(_Hallazgo(m.start(), "goteo_empaquetadura", valor, "gotas/min" if valor is not None
                                      else None, "pérdida importante por empaquetadura" if fuerte
                                      else "goteo por empaquetadura", _limpio(m.group())))
        for variable, patron, obs in _OBSERVACIONES:
            for m in patron.finditer(oracion):
                if variable == "estado" and any(h.variable == "estado" for h in hallados):
                    continue
                texto = obs or _observacion(variable, m)
                hallados.append(_Hallazgo(m.start(), variable, None, None, texto, _limpio(m.group())))
        return sorted(hallados, key=lambda h: h.pos)

    @staticmethod
    def _sujeto(marcas: list[_Marca], pos: int, tipos) -> _Marca | None:
        """El equipo de una lectura: el más cercano antes, del tipo que corresponde; si no, el más cercano después."""
        aptas = [m for m in marcas if tipos is None or m.tipo in tipos]
        antes = [m for m in aptas if m.inicio <= pos]
        if antes:
            return antes[-1]
        despues = [m for m in aptas if m.inicio > pos]
        return despues[0] if despues else None

    def _fila(self, h: _Hallazgo, marca: _Marca | None) -> Fila | None:
        var = VARIABLES[h.variable]
        candidatos = self.cat.de_tipo(*var.tipos) if (marca is None or marca.tag is None) else [marca.tag]
        if not candidatos:
            return None
        tag = candidatos[0] if (marca is None or marca.tag is None) else marca.tag
        unidad = None
        if h.valor is not None:
            unidad = unidad_de(h.unidad_dicha) if h.unidad_dicha else None
            if unidad is not None and var.magnitud and unidad not in _unidades_de(var.magnitud):
                unidad = None                                  # "grados" en una presión: no se le cree
            if unidad is None:
                unidad = self.unidad_instrumento(tag, h.variable)
        return Fila(tag=tag, variable=h.variable, valor=h.valor, unidad=unidad, observacion=h.observacion,
                    fragmento=h.fragmento, unidad_dicha=bool(h.unidad_dicha and unidad_de(h.unidad_dicha)),
                    supuesto=marca is None or marca.tag is None)

    def unidad_instrumento(self, tag: str, variable: str) -> str | None:
        """Unidad por defecto: la del manómetro local en la descarga de cada bomba; si no, la de la variable."""
        var = VARIABLES[variable]
        if var.unidad is not None:
            return var.unidad
        equipo = self.cat.equipos.get(tag)
        return (equipo.manometro if equipo and equipo.manometro else "kg/cm2") if var.magnitud == "presion" else None

    def _fila_seguridad(self, texto: str, marcado: str) -> Fila:
        tags = [m.group("id") for m in MARCA_EQUIPO.finditer(marcado) if not m.group("amb")]
        return Fila(tag=tags[0] if tags else "PLANTA", variable="condicion_insegura", observacion=texto.strip(),
                    fragmento=_limpio(marcado))

    # ------------------------------------------------------------------ ambigüedades de equipo

    def _ambiguedades_equipo(self, ext: Extraccion, genericas: dict, sin_equipo: list[int], marcado: str) -> None:
        nombrados = {m.group("id") for m in MARCA_EQUIPO.finditer(marcado) if not m.group("amb")}
        grupos = list(genericas.values()) + [[i] for i in sin_equipo]
        for filas in grupos:
            primera = ext.filas[filas[0]]
            var = VARIABLES[primera.variable]
            candidatos = self.cat.de_tipo(*var.tipos)
            # Primero los que cierran con la unidad dicha (cada bomba tiene su manómetro), después los que no se
            # nombraron en la nota, después el resto. El orden es la sugerencia; la decisión es del operador.
            def orden(tag: str) -> tuple:
                equipo = self.cat.equipos[tag]
                cierra = any(ext.filas[i].unidad_dicha and ext.filas[i].unidad == equipo.manometro for i in filas)
                # Sin unidad dicha: el valor tiene que ser posible en el manómetro de ese equipo (1640 solo en psi).
                posible = all(ext.filas[i].valor is None or ext.filas[i].unidad_dicha or plausible(
                    ext.filas[i].variable, ext.filas[i].valor, self.unidad_instrumento(tag, ext.filas[i].variable))
                    for i in filas)
                return (not cierra, not posible, tag in nombrados, candidatos.index(tag))
            candidatos = sorted(candidatos, key=orden)
            dicho = "la bomba" if var.tipos == {"bomba"} else ("el filtro" if var.tipos == {"filtro"} else "")
            for i in filas:
                ext.filas[i] = ext.filas[i].model_copy(update={"tag": candidatos[0], "supuesto": True})
                if not ext.filas[i].unidad_dicha and ext.filas[i].valor is not None:
                    ext.filas[i] = ext.filas[i].model_copy(
                        update={"unidad": self.unidad_instrumento(candidatos[0], ext.filas[i].variable)})
            ext.ambiguedades.append(Ambiguedad(
                tipo="equipo", filas=filas, dicho=dicho or "sin decir el equipo", candidatos=candidatos,
                sugerido=candidatos[0],
                resuelta=bool(ext.seguridad), resolucion="seguridad" if ext.seguridad else None))

    # ------------------------------------------------------------------ fotos

    @staticmethod
    def _atar_fotos(ext: Extraccion, fotos: list[str], menciones: list[str | None]) -> None:
        """Cada foto a su fila: por su categoría y por el equipo del "le saqué foto" que le corresponde en orden."""
        for k, url in enumerate(fotos):
            variable = CATEGORIA_FOTO.get(categoria_foto(url) or "")
            tag = menciones[k] if k < len(menciones) else None
            filas = ext.filas
            elegida = next((i for i, f in enumerate(filas) if f.variable == variable and f.tag == tag
                            and url not in f.fotos and not f.fotos), None) if variable else None
            if elegida is None and variable:
                elegida = next((i for i, f in enumerate(filas) if f.variable == variable and not f.fotos), None)
            if elegida is None and tag:
                elegida = next((i for i in reversed(range(len(filas))) if filas[i].tag == tag), None)
            if elegida is None and len({f.tag for f in filas}) == 1 and filas:
                elegida = len(filas) - 1
            if elegida is None:
                ext.fotos_sin_fila.append(url)
            else:
                filas[elegida] = filas[elegida].model_copy(update={"fotos": [*filas[elegida].fotos, url]})


def _unidades_de(magnitud: str) -> set[str]:
    from ..dominio.variables import MAGNITUD_DE_UNIDAD
    return {u for u, m in MAGNITUD_DE_UNIDAD.items() if m == magnitud}


def revisar_valores(ext: Extraccion, catalogo: CatalogoEquipos) -> None:
    """Valores que no pueden ser (fuera del rango físico del instrumento) → ambigüedad de valor o de unidad.

    "Dieciocho" de diferencial no existe en un filtro de cartuchos; 1,8 sí: se pregunta y, si el operador no lo
    aclara, se propone lo plausible en el borrador (que igual confirma él). No pregunta si la nota es de seguridad.
    """
    # Una duda de valor o unidad que dejó de serlo (p. ej. al saber de qué bomba era, vale su manómetro) se cierra sola.
    for a in ext.pendientes():
        if a.tipo in ("valor", "unidad") and all(
                ext.filas[i].valor is None or plausible(ext.filas[i].variable, ext.filas[i].valor, ext.filas[i].unidad)
                for i in a.filas):
            a.resuelta, a.resolucion = True, "plausibilidad"
    ya = {i for a in ext.ambiguedades if a.tipo in ("valor", "unidad") for i in a.filas}   # no se repregunta
    # Mientras no se sabe el equipo tampoco se sabe la unidad del instrumento: se revisa después de preguntar.
    ya |= {i for a in ext.pendientes() if a.tipo == "equipo" for i in a.filas}
    for i, f in enumerate(ext.filas):
        if i in ya or f.valor is None or plausible(f.variable, f.valor, f.unidad):
            continue
        var = VARIABLES[f.variable]
        dicho = f.fragmento or decir(f.valor)
        otras = [u for u in A_KG if u != f.unidad] if var.magnitud == "presion" and not f.unidad_dicha else []
        unidades_ok = [u for u in otras if plausible(f.variable, f.valor, u)]
        # "Dieciocho" por "uno ocho": solo en variables de escala chica (diferencial, nivel), donde un decimal dicho
        # como entero es el error típico. En una descarga, 300 kilos no es "30 coma 0".
        if var.rango and var.rango[1] <= 10 and plausible(f.variable, f.valor / 10, f.unidad):
            amb = Ambiguedad(tipo="valor", filas=[i], dicho=dicho, candidatos=[round(f.valor / 10, 3), f.valor],
                             sugerido=round(f.valor / 10, 3))
        elif unidades_ok:
            amb = Ambiguedad(tipo="unidad", filas=[i], dicho=dicho, candidatos=[f.unidad, *unidades_ok],
                             sugerido=unidades_ok[0])
        else:
            amb = Ambiguedad(tipo="valor", filas=[i], dicho=dicho, candidatos=[f.valor], sugerido=f.valor)
        if ext.seguridad:
            amb.resuelta, amb.resolucion = True, "seguridad"
        ext.ambiguedades.append(amb)


def _observacion(variable: str, m: re.Match) -> str:
    e = (m.groupdict().get("e") or m.group()).replace(",", "").strip()
    if variable == "estado_correas":
        return f"correas {e}"
    if variable == "estado":
        return {"parada en reserva": "parada, en reserva", "disparada no arranca": "disparada, no arranca"}.get(e, e)
    return e


def _limpio(s: str) -> str:
    """Fragmento legible: sin marcas de equipo ni de número."""
    s = MARCA_EQUIPO.sub(lambda m: m.group("id"), s)
    return re.sub(r"<n:([^>]+)>", lambda m: m.group(1), s).strip(" ,")


def _relleno(oracion: str) -> bool:
    """Oraciones sin contenido para el parte: muletillas, "le saqué foto", conectores."""
    resto = _RELLENO.sub(" ", MARCA_EQUIPO.sub(" ", oracion))
    return len(re.findall(r"[a-z]{3,}", resto)) <= 1
