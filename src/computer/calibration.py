"""Juego de auto-calibración de coordenadas y ventana fullscreen de objetivos."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import objc
from AppKit import (
    NSBackingStoreBuffered,
    NSBezierPath,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSMakePoint,
    NSMakeRect,
    NSMakeSize,
    NSObject,
    NSScreen,
    NSScreenSaverWindowLevel,
    NSString,
    NSView,
    NSViewHeightSizable,
    NSViewWidthSizable,
    NSWindow,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowStyleMaskBorderless,
)

logger = logging.getLogger(__name__)

TARGETS: list[tuple[str, float, float]] = [
    ("superior izquierda", 100.0, 100.0),
    ("superior derecha", 900.0, 100.0),
    ("inferior derecha", 900.0, 900.0),
    ("inferior izquierda", 100.0, 900.0),
]


def clamp_norm(value: float) -> float:
    return max(0.0, min(1000.0, float(value)))


def target_radius_px(width: int, height: int) -> float:
    return max(45.0, min(120.0, min(width, height) * 0.06))


def point_distance_px(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    width: int,
    height: int,
) -> float:
    dx = (float(ax) - float(bx)) / 1000.0 * float(width)
    dy = (float(ay) - float(by)) / 1000.0 * float(height)
    return math.hypot(dx, dy)


@dataclass(frozen=True)
class CalibrationFit:
    x_scale: float
    x_offset: float
    y_scale: float
    y_offset: float
    mean_error_before_px: float
    mean_error_after_px: float
    accepted: bool
    reason: str = ""


def _fit_axis(requested: list[float], targets: list[float]) -> tuple[float, float]:
    n = len(requested)
    if n == 0:
        return 1.0, 0.0
    mean_r = sum(requested) / n
    mean_t = sum(targets) / n
    var = sum((r - mean_r) ** 2 for r in requested)
    if var < 1e-6:
        return 1.0, 0.0
    cov = sum((r - mean_r) * (t - mean_t) for r, t in zip(requested, targets))
    scale = cov / var
    offset = mean_t - scale * mean_r
    return scale, offset


def fit_calibration(
    samples: list[tuple[float, float, float, float]],
    width: int,
    height: int,
) -> CalibrationFit:
    """Ajusta una transformación afín (por eje) desde puntos pedidos por la IA a los objetivos.

    Cada muestra es `(target_x, target_y, requested_x, requested_y)` en coordenadas [0, 1000].
    """
    if not samples:
        return CalibrationFit(1.0, 0.0, 1.0, 0.0, 0.0, 0.0, False, "sin muestras")
    targets_x = [s[0] for s in samples]
    targets_y = [s[1] for s in samples]
    req_x = [s[2] for s in samples]
    req_y = [s[3] for s in samples]
    x_scale, x_offset = _fit_axis(req_x, targets_x)
    y_scale, y_offset = _fit_axis(req_y, targets_y)

    before = [
        point_distance_px(rx, ry, tx, ty, width, height)
        for tx, ty, rx, ry in samples
    ]
    after = []
    for tx, ty, rx, ry in samples:
        cx = clamp_norm(rx * x_scale + x_offset)
        cy = clamp_norm(ry * y_scale + y_offset)
        after.append(point_distance_px(cx, cy, tx, ty, width, height))
    mean_before = sum(before) / len(before)
    mean_after = sum(after) / len(after)

    accepted = True
    reason = ""
    if not all(math.isfinite(v) for v in (x_scale, x_offset, y_scale, y_offset)):
        accepted = False
        reason = "valores no finitos"
    elif not (0.5 <= x_scale <= 2.0 and 0.5 <= y_scale <= 2.0):
        accepted = False
        reason = f"escala fuera de rango (x={x_scale:.2f}, y={y_scale:.2f})"
    elif any(a > b * 1.15 + 8.0 for a, b in zip(after, before)):
        accepted = False
        reason = "el ajuste empeora muestras que ya eran precisas"
    elif mean_before > 10.0 and mean_after > mean_before * 0.75:
        accepted = False
        reason = "la mejora del error es insuficiente"
    elif mean_after > mean_before + 1.0:
        accepted = False
        reason = "el ajuste no mejora el error"
    return CalibrationFit(
        x_scale=x_scale,
        x_offset=x_offset,
        y_scale=y_scale,
        y_offset=y_offset,
        mean_error_before_px=mean_before,
        mean_error_after_px=mean_after,
        accepted=accepted,
        reason=reason,
    )


def apply_calibration(x: float, y: float, calibration: Any) -> tuple[float, float]:
    if calibration is None or not getattr(calibration, "enabled", False):
        return clamp_norm(x), clamp_norm(y)
    cx = float(x) * float(getattr(calibration, "x_scale", 1.0)) + float(
        getattr(calibration, "x_offset", 0.0)
    )
    cy = float(y) * float(getattr(calibration, "y_scale", 1.0)) + float(
        getattr(calibration, "y_offset", 0.0)
    )
    return clamp_norm(cx), clamp_norm(cy)


def parse_point_response(text: str) -> tuple[float, float] | None:
    """Extrae coordenadas x,y de la respuesta de la IA (JSON o números sueltos)."""
    raw = (text or "").strip()
    if not raw:
        return None
    candidates: list[str] = [raw]
    for match in re.finditer(r"\{[^{}]*\}", raw, flags=re.DOTALL):
        candidates.append(match.group(0))
    if re.search(r"\bnot found\b|no (?:está|esta|encontrado|se encontr[oó])", raw, flags=re.IGNORECASE):
        return None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict):
            if data.get("found") is False:
                return None
            if "x" in data and "y" in data:
                try:
                    x = float(data["x"])
                    y = float(data["y"])
                    if math.isfinite(x) and math.isfinite(y):
                        return clamp_norm(x), clamp_norm(y)
                except Exception:
                    pass
        elif isinstance(data, list) and len(data) >= 2:
            try:
                x = float(data[0])
                y = float(data[1])
                if math.isfinite(x) and math.isfinite(y):
                    return clamp_norm(x), clamp_norm(y)
            except Exception:
                pass
    match = re.search(
        r"[\"']?x[\"']?\s*[:=]\s*(-?\d+(?:\.\d+)?).*?[\"']?y[\"']?\s*[:=]\s*(-?\d+(?:\.\d+)?)",
        raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if match:
        try:
            x = float(match.group(1))
            y = float(match.group(2))
            if math.isfinite(x) and math.isfinite(y):
                return clamp_norm(x), clamp_norm(y)
        except Exception:
            pass
    return None


class CalibrationSession:
    """Estado compartido (thread-safe) entre el hilo de calibración y la ventana AppKit."""

    def __init__(self, total: int = len(TARGETS)) -> None:
        self._lock = threading.Lock()
        first_label, first_x, first_y = TARGETS[0] if TARGETS else ("", 500.0, 500.0)
        self._state: dict[str, Any] = {
            "active": True,
            "done": False,
            "success": False,
            "index": 0,
            "total": total,
            "label": first_label,
            "target_x": first_x,
            "target_y": first_y,
            "hit": None,
            "hits": 0,
            "message": "Preparando calibración...",
            "summary": "",
        }

    def update(self, **kwargs: Any) -> None:
        with self._lock:
            self._state.update(kwargs)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)


class CalibrationView(NSView):
    def initWithFrame_(self, frame):
        self = objc.super(CalibrationView, self).initWithFrame_(frame)
        if self is not None:
            self._state = {}
        return self

    def isFlipped(self):
        return True

    def updateState_(self, state) -> None:
        new_state = dict(state or {})
        if new_state == self._state:
            return
        self._state = new_state
        self.setNeedsDisplay_(True)

    def mouseDown_(self, _event) -> None:
        # Absorbe el clic dentro de la ventana de calibración; no debe pasar a otras apps.
        pass

    def _draw_centered(self, text, cx, y, attrs) -> None:
        ns = NSString.stringWithString_(str(text))
        if not ns:
            return
        size = ns.sizeWithAttributes_(attrs)
        ns.drawAtPoint_withAttributes_(NSMakePoint(cx - size.width / 2.0, y), attrs)

    def drawRect_(self, _dirty_rect) -> None:
        bounds = self.bounds()
        w = float(bounds.size.width)
        h = float(bounds.size.height)
        # Fondo oscuro
        NSColor.colorWithCalibratedRed_green_blue_alpha_(0.03, 0.05, 0.11, 1.0).setFill()
        NSBezierPath.fillRect_(bounds)

        state = self._state
        title_attrs = {
            NSFontAttributeName: NSFont.boldSystemFontOfSize_(30.0),
            NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.96, 0.71, 0.25, 1.0
            ),
        }
        sub_attrs = {
            NSFontAttributeName: NSFont.systemFontOfSize_(20.0),
            NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.86, 0.92, 1.0, 0.95
            ),
        }
        self._draw_centered("CALIBRACIÓN DE COORDENADAS", w / 2.0, 70.0, title_attrs)

        done = bool(state.get("done"))
        if done:
            summary = str(state.get("summary") or state.get("message") or "Calibración terminada")
            success = bool(state.get("success"))
            result_attrs = {
                NSFontAttributeName: NSFont.boldSystemFontOfSize_(28.0),
                NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.30, 0.90, 0.55, 1.0
                )
                if success
                else NSColor.colorWithCalibratedRed_green_blue_alpha_(0.98, 0.35, 0.32, 1.0),
            }
            self._draw_centered(
                "Calibración completada" if success else "Calibración no aplicada",
                w / 2.0,
                h / 2.0 - 40.0,
                result_attrs,
            )
            self._draw_centered(summary, w / 2.0, h / 2.0 + 10.0, sub_attrs)
            return

        index = int(state.get("index", 0))
        total = max(1, int(state.get("total", 1)))
        label = str(state.get("label") or "")
        message = str(state.get("message") or "")
        self._draw_centered(
            f"Objetivo {index + 1}/{total} — {label}", w / 2.0, 122.0, sub_attrs
        )
        if message:
            self._draw_centered(message, w / 2.0, h - 150.0, sub_attrs)

        tx = float(state.get("target_x", 500.0))
        ty = float(state.get("target_y", 500.0))
        cx = tx / 1000.0 * w
        cy = ty / 1000.0 * h
        radius = max(45.0, min(120.0, min(w, h) * 0.06))
        hit = state.get("hit")

        # Halo y botón circular
        halo_r = radius + 18.0
        halo = NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(cx - halo_r, cy - halo_r, halo_r * 2.0, halo_r * 2.0)
        )
        NSColor.colorWithCalibratedRed_green_blue_alpha_(0.20, 0.85, 1.0, 0.16).setFill()
        halo.fill()

        circle = NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(cx - radius, cy - radius, radius * 2.0, radius * 2.0)
        )
        if hit is True:
            fill = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.12, 0.72, 0.38, 0.95)
            stroke = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.55, 1.0, 0.72, 1.0)
        elif hit is False:
            fill = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.72, 0.20, 0.22, 0.95)
            stroke = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.60, 0.55, 1.0)
        else:
            fill = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.96, 0.71, 0.25, 0.96)
            stroke = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.25, 0.88, 1.0, 0.95)
        fill.setFill()
        circle.fill()
        stroke.setStroke()
        circle.setLineWidth_(5.0)
        circle.stroke()

        label_attrs = {
            NSFontAttributeName: NSFont.boldSystemFontOfSize_(radius * 0.32),
            NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.04, 0.07, 0.14, 1.0
            ),
        }
        ns_label = NSString.stringWithString_("TOCA")
        label_size = ns_label.sizeWithAttributes_(label_attrs)
        # Texto centrado verticalmente dentro del círculo
        ns_label.drawAtPoint_withAttributes_(
            NSMakePoint(
                cx - label_size.width / 2.0,
                cy - label_size.height / 2.0,
            ),
            label_attrs,
        )


class CalibrationWindowController(NSObject):
    def initWithOnClose_(self, on_close):
        self = objc.super(CalibrationWindowController, self).init()
        if self is None:
            return None
        self._on_close = on_close
        self._window = None
        self._view = None
        self._visible = False
        self._build_window()
        return self

    def _build_window(self) -> None:
        screen = NSScreen.mainScreen()
        frame = screen.frame() if screen is not None else NSMakeRect(0, 0, 1440, 900)
        window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            NSWindowStyleMaskBorderless,
            NSBackingStoreBuffered,
            False,
        )
        window.setLevel_(NSScreenSaverWindowLevel)
        window.setOpaque_(True)
        window.setBackgroundColor_(NSColor.blackColor())
        window.setReleasedWhenClosed_(False)
        window.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        view = CalibrationView.alloc().initWithFrame_(
            NSMakeRect(0, 0, frame.size.width, frame.size.height)
        )
        view.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        window.setContentView_(view)
        self._window = window
        self._view = view

    def show(self) -> None:
        try:
            from AppKit import NSApplication

            app = NSApplication.sharedApplication()
            app.activateIgnoringOtherApps_(True)
            self._window.makeKeyAndOrderFront_(None)
            self._visible = True
        except Exception as exc:
            logger.warning("No se pudo mostrar ventana de calibración: %s", exc)

    def hide(self) -> None:
        if self._window is not None:
            try:
                self._window.orderOut_(None)
            except Exception:
                pass
        self._visible = False
        if self._on_close is not None:
            try:
                self._on_close()
            except Exception:
                pass

    def renderState_(self, state: dict[str, Any]) -> None:
        if self._view is not None:
            try:
                self._view.updateState_(state)
            except Exception as exc:
                logger.debug("No se pudo actualizar ventana de calibración: %s", exc)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
