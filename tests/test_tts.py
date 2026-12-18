import time

from computer.config import TTSConfig
from computer.tts import MacOSTTS


class _FakeProc:
    def __init__(self, spoken: list[str], text: str) -> None:
        self._spoken = spoken
        self._text = text
        self._done = False
        self.terminated = False

    def poll(self):
        return 0 if self._done else None

    def wait(self, timeout=None):
        time.sleep(0.05)
        if not self.terminated:
            self._spoken.append(self._text)
        self._done = True
        return 0

    def terminate(self):
        self.terminated = True
        self._done = True


def test_tts_queue_does_not_cut_off_previous_utterance(monkeypatch) -> None:
    spoken: list[str] = []

    def fake_popen(cmd, **kwargs):
        return _FakeProc(spoken, cmd[-1])

    monkeypatch.setattr("computer.tts.shutil.which", lambda _: "/usr/bin/say")
    monkeypatch.setattr("computer.tts.subprocess.Popen", fake_popen)

    tts = MacOSTTS(TTSConfig(enabled=True, pitch_shift=0, pitch_mod=None))
    tts.speak("Primera frase")
    tts.speak("Segunda frase")
    tts.wait_until_done(timeout=2.0)

    assert spoken == ["Primera frase", "Segunda frase"]
