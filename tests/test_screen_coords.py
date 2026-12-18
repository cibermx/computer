import numpy as np

from computer.config import InputControlConfig
from computer.input_control import InputController
from computer.screen import MonitorGeometry, ScreenFrame, frame_difference


def test_normalized_to_logical_with_offset_and_clamping() -> None:
    geom = MonitorGeometry(left=100, top=50, width=1440, height=900)
    assert geom.normalized_to_logical(0, 0) == (100, 50)
    assert geom.normalized_to_logical(500, 500) == (820, 500)
    assert geom.normalized_to_logical(1000, 1000) == (1540, 950)
    # Fuera de rango se recorta a [0, 1000]
    assert geom.normalized_to_logical(-50, 1200) == (100, 950)


def test_input_controller_dry_run() -> None:
    ctrl = InputController(InputControlConfig(enabled=True, dry_run=True))
    geom = MonitorGeometry(left=0, top=0, width=1000, height=1000)
    assert "[simulación] click(250, 750" in ctrl.click(geom, 250, 750)
    assert "[simulación] type_text('hola')" in ctrl.type_text("hola")
    assert "[simulación] press_key(cmd+space)" in ctrl.press_key("space", ["cmd"])


def test_build_screen_frame_zero_max_width_keeps_native_resolution() -> None:
    from PIL import Image

    from computer.config import ScreenConfig
    from computer.screen import build_screen_frame

    img = Image.new("RGB", (3840, 2160), color=(30, 60, 90))
    geom = MonitorGeometry(0, 0, 3840, 2160)
    frame = build_screen_frame(img, ScreenConfig(max_width=0), geom)
    assert frame.image_width == 3840
    assert frame.image_height == 2160
    assert frame.geometry == geom


def test_frame_difference_detects_identical_and_changed_frames() -> None:
    geom = MonitorGeometry(left=0, top=0, width=1000, height=1000)
    f1 = ScreenFrame("data:image/jpeg;base64,A", "image/jpeg", 100, 100, geom, np.zeros((100, 160), dtype=np.uint8))
    f2 = ScreenFrame("data:image/jpeg;base64,A", "image/jpeg", 100, 100, geom, np.zeros((100, 160), dtype=np.uint8))
    f3 = ScreenFrame("data:image/jpeg;base64,B", "image/jpeg", 100, 100, geom, np.full((100, 160), 50, dtype=np.uint8))

    assert frame_difference(f1, f2) == 0.0
    assert frame_difference(f1, f3) == 50.0
    assert frame_difference(None, f1) == 255.0
