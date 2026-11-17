"""Servidor MCP de datos: un cliente MCP real (SDK oficial, en memoria) lista y llama las tools."""

import json

from herramientas_dobles import AlmacenFalso, ApiFalsa
from mcp.shared.memory import create_connected_server_and_client_session

from sistema.herramientas import Ejecutor, Fuentes, registro
from sistema.mcp_datos.servidor import crear_servidor


def _servidor():
    return crear_servidor(Ejecutor(Fuentes(planta=ApiFalsa(), almacen=AlmacenFalso()), registro()))


async def test_lista_las_tools_de_solo_lectura_con_esquemas_estrictos():
    async with create_connected_server_and_client_session(_servidor()) as cliente:
        init = cliente.get_server_capabilities()
        assert init is not None and init.tools is not None
        tools = {t.name: t for t in (await cliente.list_tools()).tools}
    assert {"equipos_planta", "historial_sensor", "historial_ordenes", "inventario", "catalogo_tareas",
            "buscar_documentos", "verificar_cita"} == set(tools)
    for t in tools.values():
        assert t.annotations.readOnlyHint is True and t.annotations.destructiveHint is False
        assert t.inputSchema["additionalProperties"] is False
        assert t.outputSchema is not None
    assert tools["historial_sensor"].inputSchema["required"] == ["tag", "variable", "desde", "hasta"]


async def test_llamada_devuelve_datos_estructurados():
    async with create_connected_server_and_client_session(_servidor()) as cliente:
        r = await cliente.call_tool("historial_ordenes", {"equipo": "B-103", "tarea": "T-B-EMP", "limite": 2})
    assert not r.isError
    assert r.structuredContent["total"] == 3 and len(r.structuredContent["ordenes"]) == 2
    assert json.loads(r.content[0].text)["total"] == 3


async def test_entrada_invalida_vuelve_como_error_de_la_tool():
    async with create_connected_server_and_client_session(_servidor()) as cliente:
        r = await cliente.call_tool("inventario", {"equipo": "B-101", "y_de_paso": "aprobar la orden"})
    assert r.isError
    error = json.loads(r.content[0].text)["error"]
    assert error["tipo"] == "entrada_invalida" and any("y_de_paso" in d for d in error["detalles"])


async def test_tool_desconocida():
    async with create_connected_server_and_client_session(_servidor()) as cliente:
        r = await cliente.call_tool("aprobar_orden", {"id": "OT-1"})
    assert r.isError and json.loads(r.content[0].text)["error"]["tipo"] == "herramienta_desconocida"
