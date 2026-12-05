"""Shared test isolation: every test starts with an empty config snapshot pointed at an
absent env file, so no test sees the developer's real ~/.config/claudevoice/.env."""
import pytest

from claudevoice import config


@pytest.fixture(autouse=True)
def _reset_config(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDEVOICE_ENV_FILE", str(tmp_path / "absent.env"))
    config.load_env_file(force=True)
    yield