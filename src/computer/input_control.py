"""Control de mouse y teclado en macOS con protección failsafe y modo simulación."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Sequence

from pynput.keyboard import Controller as KeyboardController
from pynput.keyboard import Key
from pynput.mouse import Button
from pynput.mouse import Controller as MouseController

from computer.config import InputControlConfig
from computer.screen import MonitorGeometry


class FailsafeTriggeredError(RuntimeError):
    """Se lanza cuando el usuario mueve el mouse a la esquina de emergencia (0,0)."""


def is_accessibility_trusted() -> bool:
    """Devuelve True si macOS otorgó permiso de Accesibilidad a este proceso."""
    if sys.platform != "darwin":
        return True
    try:
        from ApplicationServices import AXIsProcessTrusted

        return bool(AXIsProcessTrusted())
    except Exception:
        return True


def request_accessibility_permission() -> bool:
    """Solicita a macOS el permiso de Accesibilidad y abre la ventana de Ajustes."""
    if sys.platform != "darwin":
        return True
    trusted = False
    try:
        from ApplicationServices import (
            AXIsProcessTrustedWithOptions,
            kAXTrustedCheckOptionPrompt,
        )

        trusted = bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True}))
    except Exception:
        trusted = is_accessibility_trusted()

    if not trusted:
        subprocess.Popen(
            [
                "open",
                "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
            ]
        )
    return trusted


def find_macos_app_name(query: str) -> str:
    """Resuelve nombres cortos como 'Brave' a 'Brave Browser' buscando en /Applications."""
    cleaned = query.strip()
    if not cleaned:
        return cleaned
    lower = cleaned.lower()
    search_dirs = [
        Path("/Applications"),
        Path("/System/Applications"),
        Path("/System/Applications/Utilities"),
        Path.home() / "Applications",
    ]
    exact_match: str | None = None
    partial_match: str | None = None
    for base in search_dirs:
        if not base.exists():
            continue
        for entry in base.iterdir():
            if entry.suffix.lower() != ".app":
                continue
            stem = entry.stem
            if stem.lower() == lower:
                exact_match = stem
                break
            if lower in stem.lower() and partial_match is None:
                partial_match = stem
        if exact_match:
            break
    return exact_match or partial_match or cleaned


_KEY_MAP: dict[str, Key] = {
    "cmd": Key.cmd,
    "command": Key.cmd,
    "super": Key.cmd,
    "ctrl": Key.ctrl,
    "control": Key.ctrl,
    "alt": Key.alt,
    "option": Key.alt,
    "shift": Key.shift,
    "enter": Key.enter,
    "return": Key.enter,
    "tab": Key.tab,
    "esc": Key.esc,
    "escape": Key.esc,
    "space": Key.space,
    "backspace": Key.backspace,
    "delete": Key.delete,
    "up": Key.up,
    "down": Key.down,
    "left": Key.left,
    "right": Key.right,
    "home": Key.home,
    "end": Key.end,
    "page_up": Key.page_up,
    "page_down": Key.page_down,
    "f1": Key.f1,
    "f2": Key.f2,
    "f3": Key.f3,
    "f4": Key.f4,
    "f5": Key.f5,
    "f6": Key.f6,
    "f7": Key.f7,
    "f8": Key.f8,
    "f9": Key.f9,
    "f10": Key.f10,
    "f11": Key.f11,
    "f12": Key.f12,
}

_BUTTON_MAP: dict[str, Button] = {
    "left": Button.left,
    "right": Button.right,
    "middle": Button.middle,
}


def resolve_key(name: str) -> Key | str:
    normalized = name.strip().lower()
    if normalized in _KEY_MAP:
        return _KEY_MAP[normalized]
    if len(name) == 1:
        return name
    raise ValueError(f"Tecla no soportada: {name!r}")


class InputController:
    """Ejecuta acciones de mouse y teclado a partir de coordenadas normalizadas [0, 1000]."""

    def __init__(self, config: InputControlConfig) -> None:
        self._config = config
        self._mouse = MouseController()
        self._keyboard = KeyboardController()

    def _guard(self) -> tuple[bool, str | None]:
        """Valida si el control está habilitado, permisos macOS y failsafe de esquina.

        Retorna `(ejecutar_fisicamente, mensaje_si_bloqueado)`.
        """
        if not self._config.enabled:
            return False, None
        if self._config.dry_run:
            return False, None
        if not is_accessibility_trusted():
            return (
                False,
                "ERROR: macOS bloqueó la acción de mouse/teclado porque este proceso no tiene "
                "permiso de Accesibilidad. Habilítalo en Ajustes del Sistema > Privacidad y "
                "seguridad > Accesibilidad (para abrir apps puedes usar la herramienta open_app).",
            )
        if self._config.corner_failsafe:
            pos_x, pos_y = self._mouse.position
            if pos_x <= 2 and pos_y <= 2:
                raise FailsafeTriggeredError(
                    "Parada de emergencia activada: mouse en la esquina superior izquierda (0,0)."
                )
        return True, None

    def _pause(self) -> None:
        if self._config.action_delay_seconds > 0:
            time.sleep(self._config.action_delay_seconds)

    def open_app(self, app_name: str) -> str:
        resolved = find_macos_app_name(app_name)
        if not self._config.enabled or self._config.dry_run:
            return f"[simulación] open_app({resolved!r})"
        if sys.platform != "darwin":
            return "ERROR: open_app solo está soportado en macOS."
        proc = subprocess.run(
            ["open", "-a", resolved],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            return f"ERROR al abrir {resolved!r}: {err}"
        self._pause()
        return f"Aplicación abierta: {resolved}"

    def move_mouse(self, geometry: MonitorGeometry, x: float, y: float) -> str:
        lx, ly = geometry.normalized_to_logical(x, y)
        ok, err = self._guard()
        if not ok:
            return err or f"[simulación] move_mouse({lx}, {ly})"
        self._mouse.position = (lx, ly)
        self._pause()
        return f"Mouse movido a ({lx}, {ly})"

    def click(
        self,
        geometry: MonitorGeometry,
        x: float,
        y: float,
        button: str = "left",
        clicks: int = 1,
    ) -> str:
        lx, ly = geometry.normalized_to_logical(x, y)
        btn = _BUTTON_MAP.get(button.lower(), Button.left)
        count = max(1, min(3, int(clicks)))
        ok, err = self._guard()
        if not ok:
            return err or f"[simulación] click({lx}, {ly}, button={button}, clicks={count})"
        self._mouse.position = (lx, ly)
        time.sleep(0.05)
        self._mouse.click(btn, count)
        self._pause()
        return f"Clic ({button} x{count}) en ({lx}, {ly})"

    def drag(
        self,
        geometry: MonitorGeometry,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        button: str = "left",
    ) -> str:
        sx, sy = geometry.normalized_to_logical(from_x, from_y)
        ex, ey = geometry.normalized_to_logical(to_x, to_y)
        btn = _BUTTON_MAP.get(button.lower(), Button.left)
        ok, err = self._guard()
        if not ok:
            return err or f"[simulación] drag(({sx}, {sy}) -> ({ex}, {ey}))"
        self._mouse.position = (sx, sy)
        time.sleep(0.05)
        self._mouse.press(btn)
        time.sleep(0.05)
        self._mouse.position = (ex, ey)
        time.sleep(0.05)
        self._mouse.release(btn)
        self._pause()
        return f"Arrastre desde ({sx}, {sy}) hasta ({ex}, {ey})"

    def scroll(
        self,
        geometry: MonitorGeometry,
        x: float,
        y: float,
        dx: int = 0,
        dy: int = -3,
    ) -> str:
        lx, ly = geometry.normalized_to_logical(x, y)
        ok, err = self._guard()
        if not ok:
            return err or f"[simulación] scroll({lx}, {ly}, dx={dx}, dy={dy})"
        self._mouse.position = (lx, ly)
        time.sleep(0.04)
        self._mouse.scroll(int(dx), int(dy))
        self._pause()
        return f"Scroll ({dx}, {dy}) en ({lx}, {ly})"

    def type_text(self, text: str) -> str:
        ok, err = self._guard()
        if not ok:
            return err or f"[simulación] type_text({text!r})"
        if sys.platform == "darwin":
            self._type_text_macos(text)
        else:
            self._keyboard.type(text)
        self._pause()
        return f"Texto escrito ({len(text)} caracteres)"

    def _type_text_macos(self, text: str) -> None:
        """Escribe texto en macOS vía portapapeles + Cmd+V para preservar espacios y tildes."""
        prev_clip: bytes | None = None
        try:
            res = subprocess.run(["pbpaste"], capture_output=True, check=False)
            if res.returncode == 0:
                prev_clip = res.stdout
        except Exception:
            prev_clip = None

        try:
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
            time.sleep(0.03)
            self._send_macos_cmd_v()
            time.sleep(0.08)
        finally:
            if prev_clip is not None:
                try:
                    subprocess.run(["pbcopy"], input=prev_clip, check=False)
                except Exception:
                    pass

    def _send_macos_cmd_v(self) -> None:
        try:
            import Quartz

            # Keycode virtual 9 = 'v' en macOS
            ev_down = Quartz.CGEventCreateKeyboardEvent(None, 9, True)
            Quartz.CGEventSetFlags(ev_down, Quartz.kCGEventFlagMaskCommand)
            ev_up = Quartz.CGEventCreateKeyboardEvent(None, 9, False)
            Quartz.CGEventSetFlags(ev_up, Quartz.kCGEventFlagMaskCommand)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
        except Exception:
            with self._keyboard.pressed(Key.cmd):
                self._keyboard.press("v")
                self._keyboard.release("v")

    def press_key(self, key: str, modifiers: Sequence[str] | None = None) -> str:
        resolved_key = resolve_key(key)
        resolved_mods = [resolve_key(m) for m in (modifiers or [])]
        combo = "+".join([*(modifiers or []), key])
        ok, err = self._guard()
        if not ok:
            return err or f"[simulación] press_key({combo})"
        for mod in resolved_mods:
            self._keyboard.press(mod)
        try:
            self._keyboard.press(resolved_key)
            self._keyboard.release(resolved_key)
        finally:
            for mod in reversed(resolved_mods):
                self._keyboard.release(mod)
        self._pause()
        return f"Tecla presionada: {combo}"
