"""RAG contra PostgreSQL 16 + pgvector real: indexación idempotente, BM25 en SQL, vectores, filtros de vigencia y
aplicabilidad, verificación de citas, conexión de solo lectura y las tools de SQL. Embeddings deterministas
(`EmbebedorHash`): lo que se prueba es la base y los filtros, no el modelo (eso lo mide evaluacion/eval_retrieval.py).

    docker run -d --rm --name pg-prueba -p 55432:5432 -e POSTGRES_PASSWORD=prueba pgvector/pgvector:pg16
    PG_PRUEBA_URL=postgresql://postgres:prueba@localhost:55432/postgres pytest tests/integracion -v
"""

import json
from datetime import date
from pathlib import Path

import psycopg
import pytest
from parte_dobles import CAT
from pg_prueba import URL, base_limpia, correr
from rag_dobles import escribir_corpus

from sistema.herramientas import Ejecutor, Fuentes, registro
from sistema.persistencia.catalogo import RepoCatalogo, cargar_materiales
from sistema.persistencia.lectura import pool_lectura
from sistema.persistencia.memoria import RepoMemoria
from sistema.rag.buscador import Buscador
from sistema.rag.corpus import cargar
from sistema.rag.embeddings import EmbebedorHash
from sistema.rag.modelos import ConsultaDocumentos, VerificarCita
from sistema.rag.repositorio import RepoRag

pytestmark = pytest.mark.skipif(not URL, reason="Necesita una base descartable (ver docstring)")

HOY = date(2026, 11, 16)
MATERIALES = """
repuestos:
  - {codigo: TX-EMP-KIT, nombre: kit de empaquetadura TX-350, unidad: kit, costo_usd: 420, stock: {yacimiento: 3, central: 12}}
  - {codigo: TX-ROD-CIG, nombre: rodamientos de cigüeñal TX-350, unidad: juego, costo_usd: 2650, stock: {yacimiento: 0, central: 2}}
  - {codigo: FC-CART-25, nombre: cartucho 25 µm, unidad: unidad, costo_usd: 14, stock: {yacimiento: 96, central: 600}}
  - {codigo: FC-CART-10, nombre: cartucho 10 µm, unidad: unidad, costo_usd: 17, stock: {yacimiento: 40, central: 600}}
lista_materiales:
  B-101: [TX-EMP-KIT, TX-ROD-CIG]
  F-201A: [FC-CART-25]
  F-201B: [FC-CART-10]
tareas_estandar:
  - {codigo: T-B-EMP, nombre: Cambio de empaquetadura, equipos: [B-101], detiene: true, horas: 4, ejecutor: propio, repuestos: [{codigo: TX-EMP-KIT, cantidad: 1}]}
  - {codigo: T-F-CAR, nombre: Cambio de cartuchos, equipos: [F-201A], detiene: false, horas: 3, ejecutor: propio, repuestos: [{codigo: FC-CART-25, cantidad: 48}]}
  - {codigo: T-F-CAR, nombre: Cambio de cartuchos, equipos: [F-201B], detiene: false, horas: 3, ejecutor: propio, repuestos: [{codigo: FC-CART-10, cantidad: 48}]}
tareas_no_estandar:
  - {codigo: T-B-ROD, nombre: Cambio de rodamientos del cigüeñal, detiene: true, horas: 16, ejecutor: contratista}
"""


async def _preparar(tmp: Path):
    pool = await base_limpia()
    repo = RepoRag(pool)
    stats = await repo.indexar(cargar(escribir_corpus(tmp / "documentos")), EmbebedorHash())
    (tmp / "materiales.yaml").write_text(MATERIALES, encoding="utf-8")
    await RepoCatalogo(pool).cargar(cargar_materiales(tmp / "materiales.yaml"))
    return pool, repo, stats


async def _citas(b: Buscador, consulta: str, **kw) -> list[str]:
    c = ConsultaDocumentos.model_validate_json(json.dumps({"consulta": consulta, "k": 10, **kw}))
    return [r.cita for r in (await b.buscar(c)).resultados]


def test_indexacion_idempotente(tmp_path):
    async def prueba():
        pool, repo, stats = await _preparar(tmp_path)
        try:
            assert stats["embebidos"] == stats["fragmentos"] == 16
            otra = await repo.indexar(cargar(tmp_path / "documentos"), EmbebedorHash())
            assert otra["embebidos"] == 0 and await repo.cantidad() == 16
            # Cambia el texto de una sección: solo esa se vuelve a embeber y sus términos se recalculan.
            frag = tmp_path / "documentos/fragmentos.jsonl"
            frag.write_text(frag.read_text(encoding="utf-8").replace("alarma 80 °C", "alarma 81 °C"),
                            encoding="utf-8")
            otra = await repo.indexar(cargar(tmp_path / "documentos"), EmbebedorHash())
            assert otra["embebidos"] == 1
            async with pool.connection() as c:
                n = await (await c.execute("SELECT count(*) AS n FROM rag_terminos WHERE fragmento_id = %s",
                                           ("TX350-D §3.2",))).fetchone()
            assert n["n"] > 5
        finally:
            await pool.close()

    correr(prueba())


def test_vigencia_revisiones_y_aplicabilidad(tmp_path):
    async def prueba():
        pool, repo, _ = await _preparar(tmp_path)
        b = Buscador(repo, EmbebedorHash(), CAT, hoy=lambda: HOY)
        try:
            hoy = await _citas(b, "límites de vibración y temperatura de aceite de la bomba")
            assert hoy[0] == "TX350-D §3.2" and not any(c.startswith("TX350-C") for c in hoy)
            # Para una fecha de 2021 vale la Rev. C (era la vigente) y no la D.
            antes = await _citas(b, "límites de vibración y temperatura de aceite", fecha_referencia="2021-05-01")
            assert "TX350-C §3.2" in antes and not any(c.startswith("TX350-D") for c in antes)
            ambas = await _citas(b, "límites de vibración y temperatura de aceite", incluir_reemplazadas=True)
            assert {"TX350-C §3.2", "TX350-D §3.2"} <= set(ambas)
            # Opcionales y otros modelos solo si se piden; los encabezados sin cuerpo, nunca.
            assert not {"TX350-D §12.4", "TX350-D §2.1"} & set(await _citas(b, "calefacción del cárter TX-250"))
            assert "TX350-D §12.4" in await _citas(b, "calefacción del cárter", incluir_no_aplicables=True)
            assert not any(c in ("TX350-D §3", "TX350-D §12") for c in ambas)
        finally:
            await pool.close()

    correr(prueba())


def test_lista_de_precios_segun_el_anio_de_la_consulta(tmp_path):
    async def prueba():
        pool, repo, _ = await _preparar(tmp_path)
        b = Buscador(repo, EmbebedorHash(), CAT, hoy=lambda: HOY)
        try:
            r2024 = await _citas(b, "precio del análisis de vibraciones I-VIB para un trabajo de 2024")
            assert "CT-SVP-2025 §2.5" in r2024 and "CT-SVP-2025 §2.1" not in r2024
            hoy = await _citas(b, "precio del análisis de vibraciones I-VIB")
            assert "CT-SVP-2025 §2.1" in hoy and "CT-SVP-2025 §2.5" not in hoy
        finally:
            await pool.close()

    correr(prueba())


def test_filtro_por_equipo_y_ordenes_del_historial(tmp_path):
    async def prueba():
        pool, repo, _ = await _preparar(tmp_path)
        b = Buscador(repo, EmbebedorHash(), CAT, hoy=lambda: HOY)
        try:
            # "b3" → B-103: la orden con abreviaturas aparece; la de la B-101 no; la de toda la planta puede.
            citas = await _citas(b, "b3 pierde por la empaquetadura, qué se cambió antes")
            assert "historial OT-25-0065" in citas and "historial OT-25-0024" not in citas
            filtro = await _citas(b, "límites de presión diferencial y vibración", equipo="F-201A")
            assert "FC48-3 §3.2" in filtro and not any(c.startswith(("TX350", "CT-")) for c in filtro)
            r = await b.buscar(ConsultaDocumentos(consulta="vibración de la bomba", k=5))
            x = next(x for x in r.resultados if x.documento == "TX350-D")
            assert x.sha256 and x.archivo.startswith("/documentos/manuales/TX350-D.pdf#page=")
            orden = next(x for x in r.resultados if x.documento == "historial")
            assert orden.archivo == "/documentos/historial/ordenes.json" and orden.fecha is not None
            assert r.filtros.ventana_de == "hoy" and r.filtros.excluye_reemplazadas
        finally:
            await pool.close()

    correr(prueba())


def test_busqueda_lexica_bm25_en_sql(tmp_path):
    async def prueba():
        pool, repo, _ = await _preparar(tmp_path)
        b = Buscador(repo, EmbebedorHash(), CAT, hoy=lambda: HOY, usar_semantica=False)
        try:
            # Sin tildes ni mayúsculas: "valvulas" (como se escribe en el campo) encuentra "válvulas".
            assert (await _citas(b, "cbio de valv la uno"))[0] == "historial OT-25-0024"
            assert (await _citas(b, "nivel del visor por debajo del minimo"))[0] == "TX350-D §8.6"
        finally:
            await pool.close()

    correr(prueba())


def test_verificar_citas_contra_la_base(tmp_path):
    async def prueba():
        pool, repo, _ = await _preparar(tmp_path)
        b = Buscador(repo, EmbebedorHash(), CAT, hoy=lambda: HOY)
        try:
            ok = await b.verificar(VerificarCita(cita="TX350-D §3.2", extracto="alarma 7,1 mm/s y disparo 11,2"))
            assert ok.valida and ok.pagina == 12 and ok.revision == "D"
            vieja = await b.verificar(VerificarCita(cita="TX350-C §3.2", extracto="alarma 4,5 mm/s"))
            assert vieja.existe and vieja.extracto_presente and not vieja.valida
            inventada = await b.verificar(VerificarCita(cita="TX350-D §3.2", extracto="alarma 9 mm/s"))
            assert inventada.extracto_presente is False and not inventada.valida
        finally:
            await pool.close()

    correr(prueba())


def test_tools_con_conexion_de_solo_lectura_y_registro_en_memoria(tmp_path):
    async def prueba():
        escritura, repo, _ = await _preparar(tmp_path)
        lectura = pool_lectura(URL, statement_timeout_ms=2000)
        await lectura.open(wait=True, timeout=10)
        try:
            # Por la conexión de las tools no se puede escribir.
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                async with lectura.connection() as c:
                    await c.execute("INSERT INTO repuestos (codigo, nombre, unidad, costo_usd) VALUES "
                                    "('X-1', 'x', 'u', 1)")
            with pytest.raises(psycopg.errors.QueryCanceled):                  # statement_timeout
                async with lectura.connection() as c:
                    await c.execute("SELECT pg_sleep(3)")

            memoria = RepoMemoria(escritura)
            fuentes = Fuentes(planta=None, almacen=RepoCatalogo(lectura),
                              buscador=Buscador(RepoRag(lectura), EmbebedorHash(), CAT, hoy=lambda: HOY))
            e = Ejecutor(fuentes, registro(), registro=memoria)
            r = await e.ejecutar("buscar_documentos", {"consulta": "temperatura de aceite alarma", "k": 3},
                                 origen="mcp")
            assert r.ok and r.datos["resultados"][0]["cita"] == "TX350-D §3.2"
            r = await e.ejecutar("inventario", {"equipo": "B-101"}, origen="mcp")
            stock = {x["codigo"]: (x["stock_yacimiento"], x["stock_central"]) for x in r.datos["repuestos"]}
            assert stock == {"TX-EMP-KIT": (3.0, 12.0), "TX-ROD-CIG": (0.0, 2.0)}
            assert {a["codigo"]: a["demora_dias_max"] for a in r.datos["almacenes"]} == {"yacimiento": 0, "central": 5}
            r = await e.ejecutar("catalogo_tareas", {"codigo": "T-F-CAR"})
            (t,) = r.datos["tareas"]
            assert t["equipos"] == ["F-201A", "F-201B"]
            assert t["costo_repuestos_usd"] == {"F-201A": 672.0, "F-201B": 816.0}
            r = await e.ejecutar("catalogo_tareas", {"equipo": "B-101"})
            assert {x["codigo"] for x in r.datos["tareas"]} == {"T-B-EMP", "T-B-ROD"}
            intentos = await memoria.intentos()
            assert [i["nombre"] for i in intentos][:4] == ["catalogo_tareas", "catalogo_tareas", "inventario",
                                                         "buscar_documentos"]
            assert all(i["ok"] and i["tipo"] == "tool" for i in intentos)
        finally:
            await lectura.close()
            await escritura.close()

    correr(prueba())
