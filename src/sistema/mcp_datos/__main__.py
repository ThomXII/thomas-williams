"""Arranque del servidor MCP de datos: `python -m sistema.mcp_datos [--transporte http|stdio]`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import logging
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from ..config import Config
from ..dominio.equipos import CatalogoEquipos
from ..herramientas import Ejecutor, Fuentes, registro
from ..integraciones.api_planta import ApiPlanta
from ..persistencia.catalogo import RepoCatalogo
from ..persistencia.lectura import LecturasLocales, pool_lectura
from ..persistencia.memoria import RepoMemoria
from ..rag.buscador import Buscador
from ..rag.embeddings import EmbebedorLocal
from ..rag.repositorio import RepoRag
from .servidor import crear_servidor

log = logging.getLogger("sistema.mcp_datos")


@dataclass
class Recursos:
    ejecutor: Ejecutor
    api: ApiPlanta
    lectura: AsyncConnectionPool
    escritura: AsyncConnectionPool

    async def cerrar(self) -> None:
        await self.api.cerrar()
        await self.lectura.close()
        await self.escritura.close()


async def armar(cfg: Config) -> Recursos:
    """Fuentes de solo lectura para las tools y un pool aparte (chico) solo para registrar los intentos."""
    # intentos=1: los reintentos los hace el Ejecutor, con su política, y no se multiplican.
    api = ApiPlanta(cfg.planta_url, cfg.planta_timeout_s, intentos=1)
    lectura = pool_lectura(cfg.database_url, cfg.tools_statement_timeout_ms)
    escritura = AsyncConnectionPool(cfg.database_url, min_size=1, max_size=2, open=False,
                                    kwargs={"autocommit": True, "row_factory": dict_row})
    await lectura.open(wait=True, timeout=30)
    await escritura.open(wait=True, timeout=30)
    try:
        catalogo = CatalogoEquipos.desde_planta(await api.planta())
    except Exception as e:  # noqa: BLE001 — sin catálogo el RAG anda igual, sin detectar equipos por nombre
        log.warning("Sin catálogo de equipos (%s): la búsqueda no detecta equipos nombrados", e)
        catalogo = None
    embebedor = EmbebedorLocal(cfg.rag_modelo, cfg.rag_cache_dir, cfg.rag_hilos)
    await embebedor.consulta("precalentar el modelo")      # la primera consulta no paga la carga
    buscador = Buscador(RepoRag(lectura), embebedor, catalogo)
    fuentes = Fuentes(planta=api, almacen=RepoCatalogo(lectura), lecturas=LecturasLocales(lectura), buscador=buscador)
    ejecutor = Ejecutor(fuentes, registro(), registro=RepoMemoria(escritura))
    return Recursos(ejecutor, api, lectura, escritura)


async def servir_stdio(cfg: Config) -> None:
    from mcp.server.stdio import stdio_server

    recursos = await armar(cfg)
    servidor = crear_servidor(recursos.ejecutor)
    try:
        async with stdio_server() as (leer, escribir):
            await servidor.run(leer, escribir, servidor.create_initialization_options())
    finally:
        await recursos.cerrar()


def app_http(cfg: Config):
    """App ASGI: `POST /mcp` (streamable HTTP, sin estado, respuestas JSON) y `GET /salud`."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    estado: dict = {}

    async def salud(_request):
        r: Recursos | None = estado.get("recursos")
        return JSONResponse({"ok": r is not None, "tools": len(r.ejecutor.herramientas) if r else 0})

    async def mcp_asgi(scope, receive, send):
        if cfg.mcp_token:
            cabeceras = dict(scope.get("headers") or [])
            dado = cabeceras.get(b"authorization", b"").decode()
            if not hmac.compare_digest(dado, f"Bearer {cfg.mcp_token}"):
                await JSONResponse({"error": "no autorizado"}, status_code=401)(scope, receive, send)
                return
        await estado["gestor"].handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def ciclo(_app) -> AsyncIterator[None]:
        recursos = await armar(cfg)
        estado["recursos"] = recursos
        hosts = [h.strip() for h in cfg.mcp_hosts_permitidos.split(",") if h.strip()]
        estado["gestor"] = StreamableHTTPSessionManager(
            app=crear_servidor(recursos.ejecutor), stateless=True, json_response=True,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts))
        async with estado["gestor"].run():
            log.info("MCP de datos listo en :%s/mcp con %s tools", cfg.mcp_puerto, len(recursos.ejecutor.herramientas))
            try:
                yield
            finally:
                await recursos.cerrar()

    return Starlette(routes=[Route("/salud", salud), Mount("/mcp", app=mcp_asgi)], lifespan=ciclo)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transporte", choices=["http", "stdio"], default="http")
    a = ap.parse_args()
    cfg = Config()
    # stdio: los logs van a stderr, stdout es el canal del protocolo.
    logging.basicConfig(level=cfg.log_level, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.transporte == "stdio":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as r:
            r.run(servir_stdio(cfg))
        return
    import uvicorn

    uvicorn.run(app_http(cfg), host=cfg.mcp_host, port=cfg.mcp_puerto, log_level=cfg.log_level.lower(),
                proxy_headers=False)


if __name__ == "__main__":
    main()
