[English](README.md) | **Español**

# COMPUTER (macOS)

Demonio local para macOS que combina escucha por micrófono filtrada localmente, tonos estilo Star Trek (LCARS), monitoreo de pantalla con IA de visión, control de mouse y teclado, manos remotas, skills, vault cifrado, memoria contextual y chat escrito.

> **English abstract:** COMPUTER is a local macOS desktop agent with locally filtered voice wake-word detection, vision-AI screen monitoring, mouse/keyboard control, remote hands (HDMI/UVC capture card + HID bridge), self-created skills, an encrypted credentials vault, freshness-aware contextual memory, and a written chat window. The app is self-contained and includes Python, dependencies, and ffmpeg. See the [English README](README.md).

## Arquitectura

- **Modo en espera (`IDLE`)**: solo ejecuta detección local de voz (VAD) y transcripción local (Whisper). No envía capturas de pantalla ni audio a la IA.
- **Activación por voz**: al detectar la palabra clave configurable (por defecto `computer`), reproduce el tono estilo LCARS, extrae la orden y pasa a modo activo.
- **Modo activo (`ACTIVE`)**: captura la pantalla a resolución nativa (`screen.max_width: 0`, se ajusta automáticamente al tamaño de la pantalla o de la capturadora; puedes poner un límite en píxeles si quieres imágenes más livianas), envía la imagen a la IA de visión (por defecto `Qwen4` en `http://127.0.0.1:8080/v1`) y ejecuta acciones de mouse, teclado, apertura de apps o voz (`say`) hasta completar la orden o recibir una orden de parada.
- **Seguridad**: incluye atajo global de parada de emergencia (`Cmd+Shift+Esc`), parada por esquina superior izquierda del mouse y modo simulación (`--dry-run`).
- **Manos remotas (opcional)**: controla otro computador usando una capturadora de pantalla UVC/HDMI (ffmpeg) y el puente HID Bridge (`http://hidbridge.local`). Se activa o desactiva por voz diciendo `COMPUTER, MANOS REMOTAS` (alterna) o `COMPUTER, MANOS LOCALES` (vuelve al control local). La IA, la memoria, el overlay y la voz siguen ejecutándose localmente; solo cambian la pantalla que se observa y el mouse/teclado que se mueven.

## Manos remotas

- Requiere `ffmpeg` (`brew install ffmpeg`) y una capturadora HDMI/UVC conectada al Mac.
- Configura el dispositivo de captura y la URL del HID en la sección `remote:` de `config.yaml` (por defecto dispositivo `0` a `1920x1080` y `http://hidbridge.local`).
- Cambio por voz: `COMPUTER, MANOS REMOTAS` alterna entre control local y remoto; `COMPUTER, MANOS LOCALES` fuerza el control local.
- También está disponible en la barra de menú (`Manos remotas`) y por consola:
  ```bash
  uv run computer doctor                      # verifica capturadora y HID remoto
  uv run computer once "Abre el navegador" --remote
  uv run computer run --remote                # inicia directamente en manos remotas
  ```
- La vista previa en vivo de la capturadora se muestra en una ventana acoplada al overlay y su tamaño se ajusta desde el menú `Vista previa: N px`.
- Si el HID no expone `drag`, esa acción devuelve un aviso a la IA para que use clics/teclado; `open_app` y `open_url` se envían al equipo remoto con atajos de Windows (`Win+S` / `Win+R`).

## Idioma y modelo de voz

- En **Configuración → Idioma de voz** puedes elegir `Automático` (detección de idioma de Whisper), `Español (es)` o `Inglés (en)`.
- En **Configuración → Modelo de voz** puedes cambiar entre modelos MLX Whisper: `small` (rápido), `medium` (equilibrado) y `large-v3-turbo` (más preciso para español). Al elegir un modelo se precarga en segundo plano.
- Si hablas principalmente español, `es` fijo + `large-v3-turbo` suele transcribir mucho mejor que `small`, manteniendo la misma tolerancia de palabra clave.

## Chat escrito

- En el menú de la barra hay **Mostrar chat**.
- Abre una ventana de chat nativa: escribes órdenes o preguntas y COMPUTER responde por escrito; mientras está abierta no usa voz (`say`).
- El chat mantiene su propio historial de conversación entre órdenes, además de poder manejar el computador con las mismas herramientas (mouse, teclado, web, skills, vault, contexto).
- La IA dispone de `chat_write` para escribir mensajes en la ventana de chat sin terminar la tarea; `speak` y el resumen de `done` también se muestran por escrito en modo chat.
- Las respuestas de voz normales vuelven automáticamente al cerrar la ventana de chat.

## Zoom para clics precisos

- `zoom_locate` recorta una región aproximada, la amplía, le pide a la IA de visión el centro de un objetivo descrito dentro del recorte y transforma la coordenada de vuelta a pantalla completa `[0,1000]`.
- Si el objetivo no está en el recorte inicial, `auto_pan` (activo por defecto) recorre la pantalla en una cuadrícula de mosaicos solapados 3×3 (cámara virtual) hasta encontrarlo.
- `zoom_click` hace lo mismo y hace clic en el punto localizado (con opción `enter` y verificación de cambio visual).
- Recomendado para celdas/botones/iconos pequeños; medido con una captura real de Sudoku 4K: el error a pantalla completa era de cientos de píxeles y con recorte + zoom 2× bajó a ~1 px.

## Auto-calibración de coordenadas

- En la barra de menú está **Calibrar coordenadas (juego)**.
- Muestra una ventana fullscreen con un botón objetivo grande en cada esquina (superior izquierda, superior derecha, inferior derecha, inferior izquierda).
- Para cada objetivo, COMPUTER captura la pantalla, le pide a la IA de visión las coordenadas normalizadas `[0,1000]` del botón, intenta hacer clic y registra el error.
- Ajusta una corrección afín por eje (`x_scale`, `x_offset`, `y_scale`, `y_offset`) y la guarda en la sección `calibration:` de `config.yaml` solo si el ajuste es razonable y reduce el error.
- Todas las coordenadas futuras de `click`, `move_mouse`, `drag` y `scroll` se corrigen automáticamente. La calibración vainilla (sin corrección) es la de por defecto (`calibration.enabled: false`); la opción del menú **Volver a calibración vainilla (sin calibración)** restablece ese estado.
- La calibración se ejecuta en modo local (desactiva antes manos remotas) y sin una tarea activa.

## Skills

- Después de una tarea exitosa puedes decir `COMPUTER, convierte esto en skill` (o simplemente `convierte esto en skill`).
- COMPUTER analiza la traza reciente, descarta pasos fallidos y guarda solo los pasos exitosos.
- Si no indicas el nombre en la frase (`... llamada revisar correos`), pregunta `¿Cómo se llama la skill?` y deja el micrófono abierto para responder.
- Las skills se guardan en `~/.config/computer/skills/*.md` (configurable en `skills.dir`) y se cargan automáticamente como contexto cuando son relevantes.
- En **Configuración → Skills** puedes abrir la carpeta, editar cualquier skill en el editor de texto o usar `Editar skill...`.
- La IA dispone de las herramientas `skill_list` y `skill_read` para consultarlas durante una tarea.

## Vault de credenciales

- Vault local cifrado (AES-256-CBC + HMAC-SHA256 + PBKDF2) en `~/.config/computer/vault.enc` con permisos `600`.
- La clave maestra se guarda en el Llavero de macOS (`computer-vault`) o en `COMPUTER_VAULT_KEY`.
- Si una ventana pide usuario/contraseña, la IA puede usar `vault_list`, `vault_type` o `request_credentials`:
  - Si la credencial ya existe, `vault_type` la escribe sin mostrarla en el chat ni en los logs.
  - Si no existe, `request_credentials` le pregunta por voz al usuario el usuario y la contraseña (el audio de la contraseña se oculta en logs). Si el usuario no responde, la tarea termina; si responde, se guarda cifrada para futuras tareas/skills.
- En **Configuración → Vault** puedes añadir/actualizar/eliminar credenciales manualmente con campo de contraseña seguro, además de editarlas desde la lista.

## Memoria contextual (fuentes, frescura y episodios)

- Guarda un registro por fuente lógica (`correos/outlook`, `dynatrace/servicios`, `web/<dominio>`, `app/<nombre>`) en `~/.config/computer/context/sources/*.json`.
- Cada registro incluye resumen, elementos recientes, watermark, últimas acciones, pendientes, `last_checked_at` y `fresh_until` (TTL por tipo de fuente).
- El prompt recibe un **contexto liviano global** acotado (`global_max_chars`) con índice/frescura/reglas; el detalle pesado se consulta con las herramientas `context_list`, `context_read`, `context_search`, `context_write` y `context_forget`, o se inyecta acotado (`task_max_chars`) solo para las fuentes relevantes a la orden.
- Al terminar cada tarea se registra un episodio compacto en `context/episodes/YYYY-MM-DD.jsonl`.
- Comportamiento esperado de la IA:
  - Fuente fresca → reutiliza la memoria sin volver a abrir la app/sitio.
  - Fuente vencida → revisa solo lo nuevo desde el watermark.
  - Fuente muy vencida (>24 h) o pedido explícito de refresco → lectura completa.
  - Acciones que cambian estado → invalida/actualiza la fuente con `context_write`.
- El historial pesado de cada tarea se compacta automáticamente (`ai.max_history_chars`) resumiendo pasos viejos y conservando los recientes.
- En **Configuración → Contexto** puedes abrir la carpeta, olvidar una fuente o editar su JSON directamente.

## Requisitos previos en macOS

Otorga estos permisos a tu terminal o a `COMPUTER.app` en **Ajustes del Sistema > Privacidad y seguridad**:

1. **Grabación de pantalla y audio del sistema**: permite capturar ventanas reales.
2. **Accesibilidad**: permite mover el mouse, escribir con el teclado y escuchar atajos globales.
3. **Micrófono**: permite escuchar órdenes de voz.
4. **Cámara**: necesaria para la capturadora de video de manos remotas.

## Instalación

El instalador está pensado para un usuario nuevo en macOS: detecta lo que falta (Homebrew, `uv`, `ffmpeg` y Command Line Tools) y **pide permiso antes de instalar cada cosa**.

```bash
# Instalar la app COMPUTER.app (en /Applications o ~/Applications si no hay permisos)
./scripts/install_macos_app.sh

# Opcional: instalar y activar inicio automático al iniciar sesión
./scripts/install_macos_app.sh --autostart
```

El instalador:

- Instala Homebrew, `uv` y `ffmpeg` con confirmación interactiva si faltan.
- Instala las Command Line Tools de Xcode si no están disponibles.
- Sincroniza las dependencias Python con `uv sync --extra mlx --extra dev`.
- Copia `config.yaml` a `~/.config/computer/config.yaml` si aún no existe.
- Crea el bundle nativo `COMPUTER.app` con su ícono y launcher, y deja los logs en `~/Library/Logs/COMPUTER.log`.

Para desarrollo también puedes usar directamente el entorno:

```bash
uv sync --extra mlx --extra dev
uv run computer run
```

## Empaquetado macOS (DMG / PKG)

Para generar un paquete instalable y autocontenido (Python 3.13, dependencias Python y `ffmpeg` incluidos dentro de la app):

```bash
./scripts/build_macos_pkg.sh
```

Genera en `dist/`:

- `COMPUTER-0.2.1-macOS-arm64.dmg`: se abre y se arrastra `COMPUTER.app` a Aplicaciones.
- `COMPUTER-0.2.1-macOS-arm64.pkg`: instalador con asistente que instala en `/Applications`.
- `COMPUTER-0.2.1-macOS-arm64.sha256`: checksums de ambos paquetes.

La arquitectura del paquete corresponde al Mac que lo construye (por defecto `arm64`). El paquete va firmado ad-hoc; para distribuirlo fuera de tu equipo a través de internet conviene firmarlo con Developer ID y notarizarlo con Apple.

## Uso rápido

1. Verifica permisos, micrófono y conexión con la IA:
   ```bash
   uv run computer doctor
   ```

2. Guarda una captura reciente (exactamente lo que vería la IA) y opcionalmente ábrela:
   ```bash
   uv run computer screenshot
   # -> ~/.config/computer/last_capture.jpg (usa -o RUTA o --remote para la capturadora)
   ```

3. Prueba la visión de la IA con una captura real:
   ```bash
   uv run computer test-vision "Describe brevemente qué aparece en la pantalla"
   ```

4. Ejecuta una orden directa desde consola:
   ```bash
   uv run computer once "Abre Safari"
   ```

5. Inicia el demonio en terminal:
   ```bash
   uv run computer run
   ```

6. Inicia el demonio con ícono en la barra de menú de macOS:
   ```bash
   uv run computer menubar
   ```

## Licencia

Este proyecto se distribuye bajo la **Apache License 2.0**. Consulta el archivo [`LICENSE`](LICENSE).
