"""Overlay transparente click-through en macOS: HUD, clics, recuadros, ticket verde y Enterprise volando."""

from __future__ import annotations

import base64
import logging
import math
import sys
import threading
import time
from dataclasses import dataclass
from typing import Literal

logger = logging.getLogger(__name__)

EffectKind = Literal["checkmark", "enterprise_flyby", "error", "banner"]


@dataclass(frozen=True)
class PointAnnotation:
    x: float
    y: float
    label: str
    expires_at: float


@dataclass(frozen=True)
class BoxAnnotation:
    x: float
    y: float
    width: float
    height: float
    label: str
    expires_at: float


@dataclass(frozen=True)
class EffectAnnotation:
    kind: EffectKind
    label: str
    started_at: float
    expires_at: float


@dataclass(frozen=True)
class ActiveTask:
    goal: str
    step: int = 0
    max_steps: int = 0
    detail: str = ""


class ScreenOverlay:
    """Gestiona estado thread-safe del overlay; se renderiza en el hilo principal de AppKit."""

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled and (sys.platform == "darwin")
        self._lock = threading.RLock()
        self._status_text: str = ""
        self._points: list[PointAnnotation] = []
        self._boxes: list[BoxAnnotation] = []
        self._effects: list[EffectAnnotation] = []
        self._preview_data_uri: str = ""
        self._preview_version: int = 0
        self._last_preview_version: int = -1
        self._preview_max_width: float = 360.0
        self._active_task: ActiveTask | None = None
        self._dirty = False

        # Recursos AppKit (inicializados perezosamente en el hilo principal)
        self._window = None
        self._view = None
        self._visible = False
        self._screen_height = 900.0

    @property
    def enabled(self) -> bool:
        return self._enabled

    def show_preview(self, data_uri: str | None) -> None:
        """Muestra una vista previa en miniatura (p. ej. lo que ve la capturadora remota)."""
        if not self._enabled:
            return
        cleaned = (data_uri or "").strip()
        with self._lock:
            if cleaned == self._preview_data_uri:
                return
            self._preview_data_uri = cleaned
            self._preview_version += 1
            self._dirty = True

    def clear_preview(self) -> None:
        if not self._enabled:
            return
        with self._lock:
            if not self._preview_data_uri:
                return
            self._preview_data_uri = ""
            self._preview_version += 1
            self._dirty = True

    def preview_snapshot(self) -> tuple[str, int]:
        with self._lock:
            return self._preview_data_uri, self._preview_version

    @property
    def preview_max_width(self) -> int:
        with self._lock:
            return int(round(self._preview_max_width))

    def set_preview_max_width(self, width: int) -> None:
        value = float(max(160, min(4000, int(width))))
        with self._lock:
            if value == self._preview_max_width:
                return
            self._preview_max_width = value
            if self._enabled:
                self._dirty = True

    def set_active_task(
        self,
        goal: str,
        *,
        step: int = 0,
        max_steps: int = 0,
        detail: str = "",
    ) -> None:
        """Muestra en el overlay la tarea en curso que aún no ha terminado."""
        if not self._enabled:
            return
        cleaned_goal = " ".join(goal.strip().split())
        if not cleaned_goal:
            self.clear_active_task()
            return
        task = ActiveTask(
            goal=cleaned_goal,
            step=max(0, int(step)),
            max_steps=max(0, int(max_steps)),
            detail=" ".join(detail.strip().split()),
        )
        with self._lock:
            if task == self._active_task:
                return
            self._active_task = task
            self._dirty = True

    def clear_active_task(self) -> None:
        if not self._enabled:
            return
        with self._lock:
            if self._active_task is None:
                return
            self._active_task = None
            self._dirty = True

    def active_task_snapshot(self) -> ActiveTask | None:
        with self._lock:
            return self._active_task

    def show_status(self, text: str) -> None:
        if not self._enabled:
            return
        with self._lock:
            self._status_text = text.strip()
            self._dirty = True

    def highlight_point(
        self, x: float, y: float, label: str = "", duration_s: float = 2.0
    ) -> None:
        if not self._enabled:
            return
        now = time.monotonic()
        with self._lock:
            self._points = [p for p in self._points if p.expires_at > now]
            self._points.append(
                PointAnnotation(
                    x=float(x),
                    y=float(y),
                    label=label.strip(),
                    expires_at=now + max(0.4, duration_s),
                )
            )
            self._dirty = True

    def highlight_box(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        label: str = "",
        duration_s: float = 4.0,
    ) -> None:
        if not self._enabled:
            return
        now = time.monotonic()
        with self._lock:
            self._boxes = [b for b in self._boxes if b.expires_at > now]
            self._boxes.append(
                BoxAnnotation(
                    x=float(x),
                    y=float(y),
                    width=max(8.0, float(width)),
                    height=max(8.0, float(height)),
                    label=label.strip(),
                    expires_at=now + max(0.5, duration_s),
                )
            )
            self._dirty = True

    def show_effect(
        self,
        kind: EffectKind,
        label: str = "",
        duration_s: float | None = None,
    ) -> None:
        if not self._enabled:
            return
        default_dur = 2.8 if kind == "enterprise_flyby" else 1.5
        dur = max(0.5, min(12.0, float(duration_s if duration_s is not None else default_dur)))
        now = time.monotonic()
        with self._lock:
            self._effects = [e for e in self._effects if e.expires_at > now]
            self._effects.append(
                EffectAnnotation(
                    kind=kind,
                    label=label.strip(),
                    started_at=now,
                    expires_at=now + dur,
                )
            )
            self._dirty = True

    def clear(self) -> None:
        if not self._enabled:
            return
        with self._lock:
            self._status_text = ""
            self._points.clear()
            self._boxes.clear()
            self._effects.clear()
            self._dirty = True

    def snapshot(
        self,
    ) -> tuple[str, list[PointAnnotation], list[BoxAnnotation], list[EffectAnnotation]]:
        now = time.monotonic()
        with self._lock:
            before = (len(self._points), len(self._boxes), len(self._effects))
            self._points = [p for p in self._points if p.expires_at > now]
            self._boxes = [b for b in self._boxes if b.expires_at > now]
            self._effects = [e for e in self._effects if e.expires_at > now]
            if (len(self._points), len(self._boxes), len(self._effects)) != before:
                self._dirty = True
            return self._status_text, list(self._points), list(self._boxes), list(self._effects)

    def sync_on_main_thread(self) -> None:
        """Debe llamarse periódicamente desde el hilo principal de AppKit (ej. rumps.Timer)."""
        if not self._enabled:
            return

        status, points, boxes, effects = self.snapshot()
        preview_uri, preview_version = self.preview_snapshot()
        active_task = self.active_task_snapshot()
        has_content = bool(
            status or points or boxes or effects or preview_uri or active_task is not None
        )
        has_animation = bool(effects)

        with self._lock:
            dirty = self._dirty
            self._dirty = False

        if not has_content:
            if self._visible and self._window is not None:
                self._window.orderOut_(None)
                self._visible = False
            return

        if self._window is None:
            self._init_appkit_window()
            if self._window is None:
                return

        preview_changed = preview_version != self._last_preview_version
        if preview_changed:
            try:
                self._view.updatePreviewData_(preview_uri)
            except Exception as exc:
                logger.debug("No se pudo actualizar la vista previa del overlay: %s", exc)
            self._last_preview_version = preview_version

        if dirty or preview_changed or has_animation or not self._visible:
            self._view.updateData_points_boxes_effects_(status, points, boxes, effects)
            try:
                self._view.updateActiveTask_(active_task)
            except Exception as exc:
                logger.debug("No se pudo actualizar la tarea activa del overlay: %s", exc)
            self._view.setNeedsDisplay_(True)
            if not self._visible:
                self._window.orderFrontRegardless()
                self._visible = True

    def _init_appkit_window(self) -> None:
        try:
            import objc
            from AppKit import (
                NSBackingStoreBuffered,
                NSBezierPath,
                NSColor,
                NSCompositingOperationSourceOver,
                NSData,
                NSFont,
                NSFontAttributeName,
                NSForegroundColorAttributeName,
                NSImage,
                NSLineCapStyleRound,
                NSLineJoinStyleRound,
                NSMakePoint,
                NSMakeRect,
                NSScreen,
                NSStatusWindowLevel,
                NSString,
                NSView,
                NSWindow,
                NSWindowCollectionBehaviorCanJoinAllSpaces,
                NSWindowCollectionBehaviorFullScreenAuxiliary,
                NSWindowCollectionBehaviorStationary,
                NSWindowSharingNone,
                NSWindowStyleMaskBorderless,
            )

            screen = NSScreen.mainScreen()
            if screen is None:
                return
            frame = screen.frame()
            self._screen_height = float(frame.size.height)

            class _OverlayView(NSView):
                def initWithFrame_(self, rect):
                    self = objc.super(_OverlayView, self).initWithFrame_(rect)
                    if self is not None:
                        self._status = ""
                        self._points = []
                        self._boxes = []
                        self._effects = []
                        self._preview = None
                        self._active_task = None
                    return self

                def updateData_points_boxes_effects_(self, status, points, boxes, effects):
                    self._status = status
                    self._points = points
                    self._boxes = boxes
                    self._effects = effects

                def updateActiveTask_(self, active_task):
                    self._active_task = active_task

                def updatePreviewData_(self, data_uri):
                    image = None
                    if data_uri and "," in data_uri:
                        try:
                            raw = base64.b64decode(data_uri.split(",", 1)[1])
                            ns_data = NSData.dataWithBytes_length_(raw, len(raw))
                            candidate = NSImage.alloc().initWithData_(ns_data)
                            if candidate is not None and candidate.isValid():
                                image = candidate
                        except Exception:
                            image = None
                    self._preview = image

                def isFlipped(self):
                    return True

                def drawRect_(self, _dirty_rect):
                    bounds = self.bounds()
                    NSColor.clearColor().set()
                    NSBezierPath.fillRect_(bounds)

                    # 1. Pill HUD superior estilo LCARS si hay estado activo
                    if self._status:
                        font = NSFont.boldSystemFontOfSize_(13.0)
                        attrs = {
                            NSFontAttributeName: font,
                            NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                                0.96, 0.98, 1.0, 1.0
                            ),
                        }
                        ns_text = NSString.stringWithString_(self._status)
                        text_size = ns_text.sizeWithAttributes_(attrs)
                        pill_w = min(bounds.size.width - 80.0, text_size.width + 44.0)
                        pill_h = 34.0
                        pill_x = (bounds.size.width - pill_w) / 2.0
                        pill_y = 44.0

                        pill_rect = NSMakeRect(pill_x, pill_y, pill_w, pill_h)
                        pill_path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                            pill_rect, 17.0, 17.0
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.05, 0.09, 0.17, 0.86
                        ).setFill()
                        pill_path.fill()

                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.96, 0.71, 0.25, 0.95
                        ).setStroke()
                        pill_path.setLineWidth_(1.8)
                        pill_path.stroke()

                        dot = NSBezierPath.bezierPathWithOvalInRect_(
                            NSMakeRect(pill_x + 12.0, pill_y + 12.0, 10.0, 10.0)
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.25, 0.88, 1.0, 1.0
                        ).setFill()
                        dot.fill()

                        ns_text.drawAtPoint_withAttributes_(
                            NSMakePoint(
                                pill_x + 28.0,
                                pill_y + (pill_h - text_size.height) / 2.0 - 1.0,
                            ),
                            attrs,
                        )

                    # 2. Cajas resaltadas (draw_overlay / drag)
                    for box in self._boxes:
                        rect = NSMakeRect(box.x, box.y, box.width, box.height)
                        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                            rect, 8.0, 8.0
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.20, 0.85, 1.0, 0.14
                        ).setFill()
                        path.fill()
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.20, 0.85, 1.0, 0.95
                        ).setStroke()
                        path.setLineWidth_(2.5)
                        path.stroke()

                        if box.label:
                            self._draw_badge(box.x, max(40.0, box.y - 26.0), box.label)

                    # 3. Puntos / objetivos de clic
                    for pt in self._points:
                        outer = NSBezierPath.bezierPathWithOvalInRect_(
                            NSMakeRect(pt.x - 22.0, pt.y - 22.0, 44.0, 44.0)
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.96, 0.71, 0.25, 0.22
                        ).setFill()
                        outer.fill()
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.96, 0.71, 0.25, 0.95
                        ).setStroke()
                        outer.setLineWidth_(2.5)
                        outer.stroke()

                        inner = NSBezierPath.bezierPathWithOvalInRect_(
                            NSMakeRect(pt.x - 5.0, pt.y - 5.0, 10.0, 10.0)
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.25, 0.88, 1.0, 1.0
                        ).setFill()
                        inner.fill()

                        if pt.label:
                            self._draw_badge(pt.x + 26.0, pt.y - 12.0, pt.label)

                    # 4. Efectos animados (ticket verde, Enterprise volando, error, banner)
                    now = time.monotonic()
                    for eff in self._effects:
                        total = max(0.05, eff.expires_at - eff.started_at)
                        progress = max(0.0, min(1.0, (now - eff.started_at) / total))
                        # Suave fade-out en el último 25%
                        alpha = 1.0 if progress < 0.75 else max(0.0, (1.0 - progress) / 0.25)

                        if eff.kind == "checkmark":
                            self._draw_checkmark(bounds, alpha, eff.label)
                        elif eff.kind == "error":
                            self._draw_error(bounds, alpha, eff.label)
                        elif eff.kind == "enterprise_flyby":
                            self._draw_enterprise_flyby(bounds, progress, eff.label)
                        elif eff.kind == "banner" and eff.label:
                            self._draw_banner(bounds, alpha, eff.label)

                    # 5. Panel de tareas en curso (aún no terminadas)
                    if self._active_task is not None:
                        self._draw_active_task(bounds)

                    # 6. Vista previa en miniatura de lo que ve COMPUTER (manos remotas)
                    if self._preview is not None:
                        self._draw_preview(bounds)

                def _truncate_text(self, text: str, attrs, max_width: float):
                    candidate = NSString.stringWithString_(text)
                    if candidate.sizeWithAttributes_(attrs).width <= max_width:
                        return candidate
                    trimmed = text
                    while len(trimmed) > 1:
                        trimmed = trimmed[:-1]
                        candidate = NSString.stringWithString_(trimmed.rstrip() + "…")
                        if candidate.sizeWithAttributes_(attrs).width <= max_width:
                            return candidate
                    return NSString.stringWithString_("…")

                def _draw_active_task(self, bounds) -> None:
                    task = self._active_task
                    if task is None:
                        return
                    panel_w = min(560.0, max(320.0, bounds.size.width * 0.42))
                    panel_h = 98.0
                    panel_x = 28.0
                    panel_y = 94.0

                    panel_rect = NSMakeRect(panel_x, panel_y, panel_w, panel_h)
                    panel_path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        panel_rect, 12.0, 12.0
                    )
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.04, 0.07, 0.14, 0.91
                    ).setFill()
                    panel_path.fill()
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.25, 0.88, 1.0, 0.92
                    ).setStroke()
                    panel_path.setLineWidth_(2.0)
                    panel_path.stroke()

                    progress_text = "TAREA EN CURSO"
                    if task.max_steps > 0 and task.step > 0:
                        progress_text += f" · PASO {min(task.step, task.max_steps)}/{task.max_steps}"
                    header_font = NSFont.boldSystemFontOfSize_(11.0)
                    header_attrs = {
                        NSFontAttributeName: header_font,
                        NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.96, 0.71, 0.25, 0.98
                        ),
                    }
                    NSString.stringWithString_(progress_text).drawAtPoint_withAttributes_(
                        NSMakePoint(panel_x + 18.0, panel_y + 11.0), header_attrs
                    )

                    inner_w = panel_w - 36.0
                    goal_font = NSFont.boldSystemFontOfSize_(15.0)
                    goal_attrs = {
                        NSFontAttributeName: goal_font,
                        NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.96, 0.98, 1.0, 1.0
                        ),
                    }
                    goal_text = self._truncate_text(task.goal, goal_attrs, inner_w)
                    goal_text.drawAtPoint_withAttributes_(
                        NSMakePoint(panel_x + 18.0, panel_y + 31.0), goal_attrs
                    )

                    if task.detail:
                        detail_font = NSFont.systemFontOfSize_(12.0)
                        detail_attrs = {
                            NSFontAttributeName: detail_font,
                            NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                                0.68, 0.88, 1.0, 0.96
                            ),
                        }
                        detail_text = self._truncate_text(
                            "▸ " + task.detail, detail_attrs, inner_w
                        )
                        detail_text.drawAtPoint_withAttributes_(
                            NSMakePoint(panel_x + 18.0, panel_y + 54.0), detail_attrs
                        )

                    if task.max_steps > 0 and task.step > 0:
                        bar_x = panel_x + 18.0
                        bar_y = panel_y + panel_h - 16.0
                        bar_w = inner_w
                        bar_h = 4.0
                        track = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                            NSMakeRect(bar_x, bar_y, bar_w, bar_h), 2.0, 2.0
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.20, 0.30, 0.44, 0.85
                        ).setFill()
                        track.fill()
                        frac = max(0.0, min(1.0, task.step / float(task.max_steps)))
                        fill_w = max(1.0, bar_w * frac)
                        fill = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                            NSMakeRect(bar_x, bar_y, fill_w, bar_h), 2.0, 2.0
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.25, 0.88, 1.0, 0.95
                        ).setFill()
                        fill.fill()

                def _draw_preview(self, bounds) -> None:
                    try:
                        size = self._preview.size()
                        img_w = float(size.width)
                        img_h = float(size.height)
                    except Exception:
                        img_w, img_h = 16.0, 9.0
                    if img_w <= 0 or img_h <= 0:
                        img_w, img_h = 16.0, 9.0

                    max_w = min(self._preview_max_width, bounds.size.width * 0.86)
                    max_h = max(140.0, bounds.size.height * 0.78)
                    box_w = max(120.0, max_w)
                    box_h = box_w * img_h / img_w
                    if box_h > max_h:
                        box_h = max_h
                        box_w = box_h * img_w / img_h

                    margin = 22.0
                    box_x = bounds.size.width - box_w - margin
                    box_y = bounds.size.height - box_h - margin

                    frame_rect = NSMakeRect(box_x, box_y, box_w, box_h)
                    frame_path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        frame_rect, 10.0, 10.0
                    )
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.04, 0.07, 0.14, 0.94
                    ).setFill()
                    frame_path.fill()
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.96, 0.71, 0.25, 0.95
                    ).setStroke()
                    frame_path.setLineWidth_(2.0)
                    frame_path.stroke()

                    inset = 4.0
                    image_rect = NSMakeRect(
                        box_x + inset,
                        box_y + inset,
                        max(1.0, box_w - inset * 2.0),
                        max(1.0, box_h - inset * 2.0),
                    )
                    self._preview.drawInRect_fromRect_operation_fraction_respectFlipped_hints_(
                        image_rect,
                        NSMakeRect(0.0, 0.0, 0.0, 0.0),
                        NSCompositingOperationSourceOver,
                        1.0,
                        True,
                        None,
                    )

                    self._draw_badge(box_x + 4.0, max(4.0, box_y - 24.0), "MANOS REMOTAS · EN VIVO")

                def _draw_checkmark(self, bounds, alpha: float, label: str) -> None:
                    cx = bounds.size.width / 2.0
                    cy = bounds.size.height / 2.0
                    r = 56.0

                    # Halo exterior brillante
                    halo = NSBezierPath.bezierPathWithOvalInRect_(
                        NSMakeRect(cx - r - 10, cy - r - 10, (r + 10) * 2, (r + 10) * 2)
                    )
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.16, 0.82, 0.44, 0.22 * alpha
                    ).setFill()
                    halo.fill()

                    # Círculo verde principal
                    circle = NSBezierPath.bezierPathWithOvalInRect_(
                        NSMakeRect(cx - r, cy - r, r * 2, r * 2)
                    )
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.10, 0.68, 0.36, 0.90 * alpha
                    ).setFill()
                    circle.fill()
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.55, 1.0, 0.72, 0.95 * alpha
                    ).setStroke()
                    circle.setLineWidth_(3.0)
                    circle.stroke()

                    # Ticket ✓ blanco grueso y redondeado
                    check = NSBezierPath.bezierPath()
                    check.moveToPoint_(NSMakePoint(cx - 24.0, cy + 2.0))
                    check.lineToPoint_(NSMakePoint(cx - 6.0, cy + 20.0))
                    check.lineToPoint_(NSMakePoint(cx + 28.0, cy - 18.0))
                    check.setLineWidth_(9.0)
                    check.setLineCapStyle_(NSLineCapStyleRound)
                    check.setLineJoinStyle_(NSLineJoinStyleRound)
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 1.0, 1.0, alpha).setStroke()
                    check.stroke()

                    if label:
                        self._draw_centered_caption(cx, cy + r + 18.0, label, alpha)

                def _draw_error(self, bounds, alpha: float, label: str) -> None:
                    cx = bounds.size.width / 2.0
                    cy = bounds.size.height / 2.0
                    r = 52.0
                    circle = NSBezierPath.bezierPathWithOvalInRect_(
                        NSMakeRect(cx - r, cy - r, r * 2, r * 2)
                    )
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.82, 0.18, 0.22, 0.88 * alpha
                    ).setFill()
                    circle.fill()

                    cross = NSBezierPath.bezierPath()
                    cross.moveToPoint_(NSMakePoint(cx - 20.0, cy - 20.0))
                    cross.lineToPoint_(NSMakePoint(cx + 20.0, cy + 20.0))
                    cross.moveToPoint_(NSMakePoint(cx + 20.0, cy - 20.0))
                    cross.lineToPoint_(NSMakePoint(cx - 20.0, cy + 20.0))
                    cross.setLineWidth_(8.0)
                    cross.setLineCapStyle_(NSLineCapStyleRound)
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 1.0, 1.0, alpha).setStroke()
                    cross.stroke()

                    if label:
                        self._draw_centered_caption(cx, cy + r + 18.0, label, alpha)

                def _draw_enterprise_flyby(self, bounds, progress: float, label: str) -> None:
                    # Vuelo suave de izquierda a derecha con ligera curva sinusoidal
                    w = bounds.size.width
                    h = bounds.size.height
                    x = -140.0 + (w + 280.0) * progress
                    y = h * 0.42 - math.sin(progress * math.pi) * 48.0

                    # Estelas warp celestes detrás de la nave
                    for dy, length, width_px, a in [
                        (-26.0, 220.0, 5.0, 0.75),
                        (26.0, 220.0, 5.0, 0.75),
                        (0.0, 150.0, 3.0, 0.45),
                    ]:
                        trail = NSBezierPath.bezierPath()
                        trail.moveToPoint_(NSMakePoint(x - 36.0, y + dy))
                        trail.lineToPoint_(NSMakePoint(x - 36.0 - length, y + dy))
                        trail.setLineWidth_(width_px)
                        trail.setLineCapStyle_(NSLineCapStyleRound)
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.25, 0.88, 1.0, a
                        ).setStroke()
                        trail.stroke()

                    # Silueta horizontal (vista superior volando hacia la derecha) del USS Enterprise
                    hull_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.93, 0.96, 1.0, 0.96)
                    outline_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.96, 0.71, 0.25, 0.95)
                    nacelle_glow = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.22, 0.85, 1.0, 0.98)

                    # Pilones
                    pylons = NSBezierPath.bezierPath()
                    pylons.moveToPoint_(NSMakePoint(x - 24.0, y - 6.0))
                    pylons.lineToPoint_(NSMakePoint(x - 16.0, y - 26.0))
                    pylons.moveToPoint_(NSMakePoint(x - 24.0, y + 6.0))
                    pylons.lineToPoint_(NSMakePoint(x - 16.0, y + 26.0))
                    pylons.setLineWidth_(5.5)
                    hull_color.setStroke()
                    pylons.stroke()

                    # Barquillas warp superior e inferior
                    for ny in (y - 31.0, y + 21.0):
                        nac = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                            NSMakeRect(x - 62.0, ny, 64.0, 10.0), 5.0, 5.0
                        )
                        hull_color.setFill()
                        nac.fill()
                        nacelle_glow.setStroke()
                        nac.setLineWidth_(1.8)
                        nac.stroke()

                        # Colector Bussard rojo/naranja en la punta delantera de cada barquilla
                        tip = NSBezierPath.bezierPathWithOvalInRect_(
                            NSMakeRect(x - 4.0, ny + 1.0, 8.0, 8.0)
                        )
                        NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.35, 0.18, 0.95).setFill()
                        tip.fill()

                    # Casco secundario (ingeniería)
                    eng = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        NSMakeRect(x - 42.0, y - 9.0, 46.0, 18.0), 8.0, 8.0
                    )
                    hull_color.setFill()
                    eng.fill()

                    # Platillo principal (saucer) adelante
                    saucer = NSBezierPath.bezierPathWithOvalInRect_(
                        NSMakeRect(x + 2.0, y - 34.0, 68.0, 68.0)
                    )
                    hull_color.setFill()
                    saucer.fill()
                    outline_color.setStroke()
                    saucer.setLineWidth_(2.2)
                    saucer.stroke()

                    # Puente central
                    bridge = NSBezierPath.bezierPathWithOvalInRect_(
                        NSMakeRect(x + 26.0, y - 10.0, 20.0, 20.0)
                    )
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(0.12, 0.19, 0.34, 0.92).setFill()
                    bridge.fill()

                    if label:
                        self._draw_centered_caption(w / 2.0, h * 0.56, label, 0.95)

                def _draw_banner(self, bounds, alpha: float, label: str) -> None:
                    self._draw_centered_caption(
                        bounds.size.width / 2.0, bounds.size.height / 2.0, label, alpha, font_size=20.0
                    )

                def _draw_centered_caption(
                    self, cx: float, cy: float, label: str, alpha: float, font_size: float = 15.0
                ) -> None:
                    font = NSFont.boldSystemFontOfSize_(font_size)
                    attrs = {
                        NSFontAttributeName: font,
                        NSForegroundColorAttributeName: NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            1.0, 1.0, 1.0, alpha
                        ),
                    }
                    ns_text = NSString.stringWithString_(label)
                    sz = ns_text.sizeWithAttributes_(attrs)
                    rect = NSMakeRect(cx - sz.width / 2.0 - 16.0, cy - sz.height / 2.0 - 8.0, sz.width + 32.0, sz.height + 16.0)
                    bg = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 10.0, 10.0)
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.05, 0.09, 0.17, 0.88 * alpha
                    ).setFill()
                    bg.fill()
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.96, 0.71, 0.25, 0.92 * alpha
                    ).setStroke()
                    bg.setLineWidth_(1.8)
                    bg.stroke()
                    ns_text.drawAtPoint_withAttributes_(
                        NSMakePoint(cx - sz.width / 2.0, cy - sz.height / 2.0), attrs
                    )

                def _draw_badge(self, x: float, y: float, label: str) -> None:
                    font = NSFont.boldSystemFontOfSize_(12.0)
                    attrs = {
                        NSFontAttributeName: font,
                        NSForegroundColorAttributeName: NSColor.whiteColor(),
                    }
                    ns_text = NSString.stringWithString_(label)
                    sz = ns_text.sizeWithAttributes_(attrs)
                    rect = NSMakeRect(x, y, sz.width + 16.0, sz.height + 8.0)
                    bg = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 6.0, 6.0)
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.06, 0.10, 0.18, 0.90
                    ).setFill()
                    bg.fill()
                    NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.25, 0.88, 1.0, 0.90
                    ).setStroke()
                    bg.setLineWidth_(1.2)
                    bg.stroke()
                    ns_text.drawAtPoint_withAttributes_(NSMakePoint(x + 8.0, y + 3.5), attrs)

            win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                frame,
                NSWindowStyleMaskBorderless,
                NSBackingStoreBuffered,
                False,
            )
            win.setOpaque_(False)
            win.setBackgroundColor_(NSColor.clearColor())
            win.setHasShadow_(False)
            win.setIgnoresMouseEvents_(True)
            win.setLevel_(NSStatusWindowLevel)
            win.setSharingType_(NSWindowSharingNone)
            win.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
                | NSWindowCollectionBehaviorStationary
            )

            view = _OverlayView.alloc().initWithFrame_(
                NSMakeRect(0, 0, frame.size.width, frame.size.height)
            )
            win.setContentView_(view)
            self._window = win
            self._view = view
        except Exception as exc:
            logger.warning("No se pudo inicializar el overlay nativo de macOS: %s", exc)
            self._enabled = False
