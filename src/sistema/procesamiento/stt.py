"""Transcripción local con faster-whisper (CTranslate2, int8, CPU). Sin red: los pesos vienen en la imagen.

Un solo modelo cargado y una transcripción a la vez (lock): en 4 núcleos compartidos, paralelizar empeora la
latencia de cada nota, y la de seguridad es la que importa.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import time
from dataclasses import dataclass

from ..dominio.transcripcion import corregir

log = logging.getLogger(__name__)

# Lista cerrada de modelos de transcripción: faster-whisper, pesos abiertos, corren en CPU dentro de la PC de planta.
MODELOS_STT_AUTORIZADOS = frozenset({"tiny", "base", "small", "medium"})

# Contexto para la decodificación: Whisper sigue el vocabulario y la forma de lo que "ya se dijo". Con frases de
# recorrida completas acierta más que con una lista de palabras (mediciones en docs/evaluacion.md). Los valores son a
# propósito raros para esta planta: si fueran los habituales, empujarían a oírlos. Los avisos de seguridad están porque
# con ruido "olor a gas" se oía "algo que acá es" y no salía la alerta.
PROMPT_PLANTA = (
    "Recorrida de la planta de inyección. Avisos de seguridad: olor a gas, olor a quemado, humo, sale agua a presión, "
    "un herido. La uno está en 87 kilos de descarga. En la uno, el rodamiento me dio "
    "34 grados con la pistola. También la dos está en 1275 psi de descarga, sigue goteando por la empaquetadura, hace "
    "un golpeteo metálico. La del medio está en 1385 libras de descarga. La tres está parada, en reserva. "
    "El filtro A me dio dos coma siete de diferencial. El primario me dio dos ocho de diferencial, le saqué foto al "
    "manómetro. El pulmón está en 3,4 metros."
)


FRECUENCIA = 16000


def decodificar(audio: bytes):
    """Audio → muestras float32 mono a 16 kHz, como las espera Whisper.

    No se le pasa el archivo a faster-whisper: su `decode_audio` (1.1.1) llama a `av.open(..., metadata_errors=...)`,
    que PyAV ya no acepta (pip instala la última), y el STT fallaría en cada nota. El WAV 16 kHz mono del contrato se
    lee con la biblioteca estándar; cualquier otra cosa (FLAC, otra frecuencia) se convierte con PyAV."""
    import numpy as np

    if audio[:4] == b"RIFF":
        import wave
        try:
            with wave.open(io.BytesIO(audio), "rb") as w:
                if w.getframerate() == FRECUENCIA and w.getnchannels() == 1 and w.getsampwidth() == 2:
                    return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
        except wave.Error:
            pass
    import av
    partes = []
    with av.open(io.BytesIO(audio), mode="r") as contenedor:
        conversor = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=FRECUENCIA)
        for cuadro in contenedor.decode(audio=0):
            partes += [f.to_ndarray() for f in conversor.resample(cuadro)]
        partes += [f.to_ndarray() for f in conversor.resample(None)]
    if not partes:
        return np.zeros(0, np.float32)
    return np.concatenate(partes, axis=1).reshape(-1).astype(np.float32) / 32768.0


@dataclass(frozen=True)
class Transcripcion:
    texto: str
    ms: int
    duracion_audio_s: float
    modelo: str


class Transcriptor:
    def __init__(self, modelo: str = "small", directorio: str | None = None, hilos: int = 2, beam: int = 1):
        if modelo not in MODELOS_STT_AUTORIZADOS:
            raise ValueError(f"Modelo STT no autorizado: {modelo!r} (autorizados: {sorted(MODELOS_STT_AUTORIZADOS)})")
        self.nombre, self.directorio, self.hilos, self.beam = modelo, directorio, hilos, beam
        self._modelo = None
        self._lock = threading.Lock()

    @property
    def listo(self) -> bool:
        return self._modelo is not None

    def cargar(self) -> None:
        from faster_whisper import WhisperModel  # import diferido: los tests no necesitan CTranslate2

        t0 = time.monotonic()
        self._modelo = WhisperModel(self.nombre, device="cpu", compute_type="int8", cpu_threads=self.hilos,
                                    download_root=self.directorio, local_files_only=self.directorio is not None)
        log.info("STT %s cargado en %.1f s", self.nombre, time.monotonic() - t0)

    def _transcribir(self, audio: bytes) -> Transcripcion:
        if self._modelo is None:
            self.cargar()
        with self._lock:
            t0 = time.monotonic()
            segmentos, info = self._modelo.transcribe(
                decodificar(audio), language="es", task="transcribe", beam_size=self.beam,
                initial_prompt=PROMPT_PLANTA, condition_on_previous_text=False, vad_filter=False,
                temperature=0.0)
            crudo = " ".join(s.text.strip() for s in segmentos).strip()
            ms = int((time.monotonic() - t0) * 1000)
        texto = corregir(crudo)
        if texto != crudo:
            log.info("Transcripción con confusiones conocidas corregidas")   # sin el texto: no va a los logs
        return Transcripcion(texto, ms, float(getattr(info, "duration", 0.0)), self.nombre)

    async def transcribir(self, audio: bytes) -> Transcripcion:
        return await asyncio.to_thread(self._transcribir, audio)
