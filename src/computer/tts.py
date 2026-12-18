"""Síntesis de voz local en macOS usando `say` con cola dedicada (no corta frases)."""

from __future__ import annotations

import queue
import shutil
import subprocess
import threading
import time

from computer.config import TTSConfig


class MacOSTTS:
    """Reproduce frases en una cola FIFO en segundo plano sin cortar audio en curso."""

    def __init__(self, config: TTSConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._cooldown_until: float = 0.0
        self._active_utterance = False
        self._has_say = shutil.which("say") is not None

        self._queue: queue.Queue[str] = queue.Queue()
        self._shutdown = threading.Event()
        self._worker = threading.Thread(target=self._run_worker, name="computer-tts", daemon=True)
        self._worker.start()

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            if self._active_utterance or not self._queue.empty():
                return True
            if self._proc is not None and self._proc.poll() is None:
                return True
            return time.monotonic() < self._cooldown_until

    def speak(self, text: str, blocking: bool = False, interrupt: bool = False) -> None:
        if not self._config.enabled or not self._has_say:
            return
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return

        if interrupt:
            self.stop()

        self._queue.put(cleaned)
        if blocking:
            self.wait_until_done()

    def wait_until_done(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else (time.monotonic() + timeout)
        while self.is_speaking:
            if deadline is not None and time.monotonic() >= deadline:
                return
            time.sleep(0.05)

    def _build_cmd(self, cleaned: str) -> list[str]:
        cmd = ["say"]
        if self._config.voice:
            cmd.extend(["-v", self._config.voice])
        if self._config.rate > 0:
            cmd.extend(["-r", str(self._config.rate)])

        prefix_parts: list[str] = []
        if self._config.pitch_shift != 0:
            sign = "+" if self._config.pitch_shift > 0 else ""
            prefix_parts.append(f"[[pbas {sign}{self._config.pitch_shift}]]")
        if self._config.pitch_mod is not None:
            prefix_parts.append(f"[[pmod {self._config.pitch_mod}]]")
        cmd.append("".join(prefix_parts) + cleaned)
        return cmd

    def _run_worker(self) -> None:
        while not self._shutdown.is_set():
            try:
                text = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue

            cmd = self._build_cmd(text)
            with self._lock:
                self._active_utterance = True
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                proc = self._proc

            try:
                proc.wait()
            finally:
                with self._lock:
                    if self._proc is proc:
                        self._proc = None
                    self._active_utterance = False
                    self._cooldown_until = time.monotonic() + 0.35
                self._queue.task_done()

    def stop(self) -> None:
        """Detiene inmediatamente la frase actual y vacía la cola pendiente."""
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                break

        with self._lock:
            proc = self._proc
            self._proc = None
            self._active_utterance = False
            self._cooldown_until = 0.0

        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
