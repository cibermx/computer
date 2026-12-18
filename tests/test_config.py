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


def test_app_from_home_uses_xdg_config_not_tilde_config_yaml(
    tmp_path: Path, monkeypatch
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "computer").mkdir(parents=True)
    (fake_home / "config.yaml").write_text(
        "screen:\n  max_width: 1280\n", encoding="utf-8"
    )
    (fake_home / ".config" / "computer" / "config.yaml").write_text(
        "screen:\n  max_width: 0\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.chdir(fake_home)
    from computer.config import resolve_config_path

    resolved = resolve_config_path(None)
    assert resolved == fake_home / ".config" / "computer" / "config.yaml"
    cfg = load_config()
    assert cfg.screen.max_width == 0


def test_dev_cwd_config_yaml_still_preferred(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "computer").mkdir(parents=True)
    (fake_home / "config.yaml").write_text(
        "screen:\n  max_width: 1280\n", encoding="utf-8"
    )
    project = tmp_path / "project"
    project.mkdir()
    (project / "config.yaml").write_text("screen:\n  max_width: 1920\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.chdir(project)
    from computer.config import resolve_config_path

    resolved = resolve_config_path(None)
    assert resolved == Path("config.yaml")
    assert load_config().screen.max_width == 1920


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
