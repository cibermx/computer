"""Cliente OpenAI-compatible para IA con visión y herramientas de control de escritorio."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from openai import BadRequestError, OpenAI

from computer.config import AIConfig
from computer.memory import (
    DEFAULT_PROMPT_MD,
    load_daily_memory_text,
    load_memory_text,
    load_prompt_text,
)
from computer.screen import ScreenFrame

logger = logging.getLogger(__name__)


SYSTEM_PROMPT = DEFAULT_PROMPT_MD

AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Busca información actualizada en internet y devuelve títulos, URLs y resúmenes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Lee el contenido de texto limpio de una URL obtenida con web_search o indicada por el usuario.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "max_chars": {"type": "integer", "minimum": 500, "maximum": 12000, "default": 6000},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": "Abre una URL (http/https) directamente en el navegador predeterminado del usuario.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Abre o enfoca una aplicación de macOS por su nombre (ej. 'Brave', 'Safari', 'Finder', 'Terminal', 'Notas').",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {"type": "string"},
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zoom_locate",
            "description": "Localiza con precisión un elemento pequeño: recorta una región aproximada de la pantalla, la amplía y devuelve sus coordenadas normalizadas globales [0,1000]. Úsalo antes de click para celdas, botones pequeños o iconos.",
            "parameters": {
                "type": "object",
                "properties": {
                    "region_x": {"type": "number", "minimum": 0, "maximum": 1000, "description": "Esquina superior izquierda aproximada de la región"},
                    "region_y": {"type": "number", "minimum": 0, "maximum": 1000},
                    "region_width": {"type": "number", "minimum": 8, "maximum": 1000, "default": 300},
                    "region_height": {"type": "number", "minimum": 8, "maximum": 1000, "default": 300},
                    "target": {"type": "string", "description": "Descripción clara del elemento a localizar dentro del recorte"},
                    "auto_pan": {"type": "boolean", "default": True, "description": "Si no aparece en el recorte, escanear la pantalla por mosaicos"},
                },
                "required": ["region_x", "region_y", "region_width", "region_height", "target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zoom_click",
            "description": "Localiza un elemento pequeño con recorte+zoom y hace clic en él en un solo paso. Recomendado para celdas de Sudoku, botones pequeños e iconos; verifica si la pantalla cambió tras el clic.",
            "parameters": {
                "type": "object",
                "properties": {
                    "region_x": {"type": "number", "minimum": 0, "maximum": 1000},
                    "region_y": {"type": "number", "minimum": 0, "maximum": 1000},
                    "region_width": {"type": "number", "minimum": 8, "maximum": 1000, "default": 300},
                    "region_height": {"type": "number", "minimum": 8, "maximum": 1000, "default": 300},
                    "target": {"type": "string"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                    "enter": {"type": "boolean", "default": False},
                    "verify": {"type": "boolean", "default": True, "description": "Capturar después del clic para avisar si no hubo cambio visual"},
                    "auto_pan": {"type": "boolean", "default": True, "description": "Si no aparece en el recorte, escanear la pantalla por mosaicos"},
                },
                "required": ["region_x", "region_y", "region_width", "region_height", "target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click",
            "description": "Hace clic con el mouse en las coordenadas normalizadas [0, 1000].",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "minimum": 0, "maximum": 1000},
                    "y": {"type": "number", "minimum": 0, "maximum": 1000},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_mouse",
            "description": "Mueve el cursor a las coordenadas normalizadas [0, 1000] sin hacer clic.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "minimum": 0, "maximum": 1000},
                    "y": {"type": "number", "minimum": 0, "maximum": 1000},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "drag",
            "description": "Arrastra el mouse desde (from_x, from_y) hasta (to_x, to_y) en coordenadas [0, 1000].",
            "parameters": {
                "type": "object",
                "properties": {
                    "from_x": {"type": "number", "minimum": 0, "maximum": 1000},
                    "from_y": {"type": "number", "minimum": 0, "maximum": 1000},
                    "to_x": {"type": "number", "minimum": 0, "maximum": 1000},
                    "to_y": {"type": "number", "minimum": 0, "maximum": 1000},
                    "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
                },
                "required": ["from_x", "from_y", "to_x", "to_y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "Hace scroll en las coordenadas [0, 1000]. dy negativo baja, dy positivo sube.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "minimum": 0, "maximum": 1000},
                    "y": {"type": "number", "minimum": 0, "maximum": 1000},
                    "dx": {"type": "integer", "default": 0},
                    "dy": {"type": "integer", "default": -3},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "Escribe texto literal en el campo actualmente enfocado.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "press_key",
            "description": "Presiona una tecla o combinación (ej. key='space', modifiers=['cmd'] para Spotlight).",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "modifiers": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["cmd", "ctrl", "alt", "shift"]},
                        "default": [],
                    },
                },
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "Espera los segundos indicados antes de observar una nueva captura de pantalla.",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "number", "minimum": 0.5, "maximum": 30.0, "default": 2.0},
                    "reason": {"type": "string", "default": ""},
                },
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chat_write",
            "description": "Escribe un mensaje de texto en la ventana de chat (sin voz) sin detener la tarea. Úsalo para responder o mostrar información por escrito cuando el modo chat está activo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {"type": "string"},
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "speak",
            "description": "Habla un mensaje breve al usuario por voz local sin detener la tarea. En modo chat el mensaje se muestra por escrito en el chat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {"type": "string"},
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_append",
            "description": "Guarda un dato importante y permanente en memory.md (preferencias, hechos clave, accesos) para recordarlo siempre.",
            "parameters": {
                "type": "object",
                "properties": {
                    "note": {"type": "string"},
                    "category": {"type": "string", "default": "Importante"},
                },
                "required": ["note"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_update",
            "description": "Reemplaza el contenido completo de memory.md (usar solo si el usuario pide borrar o reorganizar su memoria importante).",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "daily_memory_append",
            "description": "Anota un evento o recordatorio del día de hoy en la bitácora diaria (daily/YYYY-MM-DD.md).",
            "parameters": {
                "type": "object",
                "properties": {
                    "note": {"type": "string"},
                },
                "required": ["note"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "daily_memory_read",
            "description": "Lee la bitácora diaria de una fecha específica (formato YYYY-MM-DD; vacío para hoy).",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draw_overlay",
            "description": "Dibuja un recuadro brillante con etiqueta sobre la pantalla (sin bloquear clics) para señalar algo al usuario. Coordenadas normalizadas [0, 1000].",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "minimum": 0, "maximum": 1000},
                    "y": {"type": "number", "minimum": 0, "maximum": 1000},
                    "width": {"type": "number", "minimum": 10, "maximum": 1000, "default": 120},
                    "height": {"type": "number", "minimum": 10, "maximum": 1000, "default": 60},
                    "label": {"type": "string", "default": ""},
                    "duration_seconds": {"type": "number", "minimum": 2.0, "maximum": 60.0, "default": 20.0},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_effect",
            "description": "Muestra un efecto visual en pantalla a pedido del usuario: 'checkmark' (ticket verde al centro), 'enterprise_flyby' (la nave Enterprise de Star Trek volando por la pantalla), 'error' (cruz roja) o 'banner' (aviso grande centrado).",
            "parameters": {
                "type": "object",
                "properties": {
                    "effect": {
                        "type": "string",
                        "enum": ["checkmark", "enterprise_flyby", "error", "banner"],
                    },
                    "label": {"type": "string", "default": ""},
                    "duration_seconds": {"type": "number", "minimum": 0.8, "maximum": 10.0},
                },
                "required": ["effect"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "context_list",
            "description": "Lista las fuentes de memoria contextual (correos, sitios, apps) con su estado de frescura y resumen.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "context_read",
            "description": "Lee la memoria contextual guardada de una fuente por su id/nombre (resumen, elementos, watermark, frescura).",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Fuente, ej. 'correos/outlook', 'dynatrace/servicios', 'web/ejemplo.com'"},
                },
                "required": ["source"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "context_search",
            "description": "Busca en la memoria contextual (fuentes y episodios diarios recientes) por palabras clave.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "context_write",
            "description": "Guarda o actualiza la memoria contextual de una fuente después de leerla/consultarla o de realizar acciones. Actualiza frescura/TTL y watermark.",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Identificador de la fuente, ej. 'correos/outlook'"},
                    "kind": {"type": "string", "enum": ["email", "web", "app", "other"]},
                    "label": {"type": "string"},
                    "summary": {"type": "string", "description": "Resumen breve y actualizado de lo observado"},
                    "items": {"type": "array", "items": {"type": "string"}, "description": "Elementos relevantes guardados (texto compacto)"},
                    "watermark": {"type": "string", "description": "Último elemento/fecha/URL visto para lecturas incrementales"},
                    "last_actions": {"type": "array", "items": {"type": "string"}},
                    "open_items": {"type": "array", "items": {"type": "string"}},
                    "ttl_seconds": {"type": "integer", "minimum": 0},
                    "full_scan": {"type": "boolean", "default": False, "description": "True si se realizó una lectura completa"},
                    "invalidate": {"type": "boolean", "default": False, "description": "True si se modificó el estado y hay que refrescar antes de confiar en la caché"},
                    "merge_items": {"type": "boolean", "default": False},
                },
                "required": ["source"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "context_forget",
            "description": "Olvida/elimina la memoria contextual guardada de una fuente.",
            "parameters": {
                "type": "object",
                "properties": {"source": {"type": "string"}},
                "required": ["source"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vault_list",
            "description": "Lista las credenciales guardadas en el vault cifrado (solo nombre, usuario y nota; nunca contraseñas).",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vault_type",
            "description": "Escribe en el campo enfocado el usuario o la contraseña de una credencial del vault sin revelarla en pantalla ni en el chat. Para un login: primero field='username', luego field='password' y enter=true.",
            "parameters": {
                "type": "object",
                "properties": {
                    "entry": {"type": "string", "description": "Nombre de la credencial en el vault"},
                    "field": {"type": "string", "enum": ["username", "password"]},
                    "enter": {"type": "boolean", "default": False},
                },
                "required": ["entry", "field"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_credentials",
            "description": "Cuando una ventana pide usuario/contraseña y no hay credencial guardada, pide al usuario humano por voz que las dicte, las guarda cifradas en el vault y devuelve confirmación. Si el humano no las da, la tarea se termina.",
            "parameters": {
                "type": "object",
                "properties": {
                    "entry": {"type": "string", "description": "Nombre identificador para guardar la credencial (ej. 'login', 'outlook', 'windows')"},
                    "reason": {"type": "string", "default": "", "description": "Para qué ventana o servicio se requiere"},
                },
                "required": ["entry"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skill_list",
            "description": "Lista las skills guardadas (habilidades reutilizables creadas a partir de tareas exitosas).",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "skill_read",
            "description": "Lee el contenido completo de una skill guardada por su nombre o slug para seguir sus pasos verificados.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Nombre o slug de la skill"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "done",
            "description": "Finaliza la tarea actual y vuelve al modo en espera. Usa summary solo para la respuesta directa en 1 oración corta (o vacío si ya hablaste con speak).",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "default": ""},
                },
                "required": ["summary"],
            },
        },
    },
]


@dataclass(frozen=True)
class PlannedAction:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class AgentStepResult:
    text: str
    actions: list[PlannedAction]


class VisionAgentClient:
    """Gestiona la sesión de chat multimodal con la IA configurada."""

    def __init__(self, config: AIConfig) -> None:
        self._config = config
        self._client = OpenAI(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout=config.timeout_seconds,
        )
        self._resolved_model: str | None = None
        self._supports_reasoning_effort = config.reasoning_effort is not None

    def resolve_model(self) -> str:
        if self._resolved_model:
            return self._resolved_model
        if self._config.model and self._config.model.lower() != "auto":
            self._resolved_model = self._config.model
            return self._resolved_model
        models = self._client.models.list()
        if not models.data:
            raise RuntimeError(f"El servidor {self._config.base_url} no reportó modelos cargados.")
        self._resolved_model = models.data[0].id
        return self._resolved_model

    def list_models(self) -> list[str]:
        models = self._client.models.list()
        return [m.id for m in models.data]

    def describe_screen(self, frame: ScreenFrame, prompt: str) -> str:
        """Envía una sola captura y pregunta a la IA (sin herramientas de control)."""
        model = self.resolve_model()
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": frame.data_uri}},
                ],
            }
        ]
        resp = self._chat_completion(model=model, messages=messages, tools=None)
        return (resp.choices[0].message.content or "").strip()

    def build_system_prompt(self) -> str:
        prompt_text = load_prompt_text(Path(self._config.prompt_path))
        memory_text = load_memory_text(Path(self._config.memory_path))
        daily_text = load_daily_memory_text(Path(self._config.daily_memory_dir))

        parts = [prompt_text]
        if memory_text:
            parts.append(
                "--- MEMORIA IMPORTANTE PERMANENTE (memory.md) ---\n"
                f"{memory_text}\n"
                "--- FIN DE MEMORIA IMPORTANTE ---"
            )
        if daily_text:
            parts.append(
                "--- MEMORIA DIARIA DE HOY (qué hiciste hoy) ---\n"
                f"{daily_text}\n"
                "--- FIN DE MEMORIA DIARIA ---"
            )
        return "\n\n".join(parts)

    def create_session(
        self,
        goal: str,
        *,
        extra_system_note: str | None = None,
        extra_system_note_fn: Callable[[], str | None] | None = None,
        conversation_history: list[dict[str, str]] | None = None,
    ) -> VisionTaskSession:
        system_prompt = self.build_system_prompt()
        if extra_system_note_fn is None and extra_system_note and extra_system_note.strip():
            static_note = extra_system_note.strip()
            extra_system_note_fn = lambda: static_note
        return VisionTaskSession(
            self,
            goal=goal,
            max_images=self._config.max_images_in_history,
            system_prompt=system_prompt,
            extra_system_note_fn=extra_system_note_fn,
            max_history_chars=self._config.max_history_chars,
            conversation_history=conversation_history,
        )

    def estimate_point(self, frame: ScreenFrame, description: str) -> tuple[float, float] | None:
        """Pide a la IA las coordenadas normalizadas [0,1000] de un objetivo descrito."""
        from computer.calibration import parse_point_response

        model = self.resolve_model()
        prompt = (
            f"Observa la captura. {description}. "
            "Devuelve SOLO un objeto JSON con las coordenadas normalizadas [0, 1000] del centro "
            'del objetivo: {"found": true, "x": 123, "y": 456}. '
            'Si el objetivo NO aparece claramente en la imagen, devuelve {"found": false}. '
            "No agregues texto extra."
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": frame.data_uri}},
                ],
            }
        ]
        resp = self._chat_completion(
            model=model,
            messages=messages,
            tools=None,
            temperature=0.0,
            max_tokens=1024,
        )
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        point = parse_point_response(content)
        if point is None:
            # Algunos modelos de razonamiento dejan el contenido vacío y ponen texto en reasoning_content.
            reasoning = getattr(msg, "reasoning_content", None) or ""
            point = parse_point_response(str(reasoning))
        return point

    def _chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self._config.temperature if temperature is None else temperature,
            "max_tokens": self._config.max_tokens if max_tokens is None else max_tokens,
        }
        if tools is not None:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        if self._supports_reasoning_effort and self._config.reasoning_effort:
            try:
                return self._client.chat.completions.create(
                    **kwargs,
                    extra_body={"reasoning_effort": self._config.reasoning_effort},
                )
            except BadRequestError as exc:
                logger.warning("El servidor no aceptó reasoning_effort (%s); reintentando sin él.", exc)
                self._supports_reasoning_effort = False

        return self._client.chat.completions.create(**kwargs)


class VisionTaskSession:
    """Mantiene el historial de una tarea activa y poda imágenes antiguas."""

    def __init__(
        self,
        client: VisionAgentClient,
        goal: str,
        max_images: int = 2,
        system_prompt: str | None = None,
        extra_system_note_fn: Callable[[], str | None] | None = None,
        max_history_chars: int | None = None,
        conversation_history: list[dict[str, str]] | None = None,
    ) -> None:
        self._client = client
        self._goal = goal
        self._max_images = max(1, max_images)
        self._base_system_prompt = system_prompt or SYSTEM_PROMPT
        self._extra_system_note_fn = extra_system_note_fn
        if max_history_chars is None:
            max_history_chars = getattr(getattr(client, "_config", None), "max_history_chars", 24000)
        self._max_history_chars = max(0, int(max_history_chars))
        self._messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._base_system_prompt},
        ]
        if conversation_history:
            for item in conversation_history[-16:]:
                role = str(item.get("role") or "")
                content = str(item.get("content") or "").strip()
                if role in ("user", "assistant") and content:
                    self._messages.append({"role": role, "content": content[:2000]})
        self._step = 0

    def _refresh_system_prompt(self) -> None:
        """Reconstruye el system prompt según el modo activo antes de cada paso."""
        content = self._base_system_prompt
        if self._extra_system_note_fn is not None:
            try:
                note = self._extra_system_note_fn()
            except Exception:
                note = None
            if note and note.strip():
                content = f"{content}\n\n{note.strip()}"
        self._messages[0] = {"role": "system", "content": content}

    def inject_user_update(self, update_text: str) -> None:
        self._messages.append(
            {
                "role": "user",
                "content": f"Actualización de orden del usuario: {update_text}",
            }
        )

    def step(self, frame: ScreenFrame | None) -> AgentStepResult:
        self._step += 1
        self._refresh_system_prompt()
        if frame is not None:
            user_text = (
                f"Orden del usuario: {self._goal}\n"
                f"Paso {self._step}. Captura actual ({frame.image_width}x{frame.image_height}). "
                "Observa la pantalla y decide la siguiente acción usando herramientas."
            )
            self._messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_text},
                        {"type": "image_url", "image_url": {"url": frame.data_uri}},
                    ],
                }
            )
            self._prune_old_images()
        else:
            self._messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Paso {self._step}. Usa los resultados anteriores de las herramientas "
                        "para continuar o finalizar (sin nueva captura de pantalla)."
                    ),
                }
            )

        self._compact_history()
        model = self._client.resolve_model()
        resp = self._client._chat_completion(
            model=model,
            messages=self._messages,
            tools=AGENT_TOOLS,
        )
        msg = resp.choices[0].message

        assistant_record: dict[str, Any] = {
            "role": "assistant",
            "content": msg.content or "",
        }
        actions: list[PlannedAction] = []

        if msg.tool_calls:
            assistant_record["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in msg.tool_calls
            ]
            for tc in msg.tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                actions.append(
                    PlannedAction(
                        call_id=tc.id,
                        name=tc.function.name,
                        arguments=args if isinstance(args, dict) else {},
                    )
                )

        self._messages.append(assistant_record)
        return AgentStepResult(text=(msg.content or "").strip(), actions=actions)

    def record_tool_result(self, call_id: str, output: str) -> None:
        self._messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": output,
            }
        )

    @staticmethod
    def _message_chars(message: dict[str, Any]) -> int:
        total = 0
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    total += len(str(part.get("text", "")))
                elif part.get("type") == "image_url":
                    # No contar el base64 completo; una imagen consume un presupuesto fijo aproximado.
                    total += 4000
        for tool_call in message.get("tool_calls") or []:
            fn = tool_call.get("function", {}) if isinstance(tool_call, dict) else {}
            total += len(str(fn.get("name", ""))) + len(str(fn.get("arguments", "")))
        return total

    def _compact_history(self) -> None:
        """Compacta pasos viejos del historial para que el contexto pesado de tarea no crezca sin límite."""
        limit = self._max_history_chars
        if limit <= 0 or len(self._messages) <= 2:
            return
        total = sum(self._message_chars(m) for m in self._messages[1:])
        if total <= limit:
            return
        user_indices = [
            idx
            for idx in range(1, len(self._messages))
            if self._messages[idx].get("role") == "user"
        ]
        if len(user_indices) < 2:
            return
        keep_steps = 2 if len(user_indices) >= 3 else 1
        cut_idx = user_indices[-keep_steps]
        if cut_idx <= 1:
            return
        older = self._messages[1:cut_idx]
        lines = ["[Historial anterior compactado para ahorrar contexto]"]
        for message in older:
            role = message.get("role")
            content = message.get("content")
            if role == "user":
                if isinstance(content, str):
                    snippet = " ".join(content.split())[:220]
                    if snippet:
                        lines.append(f"- Orden/actualización: {snippet}")
                elif isinstance(content, list):
                    texts = [
                        str(part.get("text", ""))
                        for part in content
                        if isinstance(part, dict) and part.get("type") == "text"
                    ]
                    snippet = " ".join(" ".join(texts).split())[:180]
                    if snippet:
                        lines.append(f"- Paso observado: {snippet}")
            elif role == "assistant":
                text = str(content or "").strip()
                if text:
                    lines.append(f"- IA: {' '.join(text.split())[:160]}")
                for tool_call in message.get("tool_calls") or []:
                    fn = tool_call.get("function", {}) if isinstance(tool_call, dict) else {}
                    name = str(fn.get("name", ""))
                    args = str(fn.get("arguments", ""))[:120]
                    lines.append(f"- Acción: {name}({args})")
            elif role == "tool":
                snippet = " ".join(str(content or "").split())[:180]
                if snippet:
                    lines.append(f"  Resultado: {snippet}")
        summary_budget = max(500, min(2500, limit // 4))
        summary = "\n".join(lines)
        if len(summary) > summary_budget:
            summary = summary[: summary_budget - 30].rstrip() + "\n... (pasos anteriores omitidos)"
        self._messages = [
            self._messages[0],
            {"role": "user", "content": summary},
            *self._messages[cut_idx:],
        ]

    def _prune_old_images(self) -> None:
        """Mantiene solo las últimas `_max_images` imágenes en el historial para reducir tokens."""
        image_msg_indices: list[int] = []
        for idx, msg in enumerate(self._messages):
            content = msg.get("content")
            if isinstance(content, list) and any(
                isinstance(part, dict) and part.get("type") == "image_url" for part in content
            ):
                image_msg_indices.append(idx)

        to_prune = image_msg_indices[:-self._max_images]
        for idx in to_prune:
            content = self._messages[idx]["content"]
            new_content = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    new_content.append({"type": "text", "text": "[captura anterior omitida]"})
                else:
                    new_content.append(part)
            self._messages[idx]["content"] = new_content
