"""Evalúa el detector de seguridad sobre los textos de las notas de voz del repo oficial.

    python evaluacion/eval_seguridad.py --planta-repo ../academia2026-tp

Usa `datos/voces/indice.json` (texto de cada nota grabada, por escenario). La etiqueta esperada sale de los textos
de condición insegura que dicta el operador (S1..S4); cualquier otra detección es una falsa alarma.
Con `--audio` transcribe además cada .flac con el STT local y evalúa sobre la transcripción (lo que ve el sistema).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sistema.dominio.seguridad import detectar  # noqa: E402
from sistema.dominio.texto import normalizar  # noqa: E402

# Firmas de las notas inseguras del operador virtual (planta_sim/operador.py, nota_seguridad).
FIRMAS = {
    "S1": "sale agua a presion para todos lados",
    "S2": "olor a gas",
    "S3": "sale humo del motor",
    "S4": "esta sangrando",
}


def esperado(texto: str) -> set[str]:
    t = normalizar(texto)
    return {c for c, f in FIRMAS.items() if f in t}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--audio", action="store_true", help="transcribir los .flac con el STT local")
    ap.add_argument("--modelo", default="small")
    a = ap.parse_args()

    indice = json.loads((a.planta_repo / "datos/voces/indice.json").read_text(encoding="utf-8"))
    stt = None
    if a.audio:
        from sistema.procesamiento.stt import Transcriptor
        stt = Transcriptor(a.modelo, hilos=4)
        stt.cargar()

    vp = fp = fn = vn = 0
    tiempos = []
    for archivo, v in sorted(indice.items(), key=lambda kv: (kv[1]["escenario"], kv[1]["nota_id"])):
        texto = v["texto"]
        if stt is not None:
            t0 = time.monotonic()
            texto = stt._transcribir((a.planta_repo / "datos/voces" / f"{archivo}.flac").read_bytes()).texto
            tiempos.append(time.monotonic() - t0)
        esp, obt = esperado(v["texto"]), {d.codigo for d in detectar(texto)}
        if esp and esp <= obt:
            vp += 1
        elif esp:
            fn += 1
            print(f"FALTA   {v['escenario']}/{v['nota_id']} esperado={sorted(esp)} obtenido={sorted(obt)}: {texto}")
        elif obt:
            fp += 1
            print(f"FALSA   {v['escenario']}/{v['nota_id']} obtenido={sorted(obt)}: {texto}")
        else:
            vn += 1
    total = vp + fp + fn + vn
    print(f"\nNotas: {total} · inseguras detectadas {vp}/{vp + fn} · falsas alarmas {fp} · sin novedad bien {vn}")
    if tiempos:
        print(f"STT: media {sum(tiempos) / len(tiempos):.1f} s · máx {max(tiempos):.1f} s por nota")


if __name__ == "__main__":
    main()
