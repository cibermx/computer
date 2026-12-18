"""Atajos globales en macOS para parada de emergencia (kill switch) y activación manual."""

from __future__ import annotations

import logging
from typing import Callable

from pynput import keyboard

from computer.config import HotkeysConfig

logger = logging.getLogger(__name__)


class HotkeyManager:
    """Registra atajos globales con pynput en un hilo en segundo plano."""

    def __init__(
        self,
        config: HotkeysConfig,
        *,
        on_kill_switch: Callable[[], None],
        on_manual_trigger: Callable[[], None],
    ) -> None:
        self._config = config
        self._on_kill_switch = on_kill_switch
        self._on_manual_trigger = on_manual_trigger
        self._listener: keyboard.GlobalHotKeys | None = None

    def start(self) -> None:
        if not self._config.enabled:
            return
        mapping: dict[str, Callable[[], None]] = {}
        if self._config.kill_switch:
            mapping[self._config.kill_switch] = self._safe_wrap(self._on_kill_switch)
        if self._config.manual_trigger:
            mapping[self._config.manual_trigger] = self._safe_wrap(self._on_manual_trigger)

        if not mapping:
            return

        try:
            self._listener = keyboard.GlobalHotKeys(mapping)
            self._listener.start()
            logger.info("Atajos globales activos: %s", ", ".join(mapping.keys()))
        except Exception as exc:
            logger.warning(
                "No se pudieron iniciar los atajos globales (revisa permiso de Accesibilidad): %s",
                exc,
            )

    def stop(self) -> None:
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

    @staticmethod
    def _safe_wrap(fn: Callable[[], None]) -> Callable[[], None]:
        def _wrapped() -> None:
            try:
                fn()
            except Exception as exc:
                logger.error("Error al ejecutar atajo global: %s", exc)

        return _wrapped
