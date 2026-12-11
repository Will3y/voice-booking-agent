import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app


def make_settings(**overrides: object) -> Settings:
    # `_env_file=None` keeps a developer's local .env out of the tests.
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def test_healthz() -> None:
    response = TestClient(app).get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_defaults_need_no_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CALENDAR_BACKEND", raising=False)
    settings = make_settings()
    assert settings.calendar_backend == "memory"
    assert settings.google_busy_calendar_ids == []


def test_busy_calendars_are_comma_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_BUSY_CALENDAR_IDS", "perso@example.com, pro@example.com ,")
    assert make_settings().google_busy_calendar_ids == ["perso@example.com", "pro@example.com"]


def test_secrets_are_masked_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOL_SHARED_SECRET", "super-secret-value")
    settings = make_settings()
    assert "super-secret-value" not in repr(settings)
    assert settings.tool_shared_secret.get_secret_value() == "super-secret-value"
