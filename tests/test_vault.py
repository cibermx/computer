import queue
import threading
from pathlib import Path

import pytest

from computer.audio import VoiceEvent
from computer.config import ComputerConfig
from computer.daemon import ComputerDaemon
from computer.vault import ENV_MASTER_KEY, Vault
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

    def type_text(self, text: str) -> str:
        self.calls.append(("type_text", text))
        return f"Texto escrito ({len(text)} caracteres)"

    def press_key(self, key: str, modifiers=None) -> str:
        self.calls.append(("press_key", key, list(modifiers or [])))
        return f"Tecla presionada: {key}"


def _bare_daemon(tmp_path: Path) -> ComputerDaemon:
    daemon = ComputerDaemon.__new__(ComputerDaemon)
    daemon.config = ComputerConfig()
    daemon.config.skills.dir = str(tmp_path / "skills")
    daemon.config.vault.path = str(tmp_path / "vault.enc")
    daemon.vault = Vault(daemon.config.vault.path)
    daemon._lock = threading.RLock()
    daemon._cancel_event = threading.Event()
    daemon._shutdown_event = threading.Event()
    daemon._task_abort_reason = None
    daemon._awaiting_voice_input = False
    daemon._voice_input_raw = False
    daemon._voice_input_secret = False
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
    daemon.input_ctrl = _FakeInput()
    daemon.logs = []
    daemon._log = daemon.logs.append
    return daemon


def test_vault_encrypts_roundtrip_and_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MASTER_KEY, "clave-maestra-de-prueba")
    path = tmp_path / "vault.enc"
    vault = Vault(path)

    saved = vault.set_entry(
        "login",
        username="juan",
        password="Secreta-123!",
        note="Outlook",
    )
    assert saved["name"] == "login"
    raw = path.read_text(encoding="utf-8")
    assert "Secreta-123!" not in raw and "juan" not in raw
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    entries = vault.list_entries()
    assert entries == [
        {"name": "login", "username": "juan", "note": "Outlook", "updated_at": entries[0]["updated_at"]}
    ]
    assert "password" not in entries[0]

    found = vault.get_entry("login")
    assert found is not None
    real_name, entry = found
    assert real_name == "login"
    assert entry["username"] == "juan"
    assert entry["password"] == "Secreta-123!"

    # Actualizar solo la nota conserva usuario y contraseña
    vault.set_entry("login", note="Nueva nota")
    _name, updated = vault.get_entry("login")
    assert updated["username"] == "juan"
    assert updated["password"] == "Secreta-123!"
    assert updated["note"] == "Nueva nota"

    # Clave incorrecta falla
    monkeypatch.setenv(ENV_MASTER_KEY, "otra-clave")
    with pytest.raises(ValueError):
        vault.list_entries()
    monkeypatch.setenv(ENV_MASTER_KEY, "clave-maestra-de-prueba")

    assert vault.delete_entry("login") is True
    assert vault.get_entry("login") is None


def test_daemon_request_credentials_asks_and_saves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MASTER_KEY, "clave-maestra-de-prueba")
    daemon = _bare_daemon(tmp_path)
    answers = iter(["juan perez", "Secreto123"])
    asked: list[tuple[str, dict]] = []

    def fake_ask(question: str, **kwargs):
        asked.append((question, kwargs))
        return next(answers)

    daemon._ask_voice_input = fake_ask  # type: ignore[method-assign]
    out, is_done, wait_sec = daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="request_credentials",
            arguments={"entry": "login", "reason": "Outlook"},
        ),
        None,
    )
    assert is_done is False and wait_sec is None
    assert "guardadas de forma cifrada" in out
    assert "Secreto123" not in out
    assert len(asked) == 2
    assert asked[1][1].get("secret") is True
    assert asked[1][1].get("raw") is True

    found = daemon.vault.get_entry("login")
    assert found is not None
    _name, entry = found
    assert entry["username"] == "juan perez"
    assert entry["password"] == "Secreto123"
    assert "Secreto123" not in Path(daemon.config.vault.path).read_text(encoding="utf-8")
    assert all("Secreto123" not in line for line in daemon.logs)

    # Si ya existe, no vuelve a preguntar
    called = {"n": 0}

    def should_not_ask(*_args, **_kwargs):
        called["n"] += 1
        return "x"

    daemon._ask_voice_input = should_not_ask  # type: ignore[method-assign]
    out2, _, _ = daemon._execute_action(
        PlannedAction(
            call_id="2",
            name="request_credentials",
            arguments={"entry": "login"},
        ),
        None,
    )
    assert "Ya existe una credencial" in out2
    assert called["n"] == 0


def test_daemon_request_credentials_denied_aborts_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MASTER_KEY, "clave-maestra-de-prueba")
    daemon = _bare_daemon(tmp_path)
    daemon._ask_voice_input = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    out, _, _ = daemon._execute_action(
        PlannedAction(call_id="1", name="request_credentials", arguments={"entry": "login"}),
        None,
    )
    assert out.startswith("ERROR")
    assert daemon._task_abort_reason == "Credenciales no proporcionadas por el usuario"
    assert not Path(daemon.config.vault.path).exists()
    assert any("Termino la tarea" in call[1][0] for call in daemon.tts.calls if call[0] == "speak")


def test_daemon_vault_type_writes_without_leaking_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MASTER_KEY, "clave-maestra-de-prueba")
    daemon = _bare_daemon(tmp_path)
    daemon.vault.set_entry("login", username="juan", password="Secreto123", note="")
    out, _, _ = daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="vault_type",
            arguments={"entry": "login", "field": "password", "enter": True},
        ),
        None,
    )
    assert "Secreto123" not in out
    assert "oculta" in out
    assert daemon.input_ctrl.calls == [
        ("type_text", "Secreto123"),
        ("press_key", "enter", []),
    ]
    assert all("Secreto123" not in line for line in daemon.logs)

    list_out, _, _ = daemon._execute_action(
        PlannedAction(call_id="2", name="vault_list", arguments={}),
        None,
    )
    assert "login" in list_out and "juan" in list_out
    assert "Secreto123" not in list_out

    daemon.config.input_control.dry_run = True
    dry_out, _, _ = daemon._execute_action(
        PlannedAction(call_id="3", name="vault_type", arguments={"entry": "login", "field": "username"}),
        None,
    )
    assert "Secreto123" not in dry_out and "juan" not in dry_out
    assert dry_out.startswith("[simulación]")


def test_voice_input_masks_secret_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MASTER_KEY, "clave-maestra-de-prueba")
    daemon = _bare_daemon(tmp_path)
    daemon._awaiting_voice_input = True
    daemon._voice_input_raw = True
    daemon._voice_input_secret = True
    daemon._handle_voice_event(
        VoiceEvent(kind="command", text="secreto normalizado", raw_transcript="Secreto!123")
    )
    assert daemon._voice_input_queue.get_nowait() == "Secreto!123"
    daemon._handle_transcript_log("Secreto!123", True)
    assert "Secreto!123" not in daemon.logs[-1]
    assert "(respuesta secreta oculta)" in daemon.logs[-1]

    assert ComputerDaemon._clean_spoken_secret("la contraseña es Abc123.") == "Abc123"
    assert ComputerDaemon._clean_spoken_secret("usuario: juan") == "usuario: juan"
