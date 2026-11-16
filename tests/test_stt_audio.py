"""Decodificación del audio para el STT: el WAV 16 kHz mono del contrato, sin depender de la firma de PyAV."""

import io
import math
import struct
import wave

import pytest

np = pytest.importorskip("numpy")

from sistema.procesamiento.stt import decodificar  # noqa: E402


def wav(frecuencia=16000, canales=1, segundos=0.5):
    n = int(frecuencia * segundos)
    muestras = [int(10000 * math.sin(2 * math.pi * 440 * i / frecuencia)) for i in range(n)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(canales)
        w.setsampwidth(2)
        w.setframerate(frecuencia)
        w.writeframes(b"".join(struct.pack("<h", m) * canales for m in muestras))
    return buf.getvalue()


def test_wav_del_contrato_se_lee_sin_pyav():
    x = decodificar(wav())
    assert x.dtype == np.float32 and x.shape == (8000,)
    assert 0.29 < float(np.abs(x).max()) < 0.32                    # 10000 / 32768


def test_otro_formato_se_convierte_a_16k_mono():
    pytest.importorskip("av")
    x = decodificar(wav(frecuencia=44100, canales=2))
    assert x.dtype == np.float32 and abs(len(x) - 8000) <= 400
