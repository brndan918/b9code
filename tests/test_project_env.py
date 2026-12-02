from pathlib import Path

import main


def test_project_root_creates_env_and_loads_token(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    monkeypatch.setattr(main, "_ds", object())
    monkeypatch.setenv("DEEPSEEK_TOKEN", "old-project-token-should-go")

    main.configure_project_env(tmp_path)

    assert env_file.is_file()
    assert "DEEPSEEK_COOKIE" not in env_file.read_text(encoding="utf-8")
    assert main.DEEPSEEK_TOKEN == ""
    assert main._ds is None

    env_file.write_text('DEEPSEEK_TOKEN="new-project-token-1234567890"\n', encoding="utf-8")
    main.configure_project_env(tmp_path)
    assert main.DEEPSEEK_TOKEN == "new-project-token-1234567890"
    assert main.ACTIVE_ENV_FILE == env_file


def test_existing_project_env_is_preserved(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text('CUSTOM_VALUE="keep-me"\nDEEPSEEK_TOKEN="existing-token-1234567890"\n', encoding="utf-8")

    main.configure_project_env(tmp_path)

    text = env_file.read_text(encoding="utf-8")
    assert "CUSTOM_VALUE=\"keep-me\"" in text
    assert main.DEEPSEEK_TOKEN == "existing-token-1234567890"


def test_set_root_creates_project_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "app-data"
    monkeypatch.setattr(main, "DATA_DIR", data_dir)
    monkeypatch.setattr(main, "RECENT_FILE", data_dir / "recent.json")

    main.set_root(tmp_path)

    assert main.ACTIVE_ROOT == tmp_path
    assert (tmp_path / ".env").is_file()
    assert main.ACTIVE_ENV_FILE == tmp_path / ".env"
