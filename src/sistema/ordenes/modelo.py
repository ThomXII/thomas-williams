"""La orden de trabajo como la guarda el sistema (más rica que `OrdenSistema` del contrato, que es lo que se publica)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

from planta_contrato import EstadoOrden, OrdenSistema
from planta_contrato import Repuesto as RepuestoContrato


@dataclass
class Orden:
    id: str
    correlacion_id: str
    equipo: str
    estado: str
    tareas: list[str]
    detiene_equipo: bool
    reduce_inyeccion: bool
    ejecutor: str
    ts: datetime
    creada_ts: datetime
    repuestos: list[dict] = field(default_factory=list)   # {codigo, cantidad, almacen, costo_unitario_usd, stock}
    costo_usd: float = 0.0
    motivo: str | None = None
    habilita: str | None = None
    monto_habilita_usd: float | None = None
    evento_ids: list[str] = field(default_factory=list)
    analisis: dict = field(default_factory=dict)
    decision: dict = field(default_factory=dict)
    cierre: dict | None = None
    certificacion: dict | None = None
    version: int = 1
    aprobada_ts: datetime | None = None

    def repuestos_dict(self) -> dict[str, float]:
        return {r["codigo"]: float(r["cantidad"]) for r in self.repuestos}

    def a_contrato(self) -> OrdenSistema:
        return OrdenSistema(
            id=self.id, ts=self.ts, estado=EstadoOrden(self.estado), equipo=self.equipo,
            evento_ids=list(self.evento_ids), tareas=list(self.tareas), detiene_equipo=self.detiene_equipo,
            reduce_inyeccion=self.reduce_inyeccion, ejecutor=self.ejecutor,
            repuestos=[RepuestoContrato(codigo=r["codigo"], cantidad=float(r["cantidad"])) for r in self.repuestos],
            motivo=self.motivo, habilita=self.habilita, monto_habilita_usd=self.monto_habilita_usd)

    def a_dict(self) -> dict:
        d = asdict(self)
        for k in ("ts", "creada_ts", "aprobada_ts"):
            d[k] = d[k].isoformat() if d[k] else None
        return d

    @classmethod
    def desde_dict(cls, d: dict) -> "Orden":
        d = dict(d)
        for k in ("ts", "creada_ts", "aprobada_ts"):
            if isinstance(d.get(k), str):
                d[k] = datetime.fromisoformat(d[k])
        campos = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in campos})
