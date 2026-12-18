from computer.config import AIConfig
from computer.screen import MonitorGeometry, ScreenFrame
from computer.vision_ai import VisionAgentClient, VisionTaskSession


def _dummy_frame() -> ScreenFrame:
    return ScreenFrame(
        data_uri="data:image/jpeg;base64,AAAA",
        mime_type="image/jpeg",
        image_width=1280,
        image_height=720,
        geometry=MonitorGeometry(left=0, top=0, width=1440, height=900),
    )


def test_prune_old_images_keeps_only_recent_frames() -> None:
    client = VisionAgentClient(AIConfig(max_images_in_history=2))
    session = VisionTaskSession(client, goal="prueba", max_images=2)

    for i in range(4):
        frame = _dummy_frame()
        session._messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Paso {i}"},
                    {"type": "image_url", "image_url": {"url": frame.data_uri}},
                ],
            }
        )
        session._prune_old_images()

    image_parts = [
        part
        for msg in session._messages
        if isinstance(msg.get("content"), list)
        for part in msg["content"]
        if isinstance(part, dict) and part.get("type") == "image_url"
    ]
    assert len(image_parts) == 2


def test_task_history_compacts_old_steps_to_budget() -> None:
    client = VisionAgentClient(AIConfig(max_history_chars=700, max_images_in_history=2))
    session = VisionTaskSession(
        client,
        goal="prueba",
        max_images=2,
        system_prompt="PROMPT BASE",
        max_history_chars=700,
    )
    for i in range(6):
        session._messages.append(
            {"role": "user", "content": f"Paso {i}: " + "x" * 180}
        )
        session._messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "click", "arguments": '{"x": 10}'},
                    }
                ],
            }
        )
        session._messages.append(
            {
                "role": "tool",
                "tool_call_id": f"call_{i}",
                "content": "Resultado " + "y" * 180,
            }
        )
    before_messages = len(session._messages)
    session._compact_history()
    assert session._messages[0]["content"] == "PROMPT BASE"
    assert "Historial anterior compactado" in session._messages[1]["content"]
    assert len(session._messages) < before_messages
    # Conserva los últimos dos pasos completos (usuario + asistente + tool)
    recent_roles = [m["role"] for m in session._messages[2:]]
    assert recent_roles == ["user", "assistant", "tool", "user", "assistant", "tool"]
    total_chars = sum(session._message_chars(m) for m in session._messages[1:])
    assert total_chars <= 700 + 700  # presupuesto + resumen permitido
    # Una segunda compactación sin cambios no rompe la estructura
    session._compact_history()
    assert session._messages[0]["content"] == "PROMPT BASE"


def test_remote_note_is_refreshed_each_prompt_and_removed_when_disabled() -> None:
    client = VisionAgentClient(AIConfig(max_images_in_history=2))
    state = {"remote": True}
    note = "--- MODO MANOS REMOTAS ACTIVO ---\nrecordatorio remoto"

    session = VisionTaskSession(
        client,
        goal="prueba",
        max_images=2,
        system_prompt="PROMPT BASE",
        extra_system_note_fn=lambda: note if state["remote"] else None,
    )

    session._refresh_system_prompt()
    assert session._messages[0]["role"] == "system"
    assert session._messages[0]["content"] == f"PROMPT BASE\n\n{note}"

    state["remote"] = False
    session._refresh_system_prompt()
    assert session._messages[0]["content"] == "PROMPT BASE"
    assert "MANOS REMOTAS" not in session._messages[0]["content"]

    state["remote"] = True
    session._refresh_system_prompt()
    assert note in session._messages[0]["content"]
