"""Efectos de sonido sintetizados estilo computer de Star Trek (LCARS)."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Literal

import numpy as np
import sounddevice as sd

ChimeKind = Literal["ack", "sleep", "confirm", "done", "cancel"]
_DEFAULT_ACK_AUDIO = Path(__file__).parent / "assets" / "tng_chime_clean.mp3"


def _synth_tone(freq_hz: float, duration_s: float, sample_rate: int, volume: float) -> np.ndarray:
    n = max(1, int(sample_rate * duration_s))
    t = np.linspace(0.0, duration_s, n, endpoint=False, dtype=np.float32)
    # Tono fundamental + ligero segundo armónico para timbre limpio tipo LCARS
    wave = np.sin(2.0 * np.pi * freq_hz * t) + 0.12 * np.sin(2.0 * np.pi * (freq_hz * 2.0) * t)

    # Envolvente suave de ataque y caída para evitar clics
    fade_samples = min(n // 3, int(sample_rate * 0.012))
    if fade_samples > 0:
        fade_in = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, fade_samples, dtype=np.float32)))
        fade_out = 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, fade_samples, dtype=np.float32)))
        wave[:fade_samples] *= fade_in
        wave[-fade_samples:] *= fade_out

    return (wave * volume).astype(np.float32)


def _silence(duration_s: float, sample_rate: int) -> np.ndarray:
    return np.zeros(max(1, int(sample_rate * duration_s)), dtype=np.float32)


def _synth_motif_note(freq_hz: float, duration_s: float, sample_rate: int, volume: float) -> np.ndarray:
    """Nota corta cristalina para el motivo de COMPUTER."""
    n = max(1, int(sample_rate * duration_s))
    t = np.linspace(0.0, duration_s, n, endpoint=False, dtype=np.float32)
    wave = (
        0.75 * np.sin(2.0 * np.pi * freq_hz * t)
        + 0.20 * np.sin(2.0 * np.pi * (freq_hz * 2.0) * t)
        + 0.08 * np.sin(2.0 * np.pi * (freq_hz * 3.0) * t)
    ) * np.exp(-4.5 * t)
    wave = wave.astype(np.float32)
    atk = min(n // 5, int(sample_rate * 0.004))
    rel = min(n // 4, int(sample_rate * 0.010))
    if atk > 0:
        wave[:atk] *= np.linspace(0.0, 1.0, atk, dtype=np.float32)
    if rel > 0:
        wave[-rel:] *= np.linspace(1.0, 0.0, rel, dtype=np.float32)
    peak = float(np.max(np.abs(wave)))
    return ((wave / peak) * volume if peak > 0 else wave).astype(np.float32)


def _synth_trill(
    f1_hz: float,
    f2_hz: float,
    duration_s: float,
    sample_rate: int,
    volume: float,
    rate_hz: float = 22.0,
) -> np.ndarray:
    """Trino rápido marcado entre f1_hz y f2_hz con fase continua."""
    n = max(1, int(sample_rate * duration_s))
    t = np.linspace(0.0, duration_s, n, endpoint=False, dtype=np.float32)
    sel = 0.5 * (1.0 + np.tanh(6.0 * np.sin(2.0 * np.pi * rate_hz * t)))
    freq_t = f1_hz + (f2_hz - f1_hz) * sel
    phase = 2.0 * np.pi * np.cumsum(freq_t) / sample_rate
    wave = (0.78 * np.sin(phase) + 0.18 * np.sin(2.0 * phase)) * np.exp(-3.2 * t)
    wave = wave.astype(np.float32)
    atk = min(n // 8, int(sample_rate * 0.006))
    rel = min(n // 3, int(sample_rate * 0.035))
    if atk > 0:
        wave[:atk] *= np.linspace(0.0, 1.0, atk, dtype=np.float32)
    if rel > 0:
        wave[-rel:] *= np.linspace(1.0, 0.0, rel, dtype=np.float32)
    peak = float(np.max(np.abs(wave)))
    return ((wave / peak) * volume if peak > 0 else wave).astype(np.float32)


def generate_chime(kind: ChimeKind, sample_rate: int = 44100, volume: float = 0.28) -> np.ndarray:
    """Genera la onda PCM float32 100% local (1 sola ejecución por evento)."""
    if kind == "ack":
        # [tu-cu-tu] A5 -> E6 -> F#6 + pausa + trino agudo B6 <-> C#7
        return np.concatenate(
            [
                _synth_motif_note(880.00, 0.055, sample_rate, volume),
                _silence(0.012, sample_rate),
                _synth_motif_note(1318.51, 0.055, sample_rate, volume),
                _silence(0.012, sample_rate),
                _synth_motif_note(1479.98, 0.060, sample_rate, volume),
                _silence(0.075, sample_rate),
                _synth_trill(1975.53, 2217.46, 0.26, sample_rate, volume, rate_hz=22.0),
            ]
        )
    if kind in ("sleep", "cancel"):
        # Mismo patrón pero cerrando grave: A5 -> E6 -> F#6 + pausa + trino bajo E5 <-> F#5
        return np.concatenate(
            [
                _synth_motif_note(880.00, 0.055, sample_rate, volume),
                _silence(0.012, sample_rate),
                _synth_motif_note(1318.51, 0.055, sample_rate, volume),
                _silence(0.012, sample_rate),
                _synth_motif_note(1479.98, 0.060, sample_rate, volume),
                _silence(0.075, sample_rate),
                _synth_trill(659.25, 739.99, 0.26, sample_rate, volume, rate_hz=22.0),
            ]
        )
    if kind == "confirm":
        # Confirmación corta de orden recibida
        return np.concatenate(
            [
                _synth_motif_note(1318.51, 0.045, sample_rate, volume * 0.8),
                _silence(0.012, sample_rate),
                _synth_motif_note(1975.53, 0.065, sample_rate, volume * 0.8),
            ]
        )
    # done: cierre suave al terminar tarea
    return np.concatenate(
        [
            _synth_motif_note(1479.98, 0.055, sample_rate, volume * 0.8),
            _silence(0.015, sample_rate),
            _synth_motif_note(880.00, 0.095, sample_rate, volume * 0.8),
        ]
    )


class SoundEffects:
    """Reproduce efectos de sonido (archivo MP3/WAV o sintetizados) evitando eco en el micrófono."""

    def __init__(
        self,
        enabled: bool = True,
        volume: float = 0.6,
        sample_rate: int = 44100,
        ack_sound_path: str | None = None,
    ) -> None:
        self._enabled = enabled
        self._volume = volume
        self._sample_rate = sample_rate
        self._lock = threading.Lock()
        self._busy_until = 0.0
        self._proc: subprocess.Popen[bytes] | None = None
        self._has_afplay = shutil.which("afplay") is not None
        self._cache: dict[ChimeKind, np.ndarray] = {}

        if ack_sound_path:
            p = Path(ack_sound_path).expanduser()
            self._ack_file: Path | None = p if p.exists() else None
        elif _DEFAULT_ACK_AUDIO.exists():
            self._ack_file = _DEFAULT_ACK_AUDIO
        else:
            self._ack_file = None

    @property
    def is_playing(self) -> bool:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            return time.monotonic() < self._busy_until

    def play(self, kind: ChimeKind, blocking: bool = False) -> None:
        if not self._enabled:
            return

        if kind == "ack" and self._ack_file is not None and self._has_afplay:
            self._play_file(self._ack_file, blocking=blocking)
            return

        wave = self._cache.get(kind)
        if wave is None:
            wave = generate_chime(kind, sample_rate=self._sample_rate, volume=min(0.35, self._volume))
            self._cache[kind] = wave

        duration = wave.size / float(self._sample_rate)
        with self._lock:
            self._busy_until = time.monotonic() + duration + 0.2

        def _worker() -> None:
            try:
                sd.play(wave, samplerate=self._sample_rate, blocking=True)
            except Exception:
                pass

        if blocking:
            _worker()
        else:
            threading.Thread(target=_worker, name=f"computer-chime-{kind}", daemon=True).start()

    def _play_file(self, path: Path, blocking: bool = False) -> None:
        cmd = ["afplay", "-v", f"{self._volume:.2f}", str(path)]
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        def _wait() -> None:
            with self._lock:
                proc = self._proc
            if proc is None:
                return
            proc.wait()
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                    self._busy_until = time.monotonic() + 0.25

        if blocking:
            _wait()
        else:
            threading.Thread(target=_wait, name="computer-chime-file", daemon=True).start()
