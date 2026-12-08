"""Embeddings locales para el RAG.

- `EmbebedorLocal`: `jinaai/jina-embeddings-v2-base-es` con fastembed (ONNX, CPU), entrenado para castellano e
  inglés, 768 dimensiones y contexto largo (las secciones entran enteras, sin cortar). Corre en la PC de planta: los
  pesos se bajan al construir la imagen (`docker/mcp.Dockerfile`) y en ejecución no se baja nada.
- `EmbebedorHash`: determinista y sin modelo, para las pruebas (bolsa de palabras con hashing).
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import threading
from typing import Protocol

from ..dominio.texto import normalizar

DIMENSION = 768
MODELO_POR_DEFECTO = "jinaai/jina-embeddings-v2-base-es"
# Lista cerrada: el índice tiene vector(768) y un modelo nuevo se evalúa antes de entrar.
MODELOS_EMBEDDING_AUTORIZADOS = {MODELO_POR_DEFECTO}


class Embebedor(Protocol):
    nombre: str

    async def documentos(self, textos: list[str]) -> list[list[float]]: ...

    async def consulta(self, texto: str) -> list[float]: ...


class EmbebedorLocal:
    """fastembed en un hilo (no frena el loop). El modelo se carga la primera vez que se usa."""

    def __init__(self, nombre: str = MODELO_POR_DEFECTO, cache_dir: str | None = None, hilos: int | None = None):
        if nombre not in MODELOS_EMBEDDING_AUTORIZADOS:
            raise ValueError(f"Modelo de embeddings {nombre!r} no autorizado")
        self.nombre = nombre
        self._cache_dir = cache_dir
        self._hilos = hilos
        self._modelo = None
        self._lock = threading.Lock()

    def _cargar(self):
        with self._lock:
            if self._modelo is None:
                from fastembed import TextEmbedding
                self._modelo = TextEmbedding(self.nombre, cache_dir=self._cache_dir, threads=self._hilos)
            return self._modelo

    def _embeber(self, textos: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._cargar().embed(textos, batch_size=16)]

    async def documentos(self, textos: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(self._embeber, textos)

    async def consulta(self, texto: str) -> list[float]:
        return (await asyncio.to_thread(self._embeber, [texto]))[0]


class EmbebedorHash:
    """Bolsa de palabras (prefijos de 5 letras) proyectada con hashing y normalizada. Solo para pruebas."""

    nombre = "hash-prueba"

    def _vector(self, texto: str) -> list[float]:
        v = [0.0] * DIMENSION
        for palabra in re.findall(r"[a-z0-9]+", normalizar(texto)):
            h = int(hashlib.md5(palabra[:5].encode(), usedforsecurity=False).hexdigest(), 16)
            v[h % DIMENSION] += 1.0 if (h >> 12) % 2 else -1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    async def documentos(self, textos: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in textos]

    async def consulta(self, texto: str) -> list[float]:
        return self._vector(texto)
