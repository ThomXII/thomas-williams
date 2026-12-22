"""Arreglos de la transcripción: palabras de planta que Whisper parte o confunde con el ruido de las máquinas.

Son reglas fijas, sin modelo. El ruido cambia la palabra de mil maneras ("golpe teo", "golpequeo", "confeteo"; "lados",
"dados", "pilado" por "la dos"), así que las reglas no listan variantes: se apoyan en lo que rodea a la palabra. Lo
único metálico que se informa es un golpeteo; lo único que marca más de mil en la descarga es el manómetro en psi.

Si el contexto no está, el texto queda como vino: "sale agua para todos lados" no nombra a ninguna bomba, y es una
nota de seguridad. Un número mal oído ("ciento dos" por "ciento doce") no se puede arreglar acá: lo corrige el
operador, que confirma el borrador.
"""

from __future__ import annotations

import re

_CIFRA = r"(?:cero|uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|\d)"
_NUMERO = (r"(?:\d+(?:[.,]\d+)?|cero|uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|trece|catorce|"
           r"quince|dieci\w+|veint\w+|treinta|cuarenta|cincuenta|sesenta|setenta|ochenta|noventa|cien|ciento|mil)")
_UNIDAD = r"(?:psi|libras|kilos|kilogramos|bar|bares)"
_PRESION = r"(?:\d\.\d{3}|\d{2,4})"
_MIL = r"(?:mil\b|1\.?\d{3}\b)"

_REGLAS: list[tuple[re.Pattern, str]] = [(re.compile(p, re.IGNORECASE), r) for p, r in [
    # "hace un golpe teo metálico", "un confeteo metálico", "un golpe teometálico" ("un ruido metálico" queda).
    (r"\b(hac\w+ un) (?!ruido\b)\w+(?: \w+)?[ -]?\s*met[aá]\w*ic?o\b", r"\1 golpeteo metálico"),
    (r"\b(hac\w+ un) golpe\s*\w*met\w+o\b", r"\1 golpeteo metálico"),
    # "1610p si", "1640 p.c.", "1590, psi", "114 kilos, de descarga", "1640 de descargar el rodamiento".
    (rf"\b({_PRESION})\s*p\.?\s*(?:s\.?\s*i\b|c\b\.?)", r"\1 psi"),
    (rf"\b({_PRESION}|mil \d{{3}}),\s+(?={_UNIDAD}\b)", r"\1 "),
    (rf"\b((?:{_PRESION}|{_NUMERO})(?: {_UNIDAD})?)(?:,|\s+y)?\s+(?:[dt]e\s+)?descargar?\b", r"\1 de descarga"),
    # "uno como uno", "uno, con dos", "uno, coma, dos," y "uno, dos," de diferencial.
    (rf"\b({_CIFRA}),?\s+(?:coma|como|con)(?:\s+a)?,?\s+({_CIFRA}),?\s+(?=de diferencial\b)", r"\1 coma \2 "),
    (rf"\b({_CIFRA}),\s+({_CIFRA}),?\s+(?=de diferencial\b)", r"\1 coma \2 "),
    (rf"(?<!\by )(?<!\w,)\s*,?\s+medi[oóa],?\s+(?={_NUMERO}\b)", " me dio "),
    (r"\b(el|en|del) frito(?=\s+[ab]\b)", r"\1 filtro"),
    # Las bombas son femeninas: "en el uno, el rodamiento" es "en la uno".
    (r"\bel (uno|dos|tres)(?=,?\s+(?:el rodamiento|est[aá]|hace|pierde|sigue)\b)", r"la \1"),
    (r"\bel a ?(?:uno|1)(?=,?\s+(?:el rodamiento|est[aá]|hace|pierde|sigue)\b)", "la uno"),
    (r"\bambienta\s+(?=(?:bomba|uno|dos|tres)\b)", "también la "),
    # "la dos" pegado o partido ("lados", "dados", "el pilado", "ambientados"), solo si marca más de mil: psi.
    (rf"\b(?:el\s+)?\w*[ae]dos?\s+est[aá]\s+en\s+(?={_MIL})", "la dos está en "),
]]


def corregir(texto: str) -> str:
    """La transcripción con las confusiones conocidas arregladas. Es idempotente."""
    for patron, reemplazo in _REGLAS:
        texto = patron.sub(reemplazo, texto)
    return texto
