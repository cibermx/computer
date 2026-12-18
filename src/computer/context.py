"""Memoria contextual por fuente: caché con frescura, watermarks y episodios por día."""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from computer.config import ContextConfig
from computer.skills import slugify


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except Exception:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".ctx_", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _tokens(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text.lower())
    clean = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return {t for t in re.findall(r"[a-z0-9]+", clean) if len(t) > 2}


def _slug_source(source: str) -> str:
    return slugify(source)


def _normalize_kind(kind: str | None, fallback: str = "other") -> str:
    value = (kind or "").strip().lower()
    if value in ("email", "correo", "correos", "mail"):
        return "email"
    if value in ("web", "website", "sitio", "site", "url"):
        return "web"
    if value in ("app", "aplicacion", "aplicación", "application"):
        return "app"
    if value in ("other", "otro", "general"):
        return "other"
    return fallback if not value else "other"


class ContextStore:
    """Almacena registros por fuente y bitácora de episodios diarios en disco."""

    def __init__(self, config: ContextConfig) -> None:
        self._config = config
        self.root = Path(config.dir).expanduser()
        self.sources_dir = self.root / "sources"
        self.episodes_dir = self.root / "episodes"

    # ------------------------------------------------------------------ paths
    def ensure_dirs(self) -> None:
        self.sources_dir.mkdir(parents=True, exist_ok=True)
        self.episodes_dir.mkdir(parents=True, exist_ok=True)
        for directory in (self.root, self.sources_dir, self.episodes_dir):
            try:
                os.chmod(directory, 0o700)
            except Exception:
                pass

    def _source_path(self, source: str) -> Path:
        return self.sources_dir / f"{_slug_source(source)}.json"

    def _ttl_for(self, source_id: str, kind: str) -> int:
        custom = getattr(self._config, "source_ttls", {}) or {}
        for key in (source_id, source_id.lower(), _slug_source(source_id)):
            if key in custom:
                try:
                    return max(0, int(custom[key]))
                except Exception:
                    pass
        if kind == "email":
            return max(0, int(self._config.email_ttl_seconds))
        if kind == "web":
            return max(0, int(self._config.web_ttl_seconds))
        if kind == "app":
            return max(0, int(self._config.app_ttl_seconds))
        return max(0, int(self._config.default_ttl_seconds))

    # ---------------------------------------------------------------- reading
    def _load_json(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def list_sources(self) -> list[dict[str, Any]]:
        if not self.sources_dir.exists():
            return []
        records: list[dict[str, Any]] = []
        for path in sorted(self.sources_dir.glob("*.json")):
            record = self._load_json(path)
            if record and record.get("source"):
                records.append(record)
        records.sort(key=lambda r: str(r.get("source", "")).lower())
        return records

    def get_source(self, query: str) -> dict[str, Any] | None:
        cleaned = (query or "").strip()
        if not cleaned:
            return None
        target_slug = _slug_source(cleaned)
        lowered = cleaned.lower()
        records = self.list_sources()
        for record in records:
            source = str(record.get("source", ""))
            if source.lower() == lowered or _slug_source(source) == target_slug:
                return record
        exact_label = [
            r for r in records if str(r.get("label", "")).strip().lower() == lowered
        ]
        if len(exact_label) == 1:
            return exact_label[0]
        matches = [
            r
            for r in records
            if lowered in str(r.get("source", "")).lower()
            or lowered in str(r.get("label", "")).lower()
            or str(r.get("label", "")).lower() in lowered
        ]
        if len(matches) == 1:
            return matches[0]
        if len(records) == 1 and not cleaned:
            return records[0]
        return None

    def freshness(self, record: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        current = now or _utc_now()
        fresh_until = _parse_iso(record.get("fresh_until"))
        last_checked = _parse_iso(record.get("last_checked_at"))
        if fresh_until is None:
            return {
                "state": "old",
                "label": "sin fecha de frescura",
                "age_seconds": None,
                "fresh_until": None,
                "remaining_seconds": None,
            }
        remaining = (fresh_until - current).total_seconds()
        age = (current - last_checked).total_seconds() if last_checked else None
        if remaining > 0:
            return {
                "state": "fresh",
                "label": f"fresco (vence en {self._human_duration(remaining)})",
                "age_seconds": age,
                "fresh_until": record.get("fresh_until"),
                "remaining_seconds": remaining,
            }
        stale_seconds = -remaining
        very_old = age is not None and age >= 24 * 3600
        if very_old or stale_seconds >= 24 * 3600:
            return {
                "state": "old",
                "label": f"muy vencido ({self._human_duration(max(stale_seconds, age or 0))})",
                "age_seconds": age,
                "fresh_until": record.get("fresh_until"),
                "remaining_seconds": remaining,
            }
        return {
            "state": "stale",
            "label": f"vencido hace {self._human_duration(stale_seconds)}",
            "age_seconds": age,
            "fresh_until": record.get("fresh_until"),
            "remaining_seconds": remaining,
        }

    @staticmethod
    def _human_duration(seconds: float) -> str:
        secs = max(0, int(seconds))
        if secs < 60:
            return f"{secs}s"
        mins = secs // 60
        if mins < 60:
            return f"{mins}m"
        hours = mins // 60
        mins = mins % 60
        if hours < 48:
            return f"{hours}h" if mins == 0 else f"{hours}h {mins}m"
        days = hours // 24
        return f"{days}d"

    # ---------------------------------------------------------------- writing
    def write_source(
        self,
        source: str,
        *,
        kind: str | None = None,
        label: str | None = None,
        summary: str | None = None,
        items: list[Any] | None = None,
        watermark: str | None = None,
        last_actions: list[str] | None = None,
        open_items: list[str] | None = None,
        ttl_seconds: int | None = None,
        full_scan: bool = False,
        invalidate: bool = False,
        merge_items: bool = False,
    ) -> dict[str, Any]:
        clean_source = " ".join(str(source or "").strip().split())
        if not clean_source:
            raise ValueError("El identificador de la fuente es obligatorio.")
        self.ensure_dirs()
        existing = None
        for record in self.list_sources():
            if str(record.get("source", "")).lower() == clean_source.lower() or _slug_source(
                str(record.get("source", ""))
            ) == _slug_source(clean_source):
                existing = record
                break
        if existing is None:
            existing = {}
        real_source = str(existing.get("source") or clean_source)
        old_kind = _normalize_kind(str(existing.get("kind") or ""), "other")
        new_kind = _normalize_kind(kind, old_kind) if kind else old_kind
        now = _utc_now()

        merged_items: list[Any] = []
        if merge_items and isinstance(existing.get("items"), list):
            merged_items.extend(existing["items"])
        if items is not None:
            if not isinstance(items, list):
                items = [items]
            merged_items.extend(items)
        max_items = max(1, int(self._config.max_items_per_source))
        # Deduplicar elementos simples consecutivos/repetidos conservando orden
        deduped: list[Any] = []
        seen_reprs: set[str] = set()
        for item in merged_items:
            try:
                key = json.dumps(item, ensure_ascii=False, sort_keys=True)
            except Exception:
                key = str(item)
            if key in seen_reprs:
                continue
            seen_reprs.add(key)
            deduped.append(item)
        final_items = deduped[-max_items:] if max_items > 0 else []

        record = {
            "version": 1,
            "source": real_source,
            "kind": new_kind,
            "label": (label if label is not None else str(existing.get("label") or real_source)).strip()
            or real_source,
            "summary": (
                " ".join(str(summary).split())
                if summary is not None
                else str(existing.get("summary") or "")
            ),
            "items": final_items,
            "watermark": (
                str(watermark).strip()
                if watermark is not None
                else str(existing.get("watermark") or "")
            ),
            "last_actions": (
                [str(a).strip() for a in last_actions if str(a).strip()]
                if last_actions is not None
                else list(existing.get("last_actions") or [])
            )[-20:],
            "open_items": (
                [str(a).strip() for a in open_items if str(a).strip()]
                if open_items is not None
                else list(existing.get("open_items") or [])
            )[-20:],
            "last_checked_at": _iso(now),
            "last_full_scan_at": (
                _iso(now)
                if full_scan
                else str(existing.get("last_full_scan_at") or "")
            ),
            "updated_at": _iso(now),
            "created_at": str(existing.get("created_at") or _iso(now)),
        }
        if ttl_seconds is not None:
            ttl = max(0, int(ttl_seconds))
        else:
            ttl = self._ttl_for(real_source, new_kind)
        if invalidate:
            record["fresh_until"] = _iso(now - timedelta(seconds=1))
            record["state_hint"] = "invalidado por acción/mutación"
        else:
            record["fresh_until"] = _iso(now + timedelta(seconds=ttl))
            record.pop("state_hint", None)

        target = self._source_path(real_source)
        _atomic_write(target, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        return record

    def forget_source(self, query: str) -> bool:
        record = self.get_source(query)
        if record is None:
            return False
        path = self._source_path(str(record.get("source", "")))
        if path.exists():
            try:
                path.unlink()
                return True
            except Exception:
                return False
        return False

    # -------------------------------------------------------------- episodes
    def episodes_path(self, date_str: str | None = None) -> Path:
        day = (date_str or "").strip() or datetime.now().strftime("%Y-%m-%d")
        return self.episodes_dir / f"{day}.jsonl"

    def append_episode(
        self,
        *,
        goal: str,
        outcome: str = "",
        actions: list[str] | None = None,
        success: bool = False,
        source: str = "",
    ) -> None:
        self.ensure_dirs()
        entry = {
            "timestamp": _iso(_utc_now()),
            "goal": " ".join(str(goal or "").split())[:500],
            "outcome": " ".join(str(outcome or "").split())[:500],
            "success": bool(success),
            "source": str(source or "").strip(),
            "actions": [str(a)[:200] for a in (actions or [])[:12]],
        }
        path = self.episodes_path()
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def recent_episodes(self, limit: int = 3) -> list[dict[str, Any]]:
        if not self.episodes_dir.exists():
            return []
        entries: list[dict[str, Any]] = []
        files = sorted(self.episodes_dir.glob("*.jsonl"), reverse=True)
        for path in files:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except Exception:
                continue
            for line in reversed(lines):
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if isinstance(item, dict):
                    entries.append(item)
                if len(entries) >= max(1, limit) * 3:
                    break
            if len(entries) >= max(1, limit) * 3:
                break
        entries.sort(key=lambda e: str(e.get("timestamp", "")), reverse=True)
        return entries[: max(0, limit)]

    # ---------------------------------------------------------------- search
    def search(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        query_tokens = _tokens(query)
        if not query_tokens:
            return []
        results: list[dict[str, Any]] = []
        for record in self.list_sources():
            haystack = " ".join(
                [
                    str(record.get("source", "")),
                    str(record.get("label", "")),
                    str(record.get("summary", "")),
                    str(record.get("watermark", "")),
                    " ".join(str(i) for i in (record.get("items") or [])),
                    " ".join(str(a) for a in (record.get("last_actions") or [])),
                    " ".join(str(a) for a in (record.get("open_items") or [])),
                ]
            )
            score = len(query_tokens & _tokens(haystack))
            if score > 0:
                results.append({"kind": "source", "score": score, "record": record})
        # Buscar en episodios recientes (últimos 14 días)
        if self.episodes_dir.exists():
            files = sorted(self.episodes_dir.glob("*.jsonl"), reverse=True)[:14]
            for path in files:
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except Exception:
                    continue
                for line in reversed(lines):
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue
                    haystack = " ".join(
                        [
                            str(entry.get("goal", "")),
                            str(entry.get("outcome", "")),
                            str(entry.get("source", "")),
                            " ".join(str(a) for a in (entry.get("actions") or [])),
                        ]
                    )
                    score = len(query_tokens & _tokens(haystack))
                    if score > 0:
                        results.append({"kind": "episode", "score": score, "episode": entry})
        results.sort(key=lambda r: -int(r.get("score", 0)))
        return results[: max(1, limit)]

    # -------------------------------------------------------------- formatting
    def format_source(self, record: dict[str, Any], *, include_items: bool = True) -> str:
        fresh = self.freshness(record)
        lines = [
            f"Fuente: {record.get('source', '')}",
            f"Tipo: {record.get('kind', 'other')} | Etiqueta: {record.get('label', '')}",
            f"Estado: {fresh['label']} | Última consulta: {record.get('last_checked_at', '')}",
        ]
        if record.get("watermark"):
            lines.append(f"Marca de agua (watermark): {record['watermark']}")
        if record.get("summary"):
            lines.append(f"Resumen: {record['summary']}")
        if include_items and record.get("items"):
            lines.append("Elementos guardados:")
            for item in record["items"]:
                if isinstance(item, dict):
                    lines.append("- " + json.dumps(item, ensure_ascii=False, sort_keys=True))
                else:
                    lines.append(f"- {item}")
        if record.get("last_actions"):
            lines.append("Últimas acciones: " + "; ".join(str(a) for a in record["last_actions"]))
        if record.get("open_items"):
            lines.append("Pendientes: " + "; ".join(str(a) for a in record["open_items"]))
        if record.get("state_hint"):
            lines.append(f"Nota: {record['state_hint']}")
        return "\n".join(lines)

    def format_list(self) -> str:
        records = self.list_sources()
        if not records:
            return "No hay fuentes registradas en la memoria contextual."
        lines = ["Fuentes en memoria contextual (detalles con context_read):"]
        for record in records:
            fresh = self.freshness(record)
            summary = str(record.get("summary") or "").strip()
            if len(summary) > 180:
                summary = summary[:177].rstrip() + "…"
            line = (
                f"- [{record.get('kind', 'other')}] {record.get('source', '')} "
                f"({record.get('label', '')}) — {fresh['label']}"
            )
            if summary:
                line += f" — {summary}"
            lines.append(line)
        return "\n".join(lines)

    def format_search_results(self, query: str, limit: int = 8) -> str:
        results = self.search(query, limit=limit)
        if not results:
            return f"Sin coincidencias en memoria contextual para: {query!r}"
        lines = [f"Resultados de memoria contextual para {query!r}:"]
        for result in results:
            if result["kind"] == "source":
                record = result["record"]
                fresh = self.freshness(record)
                summary = str(record.get("summary") or "").strip()
                lines.append(
                    f"- [fuente:{record.get('source', '')}] {fresh['label']} — {summary[:220]}"
                )
            else:
                entry = result["episode"]
                lines.append(
                    f"- [episodio {entry.get('timestamp', '')}] {entry.get('goal', '')} "
                    f"→ {entry.get('outcome', '')}"
                )
        return "\n".join(lines)

    # ----------------------------------------------------------------- prompt
    def build_prompt_note(self, goal: str) -> str | None:
        if not self._config.enabled:
            return None
        records = self.list_sources()
        episodes = self.recent_episodes(limit=3)
        if not records and not episodes:
            return None
        now = _utc_now()
        local_now = datetime.now().astimezone()
        budget = max(800, int(self._config.global_max_chars))
        task_budget = max(1000, int(self._config.task_max_chars))

        lines: list[str] = [
            "--- MEMORIA CONTEXTUAL (fuentes, frescura y episodios) ---",
            f"Fecha y hora actual: {local_now.strftime('%Y-%m-%d %H:%M %Z')}",
        ]
        if records:
            lines.append(
                "Fuentes registradas (usa context_read para ver detalle, context_search para buscar):"
            )
            for record in records:
                if sum(len(l) + 1 for l in lines) > budget // 2:
                    lines.append("- ... (índice truncado por presupuesto; usa context_list/context_search)")
                    break
                fresh = self.freshness(record, now=now)
                summary = str(record.get("summary") or "").strip()
                if len(summary) > 220:
                    summary = summary[:217].rstrip() + "…"
                lines.append(
                    f"- [{record.get('kind', 'other')}] {record.get('source', '')} "
                    f"({record.get('label', '')}) — {fresh['label']}"
                    + (f" — {summary}" if summary else "")
                )
        if episodes:
            lines.append("Episodios recientes:")
            for ep in episodes:
                lines.append(
                    f"- {ep.get('timestamp', '')}: {str(ep.get('goal', ''))[:140]} "
                    f"→ {str(ep.get('outcome', ''))[:100]}"
                )
        lines.extend(
            [
                "Reglas de uso de la memoria contextual:",
                "1. Si una fuente está FRESCA y la orden es solo leer/consultar, usa context_read y responde con lo guardado SIN volver a abrir la app/sitio.",
                "2. Si la fuente está VENCIDA (poco tiempo), revisa SOLO lo nuevo desde el watermark y luego actualiza con context_write.",
                "3. Si está MUY VENCIDA (más de ~24h) o el usuario pide refrescar, realiza una lectura completa.",
                "4. Después de leer/consultar una fuente, guarda/actualiza su resumen, elementos, watermark y frescura con context_write.",
                "5. Si realizas una acción que cambia estado (responder, borrar, archivar, enviar, modificar), invalida la fuente con context_write(..., invalidate=true) o actualiza su resumen.",
                "6. Para ver el estado de todas las fuentes usa context_list; para buscar en fuentes y episodios usa context_search.",
            ]
        )

        # Tarjetas más pesadas solo para las fuentes más relevantes a la orden actual.
        relevant = self._select_relevant(records, goal, limit=2)
        if relevant:
            lines.append("Fuentes relevantes para esta orden (resumen ampliado):")
            for record in relevant:
                card = self.format_source(record, include_items=True)
                if len(card) > task_budget // max(1, len(relevant)):
                    card = card[: max(400, task_budget // max(1, len(relevant)) - 20)].rstrip() + "\n... (recortado; usa context_read para ver completo)"
                if sum(len(l) + 1 for l in lines) + len(card) > budget + task_budget:
                    lines.append("- ... (tarjetas truncadas por presupuesto; usa context_read)")
                    break
                lines.append(card)
        lines.append("--- FIN MEMORIA CONTEXTUAL ---")
        note = "\n".join(lines)
        max_total = budget + task_budget
        if len(note) > max_total:
            note = note[:max_total].rstrip() + "\n--- FIN MEMORIA CONTEXTUAL (recortada) ---"
        return note

    def _select_relevant(
        self, records: list[dict[str, Any]], goal: str, limit: int = 2
    ) -> list[dict[str, Any]]:
        goal_tokens = _tokens(goal)
        if not goal_tokens:
            return []
        scored: list[tuple[float, dict[str, Any]]] = []
        goal_lower = goal.lower()
        for record in records:
            haystack = " ".join(
                [
                    str(record.get("source", "")),
                    str(record.get("label", "")),
                    str(record.get("summary", "")),
                    " ".join(str(i) for i in (record.get("items") or [])),
                ]
            )
            score = float(len(goal_tokens & _tokens(haystack)))
            label = str(record.get("label", "")).lower()
            source = str(record.get("source", "")).lower()
            for candidate in (label, source, source.split(":")[-1]):
                if candidate and len(candidate) > 2 and candidate in goal_lower:
                    score += 3.0
            if score > 0:
                scored.append((score, record))
        scored.sort(key=lambda item: -item[0])
        return [record for _score, record in scored[: max(0, limit)]]
