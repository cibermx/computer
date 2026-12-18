import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from computer.config import ComputerConfig
from computer.context import ContextStore
from computer.daemon import ComputerDaemon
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
    daemon.config.context.dir = str(tmp_path / "context")
    daemon.config.skills.dir = str(tmp_path / "skills")
    daemon.config.vault.path = str(tmp_path / "vault.enc")
    daemon.context = ContextStore(daemon.config.context)
    daemon._lock = threading.RLock()
    daemon._cancel_event = threading.Event()
    daemon._shutdown_event = threading.Event()
    daemon._task_abort_reason = None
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


def _store(tmp_path: Path, **overrides) -> ContextStore:
    cfg = ComputerConfig().context
    cfg.dir = str(tmp_path / "context")
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return ContextStore(cfg)


def test_context_write_read_list_and_freshness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path, email_ttl_seconds=900, max_items_per_source=2)
    fixed_now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("computer.context._utc_now", lambda: fixed_now)

    rec = store.write_source(
        "correos/outlook",
        kind="email",
        label="Correos Outlook",
        summary="3 correos nuevos de Juan",
        items=["id=1 Juan asunto A", "id=2 Maria asunto B", "id=3 Luis asunto C"],
        watermark="id=3",
        last_actions=["abrir bandeja"],
    )
    assert rec["source"] == "correos/outlook"
    assert rec["kind"] == "email"
    assert len(rec["items"]) == 2
    assert rec["items"][-1] == "id=3 Luis asunto C"
    assert rec["watermark"] == "id=3"

    fresh = store.freshness(rec)
    assert fresh["state"] == "fresh"
    assert "fresco" in fresh["label"]

    # Alias por slug / etiqueta parcial encuentra la misma fuente
    assert store.get_source("correos outlook")["source"] == "correos/outlook"
    assert store.get_source("outlook")["source"] == "correos/outlook"

    # A los 20 minutos está vencida
    monkeypatch.setattr("computer.context._utc_now", lambda: fixed_now + timedelta(minutes=20))
    stale = store.freshness(rec)
    assert stale["state"] == "stale"
    assert "vencido" in stale["label"]

    # A las 30 horas está muy vencida
    monkeypatch.setattr("computer.context._utc_now", lambda: fixed_now + timedelta(hours=30))
    old = store.freshness(rec)
    assert old["state"] == "old"
    assert "muy vencido" in old["label"]

    # Persistencia: una nueva instancia lee lo guardado
    reloaded = _store(tmp_path)
    assert [r["source"] for r in reloaded.list_sources()] == ["correos/outlook"]
    assert "3 correos nuevos" in reloaded.format_list()
    assert "id=3" in reloaded.format_source(reloaded.get_source("correos/outlook"))


def test_context_merge_invalidate_and_forget(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write_source(
        "dynatrace/servicios",
        kind="app",
        label="Dynatrace Servicios",
        summary="Sin incidentes",
        items=["CanadaCentral ok"],
    )
    merged = store.write_source(
        "dynatrace/servicios",
        items=["EastUS ok"],
        merge_items=True,
        full_scan=True,
    )
    assert merged["items"] == ["CanadaCentral ok", "EastUS ok"]
    assert merged["last_full_scan_at"]
    assert merged["summary"] == "Sin incidentes"

    invalidated = store.write_source("dynatrace/servicios", invalidate=True)
    assert store.freshness(invalidated)["state"] != "fresh"
    assert "invalidado" in str(invalidated.get("state_hint", ""))

    assert store.forget_source("dynatrace servicios") is True
    assert store.get_source("dynatrace/servicios") is None
    assert store.forget_source("no existe") is False


def test_context_episodes_and_search(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.write_source(
        "web/dynatrace",
        kind="web",
        label="Dynatrace web",
        summary="Latencia alta en pagos",
        items=["pagos p95 1200ms"],
    )
    store.append_episode(
        goal="revisar latencia de pagos en dynatrace",
        outcome="Latencia alta detectada",
        actions=["context_read: dynatrace", "click: Servicios"],
        success=True,
    )
    store.append_episode(
        goal="leer correos",
        outcome="2 nuevos",
        actions=["open_app: Outlook"],
        success=True,
    )
    recent = store.recent_episodes(limit=1)
    assert len(recent) == 1
    assert recent[0]["goal"] == "leer correos"
    episodes_file = store.episodes_path()
    assert episodes_file.exists()
    lines = [json.loads(line) for line in episodes_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2

    results = store.format_search_results("pagos dynatrace")
    assert "web/dynatrace" in results or "dynatrace" in results.lower()
    assert "episodio" in results.lower() or "fuente" in results.lower()
    assert "Sin coincidencias" in store.format_search_results("xyzabc")


def test_context_prompt_note_has_budget_rules_and_relevance(tmp_path: Path) -> None:
    store = _store(tmp_path, global_max_chars=1800, task_max_chars=2500)
    store.write_source(
        "correos/outlook",
        kind="email",
        label="Correos Outlook",
        summary="3 correos nuevos de Juan sobre reporte mensual",
        items=[f"correo {i} de Juan" for i in range(10)],
    )
    store.write_source(
        "dynatrace/servicios",
        kind="web",
        label="Dynatrace Servicios",
        summary="Servicio de pagos con latencia alta",
        items=["pagos p95 1200ms"],
    )
    note = store.build_prompt_note("lee mis correos de outlook")
    assert note is not None
    assert "MEMORIA CONTEXTUAL" in note
    assert "correos/outlook" in note
    assert "Reglas de uso" in note
    assert "FRESCA" in note
    assert "SKILL" not in note
    assert "Tarjetas" not in note or "Fuentes relevantes" in note
    # Respeta el presupuesto total (con margen para el cierre recortado)
    assert len(note) <= 1800 + 2500 + 100
    # La fuente relevante aparece como tarjeta ampliada
    assert "correo 0 de Juan" in note


def test_daemon_context_tools(tmp_path: Path) -> None:
    daemon = _bare_daemon(tmp_path)
    out, _, _ = daemon._execute_action(
        PlannedAction(
            call_id="1",
            name="context_write",
            arguments={
                "source": "correos/outlook",
                "kind": "email",
                "label": "Correos Outlook",
                "summary": "1 correo nuevo",
                "items": ["id=5 Juan"],
                "watermark": "id=5",
            },
        ),
        None,
    )
    assert "actualizada" in out

    out_list, _, _ = daemon._execute_action(
        PlannedAction(call_id="2", name="context_list", arguments={}), None
    )
    assert "correos/outlook" in out_list
    assert "fresco" in out_list

    out_read, _, _ = daemon._execute_action(
        PlannedAction(call_id="3", name="context_read", arguments={"source": "outlook"}), None
    )
    assert "id=5 Juan" in out_read
    assert "Resumen: 1 correo nuevo" in out_read

    out_search, _, _ = daemon._execute_action(
        PlannedAction(call_id="4", name="context_search", arguments={"query": "correo"}), None
    )
    assert "correos/outlook" in out_search

    note = daemon._build_context_note("lee mis correos")
    assert note is not None and "correos/outlook" in note

    out_err, _, _ = daemon._execute_action(
        PlannedAction(call_id="5", name="context_read", arguments={"source": "no existe"}), None
    )
    assert out_err.startswith("ERROR")

    out_forget, _, _ = daemon._execute_action(
        PlannedAction(call_id="6", name="context_forget", arguments={"source": "correos/outlook"}),
        None,
    )
    assert "olvidada" in out_forget
    assert daemon.context.list_sources() == []
