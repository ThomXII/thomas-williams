"""Prompts y modelos versionados: lo que se despliega es la **combinación** del manifiesto, no las piezas.

```
src/sistema/manifiestos/pia3-3.0.0.yaml   ← qué modelos, qué versión de cada prompt, guardrails, presupuestos
src/sistema/prompts/analisis@1.0.0.md     ← cada prompt en su archivo, inmutable: cambiarlo es publicar @1.1.0
```

- `MANIFIESTO=pia3-2.0.0` (variable de entorno) vuelve a la combinación anterior sin tocar código: es el rollback de
  prompts y modelos (docs/produccion.md). Por defecto se usa el `activo` de `manifiestos/activo.txt`.
- El hash (SHA-256, 12 caracteres) cubre el manifiesto y el texto de cada prompt que referencia: va en cada log,
  traza y registro de auditoría, y en el resultado de la evaluación. Dos corridas con el mismo hash corrieron lo mismo.
- Al arrancar se valida: cada prompt existe, cada modelo está en su lista autorizada y la configuración en uso
  coincide con el manifiesto (si alguien fija `LLM_MODELO` a mano, queda dicho en el log y en la auditoría).
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources

import yaml

_PAQUETE = resources.files("sistema")


@dataclass(frozen=True)
class Prompt:
    nombre: str
    version: str
    texto: str

    @property
    def id(self) -> str:
        return f"{self.nombre}@{self.version}"


@dataclass(frozen=True)
class Manifiesto:
    nombre: str
    version: str
    datos: dict
    hash: str

    @property
    def id(self) -> str:
        return f"{self.nombre}@{self.version}"

    def modelo(self, rol: str) -> str:
        return self.datos["modelos"][rol]["modelo"]

    def prompt(self, nombre: str) -> Prompt:
        ref = self.datos["prompts"][nombre]               # "analisis@1.0.0"
        return cargar_prompt(ref)

    @property
    def guardrails(self) -> dict:
        return self.datos.get("guardrails", {})


def cargar_prompt(ref: str) -> Prompt:
    nombre, version = ref.split("@", 1)
    texto = (_PAQUETE / "prompts" / f"{ref}.md").read_text(encoding="utf-8").rstrip("\n")
    return Prompt(nombre, version, texto)


def disponibles() -> list[str]:
    return sorted(p.name[:-5] for p in (_PAQUETE / "manifiestos").iterdir() if p.name.endswith(".yaml"))


def activo() -> str:
    return os.environ.get("MANIFIESTO") or (_PAQUETE / "manifiestos" / "activo.txt").read_text(encoding="utf-8").strip()


@lru_cache
def cargar(nombre: str | None = None) -> Manifiesto:
    nombre = nombre or activo()
    crudo = (_PAQUETE / "manifiestos" / f"{nombre}.yaml").read_text(encoding="utf-8")
    datos = yaml.safe_load(crudo)
    h = hashlib.sha256(crudo.encode("utf-8"))
    for ref in sorted(datos.get("prompts", {}).values()):
        h.update(cargar_prompt(ref).texto.encode("utf-8"))
    return Manifiesto(datos["agente"], str(datos["version"]), datos, h.hexdigest()[:12])


def validar(m: Manifiesto) -> None:
    """Al arrancar (agente y evaluación): prompts que existen y modelos de las listas autorizadas."""
    from .llm.cliente import MODELOS_LLM_AUTORIZADOS
    from .ordenes.fotos import MODELOS_VISION_AUTORIZADOS
    from .procesamiento.stt import MODELOS_STT_AUTORIZADOS
    listas = {"llm": MODELOS_LLM_AUTORIZADOS, "vision": MODELOS_VISION_AUTORIZADOS, "stt": MODELOS_STT_AUTORIZADOS}
    for rol, lista in listas.items():
        if rol in m.datos.get("modelos", {}) and m.modelo(rol) not in lista:
            raise ValueError(f"{m.id}: el modelo {rol} {m.modelo(rol)!r} no está en la lista autorizada")
    for ref in m.datos.get("prompts", {}).values():
        cargar_prompt(ref)                         # que exista


def prompt(nombre: str) -> Prompt:
    """El prompt `nombre` en la versión que fija el manifiesto activo."""
    return cargar().prompt(nombre)


def diferencias_con_config(m: Manifiesto, cfg) -> dict[str, tuple[str, str]]:
    """Modelos de la configuración en uso que no son los del manifiesto (rol → (manifiesto, config))."""
    en_uso = {"llm": cfg.llm_modelo, "vision": cfg.vision_modelo, "stt": cfg.stt_modelo, "embeddings": cfg.rag_modelo}
    return {rol: (m.modelo(rol), v) for rol, v in en_uso.items()
            if rol in m.datos.get("modelos", {}) and m.modelo(rol) != v}
