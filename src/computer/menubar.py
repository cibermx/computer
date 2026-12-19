"""Aplicación opcional en la barra de menú de macOS (rumps) para Computer Personal."""

from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlparse

import rumps

from computer.config import ComputerConfig, resolve_config_path, save_config
from computer.daemon import ComputerDaemon
from computer.input_control import is_accessibility_trusted, request_accessibility_permission
from computer.memory import ensure_daily_memory_file, ensure_memory_file, ensure_prompt_file
from computer.overlay import ScreenOverlay
from computer.remote import list_avfoundation_video_devices
from computer.skills import ensure_skills_dir, list_skills
from computer.state import DaemonState

logger = logging.getLogger(__name__)

_ASSETS_DIR = Path(__file__).parent / "assets"
_ICON_PATH = _ASSETS_DIR / "enterprise.png"
_APP_ICON_PATH = _ASSETS_DIR / "enterprise_app.png"
_FLY_FRAMES = [
    str(_ASSETS_DIR / f"enterprise_fly_{i}.png")
    for i in range(4)
    if (_ASSETS_DIR / f"enterprise_fly_{i}.png").exists()
]

_MAX_STEPS_PRESETS = (10, 20, 30, 50, 75, 100, 150, 200, 300, 500)
_PREVIEW_WIDTH_PRESETS = (320, 480, 640, 800, 1000, 1280, 1600)
_CAPTURE_WIDTH_PRESETS = (0, 2560, 1920, 1280)
_VOICE_LANGUAGE_PRESETS = (
    ("auto", "Automático"),
    ("es", "Español"),
    ("en", "Inglés"),
)
_VOICE_MODEL_PRESETS = (
    ("mlx-community/whisper-small-mlx", "Rápido — small"),
    ("mlx-community/whisper-medium-mlx", "Equilibrado — medium"),
    ("mlx-community/whisper-large-v3-turbo", "Preciso — large-v3-turbo"),
)

_STATE_TITLES: dict[DaemonState, str] = {
    DaemonState.IDLE: "",
    DaemonState.LISTENING: "👂",
    DaemonState.ACTIVE: "",
    DaemonState.PAUSED: "⏸️",
    DaemonState.STOPPING: "⏹️",
}


class ComputerMenuBarApp(rumps.App):
    """Envuelve ComputerDaemon en un ícono de barra de menú seguro para AppKit."""

    def __init__(self, config: ComputerConfig, config_path: Path | None = None) -> None:
        icon_str = str(_ICON_PATH) if _ICON_PATH.exists() else None
        super().__init__(
            "COMPUTER",
            title="" if icon_str else "🛸",
            icon=icon_str,
            template=True,
            quit_button=None,
        )
        self._config_path = resolve_config_path(config_path)
        self._overlay = ScreenOverlay(enabled=True)
        self._daemon = ComputerDaemon(config, overlay=self._overlay)
        self._idle_icon = icon_str
        self._fly_frame_idx = 0
        self._fly_tick = 0
        self._was_flying = False

        self._status_item = rumps.MenuItem("Estado: Iniciando...")
        self._status_item.set_callback(None)
        self._pause_item = rumps.MenuItem("Pausar micrófono", callback=self._on_toggle_pause)
        self._remote_item = rumps.MenuItem(
            "Manos remotas",
            callback=self._on_toggle_remote,
        )
        self._remote_reminder_item = rumps.MenuItem(
            "Recordar manos remotas en cada prompt",
            callback=self._on_toggle_remote_reminder,
        )
        current_max_steps = self._daemon.config.ai.max_steps_per_task
        self._max_steps_item = rumps.MenuItem(f"Máximo de pasos: {current_max_steps}")
        self._max_steps_choices: dict[int, rumps.MenuItem] = {}
        for steps in _MAX_STEPS_PRESETS:
            choice_item = rumps.MenuItem(
                str(steps),
                callback=self._make_max_steps_callback(steps),
            )
            self._max_steps_choices[steps] = choice_item
            self._max_steps_item.add(choice_item)
        current_preview_width = self._daemon.config.remote.preview_max_width
        self._preview_size_item = rumps.MenuItem(
            f"Vista previa: {current_preview_width} px"
        )
        self._preview_size_choices: dict[int, rumps.MenuItem] = {}
        for width in _PREVIEW_WIDTH_PRESETS:
            preview_item = rumps.MenuItem(
                f"{width} px",
                callback=self._make_preview_size_callback(width),
            )
            self._preview_size_choices[width] = preview_item
            self._preview_size_item.add(preview_item)
        current_capture_width = self._daemon.config.screen.max_width
        self._capture_size_item = rumps.MenuItem(
            f"Captura IA: {'Nativa' if current_capture_width == 0 else f'{current_capture_width} px'}"
        )
        self._capture_size_choices: dict[int, rumps.MenuItem] = {}
        for width in _CAPTURE_WIDTH_PRESETS:
            label = "Nativa (pantalla)" if width == 0 else f"{width} px"
            capture_item = rumps.MenuItem(
                label,
                callback=self._make_capture_size_callback(width),
            )
            self._capture_size_choices[width] = capture_item
            self._capture_size_item.add(capture_item)
        self._voice_language_item = rumps.MenuItem("Idioma de voz")
        self._voice_language_choices: dict[str, rumps.MenuItem] = {}
        for lang_value, lang_label in _VOICE_LANGUAGE_PRESETS:
            item = rumps.MenuItem(
                lang_label,
                callback=self._make_voice_language_callback(lang_value),
            )
            self._voice_language_choices[lang_value] = item
            self._voice_language_item.add(item)
        self._voice_model_item = rumps.MenuItem("Modelo de voz")
        self._voice_model_choices: dict[str, rumps.MenuItem] = {}
        for model_value, model_label in _VOICE_MODEL_PRESETS:
            item = rumps.MenuItem(
                model_label,
                callback=self._make_voice_model_callback(model_value),
            )
            self._voice_model_choices[model_value] = item
            self._voice_model_item.add(item)
        self._ax_item = rumps.MenuItem(
            "Autorizar mouse y teclado...",
            callback=self._on_request_accessibility,
        )
        self._skills_menu = rumps.MenuItem("Skills")
        self._skills_menu_state: tuple = ()
        self._vault_menu = rumps.MenuItem("Vault")
        self._vault_menu_state: tuple = ()
        self._context_menu = rumps.MenuItem("Contexto")
        self._context_menu_state: tuple = ()
        self._ui_tick = 0
        self._refresh_skills_menu(force=True)
        self._refresh_vault_menu(force=True)
        self._refresh_context_menu(force=True)

        config_submenu = [
            rumps.MenuItem("Palabra clave...", callback=self._on_edit_wake_word),
            None,
            rumps.MenuItem("URL de la IA...", callback=self._on_edit_ai_url),
            rumps.MenuItem("Token / API Key de la IA...", callback=self._on_edit_ai_token),
            rumps.MenuItem("Modelo de IA...", callback=self._on_edit_ai_model),
            self._voice_language_item,
            self._voice_model_item,
            None,
            rumps.MenuItem("IP / URL del HID remoto...", callback=self._on_edit_remote_hid_url),
            rumps.MenuItem("Seleccionar capturadora remota...", callback=self._on_select_remote_capture),
            None,
            self._skills_menu,
            self._vault_menu,
            self._context_menu,
            None,
            rumps.MenuItem("Editar prompt (prompt.md)", callback=self._on_open_prompt_file),
            rumps.MenuItem("Memoria importante (memory.md)", callback=self._on_open_memory_file),
            rumps.MenuItem("Memoria diaria de hoy", callback=self._on_open_daily_memory_file),
            None,
            self._ax_item,
            rumps.MenuItem("Abrir config.yaml", callback=self._on_open_config_file),
            rumps.MenuItem("Abrir logs", callback=self._on_open_logs),
        ]

        self.menu = [
            self._status_item,
            None,
            rumps.MenuItem("Mostrar chat", callback=self._on_show_chat),
            rumps.MenuItem("Calibrar coordenadas (juego)", callback=self._on_calibrate_coordinates),
            rumps.MenuItem(
                "Volver a calibración vainilla (sin calibración)",
                callback=self._on_reset_calibration,
            ),
            rumps.MenuItem("Escuchar ahora", callback=self._on_listen_now),
            rumps.MenuItem("Enviar orden por texto...", callback=self._on_send_text),
            self._max_steps_item,
            self._remote_item,
            self._remote_reminder_item,
            self._preview_size_item,
            self._capture_size_item,
            rumps.MenuItem("Parada de emergencia", callback=self._on_emergency_stop),
            self._pause_item,
            None,
            ("Configuración", config_submenu),
            None,
            rumps.MenuItem("Salir", callback=self._on_quit),
        ]

        self._daemon_thread = threading.Thread(
            target=self._daemon.run_forever,
            name="computer-daemon-bg",
            daemon=True,
        )
        self._startup_ai_error: str | None = None
        self._startup_prompt_shown = False
        self._chat_controller = None
        self._calibration_controller = None
        self._calibration_session = None
        self._calibration_saved = False
        self._timer = rumps.Timer(self._sync_ui, 0.06)

    def start(self) -> None:
        self._configure_macos_app_identity()
        self._daemon_thread.start()
        threading.Thread(
            target=self._check_ai_on_startup,
            name="computer-ai-check",
            daemon=True,
        ).start()
        self._timer.start()
        self.run()

    def _check_ai_on_startup(self) -> None:
        """Verifica conexión con la IA al iniciar; si falla, agenda el asistente de configuración."""
        try:
            self._daemon.vision.list_models()
        except Exception as exc:
            logger.warning("La IA no respondió al iniciar (%s): %s", self._daemon.config.ai.base_url, exc)
            self._startup_ai_error = str(exc)

    @staticmethod
    def _configure_macos_app_identity() -> None:
        """Oculta el cohete de Python del Dock y asigna el ícono del Enterprise a los diálogos."""
        try:
            from AppKit import (
                NSApplication,
                NSApplicationActivationPolicyAccessory,
                NSImage,
            )

            ns_app = NSApplication.sharedApplication()
            ns_app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
            icon_file = _APP_ICON_PATH if _APP_ICON_PATH.exists() else _ICON_PATH
            if icon_file.exists():
                img = NSImage.alloc().initWithContentsOfFile_(str(icon_file))
                if img is not None:
                    ns_app.setApplicationIconImage_(img)
        except Exception as exc:
            logger.debug("No se pudo ajustar la identidad AppKit: %s", exc)

    @staticmethod
    def _configure_macos_app_identity() -> None:
        """Oculta el cohete de Python del Dock y asigna el ícono del Enterprise a los diálogos."""
        try:
            from AppKit import (
                NSApplication,
                NSApplicationActivationPolicyAccessory,
                NSImage,
            )

            ns_app = NSApplication.sharedApplication()
            ns_app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
            icon_file = _APP_ICON_PATH if _APP_ICON_PATH.exists() else _ICON_PATH
            if icon_file.exists():
                img = NSImage.alloc().initWithContentsOfFile_(str(icon_file))
                if img is not None:
                    ns_app.setApplicationIconImage_(img)
        except Exception as exc:
            logger.debug("No se pudo ajustar la identidad AppKit: %s", exc)

    def _sync_ui(self, _sender) -> None:
        state = self._daemon.state_store.state
        detail = self._daemon.state_store.detail
        self.title = _STATE_TITLES.get(state, "")

        # Animación del Enterprise volando en warp mientras está trabajando (ACTIVE)
        if state == DaemonState.ACTIVE and _FLY_FRAMES:
            self._fly_tick += 1
            if self._fly_tick % 3 == 0:
                self.icon = _FLY_FRAMES[self._fly_frame_idx % len(_FLY_FRAMES)]
                self._fly_frame_idx += 1
            self._was_flying = True
        elif self._was_flying and self._idle_icon:
            self.icon = self._idle_icon
            self._was_flying = False

        # Sincronizar overlay click-through en el hilo principal de AppKit
        self._overlay.sync_on_main_thread()

        remote_on = self._daemon.remote_mode
        mode_tag = " · MANOS REMOTAS" if remote_on else ""
        self._status_item.title = f"Estado: {state.value}{mode_tag} — {detail}"
        self._remote_item.state = 1 if remote_on else 0
        self._remote_reminder_item.state = (
            1 if self._daemon.config.remote.prompt_reminder else 0
        )
        max_steps = self._daemon.config.ai.max_steps_per_task
        self._max_steps_item.title = f"Máximo de pasos: {max_steps}"
        for value, item in self._max_steps_choices.items():
            item.title = f"✓ {value}" if value == max_steps else str(value)
        preview_width = self._daemon.config.remote.preview_max_width
        self._preview_size_item.title = f"Vista previa: {preview_width} px"
        for value, item in self._preview_size_choices.items():
            item.title = f"✓ {value} px" if value == preview_width else f"{value} px"
        capture_width = self._daemon.config.screen.max_width
        self._capture_size_item.title = (
            f"Captura IA: {'Nativa' if capture_width == 0 else f'{capture_width} px'}"
        )
        for value, item in self._capture_size_choices.items():
            label = "Nativa (pantalla)" if value == 0 else f"{value} px"
            item.title = f"✓ {label}" if value == capture_width else label
        raw_language = str(self._daemon.config.audio.language or "auto").lower()
        if raw_language in {"auto", "automatic", "automático", "automatico"}:
            active_language = "auto"
        else:
            active_language = raw_language
        for value, (_, label) in zip(
            (v for v, _ in _VOICE_LANGUAGE_PRESETS),
            _VOICE_LANGUAGE_PRESETS,
        ):
            item = self._voice_language_choices.get(value)
            if item is not None:
                item.title = f"✓ {label}" if value == active_language else label
        current_model = self._daemon.config.audio.stt_model
        for value, (_, label) in zip(
            (v for v, _ in _VOICE_MODEL_PRESETS),
            _VOICE_MODEL_PRESETS,
        ):
            item = self._voice_model_choices.get(value)
            if item is not None:
                item.title = f"✓ {label}" if value == current_model else label
        self._drain_chat_events()
        self._sync_calibration()
        self._ui_tick += 1
        if self._ui_tick % 60 == 0:
            self._refresh_skills_menu()
            self._refresh_vault_menu()
            self._refresh_context_menu()
        self._pause_item.title = (
            "Reanudar micrófono" if state == DaemonState.PAUSED else "Pausar micrófono"
        )
        if is_accessibility_trusted():
            self._ax_item.title = "Mouse y teclado: Autorizado"
        else:
            self._ax_item.title = "Autorizar mouse y teclado..."
        if self._startup_ai_error is not None and not self._startup_prompt_shown:
            self._startup_prompt_shown = True
            err = self._startup_ai_error
            self._startup_ai_error = None
            self._prompt_ai_setup(err)

    def _prompt_ai_setup(self, error_detail: str) -> None:
        """Pide configurar URL, token y modelo si la IA no responde al iniciar."""
        choice = rumps.alert(
            title="COMPUTER — No hay conexión con la IA",
            message=(
                f"No se pudo conectar a:\n{self._daemon.config.ai.base_url}\n\n"
                f"Detalle: {error_detail}\n\n"
                "¿Quieres configurar los accesos de la IA ahora?"
            ),
            ok="Configurar IA",
            cancel="Más tarde",
        )
        if choice != 1:
            return
        self._on_edit_ai_url(None)
        self._on_edit_ai_token(None)
        self._on_edit_ai_model(None)
        try:
            model = self._daemon.vision.resolve_model()
            self._notify("IA conectada", f"Conectado a {model}")
        except Exception as exc:
            self._notify("Sin conexión aún", f"Error: {exc}")

    def _on_show_chat(self, _sender) -> None:
        try:
            if self._chat_controller is None:
                from computer.chat import ChatWindowController

                self._chat_controller = ChatWindowController.alloc().initWithOnSend_onClose_(
                    self._on_chat_send,
                    self._on_chat_closed,
                )
            self._daemon.set_chat_mode(True)
            self._chat_controller.show()
            self._drain_chat_events()
        except Exception as exc:
            logger.error("No se pudo abrir la ventana de chat: %s", exc)
            self._notify("Error abriendo chat", str(exc))

    def _on_chat_send(self, text: str) -> None:
        self._daemon.submit_chat_message(text)
        self._drain_chat_events()

    def _on_chat_closed(self) -> None:
        self._daemon.set_chat_mode(False)

    def _on_calibrate_coordinates(self, _sender) -> None:
        session, error = self._daemon.start_auto_calibration()
        if session is None:
            self._notify("No se puede calibrar", error or "Error iniciando calibración.")
            return
        try:
            if self._calibration_controller is None:
                from computer.calibration import CalibrationWindowController

                self._calibration_controller = (
                    CalibrationWindowController.alloc().initWithOnClose_(lambda: None)
                )
            self._calibration_session = session
            self._calibration_saved = False
            self._calibration_controller.show()
            self._calibration_controller.renderState_(session.snapshot())
        except Exception as exc:
            logger.error("No se pudo abrir la ventana de calibración: %s", exc)
            self._notify("Error de calibración", str(exc))

    def _on_reset_calibration(self, _sender) -> None:
        self._daemon.reset_calibration()
        save_config(self._daemon.config, self._config_path)
        self._notify(
            "Calibración vainilla",
            "Corrección de coordenadas restablecida (sin ajustes).",
        )

    def _sync_calibration(self) -> None:
        session = self._calibration_session
        if session is None:
            return
        snap = session.snapshot()
        if self._calibration_controller is not None:
            self._calibration_controller.renderState_(snap)
        if snap.get("done") and not self._calibration_saved:
            self._calibration_saved = True
            try:
                save_config(self._daemon.config, self._config_path)
            except Exception as exc:
                logger.debug("No se pudo guardar calibración: %s", exc)
            self._notify(
                "Calibración de coordenadas",
                str(snap.get("summary") or "Calibración terminada"),
            )
        if not snap.get("active"):
            if self._calibration_controller is not None:
                self._calibration_controller.hide()
            self._calibration_session = None

    def _drain_chat_events(self) -> None:
        if self._chat_controller is None:
            return
        try:
            events = self._daemon.drain_chat_events()
        except Exception:
            return
        for role, text in events:
            self._chat_controller.append_message(role, text)

    def _on_listen_now(self, _sender) -> None:
        self._daemon.trigger_manual_listen()

    def _on_send_text(self, _sender) -> None:
        window = rumps.Window(
            message="Escribe la orden para que COMPUTER monitoree y actúe en pantalla:",
            title="COMPUTER — Nueva orden",
            default_text="",
            ok="Ejecutar",
            cancel="Cancelar",
        )
        resp = window.run()
        if resp.clicked and resp.text.strip():
            self._daemon.submit_command(resp.text.strip())

    def _on_emergency_stop(self, _sender) -> None:
        self._daemon.emergency_stop()

    def _on_toggle_remote(self, _sender) -> None:
        self._daemon.toggle_remote_mode()

    def _refresh_skills_menu(self, force: bool = False) -> None:
        try:
            skills = list_skills(self._daemon.config.skills.dir)
        except Exception:
            skills = []
        state = tuple((skill.slug, skill.name) for skill in skills)
        if not force and state == self._skills_menu_state:
            return
        if self._skills_menu._menu is not None:
            self._skills_menu.clear()
        self._skills_menu.add(
            rumps.MenuItem("Abrir carpeta de skills", callback=self._on_open_skills_dir)
        )
        self._skills_menu.add(
            rumps.MenuItem("Editar skill...", callback=self._on_edit_skill_dialog)
        )
        self._skills_menu.add(None)
        if skills:
            for skill in skills:
                item = rumps.MenuItem(
                    f"{skill.name} — editar",
                    callback=self._make_edit_skill_callback(skill.path),
                )
                self._skills_menu.add(item)
        else:
            self._skills_menu.add(
                rumps.MenuItem("(no hay skills guardadas)", callback=None)
            )
        self._skills_menu_state = state

    def _make_edit_skill_callback(self, path: Path):
        def _callback(_sender) -> None:
            subprocess.Popen(["open", "-t", str(path)])

        return _callback

    def _on_open_skills_dir(self, _sender) -> None:
        directory = ensure_skills_dir(self._daemon.config.skills.dir)
        subprocess.Popen(["open", str(directory)])

    def _on_edit_skill_dialog(self, _sender) -> None:
        try:
            skills = list_skills(self._daemon.config.skills.dir)
        except Exception as exc:
            self._notify("No se pudieron leer las skills", str(exc))
            return
        if not skills:
            self._notify("Sin skills", "Todavía no hay skills guardadas.")
            return
        listing = "\n".join(
            f"{idx}. {skill.name} [{skill.slug}]" for idx, skill in enumerate(skills, start=1)
        )
        window = rumps.Window(
            message=(
                "Skills guardadas:\n\n"
                f"{listing}\n\n"
                "Escribe el número o nombre de la skill que quieres editar:"
            ),
            title="COMPUTER — Editar skill",
            default_text="1",
            ok="Editar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked:
            return
        choice = (resp.text or "").strip()
        if not choice:
            return
        selected = None
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(skills):
                selected = skills[idx - 1]
        if selected is None:
            for skill in skills:
                if choice.lower() in (skill.slug.lower(), skill.name.lower()):
                    selected = skill
                    break
        if selected is None:
            matches = [
                skill
                for skill in skills
                if choice.lower() in skill.name.lower() or choice.lower() in skill.slug.lower()
            ]
            if len(matches) == 1:
                selected = matches[0]
        if selected is None:
            self._notify("Skill no encontrada", f"No se encontró: {choice!r}")
            return
        subprocess.Popen(["open", "-t", str(selected.path)])

    def _refresh_context_menu(self, force: bool = False) -> None:
        try:
            records = self._daemon.context.list_sources()
        except Exception:
            records = []
        state_items = []
        for record in records:
            try:
                fresh = self._daemon.context.freshness(record).get("label", "")
            except Exception:
                fresh = ""
            state_items.append((record.get("source", ""), fresh, record.get("updated_at", "")))
        state = tuple(state_items)
        if not force and state == self._context_menu_state:
            return
        if self._context_menu._menu is not None:
            self._context_menu.clear()
        self._context_menu.add(
            rumps.MenuItem("Abrir carpeta de contexto", callback=self._on_open_context_dir)
        )
        self._context_menu.add(
            rumps.MenuItem("Olvidar fuente...", callback=self._on_forget_context_source)
        )
        self._context_menu.add(None)
        if records:
            for record, info in zip(records, state_items):
                source = record.get("source", "")
                fresh = info[1]
                label = f"{source} ({fresh}) — editar" if fresh else f"{source} — editar"
                path = self._daemon.context._source_path(source)
                self._context_menu.add(
                    rumps.MenuItem(
                        label,
                        callback=self._make_context_edit_callback(path),
                    )
                )
        else:
            self._context_menu.add(
                rumps.MenuItem("(sin fuentes registradas)", callback=None)
            )
        self._context_menu_state = state

    def _make_context_edit_callback(self, path: Path):
        def _callback(_sender) -> None:
            subprocess.Popen(["open", "-t", str(path)])

        return _callback

    def _on_open_context_dir(self, _sender) -> None:
        self._daemon.context.ensure_dirs()
        subprocess.Popen(["open", str(self._daemon.context.root)])

    def _on_forget_context_source(self, _sender) -> None:
        try:
            records = self._daemon.context.list_sources()
        except Exception:
            records = []
        if not records:
            self._notify("Sin fuentes", "No hay fuentes en memoria contextual.")
            return
        listing = "\n".join(
            f"{idx}. {r.get('source', '')} — {r.get('label', '')}"
            for idx, r in enumerate(records, start=1)
        )
        window = rumps.Window(
            message=(
                "Fuentes en memoria contextual:\n\n"
                f"{listing}\n\n"
                "Escribe el número o nombre de la fuente a olvidar:"
            ),
            title="COMPUTER — Olvidar fuente contextual",
            default_text="1",
            ok="Olvidar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked:
            return
        choice = (resp.text or "").strip()
        if not choice:
            return
        selected = None
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(records):
                selected = records[idx - 1].get("source", "")
        if selected is None:
            for record in records:
                source = str(record.get("source", ""))
                if choice.lower() in source.lower() or choice.lower() in str(record.get("label", "")).lower():
                    selected = source
                    break
        if not selected:
            self._notify("Fuente no encontrada", f"No se encontró: {choice!r}")
            return
        confirm = rumps.alert(
            title="COMPUTER — Olvidar fuente",
            message=f"¿Olvidar la memoria contextual de '{selected}'?",
            ok="Olvidar",
            cancel="Cancelar",
        )
        if confirm != 1:
            return
        removed = self._daemon.context.forget_source(selected)
        self._refresh_context_menu(force=True)
        self._notify(
            "Fuente olvidada" if removed else "Sin cambios",
            selected,
        )

    def _refresh_vault_menu(self, force: bool = False) -> None:
        try:
            entries = self._daemon.vault.list_entries()
        except Exception:
            entries = []
        state = tuple((e.get("name", ""), e.get("username", "")) for e in entries)
        if not force and state == self._vault_menu_state:
            return
        if self._vault_menu._menu is not None:
            self._vault_menu.clear()
        self._vault_menu.add(
            rumps.MenuItem(
                "Añadir / actualizar credencial...",
                callback=self._on_add_or_edit_vault_entry,
            )
        )
        self._vault_menu.add(
            rumps.MenuItem("Eliminar credencial...", callback=self._on_delete_vault_entry)
        )
        self._vault_menu.add(None)
        if entries:
            for entry in entries:
                name = entry.get("name", "")
                username = entry.get("username", "")
                label = f"{name} ({username}) — editar" if username else f"{name} — editar"
                self._vault_menu.add(
                    rumps.MenuItem(
                        label,
                        callback=self._make_vault_entry_callback(name),
                    )
                )
        else:
            self._vault_menu.add(rumps.MenuItem("(vault vacío)", callback=None))
        self._vault_menu_state = state

    def _make_vault_entry_callback(self, name: str):
        def _callback(_sender) -> None:
            self._edit_vault_entry(name)

        return _callback

    def _on_add_or_edit_vault_entry(self, _sender) -> None:
        self._edit_vault_entry(None)

    def _edit_vault_entry(self, existing_name: str | None) -> None:
        current = None
        if existing_name:
            try:
                found = self._daemon.vault.get_entry(existing_name)
                if found:
                    current = found[1]
            except Exception:
                current = None

        if existing_name is None:
            win_name = rumps.Window(
                message="Nombre identificador de la credencial (ej. login, outlook, windows):",
                title="COMPUTER — Vault: nueva credencial",
                default_text="",
                ok="Siguiente",
                cancel="Cancelar",
            )
            resp_name = win_name.run()
            if not resp_name.clicked or not (resp_name.text or "").strip():
                return
            name = (resp_name.text or "").strip()
        else:
            name = existing_name

        win_user = rumps.Window(
            message=f"Usuario para '{name}':",
            title="COMPUTER — Vault: usuario",
            default_text=str((current or {}).get("username", "")),
            ok="Siguiente",
            cancel="Cancelar",
        )
        resp_user = win_user.run()
        if not resp_user.clicked:
            return
        username = (resp_user.text or "").strip()

        win_pass = rumps.Window(
            message=(
                f"Contraseña para '{name}'"
                + (" (déjala vacía para conservar la actual):" if current else ":")
            ),
            title="COMPUTER — Vault: contraseña",
            default_text="",
            ok="Guardar",
            cancel="Cancelar",
            secure=True,
        )
        resp_pass = win_pass.run()
        if not resp_pass.clicked:
            return
        password = resp_pass.text or ""
        if current and password == "" and username == str(current.get("username", "")):
            self._notify("Sin cambios", "No se modificó la credencial.")
            return
        try:
            saved = self._daemon.vault.set_entry(
                name,
                username=username,
                password=password,
            )
        except Exception as exc:
            self._notify("Error guardando credencial", str(exc))
            return
        self._refresh_vault_menu(force=True)
        self._notify("Credencial guardada", f"{saved['name']} (usuario: {saved['username']})")

    def _on_delete_vault_entry(self, _sender) -> None:
        try:
            entries = self._daemon.vault.list_entries()
        except Exception:
            entries = []
        if not entries:
            self._notify("Vault vacío", "No hay credenciales para eliminar.")
            return
        listing = "\n".join(
            f"{idx}. {e.get('name', '')} ({e.get('username', '')})"
            for idx, e in enumerate(entries, start=1)
        )
        window = rumps.Window(
            message=(
                "Credenciales en el vault:\n\n"
                f"{listing}\n\n"
                "Escribe el número o nombre de la credencial a eliminar:"
            ),
            title="COMPUTER — Vault: eliminar",
            default_text="1",
            ok="Eliminar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked:
            return
        choice = (resp.text or "").strip()
        if not choice:
            return
        selected = None
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(entries):
                selected = entries[idx - 1].get("name", "")
        if selected is None:
            for entry in entries:
                if choice.lower() in entry.get("name", "").lower():
                    selected = entry.get("name", "")
                    break
        if not selected:
            self._notify("Credencial no encontrada", f"No se encontró: {choice!r}")
            return
        confirm = rumps.alert(
            title="COMPUTER — Eliminar credencial",
            message=f"¿Eliminar '{selected}' del vault? Esta acción no se puede deshacer.",
            ok="Eliminar",
            cancel="Cancelar",
        )
        if confirm != 1:
            return
        try:
            removed = self._daemon.vault.delete_entry(selected)
        except Exception as exc:
            self._notify("Error eliminando credencial", str(exc))
            return
        self._refresh_vault_menu(force=True)
        self._notify(
            "Credencial eliminada" if removed else "Sin cambios",
            selected,
        )

    def _on_toggle_remote_reminder(self, _sender) -> None:
        new_value = not self._daemon.config.remote.prompt_reminder
        self._daemon.update_remote_prompt_reminder(new_value)
        save_config(self._daemon.config, self._config_path)
        self._notify(
            "Recordatorio remoto en prompts",
            "Activado" if new_value else "Desactivado",
        )

    def _on_toggle_pause(self, _sender) -> None:
        self._daemon.toggle_pause()

    def _notify(self, subtitle: str, message: str) -> None:
        try:
            rumps.notification("COMPUTER", subtitle, message)
        except Exception:
            pass

    def _on_edit_wake_word(self, _sender) -> None:
        current = ", ".join(self._daemon.config.audio.wake_words)
        window = rumps.Window(
            message="Escribe la palabra clave (puedes separar varias con comas):",
            title="COMPUTER — Palabra clave",
            default_text=current,
            ok="Guardar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked:
            return
        words = [w.strip() for w in resp.text.split(",") if w.strip()]
        if not words:
            self._notify("Sin cambios", "Debes indicar al menos una palabra clave.")
            return
        self._daemon.update_wake_words(words)
        save_config(self._daemon.config, self._config_path)
        self._notify("Palabra clave guardada", f"Activa ahora: {', '.join(words)}")

    def _on_edit_ai_url(self, _sender) -> None:
        current = self._daemon.config.ai.base_url
        window = rumps.Window(
            message="URL base compatible con OpenAI (ej. http://127.0.0.1:8080/v1):",
            title="COMPUTER — URL de la IA",
            default_text=current,
            ok="Guardar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked or not resp.text.strip():
            return
        self._daemon.update_ai_config(base_url=resp.text.strip())
        save_config(self._daemon.config, self._config_path)
        self._notify("URL de IA guardada", self._daemon.config.ai.base_url)

    def _on_edit_ai_token(self, _sender) -> None:
        current = self._daemon.config.ai.api_key
        shown = "" if current == "local-no-key" else current
        window = rumps.Window(
            message="Token / API Key de la IA (déjalo vacío si tu servidor local no usa clave):",
            title="COMPUTER — Token de la IA",
            default_text=shown,
            ok="Guardar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked:
            return
        self._daemon.update_ai_config(api_key=resp.text.strip())
        save_config(self._daemon.config, self._config_path)
        label = "Sin clave (local)" if self._daemon.config.ai.api_key == "local-no-key" else "Token configurado"
        self._notify("Acceso a IA guardado", label)

    def _on_edit_ai_model(self, _sender) -> None:
        current = self._daemon.config.ai.model
        window = rumps.Window(
            message="Nombre del modelo (escribe 'auto' para detectar el modelo activo del servidor):",
            title="COMPUTER — Modelo de IA",
            default_text=current,
            ok="Guardar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked or not resp.text.strip():
            return
        self._daemon.update_ai_config(model=resp.text.strip())
        save_config(self._daemon.config, self._config_path)
        self._notify("Modelo guardado", self._daemon.config.ai.model)

    def _make_max_steps_callback(self, value: int):
        def _callback(_sender) -> None:
            applied = self._daemon.update_max_steps(value)
            save_config(self._daemon.config, self._config_path)
            self._notify("Máximo de pasos", f"{applied} pasos por orden")

        return _callback

    def _make_preview_size_callback(self, width: int):
        def _callback(_sender) -> None:
            applied = self._daemon.update_preview_max_width(width)
            save_config(self._daemon.config, self._config_path)
            self._notify("Tamaño de vista previa", f"{applied} px")

        return _callback

    def _make_voice_language_callback(self, language: str):
        def _callback(_sender) -> None:
            applied = self._daemon.update_voice_language(language)
            save_config(self._daemon.config, self._config_path)
            label = "Automático" if applied == "auto" else applied
            self._notify("Idioma de voz", label)

        return _callback

    def _make_voice_model_callback(self, model: str):
        def _callback(_sender) -> None:
            try:
                applied = self._daemon.update_stt_model(model)
            except Exception as exc:
                self._notify("Error modelo de voz", str(exc))
                return
            save_config(self._daemon.config, self._config_path)
            self._notify("Modelo de voz", f"{applied} — cargando en segundo plano")

        return _callback

    def _make_capture_size_callback(self, width: int):
        def _callback(_sender) -> None:
            applied = self._daemon.update_screen_max_width(width)
            save_config(self._daemon.config, self._config_path)
            label = "Nativa (pantalla)" if applied == 0 else f"{applied} px"
            self._notify("Resolución de captura IA", label)

        return _callback

    def _on_edit_remote_hid_url(self, _sender) -> None:
        current = self._daemon.config.remote.hid_base_url
        window = rumps.Window(
            message=(
                "IP o URL base del servicio HID Bridge para manos remotas "
                "(ej. hidbridge.local o http://hidbridge.local):"
            ),
            title="COMPUTER — HID remoto",
            default_text=current,
            ok="Guardar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked:
            return
        value = resp.text.strip()
        if not value:
            return
        if "://" not in value:
            value = f"http://{value}"
        value = value.rstrip("/")
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            self._notify("URL inválida", f"No se guardó: {value!r}")
            return
        self._daemon.config.remote.hid_base_url = value
        save_config(self._daemon.config, self._config_path)
        suffix = " (reactiva manos remotas para aplicar)" if self._daemon.remote_mode else ""
        self._notify("HID remoto guardado", f"{value}{suffix}")

    def _on_select_remote_capture(self, _sender) -> None:
        try:
            devices = list_avfoundation_video_devices()
        except Exception as exc:
            self._notify("No se pudo listar capturadoras", str(exc))
            return
        if not devices:
            self._notify(
                "Sin capturadoras",
                "ffmpeg no detectó dispositivos de video AVFoundation.",
            )
            return

        listing = "\n".join(f"[{idx}] {name}" for idx, name in devices)
        current = self._daemon.config.remote.capture_device
        window = rumps.Window(
            message=(
                "Cámaras / capturadoras detectadas:\n\n"
                f"{listing}\n\n"
                "Escribe el número o el nombre de la capturadora para manos remotas:"
            ),
            title="COMPUTER — Capturadora remota",
            default_text=current,
            ok="Guardar",
            cancel="Cancelar",
        )
        resp = window.run()
        if not resp.clicked:
            return
        choice = (resp.text or "").strip()
        if not choice:
            return

        selected_idx: str | None = None
        selected_name = ""
        for idx, name in devices:
            if choice == idx or choice.lower() == name.lower():
                selected_idx, selected_name = idx, name
                break
        if selected_idx is None:
            matches = [(idx, name) for idx, name in devices if choice.lower() in name.lower()]
            if len(matches) == 1:
                selected_idx, selected_name = matches[0]
        if selected_idx is None:
            self._notify(
                "Capturadora no encontrada",
                f"No se encontró {choice!r}. Escribe el número de la lista.",
            )
            return

        self._daemon.config.remote.capture_device = selected_idx
        save_config(self._daemon.config, self._config_path)
        suffix = " (reactiva manos remotas para aplicar)" if self._daemon.remote_mode else ""
        self._notify(
            "Capturadora guardada",
            f"[{selected_idx}] {selected_name}{suffix}",
        )

    def _on_request_accessibility(self, _sender) -> None:
        if request_accessibility_permission():
            self._notify("Permiso activo", "COMPUTER ya puede controlar mouse y teclado.")
        else:
            self._notify(
                "Activa Accesibilidad",
                "Marca COMPUTER (y/o Python) en Accesibilidad y luego reinicia la app.",
            )

    def _on_open_prompt_file(self, _sender) -> None:
        path = ensure_prompt_file(Path(self._daemon.config.ai.prompt_path))
        subprocess.Popen(["open", str(path)])

    def _on_open_memory_file(self, _sender) -> None:
        path = ensure_memory_file(Path(self._daemon.config.ai.memory_path))
        subprocess.Popen(["open", str(path)])

    def _on_open_daily_memory_file(self, _sender) -> None:
        path = ensure_daily_memory_file(Path(self._daemon.config.ai.daily_memory_dir))
        subprocess.Popen(["open", str(path)])

    def _on_open_config_file(self, _sender) -> None:
        if not self._config_path.exists():
            save_config(self._daemon.config, self._config_path)
        subprocess.Popen(["open", str(self._config_path)])

    def _on_open_logs(self, _sender) -> None:
        log_path = Path.home() / "Library" / "Logs" / "COMPUTER.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if not log_path.exists():
            log_path.write_text("", encoding="utf-8")
        subprocess.Popen(["open", "-a", "Console", str(log_path)])

    def _on_quit(self, _sender) -> None:
        self._timer.stop()
        self._daemon.stop()
        rumps.quit_application()
