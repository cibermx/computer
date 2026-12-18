"""Interfaz de línea de comandos (CLI) para Computer Personal."""

from __future__ import annotations

import base64
import logging
import shutil
import signal
import sys
from pathlib import Path

import numpy as np
import sounddevice as sd
import typer
from rich.console import Console
from rich.table import Table

from computer.audio import CommandFilter, LocalSTT
from computer.config import ComputerConfig, load_config
from computer.daemon import ComputerDaemon
from computer.remote import HidInputController, RemoteScreenCapturer
from computer.screen import ScreenCapturer
from computer.vision_ai import VisionAgentClient

app = typer.Typer(
    name="computer",
    help="COMPUTER: demonio local para macOS con voz filtrada, visión con IA y control de mouse y teclado.",
    add_completion=False,
)
console = Console()


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _check_macos_accessibility() -> bool | None:
    if sys.platform != "darwin":
        return None
    try:
        from ApplicationServices import AXIsProcessTrusted

        return bool(AXIsProcessTrusted())
    except Exception:
        return None


@app.command()
def doctor(
    config_path: Path | None = typer.Option(None, "--config", "-c", help="Ruta a config.yaml"),
) -> None:
    """Verifica permisos de macOS, micrófono, captura de pantalla y conexión con la IA."""
    cfg = load_config(config_path)

    table = Table(title="Diagnóstico de COMPUTER")
    table.add_column("Componente", style="bold")
    table.add_column("Estado")
    table.add_column("Detalle")

    # 1. IA local / configurada
    try:
        client = VisionAgentClient(cfg.ai)
        models = client.list_models()
        resolved = client.resolve_model()
        table.add_row(
            "IA de visión",
            "[green]OK[/green]",
            f"{cfg.ai.base_url} | modelo: {resolved} ({len(models)} disponible/s)",
        )
    except Exception as exc:
        table.add_row("IA de visión", "[red]ERROR[/red]", f"{cfg.ai.base_url}: {exc}")

    # 2. Captura de pantalla
    try:
        frame = ScreenCapturer(cfg.screen).capture()
        table.add_row(
            "Pantalla",
            "[green]OK[/green]",
            f"Captura {frame.image_width}x{frame.image_height} "
            f"(lógico {frame.geometry.width}x{frame.geometry.height})",
        )
    except Exception as exc:
        table.add_row(
            "Pantalla",
            "[red]ERROR[/red]",
            f"Revisa permiso de Grabación de pantalla: {exc}",
        )

    # 2b. Manos remotas: capturadora de pantalla + HID Bridge
    remote_capture = RemoteScreenCapturer(cfg.screen, cfg.remote)
    try:
        remote_capture.start(wait_first_frame=min(cfg.remote.first_frame_timeout_seconds, 5.0))
        rframe = remote_capture.capture()
        table.add_row(
            "Capturadora remota",
            "[green]OK[/green]",
            f"Captura {rframe.image_width}x{rframe.image_height} "
            f"(dispositivo {cfg.remote.capture_device}, {cfg.remote.capture_resolution})",
        )
    except Exception as exc:
        table.add_row(
            "Capturadora remota",
            "[red]ERROR[/red]",
            f"Dispositivo {cfg.remote.capture_device}: {exc}",
        )
    finally:
        remote_capture.stop()

    remote_hid = HidInputController(cfg.input_control, cfg.remote)
    try:
        status = remote_hid.check_connection()
        table.add_row(
            "HID remoto",
            "[green]OK[/green]",
            f"{cfg.remote.hid_base_url} | hid_connected={status.get('hid_connected', '?')}",
        )
    except Exception as exc:
        table.add_row("HID remoto", "[red]ERROR[/red]", f"{cfg.remote.hid_base_url}: {exc}")
    finally:
        remote_hid.close()

    # 3. Accesibilidad macOS
    ax = _check_macos_accessibility()
    if ax is True:
        table.add_row("Accesibilidad", "[green]OK[/green]", "Control de mouse/teclado autorizado")
    elif ax is False:
        table.add_row(
            "Accesibilidad",
            "[yellow]PENDIENTE[/yellow]",
            "Habilita tu terminal en Ajustes > Privacidad y seguridad > Accesibilidad",
        )
    else:
        table.add_row("Accesibilidad", "[cyan]N/A[/cyan]", "No verificable en este entorno")

    # 4. Micrófono
    try:
        dev = sd.query_devices(cfg.audio.device, kind="input")
        table.add_row(
            "Micrófono",
            "[green]OK[/green]",
            f"{dev['name']} (sr={int(dev['default_samplerate'])} Hz)",
        )
    except Exception as exc:
        table.add_row("Micrófono", "[red]ERROR[/red]", f"No se detectó entrada de audio: {exc}")

    # 5. TTS macOS
    has_say = shutil.which("say") is not None
    if has_say:
        table.add_row("Voz (TTS)", "[green]OK[/green]", f"macOS say (voz: {cfg.tts.voice})")
    else:
        table.add_row("Voz (TTS)", "[yellow]NO DISPONIBLE[/yellow]", "Comando `say` no encontrado")

    # 6. STT Backend
    table.add_row(
        "STT local",
        "[green]CONFIGURADO[/green]",
        f"backend={cfg.audio.stt_backend}, modelo={cfg.audio.stt_model}, "
        f"wake_words={cfg.audio.wake_words}",
    )

    console.print(table)


@app.command()
def screenshot(
    output: Path = typer.Option(
        Path("~/.config/computer/last_capture.jpg"),
        "--output",
        "-o",
        help="Archivo donde guardar la captura de ejemplo",
    ),
    remote: bool = typer.Option(
        False, "--remote", help="Captura desde la capturadora de manos remotas"
    ),
    config_path: Path | None = typer.Option(None, "--config", "-c", help="Ruta a config.yaml"),
) -> None:
    """Guarda una captura reciente (exactamente lo que vería la IA) para inspeccionarla."""
    cfg = load_config(config_path)
    if remote:
        console.print("[cyan]Capturando pantalla remota desde la capturadora...[/cyan]")
        remote_capture = RemoteScreenCapturer(cfg.screen, cfg.remote)
        remote_capture.start()
        try:
            frame = remote_capture.capture()
        finally:
            remote_capture.stop()
    else:
        console.print("[cyan]Capturando pantalla...[/cyan]")
        frame = ScreenCapturer(cfg.screen).capture()
    try:
        _, b64 = frame.data_uri.split(",", 1)
        raw = base64.b64decode(b64)
    except Exception as exc:
        console.print(f"[red]No se pudo decodificar la captura: {exc}[/red]")
        raise typer.Exit(code=1)
    target = output.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    console.print(
        f"[green]Captura guardada:[/green] {target} "
        f"({frame.image_width}x{frame.image_height}, {len(raw) / 1024:.1f} KB, {frame.mime_type})"
    )


@app.command("test-vision")
def test_vision(
    prompt: str = typer.Argument(
        "Describe brevemente en español qué aparece en esta captura de pantalla.",
        help="Pregunta para probar la IA con la pantalla actual.",
    ),
    config_path: Path | None = typer.Option(None, "--config", "-c", help="Ruta a config.yaml"),
    remote: bool = typer.Option(
        False, "--remote", help="Usa la capturadora de manos remotas en vez de la pantalla local"
    ),
) -> None:
    """Captura la pantalla actual y envía una consulta de prueba a la IA con visión."""
    cfg = load_config(config_path)
    if remote:
        console.print("[cyan]Capturando pantalla remota desde la capturadora...[/cyan]")
        remote_capture = RemoteScreenCapturer(cfg.screen, cfg.remote)
        remote_capture.start()
        try:
            frame = remote_capture.capture()
        finally:
            remote_capture.stop()
    else:
        console.print("[cyan]Capturando pantalla...[/cyan]")
        frame = ScreenCapturer(cfg.screen).capture()
    console.print(
        f"Imagen lista ({frame.image_width}x{frame.image_height}, {frame.mime_type}). "
        f"Consultando {cfg.ai.base_url}..."
    )
    client = VisionAgentClient(cfg.ai)
    answer = client.describe_screen(frame, prompt)
    console.print("\n[bold green]Respuesta de la IA:[/bold green]")
    console.print(answer)


@app.command("test-audio")
def test_audio(
    seconds: float = typer.Option(4.0, "--seconds", "-s", help="Segundos de grabación de prueba"),
    config_path: Path | None = typer.Option(None, "--config", "-c", help="Ruta a config.yaml"),
) -> None:
    """Graba unos segundos del micrófono, mide el nivel RMS y prueba Whisper + filtro de palabra clave."""
    cfg = load_config(config_path)
    sr = cfg.audio.sample_rate
    console.print(f"[cyan]Habla ahora durante {seconds:.1f} segundos...[/cyan]")
    recording = sd.rec(
        int(seconds * sr),
        samplerate=sr,
        channels=1,
        dtype="float32",
        device=cfg.audio.device,
    )
    sd.wait()
    audio = recording[:, 0]
    rms = float(np.sqrt(np.mean(np.square(audio))))
    peak = float(np.max(np.abs(audio)))
    console.print(
        f"Nivel RMS: [bold]{rms:.4f}[/bold] (umbral configurado: {cfg.audio.vad_rms_threshold}) | "
        f"Pico: {peak:.4f}"
    )

    console.print(f"[cyan]Transcribiendo con {cfg.audio.stt_backend} ({cfg.audio.stt_model})...[/cyan]")
    transcript = LocalSTT(cfg.audio).transcribe(audio)
    console.print(f"Transcripción: [bold]{transcript or '(vacía)'}[/bold]")

    flt = CommandFilter(
        wake_words=cfg.audio.wake_words,
        stop_words=cfg.audio.stop_words,
        require_wake_word_to_stop=cfg.audio.require_wake_word_to_stop,
    )
    event = flt.parse(transcript, is_active=False, in_followup_window=False)
    if event is None:
        console.print("[yellow]Filtro local: descartado (no se detectó palabra clave).[/yellow]")
    else:
        console.print(f"[green]Filtro local: {event.kind} -> {event.text!r}[/green]")


@app.command()
def once(
    command: str = typer.Argument(..., help="Orden directa para ejecutar con visión y control."),
    config_path: Path | None = typer.Option(None, "--config", "-c", help="Ruta a config.yaml"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Simula mouse/teclado sin ejecutarlos"),
    remote: bool = typer.Option(False, "--remote", help="Usa manos remotas (capturadora + HID Bridge)"),
    max_steps: int | None = typer.Option(None, "--max-steps", help="Límite de pasos para esta orden"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Logs detallados"),
) -> None:
    """Ejecuta una sola orden de visión/acción en primer plano sin esperar palabra clave."""
    _setup_logging(verbose)
    cfg = load_config(config_path)
    if dry_run:
        cfg.input_control.dry_run = True
    if remote:
        cfg.remote.start_in_remote = True
    if max_steps is not None:
        cfg.ai.max_steps_per_task = max_steps

    daemon = ComputerDaemon(cfg, on_log=lambda m: console.print(m))
    daemon.run_once(command)


@app.command()
def run(
    config_path: Path | None = typer.Option(None, "--config", "-c", help="Ruta a config.yaml"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Simula mouse/teclado sin ejecutarlos"),
    remote: bool = typer.Option(False, "--remote", help="Inicia directamente en manos remotas"),
    no_audio: bool = typer.Option(False, "--no-audio", help="Deshabilita el bucle de micrófono"),
    no_tts: bool = typer.Option(False, "--no-tts", help="Deshabilita la respuesta por voz"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Logs detallados"),
) -> None:
    """Inicia el demonio local de Computer en la terminal."""
    _setup_logging(verbose)
    cfg = load_config(config_path)
    if dry_run:
        cfg.input_control.dry_run = True
    if remote:
        cfg.remote.start_in_remote = True
    if no_audio:
        cfg.audio.enabled = False
    if no_tts:
        cfg.tts.enabled = False

    daemon = ComputerDaemon(cfg, on_log=lambda m: console.print(m))

    def _handle_signal(_sig, _frame) -> None:
        console.print("\n[yellow]Deteniendo COMPUTER...[/yellow]")
        daemon.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    console.print("[bold green]COMPUTER activa.[/bold green] Presiona Ctrl+C para salir.")
    daemon.run_forever()


@app.command()
def menubar(
    config_path: Path | None = typer.Option(None, "--config", "-c", help="Ruta a config.yaml"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Simula mouse/teclado sin ejecutarlos"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Logs detallados"),
) -> None:
    """Inicia el demonio con ícono interactivo en la barra de menú de macOS."""
    if sys.platform != "darwin":
        console.print("[red]El modo barra de menú solo está disponible en macOS.[/red]")
        raise typer.Exit(code=1)

    _setup_logging(verbose)
    cfg = load_config(config_path)
    if dry_run:
        cfg.input_control.dry_run = True

    from computer.menubar import ComputerMenuBarApp

    ComputerMenuBarApp(cfg, config_path=config_path).start()


@app.command("init-config")
def init_config(
    output: Path = typer.Option(Path("config.yaml"), "--output", "-o", help="Archivo destino"),
    force: bool = typer.Option(False, "--force", help="Sobreescribir si ya existe"),
) -> None:
    """Crea un archivo config.yaml con la configuración por defecto."""
    if output.exists() and not force:
        console.print(f"[yellow]El archivo {output} ya existe. Usa --force para sobreescribir.[/yellow]")
        raise typer.Exit(code=1)
    import yaml

    cfg = ComputerConfig()
    output.write_text(
        yaml.safe_dump(cfg.model_dump(), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    console.print(f"[green]Configuración creada en {output}[/green]")


if __name__ == "__main__":
    app()
