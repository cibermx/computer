import queue
import threading
from pathlib import Path

from computer.calibration import (
    CalibrationSession,
    TARGETS,
    apply_calibration,
    fit_calibration,
    parse_point_response,
    point_distance_px,
)
from computer.config import ComputerConfig, InputControlConfig, ScreenConfig
from computer.daemon import ComputerDaemon
from computer.screen import MonitorGeometry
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
        return "ok"


def _bare_daemon(tmp_path: Path) -> ComputerDaemon:
    daemon = ComputerDaemon.__new__(ComputerDaemon)
    daemon.config = ComputerConfig()
    daemon.config.context.dir = str(tmp_path / "context")
    daemon.config.skills.dir = str(tmp_path / "skills")
    daemon._lock = threading.RLock()
    daemon._cancel_event = threading.Event()
    daemon._shutdown_event = threading.Event()
    daemon._active_thread = None
    daemon._calibration_session = None
    daemon._remote_enabled = False
    daemon._awaiting_voice_input = False
    daemon._followup_until = 0.0
    daemon._voice_input_queue = queue.Queue(maxsize=1)
    daemon._chat_enabled = False
    daemon._chat_queue = queue.Queue()
    daemon._chat_history = []
    daemon._current_task_from_chat = False
    daemon.overlay = _Stub()
    daemon.overlay.enabled = False
    daemon.sounds = _Stub()
    daemon.tts = _Stub()
    daemon.tts.is_speaking = False
    daemon.input_ctrl = _FakeInput()
    daemon.logs = []
    daemon._log = daemon.logs.append
    return daemon


def test_parse_point_response_variants() -> None:
    assert parse_point_response('{"found": true, "x": 123, "y": 456}') == (123.0, 456.0)
    assert parse_point_response('{"found": false}') is None
    assert parse_point_response('{"found": false, "x": 10, "y": 20}') is None
    assert parse_point_response("No se encontró el objetivo") is None
    assert parse_point_response('{"x": 123, "y": 456}') == (123.0, 456.0)
    assert parse_point_response('Aquí está: {"x": 100, "y": 900} gracias') == (100.0, 900.0)
    assert parse_point_response('{"x": 1200, "y": -50}') == (1000.0, 0.0)
    assert parse_point_response("x=250, y=750") == (250.0, 750.0)
    assert parse_point_response("[500, 500]") == (500.0, 500.0)
    assert parse_point_response("no hay coordenadas") is None


def test_fit_calibration_identity() -> None:
    samples = [(tx, ty, tx, ty) for _label, tx, ty in TARGETS]
    fit = fit_calibration(samples, 3840, 2160)
    assert fit.accepted is True
    assert abs(fit.x_scale - 1.0) < 1e-6
    assert abs(fit.x_offset) < 1e-6
    assert abs(fit.y_scale - 1.0) < 1e-6
    assert abs(fit.y_offset) < 1e-6
    assert fit.mean_error_before_px == 0.0
    assert fit.mean_error_after_px == 0.0


def test_fit_calibration_recovers_scale_and_offset() -> None:
    # Simula una IA que pide coordenadas con sesgo: target = 0.8 * req + 100
    samples = []
    for _label, tx, ty in TARGETS:
        rx = (tx - 100.0) / 0.8
        ry = (ty - 50.0) / 0.75
        samples.append((tx, ty, rx, ry))
    fit = fit_calibration(samples, 3840, 2160)
    assert fit.accepted is True
    assert abs(fit.x_scale - 0.8) < 1e-3
    assert abs(fit.x_offset - 100.0) < 1e-3
    assert abs(fit.y_scale - 0.75) < 1e-3
    assert abs(fit.y_offset - 50.0) < 1e-3
    assert fit.mean_error_after_px < 1.0
    assert fit.mean_error_before_px > 50.0


def test_fit_calibration_rejects_bad_or_non_improving_fit() -> None:
    # Todas las respuestas iguales: no se puede ajustar y el error no mejora
    bad = [(tx, ty, 500.0, 500.0) for _label, tx, ty in TARGETS]
    fit = fit_calibration(bad, 3840, 2160)
    assert fit.accepted is False

    # Pendiente absurda
    extreme = [(tx, ty, tx * 5.0, ty * 5.0) for _label, tx, ty in TARGETS]
    fit2 = fit_calibration(extreme, 3840, 2160)
    assert fit2.accepted is False
    assert "escala" in fit2.reason


def test_fit_calibration_rejects_outlier_that_breaks_good_samples() -> None:
    # Caso real observado: 3 esquinas casi perfectas y una esquina desviada.
    # El ajuste anterior las movía a todas y rompía la precisión interior.
    samples = [
        (100.0, 100.0, 97.0, 103.0),
        (900.0, 100.0, 900.0, 144.0),
        (900.0, 900.0, 899.0, 901.0),
        (100.0, 900.0, 99.0, 899.0),
    ]
    fit = fit_calibration(samples, 3840, 2160)
    assert fit.accepted is False
    assert "precisas" in fit.reason or "insuficiente" in fit.reason


def test_apply_calibration_and_distance() -> None:
    class Cal:
        enabled = True
        x_scale = 0.5
        x_offset = 100.0
        y_scale = 2.0
        y_offset = -50.0

    assert apply_calibration(1000, 500, Cal()) == (600.0, 950.0)
    assert apply_calibration(0, 100, Cal()) == (100.0, 150.0)
    # clamp a [0,1000]
    assert apply_calibration(5000, -500, Cal())[0] == 1000.0
    assert apply_calibration(5000, -500, Cal())[1] == 0.0
    assert apply_calibration(123, 456, Cal()) != (123.0, 456.0)

    class Disabled:
        enabled = False

    assert apply_calibration(123, 456, Disabled()) == (123.0, 456.0)
    assert point_distance_px(0, 0, 0, 0, 1000, 1000) == 0.0
    assert abs(point_distance_px(100, 0, 0, 0, 1000, 1000) - 100.0) < 1e-6


def test_click_action_applies_calibration(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    daemon.config.calibration.enabled = True
    daemon.config.calibration.x_scale = 0.5
    daemon.config.calibration.x_offset = 100.0
    daemon.config.calibration.y_scale = 0.5
    daemon.config.calibration.y_offset = 200.0
    frame_geom = MonitorGeometry(0, 0, 1000, 1000)
    from computer.screen import ScreenFrame

    frame = ScreenFrame("data:image/jpeg;base64,A", "image/jpeg", 1000, 1000, frame_geom)
    daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="click",
            arguments={"x": 1000, "y": 1000},
        ),
        frame,
    )
    assert daemon.input_ctrl.calls == [("click", 600.0, 700.0, "left", 1)]


def test_vanilla_calibration_is_default(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    cal = daemon.config.calibration
    assert cal.enabled is False
    assert cal.x_scale == 1.0 and cal.x_offset == 0.0
    assert cal.y_scale == 1.0 and cal.y_offset == 0.0
    assert daemon._calibrate_point(250.0, 750.0) == (250.0, 750.0)


def test_reset_calibration_to_vanilla(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    cal = daemon.config.calibration
    cal.enabled = True
    cal.x_scale = 0.8
    cal.x_offset = 50.0
    cal.y_scale = 1.2
    cal.y_offset = -30.0
    cal.samples = 4
    cal.updated_at = "2026-01-01T00:00:00+00:00"
    cal.last_error_px = 25.0
    daemon.reset_calibration()
    assert cal.enabled is False
    assert cal.x_scale == 1.0 and cal.x_offset == 0.0
    assert cal.y_scale == 1.0 and cal.y_offset == 0.0
    assert cal.samples == 0
    assert cal.updated_at == ""
    assert cal.last_error_px == 0.0
    assert daemon._calibrate_point(123.0, 456.0) == (123.0, 456.0)


def test_start_calibration_guards(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    daemon._remote_enabled = True
    session, error = daemon.start_auto_calibration()
    assert session is None
    assert "manos remotas" in error.lower()

    daemon._remote_enabled = False

    class _AliveThread:
        def is_alive(self) -> bool:
            return True

    daemon._active_thread = _AliveThread()
    session, error = daemon.start_auto_calibration()
    assert session is None
    assert "Termina la tarea" in error


def test_estimate_point_parses_model_json(monkeypatch) -> None:
    from types import SimpleNamespace

    from computer.config import AIConfig
    from computer.screen import ScreenFrame
    from computer.vision_ai import VisionAgentClient

    client = VisionAgentClient(AIConfig())
    monkeypatch.setattr(client, "resolve_model", lambda: "mock-model")
    monkeypatch.setattr(
        client,
        "_chat_completion",
        lambda **_kwargs: SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content='{"x": 100, "y": 900}')
                )
            ]
        ),
    )
    frame = ScreenFrame(
        "data:image/jpeg;base64,A",
        "image/jpeg",
        100,
        100,
        MonitorGeometry(0, 0, 100, 100),
    )
    assert client.estimate_point(frame, "botón") == (100.0, 900.0)


def test_calibration_session_snapshot_is_thread_safe_copy() -> None:
    session = CalibrationSession()
    snap = session.snapshot()
    assert snap["active"] is True
    snap["active"] = False
    assert session.snapshot()["active"] is True
    session.update(done=True, success=True, summary="ok")
    snap2 = session.snapshot()
    assert snap2["done"] is True and snap2["success"] is True
    assert snap2["summary"] == "ok"
