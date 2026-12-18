from pathlib import Path

from computer.config import load_config, save_config


def test_load_default_yaml_and_env_override(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
ai:
  base_url: "http://127.0.0.1:8080/v1"
  model: "Qwen4-35B-A3B Uncensored"
audio:
  wake_words: ["jarvis", "computer"]
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)
    assert cfg.ai.base_url == "http://127.0.0.1:8080/v1"
    assert cfg.audio.wake_words == ["jarvis", "computer"]

    monkeypatch.setenv("COMPUTER_WAKE_WORDS", "alfa, beta")
    monkeypatch.setenv("COMPUTER_AI_MODEL", "otro-modelo")
    cfg2 = load_config(cfg_file)
    assert cfg2.audio.wake_words == ["alfa", "beta"]
    assert cfg2.ai.model == "otro-modelo"


def test_save_and_reload_config(tmp_path: Path) -> None:
    cfg_file = tmp_path / "saved.yaml"
    cfg = load_config()
    cfg.audio.wake_words = ["computer", "enterprise"]
    cfg.ai.base_url = "https://api.example.com/v1"
    cfg.ai.api_key = "sk-test-token"
    cfg.ai.model = "auto"

    saved_path = save_config(cfg, cfg_file)
    assert saved_path == cfg_file

    reloaded = load_config(cfg_file)
    assert reloaded.audio.wake_words == ["computer", "enterprise"]
    assert reloaded.ai.base_url == "https://api.example.com/v1"
    assert reloaded.ai.api_key == "sk-test-token"
    assert reloaded.ai.model == "auto"
