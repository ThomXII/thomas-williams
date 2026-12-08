"""Configuración validada del sistema (variables de entorno)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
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

    # Parte por voz: pasos del diálogo, esperas y timeouts.
    parte_max_preguntas: int = Field(default=2, ge=0, le=5)
    parte_max_borradores: int = Field(default=4, ge=1, le=10)
    parte_max_no_entendidos: int = Field(default=1, ge=0, le=5)
    parte_espera_planta_s: float = Field(default=1800.0, gt=0)     # sin respuesta en 30 min de planta → vencido
    parte_espera_real_min_s: float = Field(default=60.0, ge=0)
    parte_timeout_s: float = Field(default=90.0, gt=0)            # extracción + LLM + historial de una nota
    historial_dias: int = Field(default=45, ge=1, le=45)

    # LLM local (servicio `llm` en planta-lan, API compatible con OpenAI). Vacío: el parte va solo por reglas.
    llm_url: str = "http://llm:11434/v1"
    llm_modelo: str = "qwen2.5:1.5b-instruct"
    llm_timeout_s: float = Field(default=30.0, gt=0)
    llm_max_tokens_respuesta: int = Field(default=400, ge=50, le=2000)
    llm_max_llamadas_por_nota: int = Field(default=3, ge=0, le=10)
    llm_max_tokens_por_nota: int = Field(default=4000, ge=0)

    # RAG (corpus oficial montado de solo lectura) y servidor MCP de datos (servicio mcp-datos, solo planta-lan).
    planta_datos_dir: str = "/planta/datos"
    rag_modelo: str = "jinaai/jina-embeddings-v2-base-es"
    rag_cache_dir: str | None = None
    rag_hilos: int = Field(default=1, ge=1, le=4)
    mcp_host: str = "0.0.0.0"
    mcp_puerto: int = Field(default=8000, ge=1, le=65535)
    mcp_token: str | None = None                      # si está, el HTTP pide Authorization: Bearer <token>
    mcp_hosts_permitidos: str = "mcp-datos:8000,localhost:8000,127.0.0.1:8000"
    tools_statement_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    memoria_purga_cada_s: float = Field(default=6 * 3600, gt=0)

    # Órdenes de trabajo (Entrega 2): workflow, LLM del análisis, fotos y Central de mantenimiento.
    ordenes_deadline_s: float = Field(default=600.0, gt=0)          # tope real de un flujo antes de seguir sin LLM
    ordenes_espera_fotos_s: float = Field(default=90.0, ge=0)       # con enlace, cuánto se espera el análisis de fotos
    ordenes_max_intentos: int = Field(default=5, ge=1, le=20)
    analisis_llm: bool = True                                       # la parte agente del análisis (LLM local)
    analisis_llm_timeout_s: float = Field(default=90.0, gt=0)
    # Central de mantenimiento: fuera de la planta, se llega por el enlace (no va en NO_PROXY).
    central_url: str | None = "http://central:8200"
    central_token: str | None = None
    central_cada_s: float = Field(default=5.0, gt=0)
    # Modelo de visión de NVIDIA (nube, por el enlace). Sin clave, las fotos quedan sin analizar y nada se frena.
    nvidia_api_key: str | None = None
    nvidia_url: str = "https://integrate.api.nvidia.com/v1"
    vision_modelo: str = "meta/llama-3.2-11b-vision-instruct"

    log_level: str = "INFO"
    log_formato: str = Field(default="json", pattern="^(json|texto)$")   # logs estructurados (5.3)

    @field_validator("vision_modelo")
    @classmethod
    def _vision_autorizado(cls, v: str) -> str:
        from .ordenes.fotos import MODELOS_VISION_AUTORIZADOS
        if v not in MODELOS_VISION_AUTORIZADOS:
            raise ValueError(f"VISION_MODELO {v!r} no está en la lista de modelos autorizados")
        return v

    @field_validator("stt_modelo")
    @classmethod
    def _stt_autorizado(cls, v: str) -> str:
        from .procesamiento.stt import MODELOS_STT_AUTORIZADOS
        if v not in MODELOS_STT_AUTORIZADOS:
            raise ValueError(f"STT_MODELO {v!r} no está en la lista de modelos autorizados")
        return v

    @field_validator("llm_modelo")
    @classmethod
    def _llm_autorizado(cls, v: str) -> str:
        from .llm.cliente import MODELOS_LLM_AUTORIZADOS
        if v not in MODELOS_LLM_AUTORIZADOS:
            raise ValueError(f"LLM_MODELO {v!r} no está en la lista de modelos autorizados")
        return v


@lru_cache
def config() -> Config:
    return Config()
