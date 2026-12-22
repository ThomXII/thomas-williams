"""Números como se dicen en una recorrida, en palabras o en cifras, a `float`.

Cubre lo que dicta un operador y lo que devuelve el STT:

- palabras: "ciento doce", "mil seiscientos cuarenta", "cincuenta y un grados", "veintiún";
- decimales: "uno coma ocho", "uno con ocho", "uno punto ocho", "uno y medio" y la forma de campo "uno ocho";
- cifras: "112", "1.640" (punto de miles), "1,8" y "1.8" (decimal), "1 coma 8".

Trabaja sobre texto ya normalizado (minúsculas, sin tildes; ver `texto.normalizar_frase`). `marcar_numeros`
reemplaza cada número por una marca `<n:valor>` para que los patrones del extractor no tengan que lidiar con las
mil formas de decir un número. Las marcas de equipo (`<eq:...>`) se respetan: "la uno" ya no es un número.
"""

from __future__ import annotations

import re

_UNIDAD = {"cero": 0, "uno": 1, "un": 1, "una": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6,
           "siete": 7, "ocho": 8, "nueve": 9}
_ESPECIAL = {"diez": 10, "once": 11, "doce": 12, "trece": 13, "catorce": 14, "quince": 15, "dieciseis": 16,
             "diecisiete": 17, "dieciocho": 18, "diecinueve": 19, "veinte": 20, "veintiuno": 21, "veintiun": 21,
             "veintiuna": 21, "veintidos": 22, "veintitres": 23, "veinticuatro": 24, "veinticinco": 25,
             "veintiseis": 26, "veintisiete": 27, "veintiocho": 28, "veintinueve": 29}
_DECENA = {"treinta": 30, "cuarenta": 40, "cincuenta": 50, "sesenta": 60, "setenta": 70, "ochenta": 80,
           "noventa": 90}
_CENTENA = {"cien": 100, "ciento": 100, "doscientos": 200, "trescientos": 300, "cuatrocientos": 400,
            "quinientos": 500, "seiscientos": 600, "setecientos": 700, "ochocientos": 800, "novecientos": 900}
# En femenino delante de "libras": "mil seiscientas libras".
_CENTENA |= {k[:-2] + "as": v for k, v in _CENTENA.items() if k.endswith("os")}
_SEP_DECIMAL = {"coma", "con", "punto"}
# "hace un golpeteo", "tiene una pérdida": "un"/"una" solo son número dentro de otro ("cincuenta y un grados") o
# pegados a una unidad ("un kilo").
_NO_INICIAN = {"un", "una"}
_UNIDADES_HABLADAS = {"kilo", "kilos", "grado", "grados", "metro", "metros", "bar", "psi", "libra", "libras",
                      "gota", "gotas"}

_TOKEN = re.compile(r"<[^>]*>|\d+(?:[.,]\d+)*|[a-zñ]+|\S")
_ES_NUMERO = re.compile(r"<n:(-?[\d.]+)>")


def _digitos(t: str) -> float:
    """'112' → 112; '1.640' → 1640 (punto de miles); '1,8' / '1.8' → 1.8; '1.640,5' → 1640.5."""
    if "," in t:
        entero, dec = t.rsplit(",", 1)
        return float(f"{entero.replace('.', '').replace(',', '') or '0'}.{dec}")
    if "." in t:
        partes = t.split(".")
        if len(partes) > 2 or (len(partes[1]) == 3 and partes[0] != "0"):
            return float("".join(partes))
        return float(t)
    return float(t)


def _grupo(toks: list[str], i: int) -> tuple[int, int, bool, bool]:
    """Un grupo menor que mil. Devuelve (valor, siguiente, hubo_numero, fue_una_sola_cifra)."""
    n, v, j, ok = len(toks), 0, i, False
    if j < n and toks[j] in _CENTENA:
        v += _CENTENA[toks[j]]
        j, ok = j + 1, True
        if toks[j - 1] == "cien":
            return v, j, ok, False
    if j < n and toks[j] in _DECENA:
        v += _DECENA[toks[j]]
        j, ok = j + 1, True
        if j + 1 < n and toks[j] == "y" and toks[j + 1] in _UNIDAD and toks[j + 1] != "cero":
            v += _UNIDAD[toks[j + 1]]
            j += 2
    elif j < n and toks[j] in _ESPECIAL:
        v += _ESPECIAL[toks[j]]
        j, ok = j + 1, True
    elif j < n and toks[j] in _UNIDAD:
        v += _UNIDAD[toks[j]]
        j, ok = j + 1, True
        return v, j, ok, j - i == 1
    return v, j, ok, False


def _entero(toks: list[str], i: int) -> tuple[int, int, bool] | None:
    v, j, ok, simple = _grupo(toks, i)
    if j < len(toks) and toks[j] == "mil":
        v = (v if ok else 1) * 1000
        j += 1
        if j < len(toks) and toks[j].isdigit() and len(toks[j]) == 3:        # "mil 610", como lo escribe el STT
            return v + int(toks[j]), j + 1, False
        v2, j2, ok2, _ = _grupo(toks, j)
        if ok2:
            v, j = v + v2, j2
        return v, j, False
    if not ok:
        return None
    return v, j, simple


def _decimales(toks: list[str], k: int) -> tuple[str, int] | None:
    """Lo que va después de "coma": "ocho" → '8', "cero cinco" → '05', "veinticinco" → '25', "8" → '8'."""
    if k >= len(toks):
        return None
    if toks[k].isdigit():
        return toks[k], k + 1
    cifras = ""
    while k < len(toks) and toks[k] in _UNIDAD and toks[k] not in _NO_INICIAN:
        cifras += str(_UNIDAD[toks[k]])
        k += 1
    if cifras:
        return cifras, k
    if toks[k] in _ESPECIAL or toks[k] in _DECENA:
        v, j, ok, _ = _grupo(toks, k)
        if ok:
            return str(v), j
    return None


def leer_numero(toks: list[str], i: int) -> tuple[float, int] | None:
    """Lee un número que empieza en `toks[i]`. Devuelve (valor, índice siguiente) o None."""
    n = len(toks)
    t = toks[i]
    if t[0].isdigit():
        v, j = _digitos(t), i + 1
        if j + 1 < n and toks[j] in ("coma", "punto") and toks[j + 1].isdigit() and float(v).is_integer():
            return float(f"{int(v)}.{toks[j + 1]}"), j + 2
        if j + 1 < n and toks[j] == "y" and toks[j + 1] == "medio":
            return v + 0.5, j + 2
        return v, j
    if t in _NO_INICIAN and not (i + 1 < n and toks[i + 1] in _UNIDADES_HABLADAS):
        return None
    leido = _entero(toks, i)
    if leido is None:
        return None
    v, j, simple = leido
    if j + 1 < n and toks[j] in _SEP_DECIMAL:
        dec = _decimales(toks, j + 1)
        if dec:
            return float(f"{v}.{dec[0]}"), dec[1]
    if j + 1 < n and toks[j] == "y" and toks[j + 1] == "medio":
        return v + 0.5, j + 2
    # "uno ocho de diferencial": dos cifras sueltas seguidas son entero y decimal.
    if simple and j < n and toks[j] in _UNIDAD and toks[j] not in _NO_INICIAN and _UNIDAD[toks[j]] < 10:
        return float(f"{v}.{_UNIDAD[toks[j]]}"), j + 1
    return float(v), j


def formato(v: float) -> str:
    """Número para una marca o un texto técnico: 1640.0 → '1640', 1.8 → '1.8'."""
    return f"{v:.4f}".rstrip("0").rstrip(".")


def decir(v: float) -> str:
    """Número para mostrarle al operador, con coma decimal: 1.8 → '1,8'."""
    return formato(v).replace(".", ",")


def marcar_numeros(texto: str) -> str:
    """Reemplaza cada número del texto normalizado por `<n:valor>`."""
    spans = [(m.start(), m.end(), m.group()) for m in _TOKEN.finditer(texto)]
    toks = [s[2] for s in spans]
    salida, cursor, i = [], 0, 0
    while i < len(toks):
        t = toks[i]
        leido = None
        if not t.startswith("<") and (t[0].isdigit() or t in _UNIDAD or t in _ESPECIAL or t in _DECENA
                                       or t in _CENTENA or t == "mil"):
            leido = leer_numero(toks, i)
        if leido is None:
            i += 1
            continue
        valor, j = leido
        salida.append(texto[cursor:spans[i][0]])
        salida.append(f"<n:{formato(valor)}>")
        cursor = spans[j - 1][1]
        i = j
    salida.append(texto[cursor:])
    return "".join(salida)


def numeros_en(texto_marcado: str) -> list[float]:
    return [float(x) for x in _ES_NUMERO.findall(texto_marcado)]
