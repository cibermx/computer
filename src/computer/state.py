"""Estado compartido y sincronizado del demonio Computer."""

from __future__ import annotations

import threading
from enum import Enum
from typing import Callable


class DaemonState(str, Enum):
    IDLE = "idle"           # Solo escucha local (VAD + wake word), sin enviar pantalla a IA
    LISTENING = "listening" # Ventana corta esperando la orden tras decir la palabra clave
    ACTIVE = "active"       # Monitoreo activo de pantalla con IA + ejecución de acciones
    PAUSED = "paused"       # Micrófono y monitoreo pausados manualmente
    STOPPING = "stopping"   # Apagando el demonio


StateListener = Callable[[DaemonState, str], None]


class StateStore:
    """Almacena el estado actual y notifica cambios de forma segura entre hilos."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = DaemonState.IDLE
        self._detail = "En espera de palabra clave"
        self._listeners: list[StateListener] = []

    @property
    def state(self) -> DaemonState:
        with self._lock:
            return self._state

    @property
    def detail(self) -> str:
        with self._lock:
            return self._detail

    def subscribe(self, listener: StateListener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def set_state(self, state: DaemonState, detail: str = "") -> None:
        with self._lock:
            self._state = state
            self._detail = detail
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(state, detail)
            except Exception:
                pass
