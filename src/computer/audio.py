"""Bucle local de micrófono con VAD, transcripción Whisper y filtro de palabra clave."""

from __future__ import annotations

import io
import logging
import queue
import re
import threading
import time
import unicodedata
import wave
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable, Literal

import numpy as np
import sounddevice as sd

from computer.config import AudioConfig

logger = logging.getLogger(__name__)


def normalize_text(text: str) -> str:
    """Convierte a minúsculas, elimina acentos y limpia puntuación periférica."""
    nfkd = unicodedata.normalize("NFKD", text.lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^\w\s]", " ", without_accents)
    return re.sub(r"\s+", " ", cleaned).strip()


@dataclass(frozen=True)
class VoiceEvent:
    kind: Literal["command", "wake_only", "stop"]
    text: str
    raw_transcript: str


class CommandFilter:
    """Filtra transcripciones locales para detectar palabra clave, órdenes y parada."""

    def __init__(
        self,
        wake_words: list[str],
        stop_words: list[str],
        require_wake_word_to_stop: bool = False,
    ) -> None:
        self._wake_words = sorted(
            {normalize_text(w) for w in wake_words if normalize_text(w)},
            key=len,
            reverse=True,
        )
        self._stop_words = sorted(
            {normalize_text(w) for w in stop_words if normalize_text(w)},
            key=len,
            reverse=True,
        )
        self._require_wake_word_to_stop = require_wake_word_to_stop

    def _match_stop(self, normalized: str) -> bool:
        for sw in self._stop_words:
            if re.search(rf"(?:^|\s){re.escape(sw)}(?:$|\s)", normalized):
                return True
        return False

    def _extract_after_wake_fuzzy(self, normalized: str) -> tuple[bool, str]:
        """Acepta errores leves de Whisper con la palabra clave (cocadora, putadora, computa dora...)."""
        tokens = normalized.split()
        if not tokens:
            return False, ""
        best: tuple[float, int, int] | None = None
        for ww in self._wake_words:
            ww_tokens = ww.split()
            n_tokens = max(1, len(ww_tokens))
            for start in range(len(tokens)):
                for size in {max(1, n_tokens - 1), n_tokens, n_tokens + 1}:
                    end = start + size
                    if end > len(tokens):
                        continue
                    candidate = " ".join(tokens[start:end])
                    ratio = SequenceMatcher(None, candidate, ww).ratio()
                    if ratio < 0.72:
                        continue
                    key = (ratio, -start, -end)
                    if best is None or key > (best[0], -best[1], -best[2]):
                        best = (ratio, start, end)
        if best is None:
            return False, ""
        _, _, end = best
        return True, " ".join(tokens[end:])

    def _extract_after_wake(self, normalized: str) -> tuple[bool, str]:
        for ww in self._wake_words:
            pattern = re.compile(rf"(?:^|\s){re.escape(ww)}(?:$|\s)(.*)")
            match = pattern.search(normalized)
            if match:
                return True, match.group(1).strip()
        return self._extract_after_wake_fuzzy(normalized)

    def parse(
        self,
        transcript: str,
        *,
        is_active: bool,
        in_followup_window: bool,
    ) -> VoiceEvent | None:
        normalized = normalize_text(transcript)
        if not normalized:
            return None

        # Si hay una tarea activa y no exige palabra clave para detener
        if is_active and not self._require_wake_word_to_stop:
            if self._match_stop(normalized):
                return VoiceEvent(kind="stop", text=normalized, raw_transcript=transcript)

        has_wake, remainder = self._extract_after_wake(normalized)
        if has_wake:
            if not remainder:
                return VoiceEvent(kind="wake_only", text="", raw_transcript=transcript)
            if self._match_stop(remainder):
                return VoiceEvent(kind="stop", text=remainder, raw_transcript=transcript)
            return VoiceEvent(kind="command", text=remainder, raw_transcript=transcript)

        # Ventana corta tras decir la palabra clave o activar el atajo manual
        if in_followup_window:
            if self._match_stop(normalized):
                return VoiceEvent(kind="stop", text=normalized, raw_transcript=transcript)
            return VoiceEvent(kind="command", text=normalized, raw_transcript=transcript)

        # Órdenes explícitas para convertir la última tarea en skill se aceptan sin palabra clave
        if self._is_skill_conversion_phrase(normalized):
            return VoiceEvent(kind="command", text=normalized, raw_transcript=transcript)

        # Sin palabra clave y fuera de ventana: descartar localmente
        return None

    @staticmethod
    def _is_skill_conversion_phrase(normalized: str) -> bool:
        markers = (
            "convierte esto en skill",
            "convierte esto en una skill",
            "conviertelo en skill",
            "conviertelo en una skill",
            "guarda esto como skill",
            "guardalo como skill",
            "crea una skill con esto",
            "crea una skill de esto",
            "haz de esto una skill",
            "convertir esto en skill",
            "guardar esto como skill",
        )
        return any(marker in normalized for marker in markers)


class LocalSTT:
    """Transcriptor configurable: mlx-whisper (Apple Silicon), faster-whisper o API OpenAI."""

    def __init__(self, config: AudioConfig) -> None:
        self._config = config
        self._faster_model = None
        self._openai_client = None
        self._lock = threading.Lock()

    def warmup(self) -> None:
        """Carga el modelo STT al arrancar para que la primera palabra clave no espere."""
        try:
            self.transcribe(np.zeros(self._config.sample_rate, dtype=np.float32))
        except Exception as exc:
            logger.warning("No se pudo precargar el modelo STT: %s", exc)

    def transcribe(self, audio_f32: np.ndarray) -> str:
        if audio_f32.size == 0:
            return ""
        backend = self._config.stt_backend
        with self._lock:
            if backend == "mlx":
                return self._transcribe_mlx(audio_f32)
            if backend == "faster-whisper":
                return self._transcribe_faster_whisper(audio_f32)
            if backend == "openai-api":
                return self._transcribe_openai_api(audio_f32)
        raise ValueError(f"Backend STT no soportado: {backend}")

    def _resolved_language(self) -> str | None:
        lang = (self._config.language or "").strip().lower()
        if not lang or lang in {"auto", "automatic", "automático", "automatico"}:
            return None
        return lang

    def _transcribe_mlx(self, audio_f32: np.ndarray) -> str:
        import mlx_whisper

        # Sin initial_prompt: Whisper small tiende a "ecoar" las palabras clave
        # (p. ej. "Comandos de voz, computer") sobre ruido o pausas.
        kwargs: dict = {
            "path_or_hf_repo": self._config.stt_model,
            "verbose": False,
            "condition_on_previous_text": False,
        }
        language = self._resolved_language()
        if language:
            kwargs["language"] = language
        result = mlx_whisper.transcribe(audio_f32, **kwargs)
        return str(result.get("text", "")).strip()

    def _transcribe_faster_whisper(self, audio_f32: np.ndarray) -> str:
        if self._faster_model is None:
            from faster_whisper import WhisperModel

            self._faster_model = WhisperModel(
                self._config.stt_model,
                device="cpu",
                compute_type="int8",
            )
        segments, _ = self._faster_model.transcribe(
            audio_f32,
            language=self._resolved_language(),
            vad_filter=False,
            condition_on_previous_text=False,
        )
        return " ".join(seg.text.strip() for seg in segments).strip()

    def _transcribe_openai_api(self, audio_f32: np.ndarray) -> str:
        if self._openai_client is None:
            from openai import OpenAI

            self._openai_client = OpenAI(
                base_url=self._config.stt_api_url,
                api_key=self._config.stt_api_key,
                timeout=30.0,
            )

        pcm16 = np.clip(audio_f32, -1.0, 1.0)
        pcm16 = (pcm16 * 32767.0).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self._config.sample_rate)
            wf.writeframes(pcm16.tobytes())
        buf.seek(0)
        buf.name = "audio.wav"

        kwargs: dict = {"model": self._config.stt_model, "file": buf}
        language = self._resolved_language()
        if language:
            kwargs["language"] = language
        resp = self._openai_client.audio.transcriptions.create(**kwargs)
        return str(getattr(resp, "text", "")).strip()


class AudioListener:
    """Escucha el micrófono en segundo plano, filtra con VAD local y emite solo eventos válidos."""

    def __init__(
        self,
        config: AudioConfig,
        *,
        is_speaking_fn: Callable[[], bool],
        is_paused_fn: Callable[[], bool],
        is_active_fn: Callable[[], bool],
        in_followup_fn: Callable[[], bool],
        on_event: Callable[[VoiceEvent], None],
        on_transcript: Callable[[str, bool], None] | None = None,
    ) -> None:
        self._config = config
        self._is_speaking = is_speaking_fn
        self._is_paused = is_paused_fn
        self._is_active = is_active_fn
        self._in_followup = in_followup_fn
        self._on_event = on_event
        self._on_transcript = on_transcript

        self._filter = CommandFilter(
            wake_words=config.wake_words,
            stop_words=config.stop_words,
            require_wake_word_to_stop=config.require_wake_word_to_stop,
        )
        self._stt = LocalSTT(config)
        self._queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=200)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._stream: sd.InputStream | None = None

    def update_wake_words(self, wake_words: list[str]) -> None:
        """Actualiza en caliente las palabras clave del filtro y del prompt de Whisper."""
        cleaned = [w.strip() for w in wake_words if w.strip()]
        if not cleaned:
            return
        self._config.wake_words = cleaned
        self._filter = CommandFilter(
            wake_words=cleaned,
            stop_words=self._config.stop_words,
            require_wake_word_to_stop=self._config.require_wake_word_to_stop,
        )

    def start(self) -> None:
        if not self._config.enabled:
            logger.info("Bucle de audio deshabilitado en configuración.")
            return
        if self._thread is not None and self._thread.is_alive():
            return

        self._stop_event.clear()
        block_size = int(self._config.sample_rate * 0.1)  # bloques de 100 ms

        def _audio_callback(indata: np.ndarray, frames: int, time_info, status) -> None:
            if status:
                logger.debug("Estado de audio: %s", status)
            chunk = indata[:, 0].copy()
            try:
                self._queue.put_nowait(chunk)
            except queue.Full:
                pass

        self._stream = sd.InputStream(
            samplerate=self._config.sample_rate,
            channels=1,
            dtype="float32",
            blocksize=block_size,
            device=self._config.device,
            callback=_audio_callback,
        )
        self._stream.start()
        self._thread = threading.Thread(target=self._run_loop, name="computer-audio", daemon=True)
        self._thread.start()
        self.prewarm_stt()

    def prewarm_stt(self) -> None:
        """Carga (o recarga) el modelo STT en segundo plano."""
        if not self._config.enabled:
            return
        threading.Thread(
            target=self._warmup_stt,
            name="computer-stt-warmup",
            daemon=True,
        ).start()

    def _warmup_stt(self) -> None:
        started = time.monotonic()
        self._stt.warmup()
        logger.info(
            "Modelo STT precargado (%.1fs) para evitar retraso en la primera orden.",
            time.monotonic() - started,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run_loop(self) -> None:
        sr = self._config.sample_rate
        min_samples = int(self._config.min_speech_seconds * sr)
        max_samples = int(self._config.max_speech_seconds * sr)
        # Límite duro: no cortar en medio de una frase continua solo por superar max_speech_seconds.
        hard_max_samples = int(max_samples * 2.5)
        silence_limit = self._config.silence_duration_seconds
        threshold = self._config.vad_rms_threshold
        early_silence = self._config.wake_early_flush_seconds
        early_max_speech = self._config.wake_early_max_speech_seconds
        chunk_duration = 0.1
        max_samples = max(min_samples, max_samples)

        speech_chunks: list[np.ndarray] = []
        speech_samples = 0
        last_voice_time: float | None = None
        last_voice_chunks = 0
        early_checked = False
        early_transcript = ""

        def _reset_buffer() -> None:
            nonlocal speech_chunks, speech_samples, last_voice_time
            nonlocal last_voice_chunks, early_checked, early_transcript
            speech_chunks = []
            speech_samples = 0
            last_voice_time = None
            last_voice_chunks = 0
            early_checked = False
            early_transcript = ""

        while not self._stop_event.is_set():
            try:
                chunk = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue

            # Ignorar audio mientras el TTS habla o el demonio está pausado
            if self._is_paused() or self._is_speaking():
                _reset_buffer()
                continue

            rms = float(np.sqrt(np.mean(np.square(chunk))))
            now = time.monotonic()

            if rms >= threshold:
                speech_chunks.append(chunk)
                speech_samples += chunk.size
                last_voice_time = now
                last_voice_chunks = len(speech_chunks)
                # Llegó voz nueva: cualquier transcripción temprana previa ya no sirve.
                early_checked = False
                early_transcript = ""
            elif speech_chunks:
                speech_chunks.append(chunk)
                speech_samples += chunk.size

            should_flush = False
            if speech_chunks and last_voice_time is not None:
                silence_for = now - last_voice_time

                # Respuesta rápida para "computer" a secas: a los ~0.8s de silencio
                # probamos si el segmento corto es solo la palabra clave. Si lo es, se
                # dispara ya y el resto de la orden entra por la ventana de seguimiento.
                if (
                    not early_checked
                    and early_silence > 0
                    and early_silence <= silence_for < silence_limit
                    and last_voice_chunks * chunk_duration <= early_max_speech
                ):
                    early_checked = True
                    early_segment = self._make_segment(speech_chunks, last_voice_chunks)
                    if early_segment.size >= min_samples:
                        transcript = self._transcribe_segment(early_segment)
                        if transcript:
                            event = self._parse_transcript(transcript)
                            if event is not None and event.kind == "wake_only":
                                self._emit_transcript_event(transcript, event)
                                _reset_buffer()
                                continue
                            early_transcript = transcript

                if silence_for >= silence_limit:
                    should_flush = True
                elif speech_samples >= hard_max_samples and silence_for >= max(0.35, chunk_duration):
                    # Solo cortar por duración extrema en una micro-pausa, no en medio de una palabra.
                    should_flush = True

            if should_flush:
                # Recortar silencio final (dejar ~0.2s) para transcribir más rápido y evitar alucinaciones.
                segment = self._make_segment(speech_chunks, last_voice_chunks)
                cached_transcript = early_transcript
                _reset_buffer()

                if segment.size < min_samples:
                    continue

                self._process_segment(segment, transcript=cached_transcript or None)

    @staticmethod
    def _make_segment(speech_chunks: list[np.ndarray], last_voice_chunks: int) -> np.ndarray:
        keep = min(len(speech_chunks), last_voice_chunks + 2)
        segment_chunks = speech_chunks[:keep] if keep > 0 else speech_chunks
        return np.concatenate(segment_chunks)

    def _transcribe_segment(self, segment: np.ndarray) -> str:
        try:
            return self._stt.transcribe(segment)
        except Exception as exc:
            logger.error("Error en transcripción local: %s", exc)
            return ""

    def _parse_transcript(self, transcript: str) -> VoiceEvent | None:
        return self._filter.parse(
            transcript,
            is_active=self._is_active(),
            in_followup_window=self._in_followup(),
        )

    def _emit_transcript_event(self, transcript: str, event: VoiceEvent | None) -> None:
        if self._on_transcript is not None:
            self._on_transcript(transcript, event is not None)
        if event is not None:
            self._on_event(event)

    def _process_segment(self, segment: np.ndarray, transcript: str | None = None) -> None:
        if transcript is None:
            transcript = self._transcribe_segment(segment)
        if not transcript:
            return
        event = self._parse_transcript(transcript)
        self._emit_transcript_event(transcript, event)
