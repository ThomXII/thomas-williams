"""Análisis de fotos con el modelo de visión (NVIDIA simulado) y colmatación acelerada de los filtros."""

import json
from datetime import timedelta

import httpx
import pytest
from ordenes_dobles import T0

from sistema.dominio import tendencia_filtros as tf
from sistema.ordenes.fotos import AnalizadorFotos, ClienteVision
from sistema.ordenes.repositorio import RepoOrdenesMemoria


def nvidia(respuesta: str | None = None, error: Exception | None = None, vistos: list | None = None):
    def manejar(request: httpx.Request) -> httpx.Response:
        if error:
            raise error
        cuerpo = json.loads(request.content)
        if vistos is not None:
            vistos.append(cuerpo)
        return httpx.Response(200, json={"choices": [{"message": {"content": respuesta}}], "usage": {"total_tokens": 9}})
    return httpx.AsyncClient(transport=httpx.MockTransport(manejar), base_url="https://nvidia")


class Api:
    async def descargar(self, url):
        return b"\xff\xd8jpeg"


async def test_foto_con_dano_estructural():
    repo, vistos = RepoOrdenesMemoria(), []
    texto = ('Veo esto: {"categoria": "linea_descarga", "dano_estructural": true, "severidad": "grave", '
             '"descripcion": "niple partido con chorro de agua"}')
    cliente = ClienteVision("https://nvidia", "meta/llama-3.2-11b-vision-instruct", "k", http=nvidia(texto, vistos=vistos))
    a = AnalizadorFotos(repo, Api(), cliente)
    await a.encolar(["/media/fotos/rotura_descarga/01.jpg"], "NOTA-1", "B-101")
    await a.procesar_una((await repo.fotos_pendientes())[0])
    (f,) = await repo.fotos(["/media/fotos/rotura_descarga/01.jpg"])
    assert f["estado"] == "procesada" and f["dano_estructural"] is True and f["categoria"] == "linea_descarga"
    contenido = vistos[0]["messages"][0]["content"]
    assert vistos[0]["model"] == "meta/llama-3.2-11b-vision-instruct"
    assert contenido[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


async def test_dano_leve_no_cuenta_como_grave():
    repo = RepoOrdenesMemoria()
    texto = '{"categoria": "empaquetadura", "dano_estructural": true, "severidad": "leve", "descripcion": "goteo"}'
    a = AnalizadorFotos(repo, Api(), ClienteVision("https://n", "microsoft/phi-3.5-vision-instruct", "k",
                                                   http=nvidia(texto)))
    await a.encolar(["/f.jpg"], None, "B-102")
    await a.procesar_una((await repo.fotos_pendientes())[0])
    assert (await repo.fotos(["/f.jpg"]))[0]["dano_estructural"] is False


async def test_sin_enlace_la_foto_queda_en_cola_sin_gastar_intentos():
    repo = RepoOrdenesMemoria()
    a = AnalizadorFotos(repo, Api(), ClienteVision("https://n", "meta/llama-3.2-11b-vision-instruct", "k",
                                                   http=nvidia(error=httpx.ConnectError("enlace caído"))))
    await a.encolar(["/f.jpg"], None, "B-101")
    await a.procesar_una((await repo.fotos_pendientes())[0])
    (f,) = await repo.fotos(["/f.jpg"])
    assert f["estado"] == "pendiente" and f["intentos"] == 0


async def test_respuesta_invalida_se_reintenta_y_despues_queda_en_error():
    repo = RepoOrdenesMemoria()
    a = AnalizadorFotos(repo, Api(), ClienteVision("https://n", "meta/llama-3.2-11b-vision-instruct", "k",
                                                   http=nvidia("no sé qué es esto")), max_intentos=2)
    await a.encolar(["/f.jpg"], None, "B-101")
    for _ in range(2):
        pend = await repo.fotos_pendientes()
        if pend:
            await a.procesar_una(pend[0])
    assert (await repo.fotos(["/f.jpg"]))[0]["estado"] == "error"


async def test_sin_clave_las_fotos_quedan_sin_modelo():
    repo = RepoOrdenesMemoria()
    await AnalizadorFotos(repo, Api(), None).encolar(["/f.jpg"], None, "B-101")
    assert (await repo.fotos(["/f.jpg"]))[0]["estado"] == "sin_modelo"


def test_modelo_no_autorizado():
    with pytest.raises(ValueError):
        ClienteVision("https://n", "openai/gpt-4o", "k")


# ---------------------------------------------------------------------------------------------- tendencia de filtros

def serie(desde, horas, dp0, pendiente, caudal=2400.0, paso_min=5, salto_en=None, salto=0.0):
    dp, q = [], []
    n = int(horas * 60 / paso_min)
    for i in range(n):
        t = desde + timedelta(minutes=i * paso_min)
        h = i * paso_min / 60
        rel = caudal / tf.CAUDAL_DISENO
        valor = (dp0 + pendiente * h + (salto if salto_en is not None and h >= salto_en else 0)) * rel ** 2
        dp.append((t, round(valor, 3)))
        q.append((t, caudal))
    return dp, q


def test_colmatacion_acelerada_escala():
    dp, q = serie(T0, 6, 1.05, 0.008)               # 7 veces la vida típica del secundario
    t = tf.evaluar("F-201B", dp, q, dp[-1][0])
    assert t.acelerada and t.escalar and t.horas_a_cambio < tf.HORIZONTE_H


def test_vida_normal_no_escala():
    dp, q = serie(T0, 6, 1.2, 0.0011)               # la pendiente de 45 días
    assert not tf.evaluar("F-201B", dp, q, dp[-1][0]).escalar


def test_corrige_por_caudal():
    """Con la mitad del caudal la ΔP medida es la cuarta parte, pero la corregida es la misma."""
    dp, q = serie(T0, 6, 1.05, 0.008, caudal=1200)
    t = tf.evaluar("F-201B", dp, q, dp[-1][0])
    assert t.dp_corregido == pytest.approx(1.05 + 0.008 * 5.9, abs=0.01) and t.escalar


def test_cambio_de_cartuchos_no_es_tendencia():
    # Bypass (0,05) y cartuchos nuevos (0,3): el salto no cuenta, y después no hay datos suficientes.
    dp, q = serie(T0, 6, 0.05, 0.0, salto_en=4, salto=0.25)
    assert tf.evaluar("F-201A", dp, q, dp[-1][0]) is None


def test_planta_acelerada_una_lectura_cada_15_min():
    """El corrector oficial corre a x1800: 24 lecturas en 6 h. La colmatación se tiene que ver igual."""
    dp, q = serie(T0, 6, 1.05, 0.011, paso_min=15)
    dp = [(t, v + (0.01 if i % 2 else -0.01)) for i, (t, v) in enumerate(dp)]
    t = tf.evaluar("F-201B", dp, q, dp[-1][0])
    assert t.muestras == 24 and t.escalar


def test_pocas_lecturas_con_ruido_no_alcanzan():
    """Con el ruido suficiente la pendiente pasa el umbral por casualidad: se le descuenta su error."""
    dp, q = serie(T0, 3.5, 1.05, 0.005, paso_min=15)
    dp = [(t, v + (0.03 if i % 2 else -0.03)) for i, (t, v) in enumerate(dp)]
    t = tf.evaluar("F-201B", dp, q, dp[-1][0])
    assert t.pendiente_por_hora >= tf.PENDIENTE_MINIMA and t.error_pendiente > 0 and not t.escalar


def test_pocos_datos_o_bombas_paradas():
    dp, q = serie(T0, 2, 1.05, 0.01)
    assert tf.evaluar("F-201B", dp, q, dp[-1][0]) is None
    dp, q = serie(T0, 6, 1.05, 0.01, caudal=100)
    assert tf.evaluar("F-201B", dp, q, dp[-1][0]) is None
    assert tf.evaluar("TK-301", dp, q, dp[-1][0]) is None
