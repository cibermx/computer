"""Manos remotas: captura por capturadora HDMI/UVC y control mediante HID Bridge HTTP."""

from __future__ import annotations

import io
import logging
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from PIL import Image

from computer.audio import normalize_text
from computer.config import InputControlConfig, RemoteConfig, ScreenConfig
from computer.screen import MonitorGeometry, ScreenFrame, build_screen_frame

logger = logging.getLogger(__name__)

RemoteCommandKind = Literal["toggle", "remote", "local"]

_KEY_ALIASES: dict[str, str] = {
    "win": "gui",
    "windows": "gui",
    "meta": "gui",
    "super": "gui",
    "cmd": "gui",
    "command": "gui",
    "gui": "gui",
    "control": "ctrl",
    "option": "alt",
    "return": "enter",
    "escape": "esc",
    "del": "delete",
    "pgup": "page_up",
    "pgdn": "page_down",
    "spacebar": "space",
}

# El HID envía scancodes US; en Windows con distribución española algunos símbolos cambian.
_ES_HID_TRANSLATION: dict[str, str] = {
    "ñ": ";",
    "Ñ": ":",
    "-": "/",
    "_": "?",
    "/": "&",
    ":": ">",
    ";": "<",
    "(": "*",
    ")": "(",
    "=": ")",
    "?": "_",
}

_REMOTE_TOGGLE_PHRASES = {
    "manos remotas",
    "modo remoto",
    "control remoto",
    "remoto",
    "remotas",
}
_REMOTE_LOCAL_PHRASES = {
    "manos locales",
    "modo local",
    "control local",
    "local",
    "locales",
}
_REMOTE_ON_VERBS = (
    "activa ",
    "activar ",
    "pon ",
    "poner ",
    "cambia a ",
    "cambiar a ",
    "entra en ",
    "entrar en ",
    "pasar a ",
    "usa ",
    "usar ",
)
_REMOTE_OFF_VERBS = (
    "desactiva ",
    "desactivar ",
    "quita ",
    "quitar ",
    "sale de ",
    "salir de ",
    "vuelve a ",
    "volver a ",
)


def normalize_hid_key(key: str) -> str:
    """Traduce modificadores/alias (cmd, return, escape...) al nombre esperado por HID Bridge."""
    cleaned = key.strip().lower()
    if not cleaned:
        return cleaned
    return _KEY_ALIASES.get(cleaned, cleaned)


def sanitize_hid_text(text: str) -> str:
    """Adapta texto con ñ/tildes/símbolos españoles a scancodes US del HID."""
    out: list[str] = []
    for ch in text:
        if ch in _ES_HID_TRANSLATION:
            out.append(_ES_HID_TRANSLATION[ch])
            continue
        if ord(ch) < 128:
            out.append(ch)
            continue
        normalized = unicodedata.normalize("NFKD", ch)
        for c in normalized:
            if ord(c) < 128:
                out.append(_ES_HID_TRANSLATION.get(c, c))
    return "".join(out)


def parse_avfoundation_devices(output: str) -> list[tuple[str, str]]:
    """Extrae pares (índice, nombre) de la salida de `ffmpeg -list_devices`."""
    devices: list[tuple[str, str]] = []
    in_video = False
    for line in output.splitlines():
        if "AVFoundation video devices:" in line:
            in_video = True
            continue
        if "AVFoundation audio devices:" in line:
            break
        if not in_video:
            continue
        match = re.search(r"\[(\d+)\]\s+(.+)$", line)
        if not match:
            continue
        idx = match.group(1)
        raw_name = match.group(2)
        name = re.split(r"\s+\[(?:uid|serial):", raw_name)[0].strip()
        devices.append((idx, name))
    return devices


def list_avfoundation_video_devices(
    ffmpeg: str | None = None, timeout: float = 8.0
) -> list[tuple[str, str]]:
    """Lista las cámaras/capturadoras de video visibles para ffmpeg en macOS."""
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("No se encontró 'ffmpeg' en PATH. Instálalo con: brew install ffmpeg")
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg tardó demasiado listando dispositivos de video.") from exc
    output = (proc.stderr or "") + (proc.stdout or "")
    return parse_avfoundation_devices(output)


def parse_remote_control_command(text: str) -> RemoteCommandKind | None:
    """Detecta órdenes de voz tipo 'manos remotas' / 'manos locales'."""
    norm = normalize_text(text)
    if not norm:
        return None
    for wake_prefix in ("oye computer ", "computer "):
        if norm.startswith(wake_prefix):
            norm = norm[len(wake_prefix) :].strip()
            break
    if not norm:
        return None

    # Frases explícitas de desactivación
    stripped_off = norm
    off_verb_matched = False
    for verb in _REMOTE_OFF_VERBS:
        if norm.startswith(verb):
            stripped_off = norm[len(verb) :].strip()
            off_verb_matched = True
            break
    if norm in _REMOTE_LOCAL_PHRASES or stripped_off in _REMOTE_LOCAL_PHRASES:
        return "local"
    if off_verb_matched and stripped_off in _REMOTE_TOGGLE_PHRASES:
        return "local"

    # Frases explícitas de activación con verbo ("activa manos remotas")
    for verb in _REMOTE_ON_VERBS:
        if norm.startswith(verb):
            rest = norm[len(verb) :].strip()
            if rest in _REMOTE_TOGGLE_PHRASES:
                return "remote"
            if rest in _REMOTE_LOCAL_PHRASES:
                return "local"

    # La frase canónica "manos remotas" alterna entre local y remoto.
    if norm in _REMOTE_TOGGLE_PHRASES:
        return "toggle"
    return None


class RemoteScreenCapturer:
    """Captura la pantalla remota desde una capturadora UVC/HDMI usando ffmpeg."""

    def __init__(self, screen_config: ScreenConfig, remote_config: RemoteConfig) -> None:
        self._screen_config = screen_config
        self._remote = remote_config
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._frame_ready = threading.Event()
        self._latest_jpeg: bytes = b""
        self._frame_ts: float = 0.0
        self._frame_count: int = 0
        self._stderr_tail: str = ""

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, wait_first_frame: float | None = None) -> None:
        if self.is_running:
            return

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError(
                "No se encontró 'ffmpeg' en PATH. Instálalo con: brew install ffmpeg"
            )

        self._stop_event.clear()
        self._frame_ready.clear()
        with self._lock:
            self._latest_jpeg = b""
            self._frame_ts = 0.0
            self._frame_count = 0
            self._stderr_tail = ""

        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "avfoundation",
            "-framerate",
            str(self._remote.capture_input_fps),
            "-video_size",
            self._remote.capture_resolution,
            "-pixel_format",
            self._remote.capture_pixel_format,
            "-i",
            f"{self._remote.capture_device}:none",
            "-vf",
            f"fps={self._remote.capture_stream_fps}",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            str(self._remote.ffmpeg_quality),
            "-",
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            self._proc = None
            raise RuntimeError(f"No se pudo iniciar ffmpeg para la capturadora: {exc}") from exc

        self._reader_thread = threading.Thread(
            target=self._reader_loop, name="computer-remote-capture", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop, name="computer-remote-ffmpeg-err", daemon=True
        )
        self._reader_thread.start()
        self._stderr_thread.start()

        timeout = (
            self._remote.first_frame_timeout_seconds
            if wait_first_frame is None
            else wait_first_frame
        )
        if timeout > 0 and not self._frame_ready.wait(timeout=timeout):
            err = self._last_error()
            self.stop()
            raise RuntimeError(
                "La capturadora remota no entregó el primer frame en "
                f"{timeout:.1f}s. {err} "
                "Verifica el dispositivo en config.remote.capture_device y el permiso de Cámara."
            )

    def _last_error(self) -> str:
        with self._lock:
            return self._stderr_tail.strip()

    def _stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw_line in proc.stderr:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                with self._lock:
                    self._stderr_tail = (self._stderr_tail + "\n" + line)[-2000:]
        except Exception:
            pass

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        stdout = proc.stdout
        buf = bytearray()
        soi = b"\xff\xd8"
        eoi = b"\xff\xd9"
        try:
            while not self._stop_event.is_set():
                chunk = stdout.read(32768)
                if not chunk:
                    if not self._stop_event.is_set():
                        with self._lock:
                            self._stderr_tail = (
                                self._stderr_tail + "\nffmpeg terminó inesperadamente."
                            )[-2000:]
                    break
                buf.extend(chunk)
                while True:
                    start = buf.find(soi)
                    if start == -1:
                        buf.clear()
                        break
                    if start > 0:
                        del buf[:start]
                    end = buf.find(eoi, 2)
                    if end == -1:
                        break
                    frame = bytes(buf[: end + 2])
                    del buf[: end + 2]
                    if not frame:
                        continue
                    with self._lock:
                        self._latest_jpeg = frame
                        self._frame_ts = time.time()
                        self._frame_count += 1
                    self._frame_ready.set()
        except Exception as exc:
            logger.debug("Lector de capturadora remota terminó: %s", exc)

    def capture(self) -> ScreenFrame:
        if not self.is_running:
            self.start()

        if not self._frame_ready.is_set():
            if not self._frame_ready.wait(timeout=self._remote.first_frame_timeout_seconds):
                err = self._last_error()
                raise RuntimeError(f"La capturadora remota aún no entrega imagen. {err}")

        with self._lock:
            jpeg = self._latest_jpeg
            ts = self._frame_ts
        if not jpeg:
            raise RuntimeError(f"La capturadora remota no tiene frames. {self._last_error()}")

        age = time.time() - ts
        if age > self._remote.stale_frame_seconds:
            raise RuntimeError(
                f"La capturadora remota no entrega frames recientes (último hace {age:.1f}s). "
                f"{self._last_error()}"
            )

        try:
            img = Image.open(io.BytesIO(jpeg))
            img.load()
            rgb = img.convert("RGB")
        except Exception as exc:
            raise RuntimeError(f"No se pudo decodificar el frame de la capturadora: {exc}") from exc

        geometry = MonitorGeometry(left=0, top=0, width=rgb.width, height=rgb.height)
        return build_screen_frame(rgb, self._screen_config, geometry)

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._proc
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            self._proc = None
        for thread in (self._reader_thread, self._stderr_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=1.5)
        self._reader_thread = None
        self._stderr_thread = None
        self._frame_ready.clear()


class HidInputController:
    """Control remoto de mouse y teclado mediante la API HTTP de HID Bridge."""

    def __init__(
        self,
        input_config: InputControlConfig,
        remote_config: RemoteConfig,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self._config = input_config
        self._remote = remote_config
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=remote_config.hid_base_url.rstrip("/"),
            timeout=remote_config.hid_timeout_seconds,
        )

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            resp = self._client.request(method, path, json=payload)
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Error de conexión con HID remoto ({self._remote.hid_base_url}): {exc}"
            ) from exc
        if resp.status_code >= 400:
            raise RuntimeError(
                f"HID remoto respondió HTTP {resp.status_code}: {resp.text[:200]}"
            )
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {"raw": resp.text}
        if isinstance(data, dict) and data.get("ok") is False:
            raise RuntimeError(f"HID remoto rechazó la orden: {data}")
        return data if isinstance(data, dict) else {"data": data}

    def check_connection(self) -> dict[str, Any]:
        status = self._request("GET", "/api/status")
        if status.get("ok") is False:
            raise RuntimeError(f"HID Bridge no está disponible: {status}")
        if status.get("hid_connected") is False:
            raise RuntimeError(
                "HID Bridge responde, pero el computador remoto no reconoce el dispositivo USB HID "
                "(hid_connected=false)."
            )
        return status

    def status(self) -> dict[str, Any]:
        return self._request("GET", "/api/status")

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _simulated(self) -> bool:
        return not self._config.enabled or self._config.dry_run

    def _pause(self) -> None:
        if self._config.action_delay_seconds > 0:
            time.sleep(self._config.action_delay_seconds)

    @staticmethod
    def _norm(value: float) -> float:
        return round(max(0.0, min(1.0, float(value) / 1000.0)), 4)

    def _coords(self, x: float, y: float) -> tuple[float, float]:
        return self._norm(x), self._norm(y)

    def move_mouse(self, geometry: MonitorGeometry, x: float, y: float) -> str:
        hx, hy = self._coords(x, y)
        if self._simulated():
            return f"[simulación] move_mouse remoto({hx}, {hy})"
        try:
            self._request("POST", "/api/mouse/move", {"x": hx, "y": hy})
        except Exception as exc:
            return f"ERROR en mouse remoto: {exc}"
        self._pause()
        return f"Mouse remoto movido a ({hx}, {hy})"

    def click(
        self,
        geometry: MonitorGeometry,
        x: float,
        y: float,
        button: str = "left",
        clicks: int = 1,
    ) -> str:
        hx, hy = self._coords(x, y)
        btn = button.lower()
        count = max(1, min(3, int(clicks)))
        if self._simulated():
            return f"[simulación] click remoto({hx}, {hy}, button={button}, clicks={count})"
        if btn not in ("left", "right"):
            return "ERROR: el HID remoto solo soporta clic izquierdo o derecho."
        try:
            for idx in range(count):
                self._request(
                    "POST",
                    "/api/mouse/click",
                    {"x": hx, "y": hy, "button": btn},
                )
                if idx < count - 1:
                    time.sleep(0.08)
        except Exception as exc:
            return f"ERROR en clic remoto: {exc}"
        self._pause()
        return f"Clic remoto ({btn} x{count}) en ({hx}, {hy})"

    def drag(
        self,
        geometry: MonitorGeometry,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        button: str = "left",
    ) -> str:
        sx, sy = self._coords(from_x, from_y)
        ex, ey = self._coords(to_x, to_y)
        if self._simulated():
            return f"[simulación] drag remoto(({sx}, {sy}) -> ({ex}, {ey}))"
        return (
            "ERROR: el servicio HID remoto no expone endpoint para arrastrar (drag). "
            "Usa clics, scroll y teclado como alternativa."
        )

    def scroll(
        self,
        geometry: MonitorGeometry,
        x: float,
        y: float,
        dx: int = 0,
        dy: int = -3,
    ) -> str:
        hx, hy = self._coords(x, y)
        if self._simulated():
            return f"[simulación] scroll remoto({hx}, {hy}, dx={dx}, dy={dy})"
        if int(dx) != 0 and int(dy) == 0:
            return "ERROR: el scroll horizontal no está soportado por el HID remoto."
        try:
            self._request("POST", "/api/mouse/move", {"x": hx, "y": hy})
            time.sleep(0.04)
            self._request("POST", "/api/mouse/scroll", {"delta": int(dy)})
        except Exception as exc:
            return f"ERROR en scroll remoto: {exc}"
        self._pause()
        return f"Scroll remoto ({dx}, {dy}) en ({hx}, {hy})"

    def _send_text(self, text: str) -> None:
        clean = sanitize_hid_text(text) if self._remote.translate_spanish_layout else text
        if not clean:
            return
        lines = clean.split("\n")
        for idx, line in enumerate(lines):
            for start in range(0, len(line), 55):
                self._request("POST", "/api/key/text", {"text": line[start : start + 55]})
                if len(line) > 55:
                    time.sleep(0.2)
            if idx < len(lines) - 1:
                self._request("POST", "/api/key/press", {"key": "enter"})
                time.sleep(0.15)

    def type_text(self, text: str) -> str:
        if self._simulated():
            return f"[simulación] type_text remoto({text!r})"
        try:
            self._send_text(text)
        except Exception as exc:
            return f"ERROR al escribir en remoto: {exc}"
        self._pause()
        return f"Texto escrito en remoto ({len(text)} caracteres)"

    def press_key(self, key: str, modifiers: list[str] | None = None) -> str:
        hid_key = normalize_hid_key(key)
        mods = [normalize_hid_key(m) for m in (modifiers or []) if str(m).strip()]
        combo = "+".join([*mods, hid_key])
        if self._simulated():
            return f"[simulación] press_key remoto({combo})"
        if not hid_key:
            return "ERROR: tecla remota vacía."
        try:
            if mods:
                self._request("POST", "/api/key/combo", {"keys": [*mods, hid_key]})
            else:
                self._request("POST", "/api/key/press", {"key": hid_key})
        except Exception as exc:
            return f"ERROR al presionar tecla remota: {exc}"
        self._pause()
        return f"Tecla remota presionada: {combo}"

    def open_app(self, app_name: str) -> str:
        cleaned = app_name.strip()
        if self._simulated():
            return f"[simulación] open_app remoto({cleaned!r})"
        if not cleaned:
            return "ERROR: nombre de aplicación vacío."
        try:
            # En Windows: tecla Windows + S abre la búsqueda; escribimos la app y Enter.
            self._request("POST", "/api/key/combo", {"keys": ["gui", "s"]})
            time.sleep(0.5)
            self._send_text(cleaned)
            time.sleep(0.3)
            self._request("POST", "/api/key/press", {"key": "enter"})
        except Exception as exc:
            return f"ERROR al abrir aplicación remota: {exc}"
        self._pause()
        return f"Aplicación abierta en remoto: {cleaned}"

    def open_url(self, url: str) -> str:
        target = url.strip()
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return f"ERROR: URL inválida: {target!r}"
        if self._simulated():
            return f"[simulación] open_url remoto({target!r})"
        try:
            # En Windows: tecla Windows + R abre Ejecutar; escribimos URL y Enter.
            self._request("POST", "/api/key/combo", {"keys": ["gui", "r"]})
            time.sleep(0.4)
            self._send_text(target)
            time.sleep(0.2)
            self._request("POST", "/api/key/press", {"key": "enter"})
        except Exception as exc:
            return f"ERROR al abrir URL remota: {exc}"
        self._pause()
        return f"URL abierta en el navegador remoto: {target}"

    def release_all(self) -> str:
        if self._simulated():
            return "[simulación] release_all remoto()"
        try:
            self._request("POST", "/api/release-all", {})
        except Exception as exc:
            return f"ERROR al liberar entradas remotas: {exc}"
        return "Teclas y botones remotos liberados."
