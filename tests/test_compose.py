"""Reglas de la PC de planta sobre docker-compose.yml: red, etiqueta, proxy y límite agregado de 4 CPU / 8 GB."""

import re
from pathlib import Path

import pytest
import yaml

COMPOSE = yaml.safe_load((Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICIOS = COMPOSE["services"]


def _bytes(m: str) -> float:
    n, u = re.fullmatch(r"([\d.]+)\s*([kmg]?)b?", str(m).lower()).groups()
    return float(n) * {"": 1, "k": 2**10, "m": 2**20, "g": 2**30}[u]


def test_red_planta_lan_externa():
    assert COMPOSE["networks"] == {"planta-lan": {"external": True}}


@pytest.mark.parametrize("nombre", list(SERVICIOS))
def test_servicio_solo_en_planta_lan_con_etiqueta(nombre):
    s = SERVICIOS[nombre]
    assert s["networks"] == ["planta-lan"]
    assert s["labels"]["academia.planta"] == "pc"
    assert "ports" not in s          # nada se expone fuera de planta-lan
    assert "network_mode" not in s
    lim = s["deploy"]["resources"]["limits"]
    assert float(lim["cpus"]) > 0 and _bytes(lim["memory"]) > 0


def test_limite_agregado_4_cpu_8_gb():
    lims = [s["deploy"]["resources"]["limits"] for s in SERVICIOS.values()]
    assert sum(float(x["cpus"]) for x in lims) <= 4
    assert sum(_bytes(x["memory"]) for x in lims) <= 8 * 2**30


@pytest.mark.parametrize("nombre", [n for n, s in SERVICIOS.items() if "build" in s])
def test_servicios_propios_salen_por_el_enlace(nombre):
    env = SERVICIOS[nombre]["environment"]
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert env[k] == "http://enlace:3128"
    no_proxy = set(env["NO_PROXY"].split(","))
    assert {"broker", "sim", "db", "localhost"} <= no_proxy   # lo local no depende del enlace
