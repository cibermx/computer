"""Captura de pantalla en macOS y conversión de coordenadas normalizadas."""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass

import mss
import numpy as np
from PIL import Image

from computer.config import ScreenConfig


@dataclass(frozen=True)
class MonitorGeometry:
    left: int
    top: int
    width: int
    height: int

    def normalized_to_logical(self, x: float, y: float) -> tuple[int, int]:
        """Convierte coordenadas normalizadas [0, 1000] a puntos lógicos de macOS."""
        cx = max(0.0, min(1000.0, float(x)))
        cy = max(0.0, min(1000.0, float(y)))
        logical_x = int(round(self.left + (cx / 1000.0) * self.width))
        logical_y = int(round(self.top + (cy / 1000.0) * self.height))
        return logical_x, logical_y


@dataclass(frozen=True)
class ScreenFrame:
    data_uri: str
    mime_type: str
    image_width: int
    image_height: int
    geometry: MonitorGeometry
    thumbnail: np.ndarray | None = None


def frame_difference(prev: ScreenFrame | None, curr: ScreenFrame) -> float:
    """Calcula la diferencia media de píxeles [0..255] entre dos capturas."""
    if prev is None or prev.thumbnail is None or curr.thumbnail is None:
        return 255.0
    if prev.thumbnail.shape != curr.thumbnail.shape:
        return 255.0
    return float(
        np.mean(
            np.abs(curr.thumbnail.astype(np.float32) - prev.thumbnail.astype(np.float32))
        )
    )


def build_screen_frame(
    img: Image.Image,
    config: ScreenConfig,
    geometry: MonitorGeometry,
) -> ScreenFrame:
    """Redimensiona, comprime y empaqueta una imagen RGB como ScreenFrame."""
    rgb = img.convert("RGB")
    if config.max_width > 0 and rgb.width > config.max_width:
        ratio = config.max_width / float(rgb.width)
        new_h = max(1, int(round(rgb.height * ratio)))
        rgb = rgb.resize((config.max_width, new_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    if config.image_format == "png":
        rgb.save(buf, format="PNG", optimize=True)
        mime_type = "image/png"
    else:
        rgb.save(buf, format="JPEG", quality=config.jpeg_quality, optimize=True)
        mime_type = "image/jpeg"

    thumb = np.asarray(
        rgb.convert("L").resize((160, 100), Image.Resampling.BILINEAR),
        dtype=np.uint8,
    )

    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return ScreenFrame(
        data_uri=f"data:{mime_type};base64,{b64}",
        mime_type=mime_type,
        image_width=rgb.width,
        image_height=rgb.height,
        geometry=geometry,
        thumbnail=thumb,
    )


class ScreenCapturer:
    """Captura frames del monitor configurado listos para enviar a la IA de visión."""

    def __init__(self, config: ScreenConfig) -> None:
        self._config = config

    def capture(self) -> ScreenFrame:
        with mss.mss() as sct:
            monitors = sct.monitors
            idx = self._config.monitor_index
            if idx < 0 or idx >= len(monitors):
                idx = 1 if len(monitors) > 1 else 0
            mon = monitors[idx]
            raw = sct.grab(mon)

            geometry = MonitorGeometry(
                left=int(mon["left"]),
                top=int(mon["top"]),
                width=int(mon["width"]),
                height=int(mon["height"]),
            )

            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        return build_screen_frame(img, self._config, geometry)
