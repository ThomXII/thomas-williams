"""Central de mantenimiento: la interfaz propia para el planificador, el supervisor y el inspector.

- **Web** (`GET /`): pendientes de aprobación (aprobar o rechazar, con quién y motivo), ejecutadas (cerrar el trabajo
  propio; certificar con habilita u observar el de la contratista) y el historial. Cada orden muestra su evidencia:
  motivo, causas con su cita, tareas, repuestos con disponibilidad y costo, el parte de cierre y sus diferencias, y el
  monto del habilita calculado con la orden y la lista de precios.
- **API JSON**: `GET /api/ordenes`, `GET /api/ordenes/{id}`, `POST /api/ordenes/{id}/{accion}` con
  `{"quien", "motivo"}`. La usa también la CLI (`python -m sistema.central.cli`).
- **Sincronización con la planta** (`/api/sync`, la llama el agente por el enlace): recibe el estado de las órdenes y
  entrega las decisiones enviadas. Si el enlace está caído la decisión queda «enviada» hasta que la planta la aplica.

El contrato de la planta no trae canal para estas decisiones: este es el canal. La Central no decide nada sola.

Seguridad (docs/seguridad.md):
- Con `CENTRAL_TOKEN`, toda la API (`/api/*`: la sincronización del agente y la de la CLI) pide
  `Authorization: Bearer <token>`. La web no tiene login: se publica solo en 127.0.0.1 del host de la oficina
  (docker-compose.yml) y sus formularios solo se aceptan desde la misma página (Origin/Referer, contra CSRF).
- Toda respuesta lleva cabeceras de seguridad (CSP sin scripts, sin iframes, nosniff, sin referrer).
- Cuerpos acotados y validados: un JSON roto o enorme es 400/413, nunca un 500; `quien` y `motivo` tienen tope.
"""

from __future__ import annotations

import hmac
import html
import json
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .almacen import ACCIONES, AlmacenCentral

e = html.escape

MAX_CUERPO = 2 * 2**20          # la sincronización manda lotes de órdenes con su análisis: 2 MiB sobra
MAX_QUIEN, MAX_MOTIVO = 120, 1000

CABECERAS = {
    # La página no usa scripts ni recursos externos: solo su CSS en línea y formularios a sí misma.
    "content-security-policy": ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'"),
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}


class _Cabeceras:
    """Agrega las cabeceras de seguridad a toda respuesta HTTP."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def enviar(m: Message) -> None:
            if m["type"] == "http.response.start":
                existentes = {k.lower() for k, _ in m.get("headers", [])}
                m["headers"] = [*m.get("headers", []),
                                *((k.encode(), v.encode()) for k, v in CABECERAS.items() if k.encode() not in existentes)]
            await send(m)

        await self.app(scope, receive, enviar)


class CuerpoInvalido(Exception):
    def __init__(self, estado: int, mensaje: str) -> None:
        super().__init__(mensaje)
        self.estado, self.mensaje = estado, mensaje


async def _json(request: Request) -> dict:
    """El cuerpo JSON como objeto, con tope de tamaño. Vacío = {}."""
    largo = request.headers.get("content-length")
    if largo and largo.isdigit() and int(largo) > MAX_CUERPO:
        raise CuerpoInvalido(413, "cuerpo demasiado grande")
    crudo = b""
    async for parte in request.stream():
        crudo += parte
        if len(crudo) > MAX_CUERPO:
            raise CuerpoInvalido(413, "cuerpo demasiado grande")
    if not crudo.strip():
        return {}
    try:
        cuerpo = json.loads(crudo)
    except (json.JSONDecodeError, UnicodeDecodeError) as ex:
        raise CuerpoInvalido(400, "JSON inválido") from ex
    if not isinstance(cuerpo, dict):
        raise CuerpoInvalido(400, "se esperaba un objeto JSON")
    return cuerpo


def _texto(v: object, tope: int) -> str | None:
    """`quien` o `motivo`: texto recortado al tope; otra cosa (número, lista) no cuenta."""
    return v.strip()[:tope] if isinstance(v, str) else None


def _mismo_origen(request: Request) -> bool:
    """Contra CSRF: el formulario tiene que venir de esta misma Central (Origin o, si no está, Referer)."""
    origen = request.headers.get("origin") or request.headers.get("referer")
    if not origen:
        return False
    return urlsplit(origen).netloc == request.headers.get("host", "")


def crear_app(almacen: AlmacenCentral, token: str | None = None) -> Starlette:
    def autorizado(request: Request) -> bool:
        if not token:
            return True
        return hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {token}".encode())

    def protegida(manejador):
        """La API: token (si hay) y cuerpo validado; un cuerpo inválido es un 4xx, nunca un 500."""
        async def envuelta(request: Request) -> Response:
            if not autorizado(request):
                return JSONResponse({"error": "no autorizado"}, status_code=401)
            try:
                return await manejador(request)
            except CuerpoInvalido as ex:
                return JSONResponse({"error": ex.mensaje}, status_code=ex.estado)
        return envuelta

    async def salud(_r: Request) -> Response:
        return JSONResponse({"ok": True})

    async def sync(request: Request) -> Response:
        items = (await _json(request)).get("items") or []
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise CuerpoInvalido(400, "items debe ser una lista de objetos")
        try:
            n = almacen.recibir(items)
        except (KeyError, TypeError, ValueError) as ex:
            raise CuerpoInvalido(400, f"item mal formado: {type(ex).__name__}") from ex
        return JSONResponse({"ok": True, "recibidos": n})

    async def sync_decisiones(_r: Request) -> Response:
        almacen.contacto()
        return JSONResponse({"decisiones": almacen.decisiones("enviada")})

    async def api_ordenes(_r: Request) -> Response:
        return JSONResponse({"ordenes": almacen.ordenes(), "decisiones": almacen.decisiones(),
                             "ultimo_contacto": _iso(almacen.ultimo_contacto())})

    async def api_orden(request: Request) -> Response:
        o = almacen.orden(request.path_params["orden_id"])
        if o is None:
            return JSONResponse({"error": "no existe"}, status_code=404)
        return JSONResponse({"orden": o, "decisiones": almacen.decisiones(orden_id=o["id"])})

    async def api_decidir(request: Request) -> Response:
        cuerpo = await _json(request)
        ok, msg, d = almacen.decidir(request.path_params["orden_id"], request.path_params["accion"],
                                     _texto(cuerpo.get("quien"), MAX_QUIEN), _texto(cuerpo.get("motivo"), MAX_MOTIVO))
        return JSONResponse({"ok": ok, "mensaje": msg, "decision": d}, status_code=200 if ok else 409)

    async def web_decidir(request: Request) -> Response:
        if not _mismo_origen(request):
            return JSONResponse({"error": "formulario de otro origen"}, status_code=403)
        largo = request.headers.get("content-length")
        if largo and largo.isdigit() and int(largo) > MAX_CUERPO:
            return JSONResponse({"error": "cuerpo demasiado grande"}, status_code=413)
        form = await request.form(max_files=0, max_fields=10)
        ok, msg, _ = almacen.decidir(request.path_params["orden_id"], request.path_params["accion"],
                                     _texto(form.get("quien"), MAX_QUIEN), _texto(form.get("motivo"), MAX_MOTIVO))
        return RedirectResponse("/?" + urlencode({"mensaje": ("" if ok else "error: ") + msg}), status_code=303)

    async def inicio(request: Request) -> Response:
        return HTMLResponse(_pagina(almacen, request.query_params.get("mensaje")))

    return Starlette(routes=[
        Route("/", inicio), Route("/salud", salud),
        Route("/api/sync", protegida(sync), methods=["POST"]),
        Route("/api/sync/decisiones", protegida(sync_decisiones)),
        Route("/api/ordenes", protegida(api_ordenes)), Route("/api/ordenes/{orden_id}", protegida(api_orden)),
        Route("/api/ordenes/{orden_id}/{accion}", protegida(api_decidir), methods=["POST"]),
        Route("/ordenes/{orden_id}/{accion}", web_decidir, methods=["POST"]),
    ], middleware=[Middleware(_Cabeceras)])


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


# ---------------------------------------------------------------------------------------------------- HTML

ESTILO = """
:root{--fondo:#f4f6f8;--tarjeta:#fff;--texto:#1d2733;--suave:#5b6b7c;--borde:#d9e0e7;--acento:#1f5fbf;
--ok:#1e7d46;--alerta:#a4441b;--pend:#8a6d00}
@media (prefers-color-scheme:dark){:root{--fondo:#11161c;--tarjeta:#1a2129;--texto:#e3e9ef;--suave:#9aa9b8;
--borde:#2c3742;--acento:#6ea8ff;--ok:#5fcf8e;--alerta:#ff9d6e;--pend:#e8c95a}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,sans-serif;background:var(--fondo);color:var(--texto)}
header{padding:16px 20px;border-bottom:1px solid var(--borde);display:flex;gap:16px;align-items:baseline;flex-wrap:wrap}
h1{font-size:20px;margin:0}h2{font-size:17px;margin:28px 0 10px}main{padding:0 16px 40px;max-width:1100px;margin:auto}
.sub{color:var(--suave);font-size:13px}.tarjeta{background:var(--tarjeta);border:1px solid var(--borde);border-radius:10px;
padding:14px 16px;margin:10px 0}.fila{display:flex;gap:10px;flex-wrap:wrap;align-items:baseline}
.estado{font-weight:600;padding:2px 8px;border-radius:999px;border:1px solid currentColor;font-size:12px}
.Aprobada,.Cerrada,.Certificada{color:var(--ok)}.PendienteAprobacion,.Observada{color:var(--pend)}
.Rechazada{color:var(--alerta)}.Ejecutada,.Borrador{color:var(--acento)}
table{border-collapse:collapse;width:100%;font-size:13px;margin:6px 0}td,th{border-bottom:1px solid var(--borde);
padding:4px 6px;text-align:left;vertical-align:top}details summary{cursor:pointer;color:var(--acento)}
form{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}input{padding:6px 8px;border:1px solid var(--borde);
border-radius:6px;background:var(--fondo);color:var(--texto);min-width:0;flex:1 1 140px}
button{padding:6px 12px;border-radius:6px;border:1px solid var(--borde);background:var(--acento);color:#fff;
cursor:pointer}button.no{background:transparent;color:var(--alerta);border-color:var(--alerta)}
.motivo{color:var(--pend)}.dif{color:var(--alerta)}.msg{padding:8px 12px;border-radius:8px;background:var(--tarjeta);
border:1px solid var(--borde);margin-top:12px}code{font-size:12px}
"""


def _repuestos(o: dict) -> str:
    if not o.get("repuestos"):
        return "<span class=sub>sin repuestos</span>"
    filas = "".join(
        f"<tr><td><code>{e(r['codigo'])}</code> {e(str(r.get('nombre') or ''))}</td><td>{r['cantidad']:g}</td>"
        f"<td>{e(str(r.get('almacen') or ''))}</td><td>yac. {r.get('stock_yacimiento', '-')} / "
        f"central {r.get('stock_central', '-')}</td><td>USD {r.get('costo_unitario_usd') or '-'}</td></tr>"
        for r in o["repuestos"])
    return ("<table><tr><th>Repuesto</th><th>Cant.</th><th>Disponible en</th><th>Stock</th><th>Costo unit.</th></tr>"
            f"{filas}</table>")


def _causas(o: dict) -> str:
    dx = (o.get("analisis") or {}).get("diagnostico") or {}
    filas = "".join(
        f"<tr><td><b>{e(c['codigo'])}</b> {e(c['nombre'])} <span class=sub>({c['puntaje']:g})</span></td>"
        f"<td>{'<br>'.join(e(x) for x in c['evidencia'][:4])}</td><td>{'<br>'.join(e(x) for x in c['falta_para_confirmar'][:3])}</td>"
        f"<td>{'<br>'.join(e(x) for x in c['citas'][:5])}</td></tr>" for c in (dx.get("causas") or [])[:4])
    llm = (o.get("analisis") or {}).get("llm") or {}
    explicacion = f"<p><b>Análisis (LLM local):</b> {e(llm['explicacion'])}</p>" if llm.get("ok") and llm.get(
        "explicacion") else ""
    rev = (o.get("analisis") or {}).get("revision") or {}
    revisor = ""
    if rev:
        revisor = (f"<p class=sub>Revisor: {len(rev.get('citas', {}))} citas verificadas"
                   f"{', descartadas: ' + e(', '.join(rev['invalidas'])) if rev.get('invalidas') else ''}"
                   f"{', sin verificar: ' + e(', '.join(rev['sin_verificar'])) if rev.get('sin_verificar') else ''}"
                   f"{'. ' + e('; '.join(rev['observaciones'])) if rev.get('observaciones') else ''}</p>")
    if not filas:
        return explicacion + revisor
    return ("<table><tr><th>Causa probable</th><th>Evidencia</th><th>Falta para confirmar</th><th>Citas</th></tr>"
            f"{filas}</table>{explicacion}{revisor}")


def _cierre(o: dict) -> str:
    c = o.get("cierre")
    if not c:
        return ""
    p = c.get("parte") or {}
    difs = "".join(f"<li class=dif>{e(d['detalle'])}</li>" for d in c.get("diferencias") or [])
    cert = o.get("certificacion") or {}
    lineas = "".join(f"<tr><td>{e(x['item'])}</td><td>{e(x['descripcion'])}</td><td>{x['cantidad']:g}</td>"
                     f"<td>USD {x['precio_usd']:,.2f}</td><td>USD {x['subtotal_usd']:,.2f}</td></tr>"
                     for x in cert.get("lineas") or [])
    habilita = (f"<p><b>Habilita calculado</b> ({e(cert.get('cita', ''))}): USD {cert['monto_usd']:,.2f}"
                f" · sugerido: <b>{e(cert.get('sugerido', ''))}</b></p><table>{lineas}</table>"
                + "".join(f"<li class=dif>{e(x)}</li>" for x in cert.get("diferencias") or [])) if cert else ""
    return (f"<details open><summary>Cierre de {e(c.get('tecnico', ''))} ({e(c.get('empresa', ''))})</summary>"
            f"<p>«{e(c.get('transcripcion') or '')}»</p><p class=sub>Tareas: {e(', '.join(p.get('tareas') or []))} · "
            f"repuestos: {e(json.dumps(p.get('repuestos') or {}))} · horas: {p.get('horas')} · prueba: "
            f"{e(p.get('prueba') or '-')}</p><ul>{difs or '<li>sin diferencias con la orden</li>'}</ul>"
            f"{habilita}</details>")


def _form(o: dict, accion: str, texto: str, motivo: bool, clase: str = "") -> str:
    ph = "motivo (obligatorio)" if accion in ("rechazar", "observar") else "motivo (opcional)"
    campo = f"<input name=motivo placeholder='{ph}'>" if motivo else ""
    return (f"<form method=post action='/ordenes/{e(o['id'])}/{accion}'><input name=quien "
            f"placeholder='quién ({ACCIONES[accion]})'>{campo}<button class='{clase}'>{texto}</button></form>")


def _tarjeta(o: dict, enviadas: dict[str, dict]) -> str:
    acciones = ""
    if o["id"] in enviadas:
        d = enviadas[o["id"]]
        acciones = f"<p class=sub>Decisión enviada ({e(d['accion'])} por {e(d['quien'] or '')}): esperando a la planta.</p>"
    elif o["estado"] == "PendienteAprobacion":
        acciones = _form(o, "aprobar", "Aprobar", True) + _form(o, "rechazar", "Rechazar", True, "no")
    elif o["estado"] == "Ejecutada" and o["ejecutor"] == "propio":
        acciones = _form(o, "cerrar", "Cerrar (supervisor)", True)
    elif o["estado"] in ("Ejecutada", "Observada") and o["ejecutor"] != "propio":
        acciones = _form(o, "certificar", "Certificar y emitir habilita", False)
        if o["estado"] == "Ejecutada":
            acciones += _form(o, "observar", "Observar", True, "no")
    hab = f" · habilita <b>{e(o['habilita'])}</b> USD {o['monto_habilita_usd']:,.2f}" if o.get("habilita") else ""
    motivo = f"<p class=motivo>Motivo: {e(o['motivo'])}</p>" if o.get("motivo") else ""
    return (f"<div class=tarjeta><div class=fila><b>{e(o['id'])}</b><span class='estado {e(o['estado'])}'>"
            f"{e(o['estado'])}</span><span>{e(o['equipo'])}</span><span>{e(', '.join(o['tareas']))}</span>"
            f"<span class=sub>{e(o['ejecutor'])} · USD {o.get('costo_usd') or 0:,.2f} · "
            f"{'detiene el equipo' if o['detiene_equipo'] else 'no detiene'}"
            f"{' · REDUCE LA INYECCIÓN' if o['reduce_inyeccion'] else ''}{hab}</span></div>{motivo}"
            f"<p class=sub>Eventos: {e(', '.join(o.get('evento_ids') or []))} · correlación "
            f"<code>{e(o['correlacion_id'])}</code> · {e((o.get('ts') or '')[:16])}</p>{_repuestos(o)}"
            f"<details><summary>Análisis y evidencia</summary>{_causas(o)}</details>{_cierre(o)}{acciones}</div>")


def _pagina(almacen: AlmacenCentral, mensaje: str | None) -> str:
    ordenes = almacen.ordenes()
    enviadas = {d["orden_id"]: d for d in almacen.decisiones("enviada")}
    contacto = almacen.ultimo_contacto()
    hace = (datetime.now(timezone.utc) - contacto).total_seconds() if contacto else None
    enlace = ("sin contacto con la planta todavía" if hace is None else
              f"último contacto con la planta hace {hace:.0f} s" + (" (enlace caído: las decisiones esperan)"
                                                                     if hace > 30 else ""))
    grupos = [("Pendientes de aprobación", [o for o in ordenes if o["estado"] == "PendienteAprobacion"]),
              ("Ejecutadas: cierre o certificación",
               [o for o in ordenes if o["estado"] == "Ejecutada" or (o["estado"] == "Observada")]),
              ("En curso", [o for o in ordenes if o["estado"] in ("Aprobada", "Borrador")]),
              ("Terminadas", [o for o in ordenes if o["estado"] in ("Cerrada", "Certificada", "Rechazada")])]
    cuerpo = "".join(f"<h2>{t} ({len(g)})</h2>" + ("".join(_tarjeta(o, enviadas) for o in g) or
                                                  "<p class=sub>Nada por ahora.</p>") for t, g in grupos)
    rechazadas = [d for d in almacen.decisiones("rechazada")][-5:]
    avisos = "".join(f"<div class=msg>La planta no aplicó {e(d['accion'])} de {e(d['orden_id'])}: "
                     f"{e(d['resultado'] or '')}</div>" for d in rechazadas)
    msg = f"<div class=msg>{e(mensaje)}</div>" if mensaje else ""
    return (f"<!doctype html><html lang=es><head><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'><meta http-equiv=refresh content=20>"
            f"<title>Central de mantenimiento</title><style>{ESTILO}</style></head><body><header>"
            f"<h1>Central de mantenimiento · PIA-3</h1><span class=sub>{e(enlace)}</span></header><main>{msg}{avisos}"
            f"{cuerpo}</main></body></html>")
