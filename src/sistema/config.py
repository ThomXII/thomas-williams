"""Configuración validada del sistema (variables de entorno)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    sistema_nombre: str = "sistema-pia3"

    # Planta
    mqtt_host: str = "broker"
    mqtt_port: int = 1883
    mqtt_client_id: str = "sistema-pia3-agente"
    mqtt_keepalive_s: int = Field(default=30, ge=5, le=300)
    mqtt_reconexion_max_s: float = Field(default=10.0, gt=0)

    # Ingesta de sensores: lotes por cantidad o por tiempo, lo que llegue primero.
    sensores_lote_max: int = Field(default=500, ge=1)
    sensores_lote_espera_s: float = Field(default=1.0, gt=0)
    planta_url: str = "http://sim:8100"
    planta_timeout_s: float = 10.0

    # Persistencia
    database_url: str = "postgresql://sistema:sistema@db:5432/sistema"

    # STT local
    stt_modelo: str = "small"
    stt_dir: str | None = None
    stt_hilos: int = Field(default=2, ge=1, le=4)
    stt_beam: int = Field(default=1, ge=1, le=5)

    # Latido y enlace
    latido_s: float = 30.0
    # El primer latido se demora hasta que el sistema está listo (modelos y base), con este tope:
    # el corrector suelta el reloj de la planta con el primer latido y espera hasta 180 s.
    latido_primer_tope_s: float = 150.0
    enlace_sonda_url: str = "https://integrate.api.nvidia.com/v1/models"
    enlace_sonda_cada_s: float = 15.0
    enlace_sonda_timeout_s: float = 5.0

    # Presupuesto de la ruta de seguridad (tiempo real, medido desde que llega la nota).
    seguridad_objetivo_s: float = 30.0

    log_level: str = "INFO"


@lru_cache
def config() -> Config:
    return Config()
