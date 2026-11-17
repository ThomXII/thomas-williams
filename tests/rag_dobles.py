"""Corpus mínimo con la forma del oficial (`indice.json` + `fragmentos.jsonl`) y sus trampas: dos revisiones del
manual de la bomba, una lista de precios del contrato anterior, un capítulo de opcionales, otro modelo de la familia
y órdenes con abreviaturas de campo."""

from __future__ import annotations

import json
from pathlib import Path

DOCS = [
    {"id": "TX350-D", "titulo": "Bomba alternativa triplex Trimax TX-350", "codigo": "MT-TX350-ES", "revision": "D",
     "vigente_desde": "2023-03-15", "vigente": True, "reemplaza": "MT-TX350-ES Rev. C (2019-06-01)",
     "reemplazado_por": None, "tipo": "manual_fabricante", "emisor": "Trimax Industrial S.A.",
     "equipos": ["B-101", "B-102", "B-103"], "archivos": {"md": "manuales/TX350-D.md", "pdf": "manuales/TX350-D.pdf"}},
    {"id": "TX350-C", "titulo": "Bomba alternativa triplex Trimax TX-350", "codigo": "MT-TX350-ES", "revision": "C",
     "vigente_desde": "2019-06-01", "vigente": False, "reemplaza": "MT-TX350-ES Rev. B (2015-09-10)",
     "reemplazado_por": "MT-TX350-ES Rev. D (2023-03-15)", "tipo": "manual_fabricante",
     "emisor": "Trimax Industrial S.A.", "equipos": ["B-101", "B-102", "B-103"],
     "archivos": {"md": "manuales/TX350-C.md", "pdf": "manuales/TX350-C.pdf"}},
    {"id": "FC48-3", "titulo": "Filtro de cartuchos Filtrapat FC-48", "codigo": "MOM-FC48", "revision": "3",
     "vigente_desde": "2022-08-01", "vigente": True, "reemplaza": None, "reemplazado_por": None,
     "tipo": "manual_fabricante", "emisor": "Filtrapat S.R.L.", "equipos": ["F-201A", "F-201B"],
     "archivos": {"md": "manuales/FC48-3.md", "pdf": "manuales/FC48-3.pdf"}},
    {"id": "CT-SVP-2025", "titulo": "Contrato de servicios de mantenimiento mecánico", "codigo": "CT-SVP-2025",
     "revision": "Anexo II, 1.ª revisión", "vigente_desde": "2025-01-01", "vigente": True,
     "reemplaza": "CT-SVP-2022 (vigente hasta 2024-12-31)", "reemplazado_por": None, "tipo": "contrato",
     "emisor": "Gerencia de Contratos", "equipos": ["B-101", "B-102", "B-103"],
     "archivos": {"md": "contrato/CT-SVP-2025.md", "pdf": "contrato/CT-SVP-2025.pdf"}},
    {"id": "historial", "titulo": "Historial de órdenes de trabajo de PIA-3", "tipo": "historial",
     "archivos": {"json": "historial/ordenes.json"}},
]


def _s(doc, numero, titulo, cuerpo=None, pagina=10):
    texto = f"{numero}. {titulo}" if cuerpo is None else f"{numero} {titulo}\n{cuerpo}"
    return {"id": f"{doc} §{numero}", "doc": doc, "numero": numero, "titulo": titulo, "clave": None,
            "pagina": pagina, "vigente": doc != "TX350-C", "texto": texto}


def _ot(numero, fecha, equipo, tarea, aviso, trabajo):
    return {"id": f"historial {numero}", "doc": "historial", "numero": numero, "titulo": f"{numero} {equipo} {tarea}",
            "clave": None, "pagina": None, "vigente": True,
            "texto": f"{numero} · {fecha} · {equipo} · {tarea} · propio\nAviso: {aviso}\nTrabajo: {trabajo}"}


FRAGMENTOS = [
    _s("TX350-D", "2", "Descripción del equipo"),
    _s("TX350-D", "2.1", "La familia TX", "La TX-250 y la TX-500 tienen otros límites de vibración y de aceite."),
    _s("TX350-D", "3", "Especificaciones técnicas"),
    _s("TX350-D", "3.2", "Límites de operación",
       "Vibración: alarma 7,1 mm/s y disparo 11,2 mm/s. Temperatura de aceite del cárter: alarma 80 °C, "
       "disparo 90 °C.", 12),
    _s("TX350-D", "8.6", "TX-T04 Bajo nivel de aceite del cárter",
       "La temperatura de aceite sube de a poco y el nivel en el visor está por debajo del mínimo."),
    _s("TX350-D", "12", "Opcionales"),
    _s("TX350-D", "12.4", "Resistencia de calefacción del cárter", "Opcional para climas fríos con aceite."),
    _s("TX350-C", "3.2", "Límites de operación",
       "Vibración: alarma 4,5 mm/s y disparo 7,1 mm/s. Temperatura de aceite del cárter: alarma 85 °C, "
       "disparo 95 °C.", 12),
    _s("FC48-3", "3.2", "Límites de presión diferencial",
       "Cambiar los cartuchos cuando la presión diferencial llega a 1,5 kg/cm2."),
    _s("CT-SVP-2025", "2", "Lista de precios (Anexo II)"),
    _s("CT-SVP-2025", "2.1", "Precios vigentes 2025-2026", "Análisis de vibraciones I-VIB: USD 320."),
    _s("CT-SVP-2025", "2.5", "Precios del contrato anterior CT-SVP-2022", "Análisis de vibraciones I-VIB: USD 260."),
    _s("CT-SVP-2025", "3.2", "Cálculo del monto", "El monto del habilita sale de la orden y la lista de precios."),
    _ot("OT-25-0065", "2025-06-02", "B-103", "T-B-EMP", "b3 pierde x empaq", "cbio de empaq, embolo rayado"),
    _ot("OT-25-0024", "2025-03-01", "B-101", "T-B-VAL", "la uno vibra", "cbio de valv, siguio vibrando"),
    _ot("OT-26-0001", "2026-01-05", "PLANTA", "I-VIB", "ruta de vibraciones", "se midieron las tres bombas"),
]


def escribir_corpus(base: Path) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "indice.json").write_text(json.dumps({"semilla": 1, "documentos": DOCS}, ensure_ascii=False),
                                      encoding="utf-8")
    (base / "fragmentos.jsonl").write_text("\n".join(json.dumps(f, ensure_ascii=False) for f in FRAGMENTOS) + "\n",
                                           encoding="utf-8")
    return base
