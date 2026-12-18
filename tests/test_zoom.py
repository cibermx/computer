import base64
import io
import queue
import threading
from pathlib import Path

from PIL import Image

from computer.config import ComputerConfig
from computer.daemon import ComputerDaemon
from computer.screen import MonitorGeometry, ScreenFrame, build_screen_frame
from computer.vision_ai import PlannedAction


class _Stub:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __getattr__(self, name: str):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


class _FakeInput:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def click(self, geometry, x, y, button="left", clicks=1):
        self.calls.append(("click", x, y, button, clicks))
        return "Clic ok"

    def press_key(self, key, modifiers=None):
        self.calls.append(("press_key", key, list(modifiers or [])))
        return f"Tecla presionada: {key}"


class _FakeVision:
    def __init__(self, point=None, responses=None):
        self.point = point
        self.responses = list(responses) if responses is not None else None
        self.frames: list[ScreenFrame] = []
        self.descriptions: list[str] = []

    def estimate_point(self, frame, description):
        self.frames.append(frame)
        self.descriptions.append(description)
        if self.responses is not None:
            return self.responses.pop(0) if self.responses else None
        return self.point


class _FakeScreen:
    def __init__(self, frame):
        self.frame = frame
        self.calls = 0

    def capture(self):
        self.calls += 1
        return self.frame


def _frame(width=1000, height=1000):
    img = Image.new("RGB", (width, height), color=(20, 30, 40))
    frame = build_screen_frame(
        img,
        __import__("computer.config", fromlist=["ScreenConfig"]).ScreenConfig(max_width=0),
        MonitorGeometry(0, 0, width, height),
    )
    return frame


def _bare_daemon(tmp_path: Path):
    daemon = ComputerDaemon.__new__(ComputerDaemon)
    daemon.config = ComputerConfig()
    daemon.config.context.dir = str(tmp_path / "context")
    daemon.config.skills.dir = str(tmp_path / "skills")
    daemon._lock = threading.RLock()
    daemon._cancel_event = threading.Event()
    daemon._shutdown_event = threading.Event()
    daemon._chat_enabled = False
    daemon._current_task_from_chat = False
    daemon._chat_queue = queue.Queue()
    daemon._chat_history = []
    daemon.overlay = _Stub()
    daemon.overlay.enabled = False
    daemon.sounds = _Stub()
    daemon.tts = _Stub()
    daemon.tts.is_speaking = False
    daemon.input_ctrl = _FakeInput()
    daemon.vision = _FakeVision(point=(500.0, 500.0))
    frame = _frame()
    daemon.screen = _FakeScreen(frame)
    daemon.logs = []
    daemon._log = daemon.logs.append
    return daemon, frame


def test_zoom_locate_maps_crop_point_back_to_full_screen(tmp_path: Path) -> None:
    daemon, frame = _bare_daemon(tmp_path)
    out, _, _ = daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="zoom_locate",
            arguments={
                "region_x": 200,
                "region_y": 300,
                "region_width": 400,
                "region_height": 200,
                "target": "celda fila 1 columna 2",
            },
        ),
        frame,
    )
    assert "Punto localizado con zoom" in out
    assert "x=400.0" in out and "y=400.0" in out
    # El frame enviado a la IA es un recorte ampliado, más grande que 400x200
    assert daemon.vision.frames
    crop = daemon.vision.frames[-1]
    assert crop.image_width > 400
    assert crop.image_height > 200
    assert "celda fila 1 columna 2" in daemon.vision.descriptions[-1]


def test_zoom_locate_handles_missing_point(tmp_path: Path) -> None:
    daemon, frame = _bare_daemon(tmp_path)
    daemon.vision = _FakeVision(point=None)
    out, _, _ = daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="zoom_locate",
            arguments={
                "region_x": 0,
                "region_y": 0,
                "region_width": 300,
                "region_height": 300,
                "target": "botón",
                "auto_pan": False,
            },
        ),
        frame,
    )
    assert out.startswith("ERROR")


def test_zoom_locate_auto_pans_tiles_when_initial_crop_fails(tmp_path: Path) -> None:
    daemon, frame = _bare_daemon(tmp_path)
    # Primer recorte no lo encuentra; el primer mosaico (esquina superior izquierda) sí.
    daemon.vision = _FakeVision(responses=[None, (500.0, 500.0)])
    out, _, _ = daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="zoom_locate",
            arguments={
                "region_x": 0,
                "region_y": 0,
                "region_width": 300,
                "region_height": 300,
                "target": "botón perdido",
                "auto_pan": True,
            },
        ),
        frame,
    )
    assert "mosaico 1/9" in out
    assert "Punto localizado" in out
    assert len(daemon.vision.frames) == 2


def test_zoom_click_clicks_located_point_and_verifies_change(tmp_path: Path) -> None:
    daemon, frame = _bare_daemon(tmp_path)
    # El vision simulado encuentra el centro del recorte: (200..600, 300..500) -> (400,400)
    out, _, _ = daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="zoom_click",
            arguments={
                "region_x": 200,
                "region_y": 300,
                "region_width": 400,
                "region_height": 200,
                "target": "celda",
                "verify": True,
            },
        ),
        frame,
    )
    assert daemon.input_ctrl.calls
    call = daemon.input_ctrl.calls[0]
    assert call[0] == "click"
    assert abs(call[1] - 400.0) < 0.5
    assert abs(call[2] - 400.0) < 0.5
    assert daemon.screen.calls == 1
    assert "Cambio visual detectado" in out or "ADVERTENCIA" in out


def test_zoom_click_applies_calibration(tmp_path: Path) -> None:
    daemon, frame = _bare_daemon(tmp_path)
    daemon.config.calibration.enabled = True
    daemon.config.calibration.x_scale = 0.5
    daemon.config.calibration.x_offset = 100.0
    daemon.config.calibration.y_scale = 0.5
    daemon.config.calibration.y_offset = 200.0
    daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="zoom_click",
            arguments={
                "region_x": 200,
                "region_y": 300,
                "region_width": 400,
                "region_height": 200,
                "target": "celda",
                "verify": False,
            },
        ),
        frame,
    )
    call = daemon.input_ctrl.calls[0]
    assert abs(call[1] - 300.0) < 0.5
    assert abs(call[2] - 400.0) < 0.5
    assert daemon.screen.calls == 0
