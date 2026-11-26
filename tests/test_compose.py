"""Reglas de la PC de planta sobre docker-compose.yml: red, etiqueta, proxy y límite agregado de 4 CPU / 8 GB.

La Central de mantenimiento (Entrega 2) es la oficina, no la PC de planta: no lleva la etiqueta pc, no está en
planta-lan y solo se alcanza desde la planta por el enlace."""

import re
from pathlib import Path

import pytest
import yaml

COMPOSE = yaml.safe_load((Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICIOS = COMPOSE["services"]
PC = {n: s for n, s in SERVICIOS.items() if (s.get("labels") or {}).get("academia.planta") == "pc"}


def _bytes(m: str) -> float:
    n, u = re.fullmatch(r"([\d.]+)\s*([kmg]?)b?", str(m).lower()).groups()
    return float(n) * {"": 1, "k": 2**10, "m": 2**20, "g": 2**30}[u]


def test_redes_externas_de_la_planta():
    assert COMPOSE["networks"] == {"planta-lan": {"external": True}, "planta-control": {"external": True}}


def test_solo_la_central_queda_fuera_de_la_pc():
    assert set(SERVICIOS) - set(PC) == {"central"}


@pytest.mark.parametrize("nombre", list(PC))
def test_servicio_solo_en_planta_lan_con_etiqueta(nombre):
    s = PC[nombre]
    assert s["networks"] == ["planta-lan"]
    assert "ports" not in s          # nada de la PC se expone fuera de planta-lan
    assert "network_mode" not in s
    lim = s["deploy"]["resources"]["limits"]
    assert float(lim["cpus"]) > 0 and _bytes(lim["memory"]) > 0


def test_limite_agregado_4_cpu_8_gb():
    lims = [s["deploy"]["resources"]["limits"] for s in PC.values()]
    assert sum(float(x["cpus"]) for x in lims) <= 4
    assert sum(_bytes(x["memory"]) for x in lims) <= 8 * 2**30


@pytest.mark.parametrize("nombre", [n for n, s in PC.items() if "build" in s])
def test_servicios_propios_salen_por_el_enlace(nombre):
    env = PC[nombre]["environment"]
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert env[k] == "http://enlace:3128"
    no_proxy = set(env["NO_PROXY"].split(","))
    assert {"broker", "sim", "db", "localhost"} <= no_proxy   # lo local no depende del enlace


def test_la_central_es_la_oficina_y_se_llega_por_el_enlace():
    c = SERVICIOS["central"]
    assert "academia.planta" not in (c.get("labels") or {})     # no se apaga con el corte de luz
    assert c["networks"] == ["planta-control"]                   # donde está el enlace, no en planta-lan
    assert any(str(p).endswith(":8200") for p in c["ports"])
    agente = SERVICIOS["agente"]["environment"]
    assert "central" in agente["CENTRAL_URL"]
    assert "central" not in agente["NO_PROXY"].split(",")       # sin enlace, no se llega
