"""Tokens que el sistema le manda al LLM local en cada tarea (INFORME.md), sin Docker y sin correr el modelo:

    python evaluacion/medir_tokens.py --planta-repo ../academia2026-tp --tokenizer tokenizer.json

`tokenizer.json` es el tokenizador oficial de Qwen2.5 (https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct, archivo
`tokenizer.json`); se lee con la librería `tokenizers`, que ya trae fastembed.

Corre los 7 escenarios oficiales (libre 48 h) y las 40 recorridas del operador virtual igual que `evaluar.py`, pero
con un LLM espía en el parte y en el análisis: registra cada llamada (tarea, prompt de sistema, mensaje de usuario) y
devuelve None, como un modelo que no responde, así que el sistema sigue por reglas y el recorrido no cambia. Cuenta
los tokens de entrada con la plantilla ChatML que aplica Ollama a qwen2.5. Lo que no mide: los tokens de salida (hace
falta el modelo; el tope es `llm_max_tokens_respuesta`) y el contexto del context builder en el análisis, que la
suite no arma (en producción el mensaje de usuario se corta en 9000 caracteres). En operación, la métrica
`llm_tokens{proposito,sentido}` da los valores reales (docs/observabilidad.md).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "src"), str(RAIZ / "tests"), str(RAIZ / "evaluacion")]

import escenarios  # noqa: E402
import eval_parte  # noqa: E402

LLAMADAS: list[dict] = []
FUENTE = {"actual": ""}


class LLMEspia:
    """Mismo `estructurado` que llm.cliente.ClienteLLM: anota la llamada y no devuelve nada."""

    modelo = "qwen2.5:1.5b-instruct"
    disponible = True

    async def estructurado(self, esquema, sistema, usuario, presupuesto, proposito, nota_id=None):
        presupuesto.llamadas += 1
        LLAMADAS.append({"fuente": FUENTE["actual"], "proposito": proposito, "sistema": sistema, "usuario": usuario,
                         "nota_id": nota_id})
        return None


def _con_espia() -> None:
    espia = LLMEspia()
    analizador, parte_esc, parte_eval = escenarios.Analizador, escenarios.AgenteParte, eval_parte.AgenteParte
    escenarios.Analizador = lambda ejecutor, _llm, repo, **kw: analizador(ejecutor, espia, repo, **kw)
    escenarios.AgenteParte = lambda db, api, bus, cat, hist, _llm, *a, **kw: parte_esc(db, api, bus, cat, hist, espia,
                                                                                        *a, **kw)
    eval_parte.AgenteParte = lambda repo, api, bus, cat, hist: parte_eval(repo, api, bus, cat, hist, espia)


def chatml(sistema: str, usuario: str) -> str:
    return (f"<|im_start|>system\n{sistema}<|im_end|>\n<|im_start|>user\n{usuario}<|im_end|>\n"
            "<|im_start|>assistant\n")


async def medir(planta: Path, recorridas: int) -> None:
    _con_espia()
    for nombre in escenarios.TODOS:
        FUENTE["actual"] = nombre
        await escenarios.correr(planta, nombre, 48.0 if nombre == "libre" else None)
    FUENTE["actual"] = f"operador-virtual-{recorridas}"
    await eval_parte.correr(planta, recorridas, 101, False, imprimir=False)


def resumir(tokenizer: Path) -> dict:
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(tokenizer))
    por: dict[tuple[str, str], list[int]] = defaultdict(list)
    sistemas = {}
    for ll in LLAMADAS:
        por[(ll["fuente"], ll["proposito"])].append(len(tok.encode(chatml(ll["sistema"], ll["usuario"])).ids))
        sistemas[ll["proposito"]] = len(tok.encode(ll["sistema"]).ids)
    return {"tokenizador": "Qwen2.5 (tokenizer.json oficial) + plantilla ChatML",
            "por_fuente_y_tarea": [{"fuente": f, "tarea": p, "llamadas": len(v), "tokens_entrada": sum(v),
                                    "min": min(v), "max": max(v)} for (f, p), v in sorted(por.items())],
            "tokens_prompt_sistema": sistemas}


def main() -> None:
    ap = argparse.ArgumentParser(description="Tokens de entrada al LLM local por tarea")
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--tokenizer", type=Path, required=True)
    ap.add_argument("--recorridas", type=int, default=40)
    ap.add_argument("--salida", type=Path)
    a = ap.parse_args()
    asyncio.run(medir(a.planta_repo, a.recorridas))
    r = resumir(a.tokenizer)
    texto = json.dumps(r, ensure_ascii=False, indent=1)
    if a.salida:
        a.salida.write_text(texto + "\n", encoding="utf-8")
    print(texto)


if __name__ == "__main__":
    main()
