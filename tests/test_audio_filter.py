import queue
import sys
import types

import numpy as np

from computer.audio import AudioListener, CommandFilter, LocalSTT, normalize_text
from computer.config import AudioConfig


def test_normalize_text_removes_accents_and_punctuation() -> None:
    assert normalize_text("¡Computer, abre Música ahora!") == "computer abre musica ahora"


def test_discards_ambient_speech_without_wake_word() -> None:
    flt = CommandFilter(wake_words=["computer", "sky dive"], stop_words=["para", "detente"])
    assert flt.parse("Hola, hoy hace buen clima", is_active=False, in_followup_window=False) is None


def test_detects_wake_word_with_command() -> None:
    flt = CommandFilter(wake_words=["computer", "sky dive"], stop_words=["para", "detente"])
    ev = flt.parse("Oye Computer, abre Safari y busca noticias", is_active=False, in_followup_window=False)
    assert ev is not None
    assert ev.kind == "command"
    assert ev.text == "abre safari y busca noticias"


def test_detects_wake_only_and_followup_window() -> None:
    flt = CommandFilter(wake_words=["computer"], stop_words=["para"])
    ev1 = flt.parse("Computer.", is_active=False, in_followup_window=False)
    assert ev1 is not None
    assert ev1.kind == "wake_only"

    ev2 = flt.parse("Cierra esa ventana", is_active=False, in_followup_window=True)
    assert ev2 is not None
    assert ev2.kind == "command"
    assert ev2.text == "cierra esa ventana"


def test_detects_stop_word_during_active_task() -> None:
    flt = CommandFilter(
        wake_words=["computer"],
        stop_words=["para", "detente", "cancelar"],
        require_wake_word_to_stop=False,
    )
    ev = flt.parse("¡Detente!", is_active=True, in_followup_window=False)
    assert ev is not None
    assert ev.kind == "stop"


def test_fuzzy_wake_word_tolerates_common_whisper_mishearings() -> None:
    flt = CommandFilter(wake_words=["computer"], stop_words=["para", "detente"])

    ev1 = flt.parse("Oye combuter, abre Safari", is_active=False, in_followup_window=False)
    assert ev1 is not None and ev1.kind == "command"
    assert ev1.text == "abre safari"

    ev2 = flt.parse("compuder", is_active=False, in_followup_window=False)
    assert ev2 is not None and ev2.kind == "wake_only"

    ev3 = flt.parse("compu ter abre el correo", is_active=False, in_followup_window=False)
    assert ev3 is not None and ev3.text == "abre el correo"

    assert flt.parse("La calculadora suma todo", is_active=False, in_followup_window=False) is None


def test_early_wake_only_flushes_before_full_silence(monkeypatch) -> None:
    cfg = AudioConfig(
        sample_rate=1000,
        vad_rms_threshold=0.01,
        silence_duration_seconds=2.4,
        min_speech_seconds=0.1,
        max_speech_seconds=30.0,
        wake_early_flush_seconds=0.8,
        wake_early_max_speech_seconds=1.6,
    )
    events = []
    transcripts = []
    listener = AudioListener(
        cfg,
        is_speaking_fn=lambda: False,
        is_paused_fn=lambda: False,
        is_active_fn=lambda: False,
        in_followup_fn=lambda: False,
        on_event=events.append,
        on_transcript=lambda text, matched: transcripts.append((text, matched)),
    )
    listener._stt.transcribe = lambda _segment: "Computer."

    voice = np.full(100, 0.5, dtype=np.float32)
    silent = np.zeros(100, dtype=np.float32)
    # 0.8s de "computer" + 0.8s de silencio: debe disparar por la vía temprana.
    chunks = [voice] * 8 + [silent] * 8

    class _FiniteQueue:
        def get(self, timeout=None):
            if not chunks:
                listener._stop_event.set()
                raise queue.Empty
            return chunks.pop(0)

    listener._queue = _FiniteQueue()
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 0.1
        return clock["t"]

    monkeypatch.setattr("computer.audio.time.monotonic", fake_monotonic)
    listener._run_loop()

    assert len(events) == 1
    assert events[0].kind == "wake_only"
    assert transcripts == [("Computer.", True)]


def test_auto_language_omits_language_and_fixed_language_is_sent(monkeypatch) -> None:
    captured: list[dict] = []

    def fake_transcribe(audio, **kwargs):
        captured.append(kwargs)
        return {"text": "hola"}

    fake_module = types.SimpleNamespace(transcribe=fake_transcribe)
    monkeypatch.setitem(sys.modules, "mlx_whisper", fake_module)
    audio = np.ones(1600, dtype=np.float32)

    stt_auto = LocalSTT(AudioConfig(language="auto"))
    assert stt_auto.transcribe(audio) == "hola"
    assert "language" not in captured[-1]

    stt_es = LocalSTT(AudioConfig(language="es"))
    assert stt_es.transcribe(audio) == "hola"
    assert captured[-1]["language"] == "es"


def test_stt_warmup_calls_backend(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_transcribe(audio):
        calls["n"] += 1
        return ""

    stt = LocalSTT(AudioConfig())
    monkeypatch.setattr(stt, "transcribe", fake_transcribe)
    stt.warmup()
    assert calls["n"] == 1


def test_mlx_transcription_does_not_send_initial_prompt(monkeypatch) -> None:
    captured: dict = {}

    def fake_transcribe(audio, **kwargs):
        captured.update(kwargs)
        return {"text": "hola"}

    fake_module = types.SimpleNamespace(transcribe=fake_transcribe)
    monkeypatch.setitem(sys.modules, "mlx_whisper", fake_module)
    stt = LocalSTT(AudioConfig())
    out = stt.transcribe(np.ones(1600, dtype=np.float32))
    assert out == "hola"
    assert "initial_prompt" not in captured
    assert "path_or_hf_repo" in captured


def test_listener_waits_natural_pause_and_does_not_cut_mid_sentence(monkeypatch) -> None:
    cfg = AudioConfig(
        sample_rate=1000,
        vad_rms_threshold=0.01,
        silence_duration_seconds=2.4,
        min_speech_seconds=0.1,
        max_speech_seconds=1.0,
        wake_early_flush_seconds=999.0,
    )
    listener = AudioListener(
        cfg,
        is_speaking_fn=lambda: False,
        is_paused_fn=lambda: False,
        is_active_fn=lambda: False,
        in_followup_fn=lambda: False,
        on_event=lambda _event: None,
    )
    recorded: list[np.ndarray] = []
    listener._process_segment = lambda segment, transcript=None: recorded.append(segment)

    voice = np.full(100, 0.5, dtype=np.float32)
    silent = np.zeros(100, dtype=np.float32)
    # 0.5s voz + pausa natural de 1.5s + 0.5s voz + 2.5s silencio final.
    chunks = [voice] * 5 + [silent] * 15 + [voice] * 5 + [silent] * 25

    class _FiniteQueue:
        def get(self, timeout=None):
            if not chunks:
                listener._stop_event.set()
                raise queue.Empty
            return chunks.pop(0)

    listener._queue = _FiniteQueue()
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        clock["t"] += 0.1
        return clock["t"]

    monkeypatch.setattr("computer.audio.time.monotonic", fake_monotonic)
    listener._run_loop()

    assert len(recorded) == 1
    # Incluye ambas partes de la frase y solo un pequeño silencio final.
    assert recorded[0].size > 2000
    assert recorded[0].size <= 2800
