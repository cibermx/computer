from pathlib import Path

from computer.memory import (
    append_daily_entry,
    append_memory_note,
    load_daily_memory_text,
    load_memory_text,
    load_prompt_text,
    log_task_to_daily_memory,
    replace_memory_content,
)


def test_prompt_and_memory_lifecycle(tmp_path: Path) -> None:
    prompt_file = tmp_path / "prompt.md"
    memory_file = tmp_path / "memory.md"

    p = load_prompt_text(prompt_file)
    assert "COMPUTER" in p
    assert prompt_file.exists()

    prompt_file.write_text("Prompt personalizado de prueba.", encoding="utf-8")
    assert load_prompt_text(prompt_file) == "Prompt personalizado de prueba."

    m = load_memory_text(memory_file)
    assert "Memoria de COMPUTER" in m

    res = append_memory_note(memory_file, "El usuario prefiere Brave", category="Preferencias")
    assert "Anotado en memoria" in res
    assert "El usuario prefiere Brave" in load_memory_text(memory_file)

    replace_memory_content(memory_file, "# Memoria limpia\n- Solo esto")
    assert "Solo esto" in load_memory_text(memory_file)


def test_daily_memory_logging_and_reading(tmp_path: Path) -> None:
    daily_dir = tmp_path / "daily"
    assert load_daily_memory_text(daily_dir, date_str="2026-12-16") == ""

    append_daily_entry(daily_dir, "Reunión a las 15:00", date_str="2026-12-16")
    text = load_daily_memory_text(daily_dir, date_str="2026-12-16")
    assert "Reunión a las 15:00" in text

    log_task_to_daily_memory(
        daily_dir,
        goal="Abre Brave",
        actions=["open_app: Aplicación abierta: Brave Browser"],
        outcome="Brave abierto.",
    )
    today_text = load_daily_memory_text(daily_dir)
    assert "Abre Brave" in today_text
    assert "Brave abierto." in today_text
