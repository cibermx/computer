import threading
from pathlib import Path

import pytest

from computer.audio import CommandFilter
from computer.config import ComputerConfig
from computer.daemon import ComputerDaemon
from computer.skills import (
    build_skill_content,
    extract_verified_steps,
    format_skills_index,
    get_skill,
    list_skills,
    load_skill,
    parse_skill_command,
    save_skill,
    select_relevant_skills,
    slugify,
)
from computer.vision_ai import PlannedAction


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
    daemon.config.skills.dir = str(tmp_path / "skills")
    daemon._lock = threading.RLock()
    daemon._cancel_event = threading.Event()
    daemon._shutdown_event = threading.Event()
    daemon._awaiting_voice_input = False
    daemon._followup_until = 0.0
    daemon._voice_input_queue = __import__("queue").Queue(maxsize=1)
    daemon._chat_enabled = False
    daemon._current_task_from_chat = False
    daemon._chat_queue = __import__("queue").Queue()
    daemon._chat_history = []
    daemon.overlay = _Stub()
    daemon.overlay.enabled = False
    daemon.sounds = _Stub()
    daemon.tts = _Stub()
    daemon.tts.is_speaking = False
    daemon.logs = []
    daemon._log = daemon.logs.append
    return daemon


def test_slugify_save_load_and_list_roundtrip(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    assert slugify("Revisar Correos Ñandú!") == "revisar-correos-nandu"
    skill = save_skill(
        skills_dir,
        name="Revisar correos",
        description="Revisa los correos no leídos",
        content="# Skill\n\n1. `click` {\"x\": 10}\n",
        triggers=["revisar correos", "mirar el correo"],
    )
    assert skill.path.exists()
    loaded = load_skill(skill.path)
    assert loaded.name == "Revisar correos"
    assert loaded.description == "Revisa los correos no leídos"
    assert loaded.triggers == ["revisar correos", "mirar el correo"]
    assert "`click`" in loaded.content
    assert [s.slug for s in list_skills(skills_dir)] == ["revisar-correos"]
    assert get_skill(skills_dir, "revisar correos").slug == "revisar-correos"
    assert get_skill(skills_dir, "no existe") is None

    with pytest.raises(FileExistsError):
        save_skill(
            skills_dir,
            name="Revisar correos",
            description="otra",
            content="x",
            overwrite=False,
        )


def test_load_skill_tolerates_invalid_frontmatter(tmp_path: Path) -> None:
    path = tmp_path / "manual.md"
    path.write_text("---\nname: [roto\n---\nTexto libre\n", encoding="utf-8")
    skill = load_skill(path)
    assert skill.slug == "manual"
    assert "Texto libre" in skill.content


def test_extract_verified_steps_discards_failures_and_meta_tools() -> None:
    steps = [
        {"name": "click", "arguments": {"x": 10, "y": 20}, "output": "Clic (left x1) en (10, 20)"},
        {
            "name": "press_key",
            "arguments": {"key": "space", "modifiers": ["cmd"]},
            "output": "ERROR: macOS bloqueó la acción de mouse/teclado",
        },
        {"name": "show_effect", "arguments": {"effect": "checkmark"}, "output": "ok"},
        {"name": "type_text", "arguments": {"text": "hola"}, "output": "Texto escrito (4 caracteres)"},
        {"name": "drag", "arguments": {}, "output": "ERROR: el servicio HID remoto no expone endpoint"},
        {"name": "done", "arguments": {"summary": ""}, "output": "Finalizado"},
    ]
    verified = extract_verified_steps(steps)
    assert len(verified) == 2
    assert verified[0].startswith("1. `click`")
    assert '"x": 10' in verified[0]
    assert verified[1].startswith("2. `type_text`")
    assert all("ERROR" not in line for line in verified)
    assert "type_text" in build_skill_content("Escribir hola", verified)


def test_format_index_and_select_relevant_skills(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    s1 = save_skill(
        skills_dir,
        name="Revisar correos",
        description="Abre Outlook y resume correos no leídos",
        content="pasos correo",
        triggers=["revisar correos", "outlook"],
    )
    s2 = save_skill(
        skills_dir,
        name="Abrir calculadora",
        description="Abre la calculadora y suma",
        content="pasos calc",
    )
    index = format_skills_index(list_skills(skills_dir))
    assert "Revisar correos" in index and "Abrir calculadora" in index

    selected = select_relevant_skills([s1, s2], "revisa mis correos de outlook", limit=1)
    assert [s.name for s in selected] == ["Revisar correos"]


def test_parse_skill_command_variants() -> None:
    assert parse_skill_command("convierte esto en skill") == (True, None)
    assert parse_skill_command("COMPUTER, convierte esto en skill") == (True, None)
    assert parse_skill_command("convierte esto en skill llamada revisar correos") == (
        True,
        "revisar correos",
    )
    assert parse_skill_command("guarda esto como skill con nombre abrir outlook") == (
        True,
        "abrir outlook",
    )
    assert parse_skill_command("abre Safari") is None


def test_audio_filter_accepts_skill_conversion_without_wake_word() -> None:
    flt = CommandFilter(wake_words=["computer"], stop_words=["para"])
    ev = flt.parse("Convierte esto en skill", is_active=False, in_followup_window=False)
    assert ev is not None and ev.kind == "command"
    assert ev.text == "convierte esto en skill"


def test_daemon_creates_skill_from_last_successful_trace(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    daemon._ask_voice_input = lambda *_args, **_kwargs: "revisar correos"  # type: ignore[method-assign]
    trace = {
        "goal": "revisar correos",
        "success": True,
        "steps": [
            {"name": "click", "arguments": {"x": 100, "y": 200}, "output": "Clic (left x1)"},
            {"name": "press_key", "arguments": {"key": "enter"}, "output": "ERROR: bloqueó"},
            {"name": "type_text", "arguments": {"text": "hola"}, "output": "Texto escrito"},
        ],
    }
    skill = daemon._create_skill_from_trace(trace, None)
    assert skill is not None
    assert skill.slug == "revisar-correos"
    content = Path(skill.path).read_text(encoding="utf-8")
    assert "click" in content
    assert "type_text" in content
    assert "press_key" not in content
    assert "ERROR" not in content
    assert "revisar correos" in content


def test_daemon_skill_tools_and_prompt_note(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    save_skill(
        daemon.config.skills.dir,
        name="Abrir correo",
        description="Abre el correo y lee el primer mensaje",
        content="# Skill\n\n1. `click` {\"x\": 5}\n",
        triggers=["correo"],
    )
    out_list, _, _ = daemon._execute_action(
        PlannedAction(call_id="1", name="skill_list", arguments={}), None
    )
    assert "Abrir correo" in out_list
    out_read, _, _ = daemon._execute_action(
        PlannedAction(call_id="2", name="skill_read", arguments={"name": "abrir correo"}),
        None,
    )
    assert "`click`" in out_read
    out_err, _, _ = daemon._execute_action(
        PlannedAction(call_id="3", name="skill_read", arguments={"name": "no existe"}),
        None,
    )
    assert "ERROR" in out_err

    note = daemon._build_skills_note("abre mi correo por favor")
    assert note is not None
    assert "SKILLS DISPONIBLES" in note
    assert "SKILL SUGERIDA: Abrir correo" in note
    assert "1. `click`" in note


def test_daemon_refuses_skill_creation_without_successful_trace(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    daemon._last_task_trace = {"goal": "algo", "success": False, "steps": []}
    daemon._start_skill_creation(None)
    assert any(
        call[0] == "speak" and "No tengo una tarea exitosa" in call[1][0]
        for call in daemon.tts.calls
    )
