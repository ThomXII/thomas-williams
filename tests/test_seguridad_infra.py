"""Defensa en profundidad de la infraestructura: SQL con nombres validados, imágenes sin root y secretos fuera del repo."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from sistema.persistencia.sql import asignaciones, columna

RAIZ = Path(__file__).resolve().parent.parent


def test_asignaciones_validas():
    assert asignaciones(["estado", "paso_2"]) == "estado = %(estado)s, paso_2 = %(paso_2)s"
    assert asignaciones(["estado", "error"], nombrados=False) == "estado = %s, error = %s"


@pytest.mark.parametrize("malo", ["estado = 'x'; DROP TABLE ordenes; --", "a b", "Estado", "1col", "", "a\"b",
                                  "x" * 64, "estado)s, otro = %(otro"])
def test_nombres_de_columna_peligrosos_se_rechazan(malo):
    with pytest.raises(ValueError):
        columna(malo)
    with pytest.raises(ValueError):
        asignaciones(["ok", malo])


@pytest.mark.parametrize("archivo", ["agente", "mcp", "central"])
def test_imagenes_propias_no_corren_como_root(archivo):
    texto = (RAIZ / "docker" / f"{archivo}.Dockerfile").read_text(encoding="utf-8")
    usuarios = re.findall(r"^USER\s+(\S+)", texto, re.M)
    assert usuarios and usuarios[-1] not in ("root", "0")
    # el USER va después del último RUN: nada de lo que corre en el contenedor es root
    assert texto.rfind("\nUSER ") > texto.rfind("\nRUN ")


def test_servicios_propios_sin_escalar_privilegios():
    c = yaml.safe_load((RAIZ / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    for nombre in ("agente", "mcp-datos", "central"):
        assert "no-new-privileges:true" in (c[nombre].get("security_opt") or []), nombre
    assert all("ports" not in c[n] for n in ("db", "agente", "llm", "mcp-datos"))   # solo la Central se publica


def test_contexto_de_docker_sin_secretos_ni_git():
    ignorado = (RAIZ / ".dockerignore").read_text(encoding="utf-8").split()
    assert {".git", ".env", ".venv"} <= set(ignorado)


def test_env_de_ejemplo_sin_claves_reales():
    for linea in (RAIZ / ".env.example").read_text(encoding="utf-8").splitlines():
        if re.match(r"^(NVIDIA_API_KEY|CENTRAL_TOKEN|MCP_TOKEN)=", linea):
            assert linea.split("=", 1)[1] == "", linea


def test_no_se_versionan_archivos_de_secretos():
    try:
        versionados = subprocess.run(["git", "ls-files"], cwd=RAIZ, capture_output=True, text=True,  # noqa: S603,S607
                                     check=True).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("sin git")
    prohibidos = [f for f in versionados if re.search(r"(^|/)\.env$|\.pem$|\.key$|id_rsa|credentials\.json$", f)]
    assert prohibidos == []
