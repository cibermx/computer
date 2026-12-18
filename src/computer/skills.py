"""Sistema de skills persistentes: creación desde tareas exitosas, lectura y edición."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import yaml

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)
_SKILL_SKIP_TOOLS = frozenset(
    {
        "done",
        "show_effect",
        "draw_overlay",
        "speak",
        "memory_append",
        "memory_update",
        "daily_memory_append",
        "daily_memory_read",
        "context_list",
        "context_read",
        "context_search",
        "context_write",
        "context_forget",
        "vault_list",
    }
)
_FAILED_MARKERS = (
    "ERROR",
    "macOS bloqueó",
    "no expone endpoint",
    "Herramienta desconocida",
    "[simulación]",
)


@dataclass
class Skill:
    slug: str
    name: str
    description: str
    content: str
    path: Path
    triggers: list[str] = field(default_factory=list)
    created: str = ""
    source_goal: str = ""

    def to_markdown(self) -> str:
        meta: dict = {
            "name": self.name,
            "description": self.description,
            "triggers": self.triggers,
            "created": self.created or datetime.now().isoformat(timespec="seconds"),
        }
        if self.source_goal:
            meta["source_goal"] = self.source_goal
        front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True).strip()
        body = self.content.strip()
        return f"---\n{front}\n---\n\n{body}\n"


def slugify(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text.lower())
    ascii_text = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return slug or "skill"


def skills_dir(path: str | Path) -> Path:
    return Path(path).expanduser()


def ensure_skills_dir(path: str | Path) -> Path:
    directory = skills_dir(path)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def load_skill(path: Path) -> Skill:
    raw = path.read_text(encoding="utf-8")
    meta: dict = {}
    content = raw.strip()
    match = _FRONTMATTER_RE.match(raw)
    if match:
        try:
            parsed = yaml.safe_load(match.group(1)) or {}
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            meta = {}
        content = match.group(2).strip()
    slug = path.stem
    name = str(meta.get("name") or slug.replace("-", " ").title()).strip()
    description = str(meta.get("description") or "").strip()
    raw_triggers = meta.get("triggers") or []
    if isinstance(raw_triggers, str):
        triggers = [raw_triggers]
    elif isinstance(raw_triggers, list):
        triggers = [str(t).strip() for t in raw_triggers if str(t).strip()]
    else:
        triggers = []
    return Skill(
        slug=slug,
        name=name,
        description=description,
        content=content,
        path=path,
        triggers=triggers,
        created=str(meta.get("created") or ""),
        source_goal=str(meta.get("source_goal") or ""),
    )


def list_skills(path: str | Path) -> list[Skill]:
    directory = skills_dir(path)
    if not directory.exists():
        return []
    skills: list[Skill] = []
    for file in sorted(directory.glob("*.md")):
        try:
            skills.append(load_skill(file))
        except Exception:
            continue
    return sorted(skills, key=lambda s: s.name.lower())


def get_skill(path: str | Path, query: str) -> Skill | None:
    cleaned = query.strip().lower()
    if not cleaned:
        return None
    directory = ensure_skills_dir(path)
    direct = directory / f"{slugify(cleaned)}.md"
    if direct.exists():
        try:
            return load_skill(direct)
        except Exception:
            pass
    for skill in list_skills(directory):
        if skill.slug.lower() == cleaned or skill.name.lower() == cleaned:
            return skill
    matches = [s for s in list_skills(directory) if cleaned in s.name.lower()]
    return matches[0] if len(matches) == 1 else None


def save_skill(
    path: str | Path,
    *,
    name: str,
    description: str,
    content: str,
    triggers: list[str] | None = None,
    source_goal: str = "",
    overwrite: bool = True,
) -> Skill:
    directory = ensure_skills_dir(path)
    slug = slugify(name)
    file_path = directory / f"{slug}.md"
    if file_path.exists() and not overwrite:
        raise FileExistsError(f"La skill ya existe: {file_path}")
    created = datetime.now().isoformat(timespec="seconds")
    if file_path.exists():
        try:
            previous = load_skill(file_path)
            if previous.created:
                created = previous.created
        except Exception:
            pass
    skill = Skill(
        slug=slug,
        name=name.strip() or slug,
        description=description.strip(),
        content=content.strip(),
        path=file_path,
        triggers=list(triggers or []),
        created=created,
        source_goal=source_goal,
    )
    file_path.write_text(skill.to_markdown(), encoding="utf-8")
    return skill


def action_failed(output: str) -> bool:
    text = (output or "").strip()
    if text.startswith("ERROR"):
        return True
    return any(marker in text for marker in _FAILED_MARKERS)


def extract_verified_steps(steps: list[dict]) -> list[str]:
    """De una traza cruda deja solo pasos exitosos y relevantes, numerados."""
    lines: list[str] = []
    for step in steps:
        name = str(step.get("name") or "").strip()
        if not name or name in _SKILL_SKIP_TOOLS:
            continue
        output = str(step.get("output") or "")
        if step.get("ok") is False or action_failed(output):
            continue
        arguments = step.get("arguments") or {}
        try:
            args_text = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        except Exception:
            args_text = str(arguments)
        lines.append(f"{len(lines) + 1}. `{name}` {args_text}")
    return lines


def build_skill_content(goal: str, verified_steps: list[str]) -> str:
    steps_text = "\n".join(verified_steps) if verified_steps else "1. (sin pasos registrados)"
    return (
        f"# Skill: {goal}\n\n"
        "Pasos verificados de una tarea exitosa. Adapta los argumentos concretos a la nueva orden.\n\n"
        "## Pasos exitosos\n\n"
        f"{steps_text}\n"
    )


def format_skills_index(skills: list[Skill]) -> str:
    if not skills:
        return "No hay skills guardadas todavía."
    lines = ["Skills guardadas:"]
    for skill in skills:
        line = f"- {skill.name} (slug: {skill.slug})"
        if skill.description:
            line += f": {skill.description}"
        if skill.triggers:
            line += f" | disparadores: {', '.join(skill.triggers[:5])}"
        lines.append(line)
    return "\n".join(lines)


def _tokens(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", text.lower())
    clean = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return {t for t in re.findall(r"[a-z0-9]+", clean) if len(t) > 2}


def select_relevant_skills(skills: list[Skill], goal: str, limit: int = 2) -> list[Skill]:
    goal_tokens = _tokens(goal)
    if not goal_tokens:
        return []
    scored: list[tuple[float, Skill]] = []
    for skill in skills:
        haystack = " ".join([skill.name, skill.description, *skill.triggers])
        text = f"{skill.name} {skill.description} {' '.join(skill.triggers)}".lower()
        overlap = len(goal_tokens & _tokens(haystack))
        score = float(overlap)
        if goal.lower().strip() and goal.lower().strip() in text:
            score += 3.0
        for trigger in skill.triggers:
            t = trigger.strip().lower()
            if t and (t in goal.lower() or goal.lower() in t):
                score += 2.5
        if score > 0:
            scored.append((score, skill))
    scored.sort(key=lambda item: (-item[0], item[1].name.lower()))
    return [skill for _score, skill in scored[: max(0, limit)]]


def _strip_skill_prefix(text: str) -> str:
    norm = text.strip().lower()
    for prefix in ("oye computer ", "computer "):
        if norm.startswith(prefix):
            return norm[len(prefix) :].strip()
    return norm


def parse_skill_command(text: str) -> tuple[bool, str | None] | None:
    """Detecta 'convierte esto en skill' (con nombre opcional).

    Retorna `(es_comando, nombre_sugerido)` o `None`.
    """
    from computer.audio import normalize_text

    norm = normalize_text(_strip_skill_prefix(text))
    if not norm:
        return None
    triggers = (
        "convierte esto en skill",
        "convierte esto en una skill",
        "conviertelo en skill",
        "conviertelo en una skill",
        "guarda esto como skill",
        "guardalo como skill",
        "crea una skill con esto",
        "crea una skill de esto",
        "haz de esto una skill",
        "convertir esto en skill",
        "guardar esto como skill",
    )
    found = None
    remainder = ""
    for trigger in sorted(triggers, key=len, reverse=True):
        idx = norm.find(trigger)
        if idx != -1:
            found = trigger
            remainder = (norm[:idx] + " " + norm[idx + len(trigger) :]).strip()
            break
    if found is None:
        return None
    # Formas de indicar nombre: "llamada X", "con nombre X", "como X", "llamala X"
    name = None
    for pattern in (
        r"(?:llamada|llamado|con nombre|de nombre)\s+(.+)$",
        r"(?:como|llamala|llamalo)\s+(.+)$",
    ):
        match = re.search(pattern, remainder)
        if match:
            candidate = match.group(1).strip(" ,.")
            if candidate:
                name = candidate
                break
    return True, name
