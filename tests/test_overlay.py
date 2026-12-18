import time

from computer.overlay import ScreenOverlay


def test_overlay_state_lifecycle() -> None:
    ov = ScreenOverlay(enabled=True)
    ov.show_status("COMPUTER · Trabajando")
    ov.highlight_point(300, 400, label="Clic", duration_s=0.5)
    ov.highlight_box(100, 100, 200, 80, label="Zona", duration_s=0.5)
    ov.show_effect("checkmark", label="Listo", duration_s=0.5)
    ov.show_effect("enterprise_flyby", duration_s=0.6)

    status, points, boxes, effects = ov.snapshot()
    assert status == "COMPUTER · Trabajando"
    assert len(points) == 1
    assert len(boxes) == 1
    assert len(effects) == 2

    ov.clear()
    status2, points2, boxes2, effects2 = ov.snapshot()
    assert status2 == ""
    assert points2 == []
    assert boxes2 == []
    assert effects2 == []

    ov.highlight_point(10, 20, duration_s=0.4)
    time.sleep(0.45)
    _, points3, _, _ = ov.snapshot()
    assert points3 == []


def test_overlay_active_task_lifecycle() -> None:
    ov = ScreenOverlay(enabled=True)
    assert ov.active_task_snapshot() is None

    ov.set_active_task("Abre Safari y busca noticias", step=2, max_steps=30, detail="Capturando…")
    task = ov.active_task_snapshot()
    assert task is not None
    assert task.goal == "Abre Safari y busca noticias"
    assert task.step == 2
    assert task.max_steps == 30
    assert task.detail == "Capturando…"

    ov.set_active_task("   ")
    assert ov.active_task_snapshot() is None

    ov.set_active_task("Otra tarea", step=1, max_steps=10, detail="Pensando…")
    ov.clear()
    assert ov.active_task_snapshot() is not None
    ov.clear_active_task()
    assert ov.active_task_snapshot() is None


def test_overlay_preview_lifecycle() -> None:
    ov = ScreenOverlay(enabled=True)
    assert ov.enabled is True
    assert ov.preview_max_width == 360
    ov.set_preview_max_width(800)
    assert ov.preview_max_width == 800
    ov.set_preview_max_width(10)
    assert ov.preview_max_width == 160
    ov.set_preview_max_width(9999)
    assert ov.preview_max_width == 4000
    ov.set_preview_max_width(360)
    assert ov.preview_snapshot() == ("", 0)

    ov.show_preview("data:image/jpeg;base64,AAAA")
    uri, version = ov.preview_snapshot()
    assert uri == "data:image/jpeg;base64,AAAA"
    assert version == 1

    ov.show_preview("data:image/jpeg;base64,AAAA")
    assert ov.preview_snapshot() == (uri, version)

    ov.clear()
    assert ov.preview_snapshot() == (uri, version)

    ov.clear_preview()
    uri2, version2 = ov.preview_snapshot()
    assert uri2 == ""
    assert version2 > version
