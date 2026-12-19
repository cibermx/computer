"""Orquestador principal del demonio Computer Personal."""

from __future__ import annotations

import base64
import io
import logging
import queue
import re
import threading
import time
from pathlib import Path
from typing import Callable

from PIL import Image

from computer.audio import AudioListener, VoiceEvent, normalize_text
from computer.calibration import (
    TARGETS,
    CalibrationSession,
    apply_calibration,
    fit_calibration,
    now_iso,
    point_distance_px,
    target_radius_px,
)
from computer.config import ComputerConfig, ScreenConfig
from computer.context import ContextStore
from computer.hotkeys import HotkeyManager
from computer.input_control import FailsafeTriggeredError, InputController
from computer.memory import (
    append_daily_entry,
    append_memory_note,
    load_daily_memory_text,
    log_task_to_daily_memory,
    replace_memory_content,
)
from computer.overlay import ScreenOverlay
from computer.remote import (
    HidInputController,
    RemoteScreenCapturer,
    parse_remote_control_command,
)
from computer.screen import (
    MonitorGeometry,
    ScreenCapturer,
    ScreenFrame,
    build_screen_frame,
    frame_difference,
)
from computer.skills import (
    Skill,
    build_skill_content,
    extract_verified_steps,
    format_skills_index,
    get_skill,
    list_skills,
    parse_skill_command,
    save_skill,
    select_relevant_skills,
    slugify,
)
from computer.sounds import SoundEffects
from computer.state import DaemonState, StateStore
from computer.tts import MacOSTTS
from computer.vision_ai import PlannedAction, VisionAgentClient, VisionTaskSession
from computer.vault import Vault
from computer.web import open_url, web_fetch, web_search

logger = logging.getLogger(__name__)


_NON_VISUAL_TOOLS = frozenset(
    {
        "web_search",
        "web_fetch",
        "memory_append",
        "memory_update",
        "daily_memory_append",
        "daily_memory_read",
        "show_effect",
        "speak",
        "chat_write",
        "skill_list",
        "skill_read",
        "vault_list",
        "context_list",
        "context_read",
        "context_search",
        "context_write",
        "context_forget",
    }
)
_SCREEN_CHANGE_THRESHOLD = 1.5
_MAX_UNCHANGED_WAIT_SKIPS = 4


class ComputerDaemon:
    """Coordina escucha local, filtro por palabra clave, visión con IA y acciones."""

    def __init__(
        self,
        config: ComputerConfig,
        *,
        on_log: Callable[[str], None] | None = None,
        overlay: ScreenOverlay | None = None,
    ) -> None:
        self.config = config
        self.state_store = StateStore()
        self.tts = MacOSTTS(config.tts)
        self.sounds = SoundEffects(
            enabled=config.tts.chime_enabled,
            volume=config.tts.chime_volume,
            ack_sound_path=config.tts.ack_sound_path,
        )
        self.overlay = overlay or ScreenOverlay(enabled=False)
        if hasattr(self.overlay, "set_preview_max_width"):
            self.overlay.set_preview_max_width(config.remote.preview_max_width)
        self._local_screen = ScreenCapturer(config.screen)
        self._local_input = InputController(config.input_control)
        self.screen = self._local_screen
        self.input_ctrl = self._local_input
        self._remote_enabled = False
        self._remote_screen: RemoteScreenCapturer | None = None
        self._remote_input: HidInputController | None = None
        self._remote_preview_stop = threading.Event()
        self._remote_preview_thread: threading.Thread | None = None
        self.vision = VisionAgentClient(config.ai)

        self._on_log = on_log
        self._followup_until: float = 0.0
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._answer_received = threading.Event()
        self._pending_question: str | None = None
        self._last_task_trace: dict | None = None
        self._task_abort_reason: str | None = None
        self._awaiting_voice_input = False
        self._voice_input_raw = False
        self._voice_input_secret = False
        self._voice_input_queue: queue.Queue[str | None] = queue.Queue(maxsize=1)
        self._chat_enabled = False
        self._current_task_from_chat = False
        self._chat_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._chat_history: list[dict[str, str]] = []
        self.vault = Vault(
            config.vault.path,
            keychain_service=config.vault.keychain_service,
            keychain_account=config.vault.keychain_account,
        )
        self.context = ContextStore(config.context)
        self._active_thread: threading.Thread | None = None
        self._active_session: VisionTaskSession | None = None
        self._calibration_session: CalibrationSession | None = None

        self._audio = AudioListener(
            config.audio,
            is_speaking_fn=lambda: self.tts.is_speaking or self.sounds.is_playing,
            is_paused_fn=lambda: self.state_store.state == DaemonState.PAUSED,
            is_active_fn=lambda: self.state_store.state == DaemonState.ACTIVE,
            in_followup_fn=self._in_followup_window,
            on_event=self._handle_voice_event,
            on_transcript=self._handle_transcript_log,
        )
        self._hotkeys = HotkeyManager(
            config.hotkeys,
            on_kill_switch=self.emergency_stop,
            on_manual_trigger=self.trigger_manual_listen,
        )

    def _log(self, msg: str) -> None:
        logger.info(msg)
        if self._on_log is not None:
            try:
                self._on_log(msg)
            except Exception:
                pass

    @property
    def chat_mode(self) -> bool:
        return self._chat_enabled

    def set_chat_mode(self, enabled: bool) -> None:
        changed = bool(enabled) != self._chat_enabled
        self._chat_enabled = bool(enabled)
        if self._chat_enabled and changed:
            self.emit_chat(
                "system",
                "Chat abierto. Las respuestas se mostrarán por escrito y no se usará voz. "
                "Puedes pedirme acciones sobre el equipo o preguntas.",
            )

    def emit_chat(self, role: str, text: str) -> None:
        cleaned = str(text or "").strip()
        if cleaned:
            self._chat_queue.put((role, cleaned))

    def drain_chat_events(self) -> list[tuple[str, str]]:
        events: list[tuple[str, str]] = []
        while True:
            try:
                events.append(self._chat_queue.get_nowait())
            except queue.Empty:
                break
        return events

    def _append_chat_history(self, role: str, text: str) -> None:
        cleaned = " ".join(str(text or "").split())
        if not cleaned:
            return
        self._chat_history.append({"role": role, "content": cleaned[:2000]})
        if len(self._chat_history) > 20:
            self._chat_history = self._chat_history[-20:]

    def _say(self, text: str) -> None:
        """Habla por TTS, o escribe al chat si la ventana de chat está activa."""
        cleaned = " ".join(str(text or "").strip().split())
        if not cleaned:
            return
        if self._chat_enabled:
            self.emit_chat("assistant", cleaned)
            if self._current_task_from_chat:
                self._append_chat_history("assistant", cleaned)
            return
        self.tts.speak(cleaned)

    def submit_chat_message(self, text: str) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        if self._awaiting_voice_input:
            if self._voice_input_secret:
                self.emit_chat("user", "(respuesta secreta oculta)")
            else:
                self.emit_chat("user", clean)
            self._put_voice_input(clean)
            return
        self.emit_chat("user", clean)
        self.submit_command(clean, from_chat=True)

    def _in_followup_window(self) -> bool:
        return time.monotonic() < self._followup_until

    @property
    def remote_mode(self) -> bool:
        with self._lock:
            return self._remote_enabled

    def start(self) -> None:
        self._shutdown_event.clear()
        self.state_store.set_state(DaemonState.IDLE, "Esperando palabra clave")
        if self.config.remote.start_in_remote:
            try:
                self.set_remote_mode(True, announce=False)
            except Exception as exc:
                self._log(f"No se pudo activar manos remotas al iniciar: {exc}")
        self._hotkeys.start()
        self._audio.start()
        mode_label = "MANOS REMOTAS" if self._remote_enabled else "LOCAL"
        self._log(
            f"Demonio iniciado ({mode_label}). Palabras clave: "
            f"{', '.join(self.config.audio.wake_words)} | "
            f"Kill switch: {self.config.hotkeys.kill_switch}"
        )

    def stop(self) -> None:
        self._shutdown_event.set()
        self.state_store.set_state(DaemonState.STOPPING, "Deteniendo demonio")
        self._cancel_event.set()
        self._audio.stop()
        self._hotkeys.stop()
        self.tts.stop()
        self.overlay.clear_active_task()
        if self._active_thread is not None and self._active_thread.is_alive():
            self._active_thread.join(timeout=3.0)
        try:
            self.set_remote_mode(False, announce=False)
        except Exception as exc:
            logger.debug("Error cerrando manos remotas: %s", exc)

    def run_forever(self) -> None:
        self.start()
        try:
            while not self._shutdown_event.is_set():
                if (
                    self.state_store.state == DaemonState.LISTENING
                    and not self._in_followup_window()
                ):
                    self.state_store.set_state(DaemonState.IDLE, "Esperando palabra clave")
                    self.overlay.clear()
                    self.sounds.play("sleep")
                time.sleep(0.25)
        finally:
            self.stop()

    def _release_remote_inputs(self) -> None:
        if not self._remote_enabled or self._remote_input is None:
            return
        try:
            self._remote_input.release_all()
        except Exception as exc:
            logger.debug("No se pudieron liberar entradas remotas: %s", exc)

    def emergency_stop(self) -> None:
        self._log("PARADA DE EMERGENCIA activada.")
        self._followup_until = 0.0
        self._pending_question = None
        self._answer_received.clear()
        self._cancel_event.set()
        self._release_remote_inputs()
        self.tts.stop()
        self.overlay.clear()
        self.overlay.clear_active_task()
        if self.state_store.state != DaemonState.PAUSED:
            self.state_store.set_state(DaemonState.IDLE, "Detenido por emergencia")
        self.sounds.play("cancel")

    def trigger_manual_listen(self) -> None:
        if self.state_store.state == DaemonState.PAUSED:
            return
        self._followup_until = time.monotonic() + self.config.audio.followup_window_seconds
        self.state_store.set_state(DaemonState.LISTENING, "Escuchando orden...")
        self.overlay.show_status("COMPUTER · Escuchando...")
        self._log("Escucha manual activada.")
        self.sounds.play("ack")

    def toggle_pause(self) -> DaemonState:
        if self.state_store.state == DaemonState.PAUSED:
            self.state_store.set_state(DaemonState.IDLE, "Esperando palabra clave")
            self._log("Demonio reanudado.")
            return DaemonState.IDLE
        self._cancel_event.set()
        self._followup_until = 0.0
        self.tts.stop()
        self.state_store.set_state(DaemonState.PAUSED, "Pausado por el usuario")
        self._log("Demonio pausado.")
        return DaemonState.PAUSED

    def update_wake_words(self, wake_words: list[str]) -> list[str]:
        """Actualiza la palabra clave en vivo sin reiniciar el demonio."""
        cleaned = [w.strip() for w in wake_words if w.strip()]
        if not cleaned:
            raise ValueError("Debes indicar al menos una palabra clave.")
        self.config.audio.wake_words = cleaned
        self._audio.update_wake_words(cleaned)
        self._log(f"Palabras clave actualizadas: {', '.join(cleaned)}")
        return cleaned

    def update_ai_config(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> None:
        """Actualiza URL, token o modelo de la IA en vivo y reconstruye el cliente."""
        if base_url is not None and base_url.strip():
            self.config.ai.base_url = base_url.strip()
        if api_key is not None:
            self.config.ai.api_key = api_key.strip() or "local-no-key"
        if model is not None and model.strip():
            self.config.ai.model = model.strip()
        self.vision = VisionAgentClient(self.config.ai)
        self._log(
            f"Configuración de IA actualizada: {self.config.ai.base_url} "
            f"(modelo: {self.config.ai.model})"
        )

    def update_max_steps(self, max_steps: int) -> int:
        """Actualiza en vivo el límite de pasos por orden."""
        value = max(1, min(500, int(max_steps)))
        self.config.ai.max_steps_per_task = value
        self._log(f"Máximo de pasos por orden actualizado: {value}")
        return value

    def _handle_transcript_log(self, transcript: str, matched: bool) -> None:
        tag = "ACEPTADO" if matched else "ignorado"
        if self._awaiting_voice_input and self._voice_input_secret:
            self._log(f"[Audio {tag}] (respuesta secreta oculta)")
            return
        self._log(f"[Audio {tag}] {transcript}")

    def _put_voice_input(self, value: str | None) -> None:
        try:
            self._voice_input_queue.put_nowait(value)
        except queue.Full:
            pass
        except Exception:
            pass

    def _handle_voice_event(self, event: VoiceEvent) -> None:
        if self._awaiting_voice_input:
            if event.kind == "stop":
                self._put_voice_input(None)
            elif event.kind == "command":
                value = event.raw_transcript if self._voice_input_raw else event.text
                self._put_voice_input(value)
            return
        if event.kind == "stop":
            self.cancel_active_task("Orden de parada por voz")
            return
        if event.kind == "wake_only":
            self._followup_until = time.monotonic() + self.config.audio.followup_window_seconds
            self.state_store.set_state(DaemonState.LISTENING, "Esperando orden...")
            self.overlay.show_status("COMPUTER · Escuchando...")
            self.sounds.play("ack")
            return
        if event.kind == "command":
            self._followup_until = 0.0
            if self._chat_enabled:
                self.emit_chat("user", f"[voz] {event.text}")
            self.submit_command(event.text)

    def cancel_active_task(self, reason: str = "Cancelado") -> None:
        self._followup_until = 0.0
        self._pending_question = None
        self._answer_received.clear()
        self._cancel_event.set()
        self._release_remote_inputs()
        self.tts.stop()
        self._log(f"Tarea cancelada: {reason}")
        self.overlay.clear_active_task()
        if self.state_store.state != DaemonState.PAUSED:
            self.state_store.set_state(DaemonState.IDLE, "Esperando palabra clave")
        self.sounds.play("cancel")

    def _start_remote_preview(self) -> None:
        self._stop_remote_preview()
        self._remote_preview_stop = threading.Event()
        thread = threading.Thread(
            target=self._remote_preview_loop,
            args=(self._remote_preview_stop,),
            name="computer-remote-preview",
            daemon=True,
        )
        self._remote_preview_thread = thread
        thread.start()

    def _stop_remote_preview(self) -> None:
        stop_event = getattr(self, "_remote_preview_stop", None)
        if stop_event is not None:
            stop_event.set()
        thread = getattr(self, "_remote_preview_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._remote_preview_thread = None

    def _remote_preview_loop(self, stop_event: threading.Event) -> None:
        """Publica en el overlay una miniatura en vivo de lo que ve la capturadora remota."""
        while not stop_event.is_set() and self._remote_enabled:
            if not self.overlay.enabled:
                stop_event.wait(0.5)
                continue
            remote_screen = self._remote_screen
            if remote_screen is None:
                break
            try:
                frame = remote_screen.capture()
                if not stop_event.is_set():
                    self.overlay.show_preview(frame.data_uri)
            except Exception as exc:
                logger.debug("Vista previa remota no disponible: %s", exc)
            stop_event.wait(0.5)

    def _remote_system_note(self) -> str:
        return (
            "--- MODO MANOS REMOTAS ACTIVO ---\n"
            "Estás viendo mediante una capturadora la pantalla de un computador remoto y lo controlas "
            "a través de un servicio HID.\n"
            "La pantalla que observas y todas las herramientas de mouse, teclado, open_app y open_url "
            "actúan sobre el equipo remoto, no sobre el Mac local.\n"
            "Para atajos usa press_key: 'cmd' se traduce a la tecla Windows del equipo remoto "
            "(también puedes usar 'ctrl', 'alt' y 'shift').\n"
            "El arrastre (drag) no está disponible por HID remoto; usa clics, teclado o scroll.\n"
            "--- FIN MODO MANOS REMOTAS ---"
        )

    def _chat_system_note(self) -> str | None:
        if not self._chat_enabled:
            return None
        return (
            "--- MODO CHAT ACTIVO ---\n"
            "El usuario está conversando por la ventana de chat escrita; no se reproduce voz.\n"
            "Tus mensajes de speak, chat_write y el summary de done se mostrarán como texto en el chat. "
            "Responde siempre por escrito, claro y directo. Si el usuario pide que escribas algo en el chat, "
            "usa chat_write o speak con ese texto exacto.\n"
            "--- FIN MODO CHAT ---"
        )

    def _remote_prompt_note(self) -> str | None:
        """Recordatorio que se añade a cada prompt si el switch está activo y manos remotas también."""
        if not self._remote_enabled or not self.config.remote.prompt_reminder:
            return None
        return self._remote_system_note()

    def update_remote_prompt_reminder(self, enabled: bool) -> bool:
        self.config.remote.prompt_reminder = bool(enabled)
        self._log(
            "Recordatorio de manos remotas en prompts: "
            + ("activado" if self.config.remote.prompt_reminder else "desactivado")
        )
        return self.config.remote.prompt_reminder

    def reset_calibration(self) -> None:
        """Vuelve a la calibración vainilla: sin corrección de coordenadas."""
        cal = self.config.calibration
        cal.enabled = False
        cal.x_scale = 1.0
        cal.x_offset = 0.0
        cal.y_scale = 1.0
        cal.y_offset = 0.0
        cal.samples = 0
        cal.updated_at = ""
        cal.last_error_px = 0.0
        self._log("Calibración restablecida a vainilla (sin corrección de coordenadas).")

    def update_voice_language(self, language: str | None) -> str:
        raw = "" if language is None else str(language).strip().lower()
        if not raw or raw in {"auto", "automatic", "automático", "automatico"}:
            value = "auto"
        else:
            value = raw
        self.config.audio.language = value
        self._log(f"Idioma de voz actualizado: {value}")
        return value

    def update_stt_model(self, model: str) -> str:
        value = str(model or "").strip()
        if not value:
            raise ValueError("El modelo de voz no puede estar vacío.")
        self.config.audio.stt_model = value
        self.config.audio.stt_backend = "mlx"
        self._log(f"Modelo de voz actualizado: {value} (se cargará en segundo plano)")
        if hasattr(self, "_audio") and self._audio is not None:
            try:
                self._audio.prewarm_stt()
            except Exception as exc:
                logger.debug("No se pudo precargar el nuevo modelo de voz: %s", exc)
        return value

    def update_screen_max_width(self, max_width: int) -> int:
        value = max(0, int(max_width))
        self.config.screen.max_width = value
        label = "nativa" if value == 0 else f"{value} px"
        self._log(f"Resolución de captura para IA actualizada: {label}")
        return value

    def update_preview_max_width(self, width: int) -> int:
        value = max(160, min(4000, int(width)))
        self.config.remote.preview_max_width = value
        if hasattr(self.overlay, "set_preview_max_width"):
            self.overlay.set_preview_max_width(value)
        self._log(f"Tamaño de vista previa actualizado: {value} px")
        return value

    def set_remote_mode(self, enabled: bool, *, announce: bool = True) -> bool:
        """Activa o desactiva manos remotas intercambiando capturadora e inyector HID."""
        with self._lock:
            if enabled == self._remote_enabled:
                if announce:
                    if enabled:
                        self._say("Manos remotas ya están activadas.")
                    else:
                        self._say("El control local ya está activo.")
                return self._remote_enabled

            if self._active_thread is not None and self._active_thread.is_alive():
                self.cancel_active_task("Cambio entre control local y manos remotas")

            if enabled:
                remote_input = HidInputController(
                    self.config.input_control, self.config.remote
                )
                try:
                    remote_input.check_connection()
                except Exception:
                    remote_input.close()
                    raise
                remote_screen = RemoteScreenCapturer(self.config.screen, self.config.remote)
                try:
                    remote_screen.start()
                except Exception:
                    remote_input.close()
                    raise

                self._remote_input = remote_input
                self._remote_screen = remote_screen
                self.input_ctrl = remote_input
                self.screen = remote_screen
                self._remote_enabled = True
                self._start_remote_preview()
                self._log(
                    "MANOS REMOTAS activadas: capturadora "
                    f"{self.config.remote.capture_resolution} "
                    f"(dispositivo {self.config.remote.capture_device}) + HID "
                    f"{self.config.remote.hid_base_url}"
                )
                self.overlay.show_status("COMPUTER · Manos remotas activadas")
                self.sounds.play("confirm")
                if announce:
                    self._say("Manos remotas activadas.")
            else:
                remote_input = self._remote_input
                remote_screen = self._remote_screen
                self._remote_input = None
                self._remote_screen = None
                self._remote_enabled = False
                self._stop_remote_preview()
                self.overlay.clear_preview()
                self.screen = self._local_screen
                self.input_ctrl = self._local_input

                if remote_input is not None:
                    try:
                        remote_input.release_all()
                    except Exception as exc:
                        logger.debug("No se pudieron liberar entradas remotas: %s", exc)
                    try:
                        remote_input.close()
                    except Exception:
                        pass
                if remote_screen is not None:
                    try:
                        remote_screen.stop()
                    except Exception as exc:
                        logger.debug("Error deteniendo capturadora remota: %s", exc)

                self._log("Modo local restaurado.")
                self.overlay.show_status("COMPUTER · Control local restaurado")
                self.sounds.play("ack")
                if announce:
                    self._say("Control local restaurado.")
            return self._remote_enabled

    def toggle_remote_mode(self) -> bool:
        try:
            return self.set_remote_mode(not self._remote_enabled, announce=True)
        except Exception as exc:
            self._log(f"No se pudo cambiar el modo de manos remotas: {exc}")
            self.overlay.show_status("COMPUTER · Error en manos remotas")
            self.sounds.play("cancel")
            self._say("No pude activar manos remotas.")
            return self._remote_enabled

    def _handle_remote_control_command(self, kind: str) -> None:
        try:
            if kind == "toggle":
                self.set_remote_mode(not self._remote_enabled, announce=True)
            elif kind == "remote":
                self.set_remote_mode(True, announce=True)
            else:
                self.set_remote_mode(False, announce=True)
        except Exception as exc:
            self._log(f"No se pudo cambiar el modo de manos remotas: {exc}")
            self.overlay.show_status("COMPUTER · Error en manos remotas")
            self.sounds.play("cancel")
            self._say("No pude activar manos remotas.")

    def _ask_voice_input(
        self,
        question: str,
        *,
        task_label: str = "Crear skill",
        timeout: float | None = None,
        raw: bool = False,
        secret: bool = False,
    ) -> str | None:
        """Pregunta algo por voz y deja el micrófono abierto para capturar la respuesta."""
        wait_window = (
            max(1.0, float(self.config.audio.followup_window_seconds))
            if timeout is None
            else max(0.5, float(timeout))
        )
        while True:
            try:
                self._voice_input_queue.get_nowait()
            except queue.Empty:
                break
        self._awaiting_voice_input = True
        self._voice_input_raw = raw
        self._voice_input_secret = secret
        self.overlay.set_active_task(
            task_label, step=0, max_steps=0, detail="Esperando tu respuesta…"
        )
        self.overlay.show_status("COMPUTER · Esperando respuesta...")
        try:
            if question:
                self._say(question)
                self._wait_for_tts_if_speaking()
            if self._cancel_event.is_set() or self._shutdown_event.is_set():
                return None
            self._followup_until = time.monotonic() + wait_window
            deadline = time.monotonic() + wait_window
            while time.monotonic() < deadline:
                if self._cancel_event.is_set() or self._shutdown_event.is_set():
                    return None
                try:
                    return self._voice_input_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
            return None
        finally:
            self._awaiting_voice_input = False
            self._voice_input_raw = False
            self._voice_input_secret = False
            self._followup_until = 0.0
            self.overlay.clear_active_task()
            self.overlay.show_status("")

    def _start_skill_creation(self, suggested_name: str | None) -> None:
        if not self.config.skills.enabled:
            self._log("Sistema de skills deshabilitado en configuración.")
            self._say("El sistema de skills está deshabilitado.")
            return
        trace = self._last_task_trace
        if not trace or not trace.get("success"):
            self._log("No hay una tarea exitosa reciente para convertir en skill.")
            self._say("No tengo una tarea exitosa reciente para convertir en skill.")
            return
        with self._lock:
            if self._active_thread is not None and self._active_thread.is_alive():
                self._log("No se puede convertir en skill mientras hay una tarea activa.")
                self._say("Termina la tarea actual antes de convertirla en skill.")
                return
        threading.Thread(
            target=self._skill_creation_worker,
            args=(dict(trace), suggested_name),
            name="computer-skill-create",
            daemon=True,
        ).start()

    def _skill_creation_worker(self, trace: dict, suggested_name: str | None) -> None:
        try:
            self._create_skill_from_trace(trace, suggested_name)
        except Exception as exc:
            logger.error("Error creando skill: %s", exc)
            self._log(f"Error creando skill: {exc}")
            self._say("Ocurrió un error al crear la skill.")

    def _create_skill_from_trace(
        self,
        trace: dict,
        suggested_name: str | None,
    ) -> Skill | None:
        verified_steps = extract_verified_steps(list(trace.get("steps") or []))
        goal = str(trace.get("goal") or "Tarea").strip() or "Tarea"
        if not verified_steps:
            self._log("La última tarea no tiene pasos exitosos convertibles en skill.")
            self._say("No encontré pasos exitosos para guardar en la skill.")
            return None
        content = build_skill_content(goal, verified_steps)

        name = " ".join(str(suggested_name or "").split()).strip(" .,;:")
        if not name:
            answer = self._ask_voice_input("¿Cómo se llama la skill?")
            if not answer:
                self._log("No se recibió el nombre de la skill.")
                self._say("No recibí el nombre. No guardé la skill.")
                return None
            name = " ".join(answer.split()).strip(" .,;:")
        if not name or len(name) < 2 or not slugify(name):
            self._log(f"Nombre de skill inválido: {name!r}")
            self._say("El nombre de la skill no es válido.")
            return None
        name = name[:80].strip()

        existing = get_skill(self.config.skills.dir, name)
        if existing is not None and existing.slug == slugify(name):
            answer = self._ask_voice_input(
                f"Ya existe la skill {name}. ¿La reemplazo?",
                task_label="Crear skill",
            )
            yes_words = {
                "si",
                "s",
                "yes",
                "claro",
                "dale",
                "ok",
                "reemplaza",
                "reemplazar",
                "confirmo",
                "actualiza",
                "actualizar",
            }
            if not answer or normalize_text(answer) not in yes_words:
                self._log(f"Creación de skill cancelada: ya existía {name}.")
                self._say("No reemplacé la skill.")
                return None

        skill = save_skill(
            self.config.skills.dir,
            name=name,
            description=goal,
            content=content,
            triggers=[goal],
            source_goal=goal,
            overwrite=True,
        )
        self._log(
            f"Skill guardada: {skill.name} ({skill.slug}) con "
            f"{len(verified_steps)} pasos exitosos en {skill.path}"
        )
        self.overlay.show_effect("checkmark", label="Skill guardada", duration_s=1.8)
        self._say(f"Skill guardada: {skill.name}.")
        return skill

    @staticmethod
    def _clean_spoken_secret(text: str) -> str:
        raw = (text or "").strip().strip('"').strip("'")
        raw = re.sub(
            r"^(?:(?:la|el|mi)\s+)?(?:usuario|username|contraseña|contrasena|password|clave)\s+(?:es\s+)?",
            "",
            raw,
            flags=re.IGNORECASE,
        )
        raw = re.sub(r"^es\s+", "", raw, flags=re.IGNORECASE)
        if raw.endswith(".") and not raw.endswith(".."):
            raw = raw[:-1]
        return raw.strip()

    def _abort_missing_credentials(self, entry_name: str) -> str:
        self._task_abort_reason = "Credenciales no proporcionadas por el usuario"
        self._log(f"Sin credenciales para '{entry_name}'; se termina la tarea.")
        self._say("No recibí las credenciales. Termino la tarea.")
        return "ERROR: el usuario no proporcionó credenciales. La tarea se termina."

    def _request_credentials(self, entry_name: str, reason: str) -> str:
        if not self.config.vault.enabled:
            return "ERROR: el vault está deshabilitado en configuración."
        clean_entry = " ".join(entry_name.split()).strip() or "principal"
        try:
            existing = self.vault.get_entry(clean_entry, allow_missing_file=True)
        except Exception as exc:
            return f"ERROR al consultar el vault: {exc}"
        if existing is not None:
            real_name, entry = existing
            return (
                f"Ya existe una credencial guardada en el vault para '{real_name}' "
                f"(usuario: {entry.get('username', '')}). "
                "Usa vault_type para escribir el usuario y la contraseña."
            )

        details = f" para {reason}" if reason else ""
        username_raw = self._ask_voice_input(
            f"Voy a pedirte credenciales{details} para {clean_entry}. "
            "¿Cuál es el usuario? Di solo el usuario.",
            task_label=f"Credenciales: {clean_entry}",
            raw=True,
        )
        if username_raw is None:
            return self._abort_missing_credentials(clean_entry)
        username = self._clean_spoken_secret(username_raw)
        if not username or normalize_text(username) in {"no", "cancelar", "cancela", "nada", "ninguno", "mejor no"}:
            return self._abort_missing_credentials(clean_entry)

        password_raw = self._ask_voice_input(
            f"Ahora di solo la contraseña para {clean_entry}.",
            task_label=f"Credenciales: {clean_entry}",
            raw=True,
            secret=True,
        )
        if password_raw is None:
            return self._abort_missing_credentials(clean_entry)
        password = self._clean_spoken_secret(password_raw)
        if not password or normalize_text(password_raw) in {
            "no",
            "cancelar",
            "cancela",
            "nada",
            "mejor no",
        }:
            return self._abort_missing_credentials(clean_entry)

        try:
            saved = self.vault.set_entry(
                clean_entry,
                username=username,
                password=password,
                note=reason,
            )
        except Exception as exc:
            self._log(f"Error guardando credencial '{clean_entry}' en el vault: {exc}")
            self._say("No pude guardar la credencial en el vault.")
            return f"ERROR al guardar credencial en el vault: {exc}"
        self._log(f"Credencial '{saved['name']}' guardada cifrada en el vault.")
        self._say(f"Credenciales guardadas para {saved['name']}.")
        return (
            f"Credenciales guardadas de forma cifrada en el vault como '{saved['name']}' "
            f"(usuario: {saved['username']}). Ya puedes usar vault_type."
        )

    def _calibrate_point(self, x: float, y: float) -> tuple[float, float]:
        return apply_calibration(x, y, self.config.calibration)

    def _locate_in_px_box(
        self,
        img: Image.Image,
        box: tuple[int, int, int, int],
        target: str,
    ) -> tuple[float, float] | None:
        """Recorta una caja en píxeles, la amplía y devuelve el punto en [0,1000] global."""
        iw, ih = img.size
        x0, y0, x1, y1 = box
        x0 = max(0, min(iw - 1, x0))
        y0 = max(0, min(ih - 1, y0))
        x1 = max(x0 + 1, min(iw, x1))
        y1 = max(y0 + 1, min(ih, y1))
        crop = img.crop((x0, y0, x1, y1))
        cw, ch = crop.size
        long_side = max(cw, ch)
        if long_side < 1600:
            scale = min(3.0, 1600.0 / float(long_side))
        elif long_side > 2200:
            scale = 2200.0 / float(long_side)
        else:
            scale = 1.0
        if scale != 1.0:
            crop = crop.resize(
                (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                Image.Resampling.LANCZOS,
            )
        crop_cfg = ScreenConfig(
            monitor_index=0,
            max_width=0,
            image_format="jpeg",
            jpeg_quality=88,
        )
        crop_frame = build_screen_frame(
            crop, crop_cfg, MonitorGeometry(0, 0, crop.width, crop.height)
        )
        description = f"En este recorte ampliado de la pantalla, localiza el centro de: {target}"
        point = self.vision.estimate_point(crop_frame, description)
        if point is None:
            return None
        cx, cy = point
        full_x = (x0 + (cx / 1000.0) * (x1 - x0)) / float(iw) * 1000.0
        full_y = (y0 + (cy / 1000.0) * (y1 - y0)) / float(ih) * 1000.0
        return max(0.0, min(1000.0, full_x)), max(0.0, min(1000.0, full_y))

    def _zoom_locate(
        self, frame: ScreenFrame | None, args: dict
    ) -> tuple[str, tuple[float, float] | None]:
        """Recorta una región, la amplía y pide a la IA un punto dentro del recorte."""
        if frame is None:
            return "ERROR: no hay captura de pantalla disponible para zoom.", None
        try:
            rx = float(args.get("region_x", 0))
            ry = float(args.get("region_y", 0))
            rw = float(args.get("region_width", 300))
            rh = float(args.get("region_height", 300))
        except Exception:
            return "ERROR: región de zoom inválida.", None
        rx = max(0.0, min(1000.0, rx))
        ry = max(0.0, min(1000.0, ry))
        rw = min(rw, 1000.0 - rx)
        rh = min(rh, 1000.0 - ry)
        if rw < 8.0 or rh < 8.0:
            return "ERROR: la región de zoom es demasiado pequeña.", None
        target = str(args.get("target", "")).strip() or "el elemento solicitado"
        try:
            raw_b64 = frame.data_uri.split(",", 1)[1]
            raw = base64.b64decode(raw_b64)
            img = Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception as exc:
            return f"ERROR al decodificar la captura para zoom: {exc}", None
        iw, ih = img.size
        if iw <= 0 or ih <= 0:
            return "ERROR: captura vacía para zoom.", None
        x0 = int(round(rx / 1000.0 * iw))
        y0 = int(round(ry / 1000.0 * ih))
        x1 = int(round((rx + rw) / 1000.0 * iw))
        y1 = int(round((ry + rh) / 1000.0 * ih))
        # Margen de contexto alrededor de la región inicial
        mx = max(16, int(round((x1 - x0) * 0.06)))
        my = max(16, int(round((y1 - y0) * 0.06)))
        box = (max(0, x0 - mx), max(0, y0 - my), min(iw, x1 + mx), min(ih, y1 + my))
        try:
            point = self._locate_in_px_box(img, box, target)
        except Exception as exc:
            return f"ERROR al consultar la IA para zoom: {exc}", None
        if point is not None:
            return (
                f"Punto localizado con zoom: x={point[0]:.1f}, y={point[1]:.1f} "
                f"(normalizado [0,1000]). Recorte usado: ({rx:.0f},{ry:.0f},{rw:.0f},{rh:.0f}).",
                point,
            )

        # Cámara virtual: si el recorte inicial no contiene el objetivo, recorrer la pantalla
        # por mosaicos solapados 3x3 y buscar en cada uno.
        auto_pan = bool(args.get("auto_pan", True))
        if auto_pan:
            cols = rows = 3
            overlap = 0.2
            tile_w = 1000.0 / (1.0 + (cols - 1) * (1.0 - overlap))
            tile_h = 1000.0 / (1.0 + (rows - 1) * (1.0 - overlap))
            step_x = tile_w * (1.0 - overlap)
            step_y = tile_h * (1.0 - overlap)
            self._log(f"Zoom: {target!r} no apareció en el recorte; escaneando por mosaicos...")
            total_tiles = cols * rows
            tile_idx = 0
            for row in range(rows):
                for col in range(cols):
                    tile_idx += 1
                    tx = col * step_x
                    ty = row * step_y
                    tw = min(tile_w, 1000.0 - tx)
                    th = min(tile_h, 1000.0 - ty)
                    tbox = (
                        int(round(tx / 1000.0 * iw)),
                        int(round(ty / 1000.0 * ih)),
                        int(round((tx + tw) / 1000.0 * iw)),
                        int(round((ty + th) / 1000.0 * ih)),
                    )
                    try:
                        tpoint = self._locate_in_px_box(img, tbox, target)
                    except Exception:
                        continue
                    if tpoint is not None:
                        return (
                            f"Punto localizado con zoom (mosaico {tile_idx}/{total_tiles}): "
                            f"x={tpoint[0]:.1f}, y={tpoint[1]:.1f} (normalizado [0,1000]). "
                            f"Recorte usado: ({tx:.0f},{ty:.0f},{tw:.0f},{th:.0f}).",
                            tpoint,
                        )
            return (
                f"ERROR: la IA no pudo localizar {target!r} tras escanear la pantalla por mosaicos."
            ), None
        return f"ERROR: la IA no pudo localizar {target!r} en el recorte.", None

    def start_auto_calibration(self) -> tuple[CalibrationSession | None, str]:
        """Inicia el juego de calibración de coordenadas en la pantalla local."""
        with self._lock:
            if self._active_thread is not None and self._active_thread.is_alive():
                return None, "Termina la tarea actual antes de calibrar."
        if self._remote_enabled:
            return None, "Desactiva manos remotas antes de calibrar (se calibra la pantalla local)."
        current = self._calibration_session
        if current is not None and current.snapshot().get("active"):
            return current, ""
        session = CalibrationSession(len(TARGETS))
        self._calibration_session = session
        threading.Thread(
            target=self._calibration_worker,
            args=(session,),
            name="computer-calibration",
            daemon=True,
        ).start()
        return session, ""

    def _calibration_worker(self, session: CalibrationSession) -> None:
        samples: list[tuple[float, float, float, float]] = []
        hits = 0
        total = len(TARGETS)
        try:
            # Dar tiempo a que la ventana fullscreen aparezca y se pinte antes de capturar.
            time.sleep(1.0)
            last_width, last_height = 1, 1
            for idx, (label, tx, ty) in enumerate(TARGETS):
                if self._cancel_event.is_set() or self._shutdown_event.is_set():
                    raise RuntimeError("cancelado")
                session.update(
                    active=True,
                    done=False,
                    index=idx,
                    total=total,
                    label=label,
                    target_x=tx,
                    target_y=ty,
                    hit=None,
                    message="Capturando pantalla...",
                )
                time.sleep(0.6)
                frame = self.screen.capture()
                last_width = frame.geometry.width
                last_height = frame.geometry.height
                session.update(message="Consultando coordenadas a la IA...")
                point = self.vision.estimate_point(
                    frame,
                    "Hay un único botón circular dorado grande con la palabra TOCA en el centro",
                )
                if point is None:
                    raise RuntimeError("la IA no devolvió coordenadas válidas")
                ax, ay = point
                dist = point_distance_px(ax, ay, tx, ty, last_width, last_height)
                radius = target_radius_px(last_width, last_height)
                hit = dist <= radius
                if hit:
                    hits += 1
                samples.append((tx, ty, ax, ay))
                msg = (
                    f"IA: ({ax:.0f}, {ay:.0f}) · error {dist:.0f}px · "
                    + ("¡TOCADO!" if hit else "falló")
                )
                session.update(hit=hit, hits=hits, message=msg)
                self._log(f"[Calibración {idx + 1}/{total}] {label}: {msg}")
                try:
                    self.input_ctrl.click(
                        frame.geometry,
                        x=ax,
                        y=ay,
                        button="left",
                        clicks=1,
                    )
                except Exception as exc:
                    logger.debug("No se pudo ejecutar clic de calibración: %s", exc)
                time.sleep(0.8)

            fit = fit_calibration(samples, last_width, last_height)
            if fit.accepted:
                cal = self.config.calibration
                cal.enabled = True
                cal.x_scale = fit.x_scale
                cal.x_offset = fit.x_offset
                cal.y_scale = fit.y_scale
                cal.y_offset = fit.y_offset
                cal.samples = len(samples)
                cal.updated_at = now_iso()
                cal.last_error_px = fit.mean_error_after_px
                summary = (
                    f"Aciertos {hits}/{total} · error medio {fit.mean_error_before_px:.0f}px → "
                    f"{fit.mean_error_after_px:.0f}px. Corrección guardada."
                )
                self._log(f"Calibración aplicada: {summary} (x{fit.x_scale:.3f}+{fit.x_offset:.1f}, y{fit.y_scale:.3f}+{fit.y_offset:.1f})")
                session.update(done=True, success=True, summary=summary, message=summary)
            else:
                summary = (
                    f"Aciertos {hits}/{total} · error medio {fit.mean_error_before_px:.0f}px → "
                    f"{fit.mean_error_after_px:.0f}px. No se aplicó: {fit.reason}."
                )
                self._log(f"Calibración descartada: {summary}")
                session.update(done=True, success=False, summary=summary, message=summary)
        except Exception as exc:
            summary = f"Calibración fallida: {exc}"
            self._log(summary)
            session.update(done=True, success=False, summary=summary, message=summary)
        finally:
            time.sleep(2.5)
            session.update(active=False)
            if self._calibration_session is session:
                self._calibration_session = None

    def _build_context_note(self, goal: str) -> str | None:
        if not self.config.context.enabled:
            return None
        try:
            return self.context.build_prompt_note(goal)
        except Exception as exc:
            logger.debug("No se pudo construir la memoria contextual: %s", exc)
            return None

    def _build_skills_note(self, goal: str) -> str | None:
        if not self.config.skills.enabled:
            return None
        try:
            skills = list_skills(self.config.skills.dir)
        except Exception as exc:
            logger.debug("No se pudieron leer las skills: %s", exc)
            return None
        if not skills:
            return None
        lines = [
            "--- SKILLS DISPONIBLES ---",
            "Tienes estas skills guardadas (procedimientos verificados de tareas anteriores):",
            format_skills_index(skills),
            "Si alguna aplica, usa skill_read con su slug o nombre antes de improvisar.",
        ]
        if self.config.skills.auto_inject:
            for skill in select_relevant_skills(skills, goal, limit=2):
                lines.append(
                    f"\n--- SKILL SUGERIDA: {skill.name} ---\n"
                    f"{skill.content.strip()}\n"
                    "--- FIN SKILL SUGERIDA ---"
                )
        lines.append("--- FIN SKILLS DISPONIBLES ---")
        return "\n".join(lines)

    def submit_command(self, command: str, *, from_chat: bool = False) -> None:
        text = command.strip()
        if not text:
            return

        if self._awaiting_voice_input:
            self._put_voice_input(text)
            return

        remote_command = parse_remote_control_command(text)
        if remote_command is not None:
            self._handle_remote_control_command(remote_command)
            return

        skill_command = parse_skill_command(text)
        if skill_command is not None:
            _matched, suggested_name = skill_command
            self._start_skill_creation(suggested_name)
            return

        with self._lock:
            # Si ya hay una tarea activa, inyectar actualización en la sesión actual
            if (
                self._active_thread is not None
                and self._active_thread.is_alive()
                and self._active_session is not None
            ):
                if from_chat:
                    self._append_chat_history("user", text)
                    self._current_task_from_chat = True
                self._active_session.inject_user_update(text)
                self._answer_received.set()
                self._log(f"Actualización enviada a tarea activa: {text}")
                return

            self._cancel_event.clear()
            self._active_thread = threading.Thread(
                target=self._run_vision_loop,
                args=(text,),
                kwargs={"from_chat": from_chat},
                name="computer-vision-loop",
                daemon=True,
            )
            self._active_thread.start()

    def run_once(self, command: str) -> None:
        """Ejecuta una sola orden en primer plano (útil para `computer once`)."""
        self._cancel_event.clear()
        self._hotkeys.start()
        activated_remote = False
        if self.config.remote.start_in_remote and not self._remote_enabled:
            try:
                self.set_remote_mode(True, announce=False)
                activated_remote = True
            except Exception as exc:
                self._log(f"No se pudo activar manos remotas: {exc}")
        try:
            self._run_vision_loop(command)
            if not self._cancel_event.is_set():
                self.tts.wait_until_done(timeout=15.0)
        finally:
            self._hotkeys.stop()
            self.tts.stop()
            if activated_remote:
                try:
                    self.set_remote_mode(False, announce=False)
                except Exception:
                    pass

    def _run_vision_loop(self, goal: str, *, from_chat: bool = False) -> None:
        self.state_store.set_state(DaemonState.ACTIVE, f"Ejecutando: {goal[:60]}")
        self.overlay.show_status(f"COMPUTER · {goal[:55]}")
        self._log(f"Iniciando monitoreo activo con IA: {goal}")
        self.sounds.play("confirm")

        self._current_task_from_chat = bool(from_chat)
        chat_history: list[dict[str, str]] | None = None
        if from_chat:
            chat_history = list(self._chat_history)
            self._append_chat_history("user", goal)

        skills_note = self._build_skills_note(goal)
        context_note = self._build_context_note(goal)

        zoom_hint = (
            "Para objetivos pequeños o difíciles de acertar (celdas, botones pequeños, iconos), "
            "usa zoom_locate/zoom_click con una región aproximada en lugar de click directo. "
            "Después de un clic importante, verifica que la pantalla cambió."
        )

        def _combined_system_note() -> str | None:
            parts: list[str] = [zoom_hint]
            chat_note = self._chat_system_note()
            if chat_note:
                parts.append(chat_note)
            remote_note = self._remote_prompt_note()
            if remote_note:
                parts.append(remote_note)
            if context_note:
                parts.append(context_note)
            if skills_note:
                parts.append(skills_note)
            return "\n\n".join(parts) if parts else None

        session = self.vision.create_session(
            goal,
            extra_system_note_fn=_combined_system_note,
            conversation_history=chat_history,
        )
        with self._lock:
            self._active_session = session

        max_steps = self.config.ai.max_steps_per_task
        base_interval = self.config.ai.loop_interval_seconds
        self.overlay.set_active_task(
            goal, step=0, max_steps=max_steps, detail="Preparando tarea…"
        )
        self._pending_question = None
        self._answer_received.clear()
        self._task_abort_reason = None
        executed_actions: list[str] = []
        trace_steps: list[dict] = []
        task_succeeded = False
        final_outcome = "Completado"
        last_frame: ScreenFrame | None = None
        skip_next_capture = False
        waiting_for_change = False
        unchanged_skips = 0
        last_wait_seconds = base_interval

        try:
            for step_idx in range(1, max_steps + 1):
                if self._cancel_event.is_set() or self._shutdown_event.is_set():
                    final_outcome = "Cancelado"
                    break

                frame_for_ai: ScreenFrame | None
                if skip_next_capture and last_frame is not None:
                    frame_for_ai = None
                    self.overlay.set_active_task(
                        goal,
                        step=step_idx,
                        max_steps=max_steps,
                        detail="Continuando con resultado de herramientas…",
                    )
                    self._log(f"[Paso {step_idx}/{max_steps}] Sin captura (continuación de herramientas) -> IA")
                else:
                    self.overlay.set_active_task(
                        goal,
                        step=step_idx,
                        max_steps=max_steps,
                        detail="Capturando pantalla…",
                    )
                    captured = self.screen.capture()
                    if waiting_for_change and last_frame is not None:
                        diff = frame_difference(last_frame, captured)
                        if diff < _SCREEN_CHANGE_THRESHOLD and unchanged_skips < _MAX_UNCHANGED_WAIT_SKIPS:
                            unchanged_skips += 1
                            self._log(
                                f"[Monitoreo] Pantalla sin cambios (diff={diff:.2f}, "
                                f"omisión {unchanged_skips}/{_MAX_UNCHANGED_WAIT_SKIPS}); esperando..."
                            )
                            self.overlay.set_active_task(
                                goal,
                                step=step_idx,
                                max_steps=max_steps,
                                detail="Esperando cambio en pantalla…",
                            )
                            self._interruptible_sleep(last_wait_seconds)
                            continue
                    unchanged_skips = 0
                    last_frame = captured
                    frame_for_ai = captured
                    self._log(
                        f"[Paso {step_idx}/{max_steps}] Captura {captured.image_width}x{captured.image_height} -> IA"
                    )

                skip_next_capture = False
                waiting_for_change = False

                self.overlay.set_active_task(
                    goal,
                    step=step_idx,
                    max_steps=max_steps,
                    detail="Pensando siguiente acción…",
                )
                result = session.step(frame_for_ai)
                if result.text:
                    self._log(f"[IA] {result.text}")
                    if self._chat_enabled:
                        self.emit_chat("assistant", result.text)
                        if self._current_task_from_chat:
                            self._append_chat_history("assistant", result.text)

                if not result.actions:
                    self._log("La IA no devolvió acciones; esperando siguiente ciclo.")
                    self.overlay.set_active_task(
                        goal,
                        step=step_idx,
                        max_steps=max_steps,
                        detail=f"Esperando {base_interval:.1f}s…",
                    )
                    self._interruptible_sleep(base_interval)
                    continue

                finished = False
                custom_wait: float | None = None
                action_names: list[str] = []

                total_actions = len(result.actions)
                for action_idx, action in enumerate(result.actions, start=1):
                    if self._cancel_event.is_set() or self._shutdown_event.is_set():
                        final_outcome = "Cancelado"
                        break
                    action_detail = f"Ejecutando {action.name}…"
                    if total_actions > 1:
                        action_detail = f"Ejecutando {action.name} ({action_idx}/{total_actions})…"
                    self.overlay.set_active_task(
                        goal,
                        step=step_idx,
                        max_steps=max_steps,
                        detail=action_detail,
                    )
                    # Asegurar geometría válida si una acción visual llegara tras un paso sin captura
                    active_frame = last_frame or self.screen.capture()
                    last_frame = active_frame
                    output, is_done, wait_sec = self._execute_action(action, active_frame)
                    trace_steps.append(
                        {
                            "name": action.name,
                            "arguments": dict(action.arguments),
                            "output": output,
                        }
                    )
                    session.record_tool_result(action.call_id, output)
                    self._log(f"  -> {action.name}: {output}")
                    if self._chat_enabled:
                        self.emit_chat("tool", f"{action.name}: {output[:500]}")
                    action_names.append(action.name)
                    if action.name == "done":
                        final_outcome = str(action.arguments.get("summary", "")).strip() or "Finalizado"
                    elif action.name != "wait":
                        executed_actions.append(f"{action.name}: {output[:80]}")
                    if self._task_abort_reason:
                        break
                    if is_done:
                        finished = True
                        break
                    if wait_sec is not None:
                        custom_wait = wait_sec

                if self._task_abort_reason:
                    final_outcome = self._task_abort_reason
                    break
                if finished:
                    task_succeeded = True
                    break

                # Si COMPUTER preguntó algo, mantener el micrófono abierto y esperar la respuesta
                # sin exigir la palabra clave; la respuesta se inyecta en esta misma sesión.
                if self._pending_question:
                    answered = self._wait_for_user_answer(goal, step_idx, max_steps)
                    self._pending_question = None
                    if not answered:
                        if self._cancel_event.is_set() or self._shutdown_event.is_set():
                            final_outcome = "Cancelado"
                        else:
                            final_outcome = "Sin respuesta del usuario"
                        break
                    skip_next_capture = False
                    waiting_for_change = False
                    continue

                # Si todas las acciones fueron no visuales (web/memoria/etc.), omitir captura en el siguiente paso
                if action_names and all(n in _NON_VISUAL_TOOLS for n in action_names):
                    skip_next_capture = True
                elif action_names == ["wait"]:
                    waiting_for_change = True
                    last_wait_seconds = custom_wait if custom_wait is not None else base_interval

                wait_seconds = custom_wait if custom_wait is not None else base_interval
                self.overlay.set_active_task(
                    goal,
                    step=step_idx,
                    max_steps=max_steps,
                    detail=f"Esperando {wait_seconds:.1f}s antes del siguiente paso…",
                )
                # Esperar si COMPUTER aún está hablando para no reintentar visión encima del audio
                self._wait_for_tts_if_speaking()
                self._interruptible_sleep(wait_seconds)
            else:
                final_outcome = f"Límite de {max_steps} pasos alcanzado"
                self._log(f"Se alcanzó el límite máximo de {max_steps} pasos.")
                self._say("Alcancé el límite de pasos para esta orden.")

        except FailsafeTriggeredError as exc:
            final_outcome = "Parada de emergencia"
            self._log(str(exc))
            self._say("Parada de emergencia activada.")
        except Exception as exc:
            final_outcome = f"Error: {exc}"
            self._log(f"Error en bucle de visión: {exc}")
            self._say("Ocurrió un error al consultar la inteligencia artificial.")
        finally:
            self._last_task_trace = {
                "goal": goal,
                "steps": list(trace_steps),
                "success": bool(task_succeeded),
                "summary": final_outcome,
                "timestamp": time.monotonic(),
            }
            try:
                log_task_to_daily_memory(
                    Path(self.config.ai.daily_memory_dir),
                    goal=goal,
                    actions=executed_actions,
                    outcome=final_outcome,
                )
            except Exception as exc:
                logger.debug("No se pudo registrar en memoria diaria: %s", exc)
            if self.config.context.enabled:
                try:
                    self.context.append_episode(
                        goal=goal,
                        outcome=final_outcome,
                        actions=executed_actions,
                        success=task_succeeded,
                    )
                except Exception as exc:
                    logger.debug("No se pudo registrar episodio contextual: %s", exc)
            with self._lock:
                self._active_session = None
            self._pending_question = None
            self._task_abort_reason = None
            self._current_task_from_chat = False
            self._answer_received.clear()
            self._followup_until = 0.0
            if (
                not self._shutdown_event.is_set()
                and self.state_store.state != DaemonState.PAUSED
            ):
                self.state_store.set_state(DaemonState.IDLE, "Esperando palabra clave")
            self.overlay.show_status("")
            self.overlay.clear_active_task()

    def _execute_action(
        self, action: PlannedAction, frame
    ) -> tuple[str, bool, float | None]:
        """Ejecuta una herramienta solicitada por la IA.

        Retorna `(resultado_texto, tarea_terminada, segundos_espera_opcional)`.
        """
        args = action.arguments
        name = action.name

        if name == "memory_append":
            out = append_memory_note(
                Path(self.config.ai.memory_path),
                note=str(args.get("note", "")),
                category=str(args.get("category", "Notas")),
            )
            return out, False, 0.0

        if name == "memory_update":
            out = replace_memory_content(
                Path(self.config.ai.memory_path),
                content=str(args.get("content", "")),
            )
            return out, False, 0.0

        if name == "daily_memory_append":
            out = append_daily_entry(
                Path(self.config.ai.daily_memory_dir),
                entry=str(args.get("note", "")),
            )
            return out, False, 0.0

        if name == "daily_memory_read":
            date_str = str(args.get("date", "")).strip() or None
            text = load_daily_memory_text(Path(self.config.ai.daily_memory_dir), date_str=date_str)
            return text or "No hay registros diarios para esa fecha.", False, 0.0

        if name == "web_search":
            q = str(args.get("query", ""))
            self.overlay.show_status(f"COMPUTER · Buscando: {q[:40]}")
            out = web_search(
                query=q,
                max_results=int(args.get("max_results", 5)),
            )
            return out, False, 0.0

        if name == "web_fetch":
            self.overlay.show_status("COMPUTER · Leyendo página web...")
            out = web_fetch(
                url=str(args.get("url", "")),
                max_chars=int(args.get("max_chars", 6000)),
            )
            return out, False, 0.0

        if name == "open_url":
            self.overlay.show_status("COMPUTER · Abriendo enlace...")
            url = str(args.get("url", ""))
            if self._remote_enabled and hasattr(self.input_ctrl, "open_url"):
                out = self.input_ctrl.open_url(url)  # type: ignore[attr-defined]
            else:
                out = open_url(
                    url=url,
                    dry_run=self.config.input_control.dry_run,
                )
            return out, False, None

        if name == "open_app":
            app_name = str(args.get("app_name", ""))
            self.overlay.show_status(f"COMPUTER · Abriendo {app_name}...")
            out = self.input_ctrl.open_app(app_name)
            return out, False, None

        if name == "draw_overlay":
            lx, ly = frame.geometry.normalized_to_logical(
                float(args.get("x", 0)), float(args.get("y", 0))
            )
            lw = (float(args.get("width", 120)) / 1000.0) * frame.geometry.width
            lh = (float(args.get("height", 60)) / 1000.0) * frame.geometry.height
            label = str(args.get("label", ""))
            dur = max(2.0, min(60.0, float(args.get("duration_seconds", 20.0))))
            self.overlay.highlight_box(lx, ly, lw, lh, label=label, duration_s=dur)
            return f"Overlay dibujado en ({lx}, {ly}, {int(lw)}x{int(lh)})", False, 0.0

        if name == "show_effect":
            eff = str(args.get("effect", "checkmark"))
            label = str(args.get("label", ""))
            dur = args.get("duration_seconds")
            dur_val = float(dur) if dur is not None else None
            self.overlay.show_effect(eff, label=label, duration_s=dur_val)  # type: ignore[arg-type]
            return f"Efecto visual mostrado: {eff}", False, 0.0

        if name == "zoom_locate":
            out, _point = self._zoom_locate(frame, args)
            return out, False, None

        if name == "zoom_click":
            out, point = self._zoom_locate(frame, args)
            if point is None:
                return out, False, None
            nx, ny = self._calibrate_point(point[0], point[1])
            button = str(args.get("button", "left"))
            clicks = int(args.get("clicks", 1))
            lx, ly = frame.geometry.normalized_to_logical(nx, ny)
            self.overlay.highlight_point(lx, ly, label="Zoom clic", duration_s=1.8)
            self.overlay.show_status(f"COMPUTER · Clic zoom en ({lx}, {ly})")
            click_out = str(
                self.input_ctrl.click(
                    frame.geometry,
                    x=nx,
                    y=ny,
                    button=button,
                    clicks=clicks,
                )
            )
            if click_out.strip().startswith("ERROR"):
                return click_out, False, None
            extras: list[str] = []
            if bool(args.get("enter", False)):
                key_out = str(self.input_ctrl.press_key("enter"))
                if not key_out.strip().startswith("ERROR"):
                    extras.append("Enter presionado.")
            if bool(args.get("verify", True)) and not self.config.input_control.dry_run:
                time.sleep(0.35)
                try:
                    new_frame = self.screen.capture()
                    diff = frame_difference(frame, new_frame)
                    if diff >= 0.25:
                        extras.append(f"Cambio visual detectado (diff={diff:.2f}).")
                    else:
                        extras.append(
                            "ADVERTENCIA: no se detectó cambio visual tras el clic; "
                            "puede haber fallado o la interfaz no cambió."
                        )
                except Exception as exc:
                    logger.debug("No se pudo verificar cambio visual tras zoom_click: %s", exc)
            return (
                f"{out} Clic realizado en ({nx:.1f}, {ny:.1f}) con zoom. "
                + " ".join(extras)
            ).strip(), False, None

        if name == "click":
            nx, ny = self._calibrate_point(
                float(args.get("x", 0)), float(args.get("y", 0))
            )
            lx, ly = frame.geometry.normalized_to_logical(nx, ny)
            self.overlay.highlight_point(lx, ly, label="Clic", duration_s=1.8)
            self.overlay.show_status(f"COMPUTER · Clic en ({lx}, {ly})")
            out = self.input_ctrl.click(
                frame.geometry,
                x=nx,
                y=ny,
                button=str(args.get("button", "left")),
                clicks=int(args.get("clicks", 1)),
            )
            return out, False, None

        if name == "move_mouse":
            nx, ny = self._calibrate_point(
                float(args.get("x", 0)), float(args.get("y", 0))
            )
            lx, ly = frame.geometry.normalized_to_logical(nx, ny)
            self.overlay.highlight_point(lx, ly, label="Cursor", duration_s=1.5)
            out = self.input_ctrl.move_mouse(
                frame.geometry,
                x=nx,
                y=ny,
            )
            return out, False, None

        if name == "drag":
            fx, fy = self._calibrate_point(
                float(args.get("from_x", 0)), float(args.get("from_y", 0))
            )
            tx, ty = self._calibrate_point(
                float(args.get("to_x", 0)), float(args.get("to_y", 0))
            )
            sx, sy = frame.geometry.normalized_to_logical(fx, fy)
            ex, ey = frame.geometry.normalized_to_logical(tx, ty)
            self.overlay.highlight_box(
                min(sx, ex), min(sy, ey), abs(ex - sx) + 8, abs(ey - sy) + 8, label="Arrastre"
            )
            out = self.input_ctrl.drag(
                frame.geometry,
                from_x=fx,
                from_y=fy,
                to_x=tx,
                to_y=ty,
                button=str(args.get("button", "left")),
            )
            return out, False, None

        if name == "scroll":
            nx, ny = self._calibrate_point(
                float(args.get("x", 500)), float(args.get("y", 500))
            )
            lx, ly = frame.geometry.normalized_to_logical(nx, ny)
            self.overlay.highlight_point(lx, ly, label="Scroll", duration_s=1.2)
            out = self.input_ctrl.scroll(
                frame.geometry,
                x=nx,
                y=ny,
                dx=int(args.get("dx", 0)),
                dy=int(args.get("dy", -3)),
            )
            return out, False, None

        if name == "type_text":
            self.overlay.show_status("COMPUTER · Escribiendo...")
            out = self.input_ctrl.type_text(str(args.get("text", "")))
            return out, False, None

        if name == "press_key":
            out = self.input_ctrl.press_key(
                key=str(args.get("key", "")),
                modifiers=list(args.get("modifiers", [])),
            )
            return out, False, None

        if name == "wait":
            secs = max(0.5, min(30.0, float(args.get("seconds", 2.0))))
            reason = str(args.get("reason", "")).strip()
            msg = f"Esperando {secs:.1f}s" + (f" ({reason})" if reason else "")
            return msg, False, secs

        if name == "context_list":
            if not self.config.context.enabled:
                return "La memoria contextual está deshabilitada en configuración.", False, 0.0
            return self.context.format_list(), False, 0.0

        if name == "context_read":
            if not self.config.context.enabled:
                return "La memoria contextual está deshabilitada en configuración.", False, 0.0
            query = str(args.get("source", "")).strip()
            record = self.context.get_source(query)
            if record is None:
                return (
                    f"ERROR: fuente '{query}' no encontrada en memoria contextual. "
                    "Usa context_list para ver las disponibles."
                ), False, 0.0
            return self.context.format_source(record), False, 0.0

        if name == "context_search":
            if not self.config.context.enabled:
                return "La memoria contextual está deshabilitada en configuración.", False, 0.0
            query = str(args.get("query", "")).strip()
            if not query:
                return "ERROR: consulta de búsqueda vacía.", False, 0.0
            try:
                limit = int(args.get("limit", 8))
            except Exception:
                limit = 8
            return self.context.format_search_results(query, limit=limit), False, 0.0

        if name == "context_write":
            if not self.config.context.enabled:
                return "La memoria contextual está deshabilitada en configuración.", False, 0.0
            source = str(args.get("source", "")).strip()
            if not source:
                return "ERROR: source es obligatorio para context_write.", False, 0.0
            raw_items = args.get("items")
            items = raw_items if isinstance(raw_items, list) else None
            raw_actions = args.get("last_actions")
            last_actions = raw_actions if isinstance(raw_actions, list) else None
            raw_open = args.get("open_items")
            open_items = raw_open if isinstance(raw_open, list) else None
            ttl_val = args.get("ttl_seconds")
            ttl_seconds = None
            if ttl_val is not None:
                try:
                    ttl_seconds = int(ttl_val)
                except Exception:
                    ttl_seconds = None
            try:
                record = self.context.write_source(
                    source,
                    kind=str(args.get("kind")) if args.get("kind") else None,
                    label=str(args.get("label")) if args.get("label") is not None else None,
                    summary=str(args.get("summary")) if args.get("summary") is not None else None,
                    items=items,
                    watermark=str(args.get("watermark")) if args.get("watermark") is not None else None,
                    last_actions=[str(a) for a in last_actions] if last_actions is not None else None,
                    open_items=[str(a) for a in open_items] if open_items is not None else None,
                    ttl_seconds=ttl_seconds,
                    full_scan=bool(args.get("full_scan", False)),
                    invalidate=bool(args.get("invalidate", False)),
                    merge_items=bool(args.get("merge_items", False)),
                )
            except Exception as exc:
                return f"ERROR al guardar memoria contextual: {exc}", False, 0.0
            fresh = self.context.freshness(record)
            return (
                f"Memoria contextual actualizada: {record.get('source')} — {fresh['label']}."
            ), False, 0.0

        if name == "context_forget":
            if not self.config.context.enabled:
                return "La memoria contextual está deshabilitada en configuración.", False, 0.0
            source = str(args.get("source", "")).strip()
            removed = self.context.forget_source(source)
            if removed:
                return f"Fuente olvidada de la memoria contextual: {source}", False, 0.0
            return f"ERROR: no encontré la fuente '{source}' en memoria contextual.", False, 0.0

        if name == "vault_list":
            if not self.config.vault.enabled:
                return "El vault está deshabilitado en configuración.", False, 0.0
            try:
                entries = self.vault.list_entries()
            except FileNotFoundError:
                return "El vault está vacío (aún no hay credenciales guardadas).", False, 0.0
            except Exception as exc:
                return f"ERROR al leer el vault: {exc}", False, 0.0
            if not entries:
                return "El vault está vacío (aún no hay credenciales guardadas).", False, 0.0
            lines = ["Credenciales en el vault (contraseñas ocultas):"]
            for item in entries:
                line = f"- {item['name']} (usuario: {item.get('username', '')})"
                if item.get("note"):
                    line += f" — {item['note']}"
                lines.append(line)
            return "\n".join(lines), False, 0.0

        if name == "vault_type":
            if not self.config.vault.enabled:
                return "ERROR: el vault está deshabilitado en configuración.", False, 0.0
            requested = str(args.get("entry", "")).strip()
            field = str(args.get("field", "password")).strip().lower()
            if field not in ("username", "password"):
                return "ERROR: field debe ser 'username' o 'password'.", False, 0.0
            try:
                found = self.vault.get_entry(requested)
            except Exception as exc:
                return f"ERROR al leer el vault: {exc}", False, 0.0
            if found is None:
                return (
                    f"ERROR: no encontré la credencial '{requested}' en el vault. "
                    "Usa vault_list o request_credentials."
                ), False, 0.0
            real_name, entry = found
            value = str(entry.get(field, ""))
            if not value:
                return f"ERROR: la credencial '{real_name}' no tiene {field}.", False, 0.0
            if not self.config.input_control.enabled or self.config.input_control.dry_run:
                return (
                    f"[simulación] vault_type '{real_name}'.{field} (oculto)",
                    False,
                    None,
                )
            out = self.input_ctrl.type_text(value)
            if str(out).strip().startswith("ERROR"):
                return str(out), False, None
            enter_suffix = ""
            if bool(args.get("enter", False)):
                key_out = self.input_ctrl.press_key("enter")
                if not str(key_out).strip().startswith("ERROR"):
                    enter_suffix = " y Enter presionado"
            return (
                f"Credencial '{real_name}'.{field} escrita (oculta){enter_suffix}.",
                False,
                None,
            )

        if name == "request_credentials":
            entry_name = str(args.get("entry", "")).strip() or "principal"
            reason = str(args.get("reason", "")).strip()
            return self._request_credentials(entry_name, reason), False, None

        if name == "skill_list":
            if not self.config.skills.enabled:
                return "El sistema de skills está deshabilitado en configuración.", False, 0.0
            return format_skills_index(list_skills(self.config.skills.dir)), False, 0.0

        if name == "skill_read":
            query = str(args.get("name", "")).strip()
            if not self.config.skills.enabled:
                return "El sistema de skills está deshabilitado en configuración.", False, 0.0
            skill = get_skill(self.config.skills.dir, query)
            if skill is None:
                return (
                    f"ERROR: skill no encontrada: {query!r}. "
                    "Usa skill_list para ver las disponibles."
                ), False, 0.0
            return (
                f"Skill: {skill.name}\nDescripción: {skill.description}\n\n{skill.content}",
                False,
                0.0,
            )

        if name == "chat_write":
            message = str(args.get("message", "")).strip()
            if not message:
                return "ERROR: mensaje de chat vacío.", False, None
            if not self._chat_enabled:
                return "ERROR: la ventana de chat no está abierta.", False, None
            self.emit_chat("assistant", message)
            if self._current_task_from_chat:
                self._append_chat_history("assistant", message)
            return "Mensaje escrito en el chat.", False, None

        if name == "speak":
            message = str(args.get("message", "")).strip()
            if message:
                if self._looks_like_question(message):
                    self._pending_question = message
                    self._answer_received.clear()
                    self._followup_until = (
                        time.monotonic() + self.config.audio.followup_window_seconds
                    )
                self._say(message)
            return f"Voz reproducida: {message}", False, None

        if name == "done":
            summary = str(args.get("summary", "")).strip()
            if self._looks_like_question(summary) or (not summary and self._pending_question):
                if summary:
                    self._pending_question = summary
                    self._answer_received.clear()
                    self._followup_until = (
                        time.monotonic() + self.config.audio.followup_window_seconds
                    )
                    self._say(summary)
                question = self._pending_question or summary
                return f"Pregunta al usuario (esperando respuesta): {question}", False, None
            self._pending_question = None
            self.sounds.play("done")
            self.overlay.show_effect("checkmark", label="", duration_s=1.4)
            if summary:
                self._say(summary)
            return f"Finalizado: {summary or '(sin mensaje)'}", True, None

        return f"Herramienta desconocida: {name}", False, None

    @staticmethod
    def _looks_like_question(text: str) -> bool:
        return "?" in text or "¿" in text

    def _wait_for_user_answer(self, goal: str, step: int, max_steps: int) -> bool:
        """Deja el micrófono abierto (sin palabra clave) esperando la respuesta a una pregunta."""
        self._wait_for_tts_if_speaking()
        if self._cancel_event.is_set() or self._shutdown_event.is_set():
            self._followup_until = 0.0
            return False
        window = max(1.0, float(self.config.audio.followup_window_seconds))
        self._followup_until = time.monotonic() + window
        self.overlay.set_active_task(
            goal,
            step=step,
            max_steps=max_steps,
            detail="Esperando tu respuesta…",
        )
        self._log(f"Micrófono abierto esperando respuesta del usuario ({window:.0f}s)...")
        deadline = time.monotonic() + window
        while time.monotonic() < deadline:
            if self._cancel_event.is_set() or self._shutdown_event.is_set():
                self._answer_received.clear()
                self._followup_until = 0.0
                return False
            if self._answer_received.is_set():
                self._answer_received.clear()
                self._followup_until = 0.0
                return True
            time.sleep(0.1)
        self._answer_received.clear()
        self._followup_until = 0.0
        self._log("No hubo respuesta del usuario.")
        return False

    def _wait_for_tts_if_speaking(self) -> None:
        while self.tts.is_speaking:
            if self._cancel_event.is_set() or self._shutdown_event.is_set():
                return
            time.sleep(0.1)

    def _interruptible_sleep(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if self._cancel_event.is_set() or self._shutdown_event.is_set():
                return
            time.sleep(min(0.1, end - time.monotonic()))
