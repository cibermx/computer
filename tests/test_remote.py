import io
import json
import queue
import threading
import time

import httpx
import pytest
from PIL import Image

from computer.config import InputControlConfig, RemoteConfig, ScreenConfig, ComputerConfig
from computer.daemon import ComputerDaemon
from computer.vision_ai import PlannedAction
from computer.remote import (
    HidInputController,
    normalize_hid_key,
    parse_avfoundation_devices,
    parse_remote_control_command,
    sanitize_hid_text,
)
from computer.screen import MonitorGeometry, build_screen_frame


def test_parse_remote_control_command_variants() -> None:
    assert parse_remote_control_command("manos remotas") == "toggle"
    assert parse_remote_control_command("COMPUTER, MANOS REMOTAS") == "toggle"
    assert parse_remote_control_command("manos locales") == "local"
    assert parse_remote_control_command("modo local") == "local"
    assert parse_remote_control_command("activa manos remotas") == "remote"
    assert parse_remote_control_command("desactiva manos remotas") == "local"
    assert parse_remote_control_command("abre Safari") is None


def test_parse_avfoundation_devices_filters_video_only() -> None:
    output = """
[AVFoundation indev @ 0x1] AVFoundation video devices:
[AVFoundation indev @ 0x1] [0] USB3.0 Video  [uid:0x1140] [serial:0836]
[AVFoundation indev @ 0x1] [1] Capture screen 0
[AVFoundation indev @ 0x1] AVFoundation audio devices:
[AVFoundation indev @ 0x1] [0] USB3.0 Audio  [uid:AppleUSBAudioEngine:MACROSILICON]
"""
    assert parse_avfoundation_devices(output) == [
        ("0", "USB3.0 Video"),
        ("1", "Capture screen 0"),
    ]


def test_hid_key_and_text_normalization() -> None:
    assert normalize_hid_key("cmd") == "gui"
    assert normalize_hid_key("return") == "enter"
    assert normalize_hid_key("Escape") == "esc"
    assert sanitize_hid_text("mañana (sí)") == "ma;ana *si("
    assert sanitize_hid_text("hola mundo") == "hola mundo"


def _mock_hid(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, payload))
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"ok": True, "hid_connected": True})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr("computer.remote.time.sleep", lambda _s: None)
    client = httpx.Client(
        base_url="http://hid.test",
        transport=httpx.MockTransport(handler),
    )
    ctrl = HidInputController(
        InputControlConfig(enabled=True, dry_run=False, action_delay_seconds=0.0),
        RemoteConfig(hid_base_url="http://hid.test", translate_spanish_layout=True),
        client=client,
    )
    return ctrl, calls


def test_hid_controller_maps_actions_to_bridge_api(monkeypatch: pytest.MonkeyPatch) -> None:
    ctrl, calls = _mock_hid(monkeypatch)
    geom = MonitorGeometry(0, 0, 1920, 1080)

    assert ctrl.check_connection()["hid_connected"] is True
    assert "movido" in ctrl.move_mouse(geom, 500, 250)
    assert "Clic" in ctrl.click(geom, 1000, 0, button="right", clicks=2)
    assert "Scroll" in ctrl.scroll(geom, 250, 500, dx=0, dy=-3)
    assert "combo" not in ctrl.press_key("space", ["cmd"])
    assert "Tecla remota" in ctrl.press_key("space", ["cmd"])
    assert "Texto" in ctrl.type_text("mañana\nhola")
    assert "Aplicación" in ctrl.open_app("Safari")
    assert "URL" in ctrl.open_url("https://example.com")
    assert "no expone endpoint" in ctrl.drag(geom, 0, 0, 500, 500)
    assert "liberados" in ctrl.release_all()

    assert calls[0] == ("GET", "/api/status", None)
    assert calls[1] == ("POST", "/api/mouse/move", {"x": 0.5, "y": 0.25})
    # doble clic derecho en la esquina superior derecha
    assert calls[2] == ("POST", "/api/mouse/click", {"x": 1.0, "y": 0.0, "button": "right"})
    assert calls[3] == ("POST", "/api/mouse/click", {"x": 1.0, "y": 0.0, "button": "right"})
    assert calls[4] == ("POST", "/api/mouse/move", {"x": 0.25, "y": 0.5})
    assert calls[5] == ("POST", "/api/mouse/scroll", {"delta": -3})

    payloads = [(method, path, p) for method, path, p in calls[6:]]
    assert ("POST", "/api/key/combo", {"keys": ["gui", "space"]}) in payloads
    assert ("POST", "/api/key/combo", {"keys": ["gui", "s"]}) in payloads
    assert ("POST", "/api/key/combo", {"keys": ["gui", "r"]}) in payloads
    assert ("POST", "/api/key/text", {"text": "ma;ana"}) in payloads
    assert ("POST", "/api/key/press", {"key": "enter"}) in payloads
    assert ("POST", "/api/release-all", {}) in payloads


def test_hid_controller_dry_run_does_not_call_network() -> None:
    ctrl = HidInputController(
        InputControlConfig(enabled=True, dry_run=True),
        RemoteConfig(hid_base_url="http://hid.test"),
    )
    geom = MonitorGeometry(0, 0, 1000, 1000)
    assert "[simulación]" in ctrl.click(geom, 250, 750)
    assert "[simulación]" in ctrl.type_text("hola")
    assert "[simulación]" in ctrl.open_url("https://example.com")
    ctrl.close()


def test_hid_controller_connection_errors_are_returned() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sin ruta", request=request)

    client = httpx.Client(base_url="http://hid.test", transport=httpx.MockTransport(handler))
    ctrl = HidInputController(
        InputControlConfig(enabled=True, dry_run=False, action_delay_seconds=0.0),
        RemoteConfig(hid_base_url="http://hid.test"),
        client=client,
    )
    with pytest.raises(RuntimeError, match="Error de conexión"):
        ctrl.check_connection()
    out = ctrl.move_mouse(MonitorGeometry(0, 0, 1000, 1000), 100, 100)
    assert out.startswith("ERROR")


def test_build_screen_frame_resizes_and_keeps_geometry() -> None:
    img = Image.new("RGB", (320, 180), color=(20, 40, 60))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    loaded = Image.open(io.BytesIO(buf.getvalue()))
    loaded.load()
    geometry = MonitorGeometry(0, 0, 320, 180)
    frame = build_screen_frame(loaded, ScreenConfig(max_width=160), geometry)
    assert frame.image_width == 160
    assert frame.image_height == 90
    assert frame.geometry == geometry
    assert frame.data_uri.startswith("data:image/jpeg;base64,")
    assert frame.thumbnail is not None and frame.thumbnail.shape == (100, 160)


class _Stub:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __getattr__(self, name: str):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


def _bare_daemon() -> tuple[ComputerDaemon, list[str]]:
    daemon = ComputerDaemon.__new__(ComputerDaemon)
    daemon.config = ComputerConfig()
    daemon._lock = threading.RLock()
    daemon._remote_enabled = False
    daemon._active_thread = None
    daemon._remote_screen = None
    daemon._remote_input = None
    daemon._remote_preview_stop = threading.Event()
    daemon._remote_preview_thread = None
    daemon._cancel_event = threading.Event()
    daemon._shutdown_event = threading.Event()
    daemon._answer_received = threading.Event()
    daemon._pending_question = None
    daemon._followup_until = 0.0
    daemon._last_task_trace = None
    daemon._awaiting_voice_input = False
    daemon._voice_input_queue = queue.Queue(maxsize=1)
    daemon._chat_enabled = False
    daemon._current_task_from_chat = False
    daemon._chat_queue = queue.Queue()
    daemon._chat_history = []
    daemon._local_screen = _Stub()
    daemon._local_input = _Stub()
    daemon.screen = daemon._local_screen
    daemon.input_ctrl = daemon._local_input
    daemon.overlay = _Stub()
    daemon.overlay.enabled = False
    daemon.sounds = _Stub()
    daemon.tts = _Stub()
    daemon.tts.is_speaking = False
    logs: list[str] = []
    daemon._log = logs.append
    return daemon, logs


def test_question_done_keeps_microphone_open_and_waits_for_answer() -> None:
    daemon, logs = _bare_daemon()
    daemon.config.audio.followup_window_seconds = 2.0
    action = PlannedAction(
        call_id="1",
        name="done",
        arguments={"summary": "¿Quieres que continúe con la tarea?"},
    )
    out, is_done, wait_sec = daemon._execute_action(action, None)
    assert is_done is False
    assert wait_sec is None
    assert "Pregunta al usuario" in out
    assert daemon._pending_question == "¿Quieres que continúe con la tarea?"
    assert daemon._followup_until > time.monotonic()
    assert not any(call[0] == "play" and call[1] == ("done",) for call in daemon.sounds.calls)

    def _answer() -> None:
        time.sleep(0.15)
        daemon._answer_received.set()

    threading.Thread(target=_answer, daemon=True).start()
    assert daemon._wait_for_user_answer("Tarea", 1, 30) is True
    assert daemon._followup_until == 0.0
    assert any(
        call[0] == "set_active_task" and "respuesta" in call[2].get("detail", "")
        for call in daemon.overlay.calls
    )
    assert any("Micrófono abierto esperando respuesta" in line for line in logs)


def test_speak_question_marks_pending_question() -> None:
    daemon, _logs = _bare_daemon()
    action = PlannedAction(call_id="2", name="speak", arguments={"message": "¿Sigo?"})
    out, is_done, _wait = daemon._execute_action(action, None)
    assert is_done is False
    assert "¿Sigo?" in out
    assert daemon._pending_question == "¿Sigo?"
    assert daemon._followup_until > 0


def test_normal_done_still_finishes_and_plays_checkmark() -> None:
    daemon, _logs = _bare_daemon()
    action = PlannedAction(call_id="3", name="done", arguments={"summary": "Listo"})
    out, is_done, _wait = daemon._execute_action(action, None)
    assert is_done is True
    assert "Finalizado" in out
    assert daemon._pending_question is None
    assert any(call[0] == "play" and call[1] == ("done",) for call in daemon.sounds.calls)
    assert any(call[0] == "show_effect" for call in daemon.overlay.calls)


def test_daemon_remote_prompt_reminder_switch() -> None:
    daemon, _logs = _bare_daemon()
    daemon._remote_enabled = True
    daemon.config.remote.prompt_reminder = True
    note = daemon._remote_prompt_note()
    assert note is not None and "MANOS REMOTAS" in note

    daemon.update_remote_prompt_reminder(False)
    assert daemon._remote_prompt_note() is None

    daemon.update_remote_prompt_reminder(True)
    daemon._remote_enabled = False
    assert daemon._remote_prompt_note() is None


def test_draw_overlay_uses_long_default_duration() -> None:
    from computer.screen import MonitorGeometry, ScreenFrame

    daemon, _logs = _bare_daemon()
    frame = ScreenFrame(
        "data:image/jpeg;base64,A",
        "image/jpeg",
        1000,
        1000,
        MonitorGeometry(0, 0, 1000, 1000),
    )
    daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="draw_overlay",
            arguments={"x": 300, "y": 200, "width": 100, "height": 100, "label": "box"},
        ),
        frame,
    )
    calls = [c for c in daemon.overlay.calls if c[0] == "highlight_box"]
    assert calls
    assert calls[-1][2]["duration_s"] == 20.0


def test_daemon_voice_language_and_model_updates() -> None:
    daemon, _logs = _bare_daemon()
    assert daemon.update_voice_language("auto") == "auto"
    assert daemon.config.audio.language == "auto"
    assert daemon.update_voice_language("es") == "es"
    assert daemon.config.audio.language == "es"
    assert daemon.update_voice_language(None) == "auto"
    daemon.config.audio.stt_backend = "faster-whisper"
    assert daemon.update_stt_model("mlx-community/whisper-large-v3-turbo") == (
        "mlx-community/whisper-large-v3-turbo"
    )
    assert daemon.config.audio.stt_backend == "mlx"
    assert daemon.config.audio.stt_model == "mlx-community/whisper-large-v3-turbo"


def test_daemon_update_screen_max_width() -> None:
    daemon, _logs = _bare_daemon()
    assert daemon.update_screen_max_width(1920) == 1920
    assert daemon.config.screen.max_width == 1920
    assert daemon.update_screen_max_width(0) == 0
    assert daemon.config.screen.max_width == 0
    assert daemon.update_screen_max_width(-5) == 0


def test_daemon_update_preview_max_width_updates_and_clamps() -> None:
    daemon, _logs = _bare_daemon()
    assert daemon.update_preview_max_width(800) == 800
    assert daemon.config.remote.preview_max_width == 800
    assert any(call[0] == "set_preview_max_width" for call in daemon.overlay.calls)
    assert daemon.update_preview_max_width(50) == 160
    assert daemon.update_preview_max_width(9999) == 4000


def test_daemon_update_max_steps_updates_and_clamps() -> None:
    daemon, _logs = _bare_daemon()
    assert daemon.update_max_steps(45) == 45
    assert daemon.config.ai.max_steps_per_task == 45
    assert daemon.update_max_steps(0) == 1
    assert daemon.update_max_steps(9999) == 500


def test_daemon_remote_toggle_swaps_screen_and_input(monkeypatch: pytest.MonkeyPatch) -> None:
    created: dict[str, object] = {}

    class FakeHid:
        def __init__(self, *_args, **_kwargs) -> None:
            self.released = 0
            self.closed = 0
            created["hid"] = self

        def check_connection(self):
            return {"ok": True, "hid_connected": True}

        def release_all(self) -> str:
            self.released += 1
            return "ok"

        def close(self) -> None:
            self.closed += 1

    class FakeCapture:
        def __init__(self, *_args, **_kwargs) -> None:
            self.started = 0
            self.stopped = 0
            created["capture"] = self

        def start(self, *_args, **_kwargs) -> None:
            self.started += 1

        def stop(self) -> None:
            self.stopped += 1

    monkeypatch.setattr("computer.daemon.HidInputController", FakeHid)
    monkeypatch.setattr("computer.daemon.RemoteScreenCapturer", FakeCapture)

    daemon, logs = _bare_daemon()
    assert daemon.set_remote_mode(True) is True
    assert daemon.remote_mode is True
    assert isinstance(daemon.screen, FakeCapture)
    assert isinstance(daemon.input_ctrl, FakeHid)
    assert "MANOS REMOTAS activadas" in logs[-1]

    assert daemon.set_remote_mode(False) is False
    assert daemon.remote_mode is False
    assert daemon.screen is daemon._local_screen
    assert daemon.input_ctrl is daemon._local_input
    assert created["hid"].released == 1
    assert created["hid"].closed == 1
    assert created["capture"].stopped == 1


def test_daemon_voice_command_toggles_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeHid:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def check_connection(self):
            return {"ok": True}

        def release_all(self) -> str:
            return "ok"

        def close(self) -> None:
            pass

    class FakeCapture:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self, *_args, **_kwargs) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr("computer.daemon.HidInputController", FakeHid)
    monkeypatch.setattr("computer.daemon.RemoteScreenCapturer", FakeCapture)

    daemon, _logs = _bare_daemon()
    daemon.submit_command("manos remotas")
    assert daemon.remote_mode is True
    daemon.submit_command("manos remotas")
    assert daemon.remote_mode is False
