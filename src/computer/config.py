"""Modelos de configuración y carga desde YAML y variables de entorno."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class AIConfig(BaseModel):
    base_url: str = "http://127.0.0.1:8080/v1"
    api_key: str = "local-no-key"
    model: str = "Qwen4-35B-A3B Uncensored"
    reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = "low"
    temperature: float = 0.1
    max_tokens: int = 512
    timeout_seconds: float = 60.0
    max_steps_per_task: int = 30
    loop_interval_seconds: float = 1.5
    max_images_in_history: int = 2
    max_history_chars: int = 24000
    prompt_path: str = "~/.config/computer/prompt.md"
    memory_path: str = "~/.config/computer/memory.md"
    daily_memory_dir: str = "~/.config/computer/daily"


class ScreenConfig(BaseModel):
    monitor_index: int = 1
    # 0 = resolución nativa de la pantalla/capturadora (se ajusta automáticamente); >0 = ancho máximo
    max_width: int = 0
    image_format: Literal["jpeg", "png"] = "jpeg"
    jpeg_quality: int = Field(default=75, ge=20, le=100)


class AudioConfig(BaseModel):
    enabled: bool = True
    wake_words: list[str] = Field(default_factory=lambda: ["computer"])
    stop_words: list[str] = Field(
        default_factory=lambda: ["para", "detente", "deten", "cancelar", "stop", "basta"]
    )
    require_wake_word_to_stop: bool = False
    followup_window_seconds: float = 18.0
    stt_backend: Literal["mlx", "faster-whisper", "openai-api"] = "mlx"
    stt_model: str = "mlx-community/whisper-small-mlx"
    language: str | None = "es"
    stt_api_url: str = "http://127.0.0.1:8080/v1"
    stt_api_key: str = "local-no-key"
    sample_rate: int = 16000
    device: int | str | None = None
    vad_rms_threshold: float = 0.015
    silence_duration_seconds: float = 2.4
    min_speech_seconds: float = 0.35
    max_speech_seconds: float = 30.0
    wake_early_flush_seconds: float = 0.8
    wake_early_max_speech_seconds: float = 1.6


class InputControlConfig(BaseModel):
    enabled: bool = True
    dry_run: bool = False
    corner_failsafe: bool = True
    action_delay_seconds: float = 0.15


class RemoteConfig(BaseModel):
    """Control de otro computador mediante capturadora de pantalla y puente HID."""

    hid_base_url: str = "http://hidbridge.local"
    hid_timeout_seconds: float = 5.0
    capture_device: str = "0"
    capture_resolution: str = "1920x1080"
    capture_input_fps: int = 30
    capture_stream_fps: float = 3.0
    capture_pixel_format: str = "uyvy422"
    ffmpeg_quality: int = 2
    first_frame_timeout_seconds: float = 8.0
    stale_frame_seconds: float = 5.0
    start_in_remote: bool = False
    translate_spanish_layout: bool = True
    prompt_reminder: bool = True
    preview_max_width: int = 360


class SkillsConfig(BaseModel):
    """Sistema de skills persistentes creadas desde tareas exitosas."""

    enabled: bool = True
    dir: str = "~/.config/computer/skills"
    auto_inject: bool = True


class CalibrationConfig(BaseModel):
    """Corrección afín de coordenadas normalizadas [0,1000] aprendida con el juego de calibración.

    Por defecto está desactivada: la calibración vainilla (sin corrección) es la configuración base.
    """

    enabled: bool = False
    x_scale: float = 1.0
    x_offset: float = 0.0
    y_scale: float = 1.0
    y_offset: float = 0.0
    samples: int = 0
    updated_at: str = ""
    last_error_px: float = 0.0


class VaultConfig(BaseModel):
    """Vault cifrado de credenciales con clave maestra en macOS Keychain."""

    enabled: bool = True
    path: str = "~/.config/computer/vault.enc"
    keychain_service: str = "computer-vault"
    keychain_account: str = "master"


class ContextConfig(BaseModel):
    """Memoria contextual por fuente con frescura/TTL, watermarks y episodios."""

    enabled: bool = True
    dir: str = "~/.config/computer/context"
    global_max_chars: int = 3500
    task_max_chars: int = 6000
    default_ttl_seconds: int = 1800
    email_ttl_seconds: int = 900
    web_ttl_seconds: int = 3600
    app_ttl_seconds: int = 1800
    max_items_per_source: int = 12
    source_ttls: dict[str, int] = Field(default_factory=dict)


class HotkeysConfig(BaseModel):
    enabled: bool = True
    kill_switch: str = "<cmd>+<shift>+<esc>"
    manual_trigger: str = "<cmd>+<shift>+s"


class TTSConfig(BaseModel):
    enabled: bool = True
    voice: str = "Paulina"
    rate: int = 205
    pitch_shift: int = 3
    pitch_mod: int | None = 80
    chime_enabled: bool = True
    chime_volume: float = Field(default=0.35, ge=0.0, le=1.0)
    ack_sound_path: str | None = None


class ComputerConfig(BaseModel):
    ai: AIConfig = Field(default_factory=AIConfig)
    screen: ScreenConfig = Field(default_factory=ScreenConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    input_control: InputControlConfig = Field(default_factory=InputControlConfig)
    remote: RemoteConfig = Field(default_factory=RemoteConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    vault: VaultConfig = Field(default_factory=VaultConfig)
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    hotkeys: HotkeysConfig = Field(default_factory=HotkeysConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)


def _user_config_path() -> Path:
    return Path.home() / ".config" / "computer" / "config.yaml"


USER_CONFIG_PATH = _user_config_path()
DEFAULT_CONFIG_PATHS = [Path("config.yaml"), USER_CONFIG_PATH]


def _effective_config_paths() -> list[Path]:
    """Rutas candidatas de configuración.

    Cuando el proceso corre desde el HOME (la app lanzada desde Finder), no se usa
    `~/config.yaml` como configuración: se usa `~/.config/computer/config.yaml`.
    Desde un directorio de proyecto/desarrollo sí se prioriza `./config.yaml`.
    """
    paths: list[Path] = []
    try:
        cwd = Path.cwd().resolve()
        home = Path.home().resolve()
    except Exception:
        cwd = home = None
    if cwd is not None and home is not None and cwd != home:
        paths.append(Path("config.yaml"))
    paths.append(_user_config_path())
    return paths


def resolve_config_path(config_path: str | Path | None = None) -> Path:
    """Devuelve la ruta de config.yaml activa (existente o por defecto)."""
    if config_path is not None:
        return Path(config_path).expanduser()
    candidates = _effective_config_paths()
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def save_config(cfg: ComputerConfig, config_path: str | Path | None = None) -> Path:
    """Guarda la configuración actual en disco en formato YAML."""
    path = resolve_config_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(cfg.model_dump(), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def load_config(config_path: str | Path | None = None) -> ComputerConfig:
    """Carga la configuración desde YAML y aplica sobreescrituras de entorno."""
    raw: dict = {}

    if config_path is not None:
        path = Path(config_path).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"No se encontró el archivo de configuración: {path}")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    else:
        for candidate in _effective_config_paths():
            if candidate.exists():
                raw = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
                break

    cfg = ComputerConfig.model_validate(raw)

    # Sobreescrituras por variables de entorno
    if env_url := os.getenv("COMPUTER_AI_BASE_URL"):
        cfg.ai.base_url = env_url
    if env_key := os.getenv("COMPUTER_AI_API_KEY"):
        cfg.ai.api_key = env_key
    if env_model := os.getenv("COMPUTER_AI_MODEL"):
        cfg.ai.model = env_model
    if env_wake := os.getenv("COMPUTER_WAKE_WORDS"):
        cfg.audio.wake_words = [w.strip() for w in env_wake.split(",") if w.strip()]
    if env_hid := os.getenv("COMPUTER_HID_BASE_URL"):
        cfg.remote.hid_base_url = env_hid
    if env_capture := os.getenv("COMPUTER_CAPTURE_DEVICE"):
        cfg.remote.capture_device = env_capture
    if env_remote := os.getenv("COMPUTER_START_IN_REMOTE"):
        cfg.remote.start_in_remote = env_remote.strip().lower() in ("1", "true", "yes", "si", "sí", "on")
    if env_skills_dir := os.getenv("COMPUTER_SKILLS_DIR"):
        cfg.skills.dir = env_skills_dir
    if env_context_dir := os.getenv("COMPUTER_CONTEXT_DIR"):
        cfg.context.dir = env_context_dir

    return cfg
