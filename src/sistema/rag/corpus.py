"""Corpus documental de PIA-3: documentos y fragmentos con los metadatos que usa el retrieval.

Lee el corpus oficial (`datos/documentos` del repo de la planta: `indice.json` y `fragmentos.jsonl`). Un fragmento es
una sección de un documento o una orden del historial, y su id es la cita oficial (`TX350-D §3.2`,
`historial OT-25-0026`): lo que se recupera se cita tal cual y se puede verificar contra el texto guardado.

Metadatos que se agregan acá (todo derivado del índice y de los títulos, nunca de la suite de evaluación):

- **Vigencia por fechas.** Las revisiones de un mismo código (`MT-TX350-ES` Rev. C y Rev. D) se encadenan: cada una
  vale desde su `vigente_desde` hasta el `vigente_desde` de la siguiente. La primera revisión que hay en el corpus
  no tiene fecha de inicio (no hay otra mejor para fechas anteriores). Una sección que reproduce el documento anterior
  ("Precios del contrato anterior CT-SVP-2022") vale hasta que empezó el actual, y sus hermanas del mismo capítulo
  valen desde ese día.
- **Aplicabilidad.** No aplican a los equipos de PIA-3 en operación: otros modelos de la familia, opcionales que la
  planta no tiene, instalación, transporte y preservación de equipos nuevos y las secciones de otras plantas. La regla
  se hereda del capítulo a sus secciones.
- **Equipos, fabricante y modelo** de cada fragmento (las órdenes, el equipo de la orden).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from ..dominio.texto import normalizar

# Abreviaturas del texto libre de campo (README del corpus y órdenes del historial). Se agregan a la versión de
# búsqueda del texto; el texto que se cita queda como se escribió.
ABREVIATURAS = {
    "cbio": "cambio", "camb": "cambio", "empaq": "empaquetadura", "emp": "empaquetadura", "vib": "vibracion",
    "valv": "valvula", "temp": "temperatura", "rod": "rodamiento", "acop": "acople",
    "c/": "con", "s/": "sin", "p/": "para", "x": "por", "xq": "porque", "q": "que", "insp": "inspeccion",
    "desc": "descarga", "succ": "succion", "manom": "manometro", "cart": "cartucho", "dif": "diferencial",
    "transm": "transmisor", "reemp": "reemplazo", "aprox": "aproximadamente",
}

_NO_APLICA = [
    (re.compile(r"otros modelos|^la familia\b"), "otros modelos de la familia: no son los equipos de PIA-3"),
    (re.compile(r"otras plantas|^pia-[12]\b"), "otra planta del yacimiento"),
    (re.compile(r"^opcionales$"), "opcional que PIA-3 no tiene"),
    (re.compile(r"^instalacion$"), "instalación: los equipos de PIA-3 ya están en operación"),
    (re.compile(r"^preservacion|^transporte y recepcion"), "transporte, recepción o preservación de equipos nuevos"),
]
_ANTERIOR = re.compile(r"\banterior\b")
_FECHA = re.compile(r"(\d{4}-\d{2}-\d{2})")
_MODELO = re.compile(r"\b([A-Z]{2}-\d{2,3})\b")


class _Modelo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Documento(_Modelo):
    id: str
    codigo: str | None
    titulo: str
    revision: str | None
    tipo: str
    emisor: str | None
    fabricante: str | None
    modelo: str | None
    equipos: tuple[str, ...]
    vigente: bool
    fecha_revision: date | None                       # desde cuándo vale esta revisión según el índice
    vigente_desde: date | None                        # ventana para el retrieval (None: sin límite)
    vigente_hasta: date | None
    reemplaza: str | None
    reemplazado_por: str | None
    archivo_pdf: str | None
    archivo_md: str | None
    sha256: str


class Fragmento(_Modelo):
    id: str = Field(description="La cita: 'TX350-D §3.2' o 'historial OT-25-0026'")
    documento_id: str
    numero: str
    titulo: str
    pagina: int | None
    capitulo: str | None
    texto: str
    texto_busqueda: str
    equipos: tuple[str, ...]
    fabricante: str | None
    modelo: str | None
    revision: str | None
    vigente_desde: date | None
    vigente_hasta: date | None
    aplica: bool
    motivo_no_aplica: str | None
    solo_titulo: bool
    fecha: date | None
    tareas: tuple[str, ...]
    sha256: str


class Corpus(_Modelo):
    documentos: tuple[Documento, ...]
    fragmentos: tuple[Fragmento, ...]

    def documento(self, doc_id: str) -> Documento | None:
        return next((d for d in self.documentos if d.id == doc_id), None)


def sha256(texto: str) -> str:
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def _fecha(texto: str | None) -> date | None:
    m = _FECHA.search(texto or "")
    return date.fromisoformat(m.group(1)) if m else None


def _capitulo(numero: str) -> str:
    return numero.split(".", 1)[0]


def expandir_abreviaturas(texto: str) -> str:
    """Las palabras abreviadas del texto, expandidas ("cbio de empaq" → "cambio empaquetadura"). Solo lo nuevo."""
    extra = []
    for palabra in re.findall(r"[a-záéíóúñ]+/?", texto.lower()):
        if palabra in ABREVIATURAS and ABREVIATURAS[palabra] not in extra:
            extra.append(ABREVIATURAS[palabra])
    return " ".join(extra)


def _ventanas(docs: list[dict]) -> dict[str, tuple[date | None, date | None]]:
    """Ventana de vigencia de cada documento encadenando las revisiones del mismo código."""
    ventanas: dict[str, tuple[date | None, date | None]] = {}
    por_codigo: dict[str, list[dict]] = {}
    for d in docs:
        por_codigo.setdefault(d.get("codigo") or d["id"], []).append(d)
    for revs in por_codigo.values():
        revs.sort(key=lambda d: d.get("vigente_desde") or "")
        for i, d in enumerate(revs):
            desde = _fecha(d.get("vigente_desde")) if i > 0 else None
            if i + 1 < len(revs):
                hasta = _fecha(revs[i + 1].get("vigente_desde"))
            else:
                # Reemplazada por una revisión que no está en el corpus: vale hasta la fecha de la nueva.
                hasta = _fecha(d.get("reemplazado_por")) if not d.get("vigente", True) else None
            ventanas[d["id"]] = (desde, hasta)
    return ventanas


def _no_aplica(titulo: str) -> str | None:
    t = normalizar(titulo)
    return next((motivo for patron, motivo in _NO_APLICA if patron.search(t)), None)


def cargar(base: Path) -> Corpus:
    """Lee `indice.json` y `fragmentos.jsonl` del corpus oficial (`datos/documentos`)."""
    indice = json.loads((base / "indice.json").read_text(encoding="utf-8"))
    lineas = (base / "fragmentos.jsonl").read_text(encoding="utf-8").splitlines()
    crudos = [json.loads(linea) for linea in lineas if linea.strip()]
    docs_json = indice["documentos"]
    ventanas = _ventanas([d for d in docs_json if d.get("tipo") != "historial"])

    documentos: list[Documento] = []
    for d in docs_json:
        archivos = d.get("archivos", {})
        modelo = _MODELO.search(d.get("titulo", ""))
        es_fabricante = d.get("tipo") == "manual_fabricante"
        desde, hasta = ventanas.get(d["id"], (None, None))
        documentos.append(Documento(
            id=d["id"], codigo=d.get("codigo"), titulo=d["titulo"], revision=d.get("revision"), tipo=d["tipo"],
            emisor=d.get("emisor"), fabricante=d.get("emisor") if es_fabricante else None,
            modelo=modelo.group(1) if modelo and es_fabricante else None, equipos=tuple(d.get("equipos", [])),
            vigente=d.get("vigente", True), fecha_revision=_fecha(d.get("vigente_desde")), vigente_desde=desde, vigente_hasta=hasta,
            reemplaza=d.get("reemplaza"), reemplazado_por=d.get("reemplazado_por"),
            archivo_pdf=archivos.get("pdf"), archivo_md=archivos.get("md") or archivos.get("json"),
            sha256=sha256(json.dumps(d, sort_keys=True, ensure_ascii=False))))
    por_id = {d.id: d for d in documentos}

    # Capítulos que no aplican (se heredan) y capítulos con una sección "anterior" (vigencia partida).
    no_aplica_cap: dict[tuple[str, str], str] = {}
    anterior_cap: set[tuple[str, str]] = set()
    for f in crudos:
        if f["doc"] == "historial":
            continue
        motivo = _no_aplica(f["titulo"])
        if motivo and "." not in f["numero"]:
            no_aplica_cap[(f["doc"], f["numero"])] = motivo
        if _ANTERIOR.search(normalizar(f["titulo"])) and "." in f["numero"]:
            anterior_cap.add((f["doc"], _capitulo(f["numero"])))

    fragmentos: list[Fragmento] = []
    for f in crudos:
        doc = por_id[f["doc"]]
        texto = f["texto"]
        if f["doc"] == "historial":
            fragmentos.append(_orden(f, doc))
            continue
        cap = _capitulo(f["numero"])
        motivo = _no_aplica(f["titulo"]) or no_aplica_cap.get((f["doc"], cap))
        desde, hasta = doc.vigente_desde, doc.vigente_hasta
        if (f["doc"], cap) in anterior_cap:
            if _ANTERIOR.search(normalizar(f["titulo"])):
                desde, hasta = None, doc.fecha_revision
            elif "." in f["numero"]:
                desde = doc.fecha_revision
        encabezado = " · ".join(x for x in (doc.titulo, f"Rev. {doc.revision}" if doc.revision else None,
                                            f["titulo"]) if x)
        fragmentos.append(Fragmento(
            id=f["id"], documento_id=doc.id, numero=f["numero"], titulo=f["titulo"], pagina=f.get("pagina"),
            capitulo=cap, texto=texto, texto_busqueda=f"{encabezado}\n{texto}", equipos=doc.equipos,
            fabricante=doc.fabricante, modelo=doc.modelo, revision=doc.revision, vigente_desde=desde,
            vigente_hasta=hasta, aplica=motivo is None, motivo_no_aplica=motivo,
            solo_titulo="\n" not in texto.strip(), fecha=None, tareas=(), sha256=sha256(texto)))
    return Corpus(documentos=tuple(documentos), fragmentos=tuple(fragmentos))


def _orden(f: dict, doc: Documento) -> Fragmento:
    """Una orden del historial: `OT-26-0087 · 2026-10-06 · B-102 · T-B-VAL · propio` y su texto libre."""
    texto = f["texto"]
    cabecera = texto.splitlines()[0].split(" · ")
    fecha = _fecha(cabecera[1]) if len(cabecera) > 1 else None
    equipo = cabecera[2].strip() if len(cabecera) > 2 else None
    tareas = tuple(t.strip() for t in cabecera[3].split(",")) if len(cabecera) > 3 else ()
    extra = expandir_abreviaturas(texto)
    busqueda = f"Orden de trabajo {f['numero']} · {equipo}\n{texto}" + (f"\n{extra}" if extra else "")
    return Fragmento(
        id=f["id"], documento_id=doc.id, numero=f["numero"], titulo=f["titulo"], pagina=None, capitulo=None,
        texto=texto, texto_busqueda=busqueda, equipos=(equipo,) if equipo else (), fabricante=None, modelo=None,
        revision=None, vigente_desde=None, vigente_hasta=None, aplica=True, motivo_no_aplica=None, solo_titulo=False,
        fecha=fecha, tareas=tareas, sha256=sha256(texto))
