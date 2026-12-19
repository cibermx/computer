**English** | [Español](README.es.md)

# COMPUTER (macOS)

Local macOS daemon that combines locally filtered microphone wake-word listening, Star Trek-style LCARS tones, vision-AI screen monitoring, mouse and keyboard control, remote hands, skills, an encrypted credentials vault, contextual memory, and a written chat window.

> **Resumen en español:** COMPUTER es un agente de escritorio local para macOS con activación por voz filtrada localmente, visión de pantalla con IA, control de mouse y teclado, manos remotas mediante capturadora HDMI/UVC y puente HID, skills creadas por la propia IA, vault cifrado de credenciales, memoria contextual con frescura y chat escrito. La app es autocontenida e incluye Python, dependencias y ffmpeg. Ver el [README en español](README.es.md).

## Architecture

- **Idle mode (`IDLE`)**: only runs local voice activity detection (VAD) and local Whisper transcription. No screenshots or audio are sent to the AI.
- **Voice activation**: when the configurable wake word (default `computer`) is detected, it plays an LCARS-style tone, extracts the command, and switches to active mode.
- **Active mode (`ACTIVE`)**: periodically captures the screen at native resolution (`screen.max_width: 0`, automatically matching the display/capture card; set a pixel cap if you want smaller images), sends the image to the vision AI (default `Qwen4` at `http://127.0.0.1:8080/v1`), and executes mouse, keyboard, app-opening, or speech (`say`) actions until the command is completed or a stop order is received.
- **Safety**: includes a global emergency-stop hotkey (`Cmd+Shift+Esc`), a top-left mouse-corner failsafe, and a dry-run mode (`--dry-run`).
- **Remote hands (optional)**: controls another computer through a UVC/HDMI screen capture card (ffmpeg) and an HID Bridge (`http://hidbridge.local`). Toggle by voice with `COMPUTER, MANOS REMOTAS` (toggles) or `COMPUTER, MANOS LOCALES` (back to local control). The AI, memory, overlay, and voice still run locally; only the observed screen and the mouse/keyboard target change.

## Remote hands

- Requires `ffmpeg` (`brew install ffmpeg`) and an HDMI/UVC capture card connected to the Mac.
- Configure the capture device and HID URL in the `remote:` section of `config.yaml` (defaults: device `0` at `1920x1080` and `http://hidbridge.local`).
- Voice toggle: `COMPUTER, MANOS REMOTAS` switches between local and remote control; `COMPUTER, MANOS LOCALES` forces local control.
- Also available from the menu bar (`Manos remotas` → checked when active) and the CLI:
  ```bash
  uv run computer doctor                      # checks capture card and remote HID
  uv run computer once "Open the browser" --remote
  uv run computer run --remote                # starts directly in remote hands mode
  ```
- A live preview of the capture card is shown in an overlay window; its size is adjustable from the `Vista previa: N px` menu.
- If the HID bridge does not expose `drag`, that action returns a notice to the AI to use clicks/keyboard instead; `open_app` and `open_url` are sent to the remote computer using Windows shortcuts (`Win+S` / `Win+R`).

## Voice language and model

- In **Configuración → Idioma de voz** you can choose `Automático` (Whisper language detection), `Español (es)`, or `Inglés (en)`.
- In **Configuración → Modelo de voz** you can switch between MLX Whisper models: `small` (fast), `medium` (balanced), and `large-v3-turbo` (most accurate for Spanish). Selecting a model preloads it in the background.
- For mostly Spanish speech, fixed `es` plus `large-v3-turbo` usually transcribes much better than `small` while keeping the same wake-word tolerance.

## Written chat

- The menu bar includes **Mostrar chat** (Show chat).
- Opens a native chat window: type commands or questions and COMPUTER replies in writing; while it is open, it does not use voice (`say`).
- The chat keeps its own conversation history across commands and can still control the computer with the same tools (mouse, keyboard, web, skills, vault, context).
- The AI has `chat_write` to post messages in the chat window without ending the task; `speak` and the `done` summary are also shown as text in chat mode.
- Closing the chat window automatically restores normal voice output.

## Zoom for precise clicks

- `zoom_locate` crops an approximate region, upscales it, asks the vision AI for the center of a described target inside the crop, and maps coordinates back to full-screen `[0,1000]`.
- If the target is not in the initial crop, `auto_pan` (default on) scans the screen in a 3×3 overlapping tile grid (virtual camera) until it finds it.
- `zoom_click` does the same and clicks the located point (with optional `enter` and visual change verification).
- Recommended for small cells/buttons/icons; measured on a real 4K Sudoku screenshot: full-screen error was hundreds of pixels, crop+2× zoom reduced it to ~1 px.

## Coordinate auto-calibration

- The menu bar includes **Calibrar coordenadas (juego)**.
- It shows a fullscreen calibration window with one large target button in each corner (top-left, top-right, bottom-right, bottom-left).
- For each target, COMPUTER captures the screen, asks the vision AI for the normalized coordinates `[0,1000]` of the button, tries to click it, and records the error.
- It fits a per-axis affine correction (`x_scale`, `x_offset`, `y_scale`, `y_offset`) and stores it in the `calibration:` section of `config.yaml` only if the fit is reasonable and improves the error.
- All future `click`, `move_mouse`, `drag`, and `scroll` coordinates from the AI are corrected automatically. Vanilla calibration (no correction) is the default (`calibration.enabled: false`); the menu option **Volver a calibración vainilla (sin calibración)** resets to it.
- Calibration must be run in local mode (turn off remote hands first) and with no active task.

## Skills

- After a successful task you can say `COMPUTER, convierte esto en skill` (or just `convierte esto en skill`).
- COMPUTER analyzes the recent trace, discards failed steps, and stores only successful steps.
- If you do not give a name in the phrase (`... llamada revisar correos`), it asks `¿Cómo se llama la skill?` and keeps the microphone open for the answer.
- Skills are stored in `~/.config/computer/skills/*.md` (configurable via `skills.dir`) and automatically loaded as context when relevant.
- In **Configuración → Skills** you can open the folder, edit any skill in the text editor, or use `Editar skill...`.
- The AI has `skill_list` and `skill_read` tools to consult them during a task.

## Credentials vault

- Local encrypted vault (AES-256-CBC + HMAC-SHA256 + PBKDF2) at `~/.config/computer/vault.enc` with `600` permissions.
- The master key is stored in the macOS Keychain (`computer-vault`) or in `COMPUTER_VAULT_KEY`.
- When a window asks for a username/password, the AI can use `vault_list`, `vault_type`, or `request_credentials`:
  - If the credential exists, `vault_type` types it without showing it in chat or logs.
  - If it does not exist, `request_credentials` asks the human user for username and password by voice (password audio is hidden from logs). If the user does not answer, the task ends; if they do, the credential is stored encrypted for future tasks/skills.
- In **Configuración → Vault** you can add/update/delete credentials manually with a secure password field, or edit them from the list.

## Contextual memory (sources, freshness, and episodes)

- Keeps one record per logical source (`correos/outlook`, `dynatrace/servicios`, `web/<domain>`, `app/<name>`) in `~/.config/computer/context/sources/*.json`.
- Each record includes a summary, recent items, watermark, last actions, open items, `last_checked_at`, and `fresh_until` (TTL by source kind).
- The prompt receives a bounded **light global context** (`global_max_chars`) with source index/freshness/rules; heavy detail is fetched via `context_list`, `context_read`, `context_search`, `context_write`, and `context_forget`, or injected in a bounded card (`task_max_chars`) only for sources relevant to the command.
- At the end of each task a compact episode is logged to `context/episodes/YYYY-MM-DD.jsonl`.
- Expected AI behavior:
  - Fresh source → reuse cached memory without reopening the app/site.
  - Stale source → check only what is new since the watermark.
  - Very old source (>24 h) or explicit refresh request → full read.
  - State-changing actions → invalidate/update the source with `context_write`.
- Heavy per-task history is automatically compacted (`ai.max_history_chars`) by summarizing older steps and keeping recent ones.
- In **Configuración → Contexto** you can open the folder, forget a source, or edit its JSON directly.

## macOS prerequisites

Grant these permissions to your terminal or `COMPUTER.app` in **System Settings > Privacy & Security**:

1. **Screen & System Audio Recording**: allows capturing real windows.
2. **Accessibility**: allows moving the mouse, typing with the keyboard, and listening for global hotkeys.
3. **Microphone**: allows listening for voice commands.
4. **Camera**: required for the remote-hands video capture card.

## Installation

The installer is designed for a new macOS user: it detects missing prerequisites (Homebrew, `uv`, `ffmpeg`, and Command Line Tools) and **asks permission before installing each one**.

```bash
# Install COMPUTER.app (/Applications, or ~/Applications if not writable)
./scripts/install_macos_app.sh

# Optional: install and enable launch at login
./scripts/install_macos_app.sh --autostart
```

The installer:

- Installs Homebrew, `uv`, and `ffmpeg` with interactive confirmation when missing.
- Installs Xcode Command Line Tools when unavailable.
- Syncs Python dependencies with `uv sync --extra mlx --extra dev`.
- Copies `config.yaml` to `~/.config/computer/config.yaml` if it does not exist yet.
- Builds the native `COMPUTER.app` bundle with its icon and launcher, and writes logs to `~/Library/Logs/COMPUTER.log`.

For development you can also use the environment directly:

```bash
uv sync --extra mlx --extra dev
uv run computer run
```

## macOS packaging (DMG / PKG)

To build a self-contained installable package (Python 3.13, Python dependencies, and `ffmpeg` bundled inside the app):

```bash
./scripts/build_macos_pkg.sh
```

Outputs in `dist/`:

- `COMPUTER-0.2.1-macOS-arm64.dmg`: open and drag `COMPUTER.app` to Applications.
- `COMPUTER-0.2.1-macOS-arm64.pkg`: wizard installer that installs to `/Applications`.
- `COMPUTER-0.2.1-macOS-arm64.sha256`: checksums for both packages.

The package architecture matches the Mac that builds it (default `arm64`). The bundle is ad-hoc signed; for public internet distribution it should be signed with an Apple Developer ID and notarized.

## Quick start

1. Check permissions, microphone, and AI connection:
   ```bash
   uv run computer doctor
   ```

2. Save a recent screenshot (exactly what the AI would see) and optionally open it:
   ```bash
   uv run computer screenshot
   # -> ~/.config/computer/last_capture.jpg (use -o PATH or --remote for the capture card)
   ```

3. Test AI vision with a real screenshot:
   ```bash
   uv run computer test-vision "Briefly describe what appears on the screen"
   ```

4. Run a single command from the CLI:
   ```bash
   uv run computer once "Open Safari"
   ```

5. Start the daemon in the terminal:
   ```bash
   uv run computer run
   ```

6. Start the daemon with a menu bar icon:
   ```bash
   uv run computer menubar
   ```

## License

This project is distributed under the **Apache License 2.0**. See the [`LICENSE`](LICENSE) file.
