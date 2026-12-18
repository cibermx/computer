import queue
import threading
from pathlib import Path

from computer.config import AIConfig, ComputerConfig
from computer.daemon import ComputerDaemon
from computer.vision_ai import PlannedAction, VisionAgentClient, VisionTaskSession


class _Stub:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def __getattr__(self, name: str):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


def _bare_daemon(tmp_path: Path) -> ComputerDaemon:
    daemon = ComputerDaemon.__new__(ComputerDaemon)
    daemon.config = ComputerConfig()
    daemon.config.context.dir = str(tmp_path / "context")
    daemon.config.skills.dir = str(tmp_path / "skills")
    daemon._lock = threading.RLock()
    daemon._cancel_event = threading.Event()
    daemon._shutdown_event = threading.Event()
    daemon._task_abort_reason = None
    daemon._awaiting_voice_input = False
    daemon._voice_input_raw = False
    daemon._voice_input_secret = False
    daemon._voice_input_queue = queue.Queue(maxsize=1)
    daemon._voice_input_queue = queue.Queue(maxsize=1)
    daemon._followup_until = 0.0
    daemon._chat_enabled = False
    daemon._current_task_from_chat = False
    daemon._chat_queue = queue.Queue()
    daemon._chat_history = []
    daemon.overlay = _Stub()
    daemon.overlay.enabled = False
    daemon.sounds = _Stub()
    daemon.tts = _Stub()
    daemon.tts.is_speaking = False
    daemon.logs = []
    daemon._log = daemon.logs.append
    return daemon


def test_chat_mode_writes_to_chat_instead_of_tts(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    daemon.set_chat_mode(True)
    events = daemon.drain_chat_events()
    assert events and events[0][0] == "system"
    assert daemon._chat_system_note() is not None

    daemon._say("Hola desde el chat")
    events = daemon.drain_chat_events()
    assert events == [("assistant", "Hola desde el chat")]
    assert not any(call[0] == "speak" for call in daemon.tts.calls)

    daemon.set_chat_mode(False)
    assert daemon._chat_system_note() is None
    daemon._say("Voz normal")
    assert any(call[0] == "speak" and call[1] == ("Voz normal",) for call in daemon.tts.calls)


def test_submit_chat_message_emits_user_and_forwards(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    calls: list[tuple] = []
    daemon.submit_command = lambda text, from_chat=False: calls.append((text, from_chat))  # type: ignore[method-assign]
    daemon.submit_chat_message("  ¿qué ves?  ")
    assert calls == [("¿qué ves?", True)]
    assert daemon.drain_chat_events() == [("user", "¿qué ves?")]


def test_chat_write_tool_writes_message_and_history(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    daemon.set_chat_mode(True)
    daemon.drain_chat_events()
    daemon._current_task_from_chat = True
    out, _, _ = daemon._execute_action(
        PlannedAction(call_id="1", name="chat_write", arguments={"message": "eco en el chat"}),
        None,
    )
    assert "escrito en el chat" in out
    assert daemon.drain_chat_events() == [("assistant", "eco en el chat")]
    assert daemon._chat_history[-1] == {"role": "assistant", "content": "eco en el chat"}


def test_chat_secret_input_is_masked_in_chat(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    daemon.set_chat_mode(True)
    daemon.drain_chat_events()
    daemon._awaiting_voice_input = True
    daemon._voice_input_secret = True
    daemon.submit_chat_message("Secreto123")
    events = daemon.drain_chat_events()
    assert events and events[0][0] == "user"
    assert "Secreto123" not in events[0][1]
    assert daemon._voice_input_queue.get_nowait() == "Secreto123"


def test_conversation_history_is_added_to_task_session() -> None:
    client = VisionAgentClient(AIConfig())
    session = VisionTaskSession(
        client,
        goal="nueva orden",
        system_prompt="BASE",
        conversation_history=[
            {"role": "user", "content": "hola"},
            {"role": "assistant", "content": "respuesta"},
            {"role": "system", "content": "ignorar"},
        ],
    )
    assert session._messages[0] == {"role": "system", "content": "BASE"}
    assert session._messages[1] == {"role": "user", "content": "hola"}
    assert session._messages[2] == {"role": "assistant", "content": "respuesta"}
    assert len(session._messages) == 3
