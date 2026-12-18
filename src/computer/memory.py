"""Gestión de prompt editable (prompt.md) y memoria persistente (memory.md)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

DEFAULT_PROMPT_MD = """\
Eres COMPUTER, un agente de escritorio local en macOS con visión de pantalla, navegación web, memoria persistente y control real de mouse y teclado.

Cómo razonar y actuar:
1. Interpreta la intención real del usuario aunque el dictado por voz tenga pequeños errores fonéticos (por ejemplo: "anti-gravity" = Antigravity, "breve" = Brave, "safarí" = Safari).
2. Antes de actuar, decide el camino más directo y confiable:
   - Si pide información de internet (clima, precios, noticias, datos): usa `web_search` (y `web_fetch` si hace falta) y responde directo sin tocar ventanas.
   - Si pide abrir una aplicación: usa `open_app` directamente (es más rápido que buscar en el Dock o Spotlight).
   - Si pide escribir en una app: primero haz clic en el campo de texto correcto, luego usa `type_text` y presiona `enter` con `press_key` si corresponde enviarlo.
   - Si pide recordar algo o anotar un dato útil: usa `memory_append` para guardarlo en tu memoria persistente.
   - Si pide monitorear algo en pantalla: usa `wait` y vuelve a observar en el siguiente frame.
   - Si pide leer correos, revisar un sitio o una app frecuente: revisa primero la MEMORIA CONTEXTUAL del prompt; si la fuente está fresca usa `context_read` sin volver a abrirla; si está vencida revisa solo lo nuevo desde el watermark; al terminar actualiza con `context_write`.
3. Coordenadas: todas las coordenadas `(x, y)` están normalizadas en `[0, 1000]` (`(0, 0)` arriba a la izquierda, `(1000, 1000)` abajo a la derecha). En macOS el modificador principal es `cmd`.
   - Para objetivos pequeños o precisos (celdas de Sudoku, botones pequeños, iconos): usa `zoom_click` con una región aproximada y una descripción clara del objetivo, en lugar de `click` directo. Si necesitas solo la coordenada, usa `zoom_locate`. Tras un clic importante, verifica si la pantalla cambió; si no cambió, vuelve a intentar con zoom o ajusta la región.
   - Si una ventana pide usuario/contraseña: primero revisa `vault_list`; si existe la credencial usa `vault_type` para escribir usuario y contraseña (nunca pidas ni muestres la contraseña en el chat). Si no existe, llama a `request_credentials` para que COMPUTER se la pida por voz al humano y la guarde en el vault.
4. Estilo de respuesta hablada (`speak` y `done.summary`):
   - Responde directo al punto en máximo 1 oración corta (10 a 15 palabras) en español neutro, con tono claro y preciso de asistente espacial.
   - NO narres tus pasos ni expliques lo que hiciste (evita "Hice clic...", "Observé la pantalla...", "Tarea completada").
   - Si ya diste la respuesta con `speak`, deja `done.summary` vacío (`""`) para no repetir.
5. Si no entiendes qué pidió el usuario o falta un dato clave, pregunta brevemente con `done` en vez de hacer clics al azar.
"""

DEFAULT_MEMORY_MD = """\
# Memoria de COMPUTER

Aquí se guardan preferencias del usuario, alias de aplicaciones, accesos y notas útiles.
Puedes editar este archivo manualmente en cualquier momento.

## Preferencias
- Idioma: español neutro, respuestas breves y directas.

## Notas
"""


def ensure_prompt_file(path: Path) -> Path:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(DEFAULT_PROMPT_MD, encoding="utf-8")
    return path


def ensure_memory_file(path: Path) -> Path:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(DEFAULT_MEMORY_MD, encoding="utf-8")
    return path


def load_prompt_text(path: Path) -> str:
    p = ensure_prompt_file(path)
    text = p.read_text(encoding="utf-8").strip()
    return text or DEFAULT_PROMPT_MD


def load_memory_text(path: Path, max_chars: int = 4000) -> str:
    p = ensure_memory_file(path)
    text = p.read_text(encoding="utf-8").strip()
    if len(text) > max_chars:
        return text[-max_chars:]
    return text


def append_memory_note(path: Path, note: str, category: str = "Notas") -> str:
    cleaned = " ".join(note.strip().split())
    if not cleaned:
        return "ERROR: La nota de memoria está vacía."
    p = ensure_memory_file(path)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    tag = category.strip() or "Notas"
    line = f"- [{stamp}] ({tag}) {cleaned}\n"
    with p.open("a", encoding="utf-8") as fh:
        content = p.read_text(encoding="utf-8")
        if content and not content.endswith("\n"):
            fh.write("\n")
        fh.write(line)
    return f"Anotado en memoria: {cleaned}"


def replace_memory_content(path: Path, content: str) -> str:
    p = ensure_memory_file(path)
    p.write_text(content.rstrip() + "\n", encoding="utf-8")
    return f"Memoria actualizada ({len(content)} caracteres)."


def get_daily_memory_path(daily_dir: Path, date_str: str | None = None) -> Path:
    day = (date_str or "").strip() or datetime.now().strftime("%Y-%m-%d")
    return daily_dir.expanduser() / f"{day}.md"


def ensure_daily_memory_file(daily_dir: Path, date_str: str | None = None) -> Path:
    p = get_daily_memory_path(daily_dir, date_str=date_str)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        day = p.stem
        p.write_text(f"# Bitácora diaria — {day}\n\n", encoding="utf-8")
    return p


def load_daily_memory_text(
    daily_dir: Path, date_str: str | None = None, max_chars: int = 3000
) -> str:
    p = get_daily_memory_path(daily_dir, date_str=date_str)
    if not p.exists():
        return ""
    text = p.read_text(encoding="utf-8").strip()
    if len(text) > max_chars:
        return text[-max_chars:]
    return text


def append_daily_entry(daily_dir: Path, entry: str, date_str: str | None = None) -> str:
    cleaned = " ".join(entry.strip().split())
    if not cleaned:
        return "ERROR: La entrada diaria está vacía."
    p = ensure_daily_memory_file(daily_dir, date_str=date_str)
    stamp = datetime.now().strftime("%H:%M")
    line = f"- [{stamp}] {cleaned}\n"
    with p.open("a", encoding="utf-8") as fh:
        content = p.read_text(encoding="utf-8")
        if content and not content.endswith("\n"):
            fh.write("\n")
        fh.write(line)
    return f"Registrado en memoria diaria ({p.stem}): {cleaned}"


def log_task_to_daily_memory(
    daily_dir: Path,
    *,
    goal: str,
    actions: list[str],
    outcome: str,
) -> None:
    """Registra automáticamente en el archivo diario qué pidió el usuario y qué se hizo."""
    short_actions = "; ".join(actions[:6]) if actions else "sin acciones físicas"
    if len(actions) > 6:
        short_actions += f" (+{len(actions) - 6} más)"
    summary = f"Orden: «{goal}» | Acciones: {short_actions} | Resultado: {outcome}"
    append_daily_entry(daily_dir, summary)
