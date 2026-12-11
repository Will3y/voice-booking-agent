"""The application as it really starts: no dependency override, shipped rules
file, real clock, settings read from environment variables."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import get_engine
from app.deps import get_calendar, get_rules
from app.main import app

CACHED = (get_settings, get_engine, get_rules, get_calendar)


@pytest.fixture
def real_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("TOOL_SHARED_SECRET", "wiring-secret")
    monkeypatch.setenv("CALENDAR_BACKEND", "memory")
    monkeypatch.setenv("RULES_FILE", "config/rules.yaml")
    monkeypatch.setenv(
        "DATABASE_URL", f"sqlite:///{(tmp_path / 'history' / 'calls.db').as_posix()}"
    )
    for cached in CACHED:
        cached.cache_clear()
    # Used as a context manager, TestClient runs the startup and shutdown code.
    with TestClient(app, headers={"X-Tool-Secret": "wiring-secret"}) as client:
        yield client
    get_engine().dispose()  # release the SQLite file before tmp_path is removed
    for cached in CACHED:
        cached.cache_clear()


def test_startup_creates_the_database(real_app: TestClient, tmp_path: Path) -> None:
    assert real_app.get("/healthz").json() == {"status": "ok"}
    assert (tmp_path / "history" / "calls.db").is_file()


def test_a_full_call_against_the_shipped_configuration(real_app: TestClient) -> None:
    def tool(name: str, /, **body: str) -> dict[str, object]:
        response = real_app.post(f"/tools/{name}", json=body)
        assert response.status_code == 200
        result: dict[str, object] = response.json()
        return result

    assert tool("check_service_area", postal_code="77240")["in_service_area"] is True

    offered = tool("get_available_slots", service_type="installation_complete")
    slots = offered["slots"]
    assert isinstance(slots, list)
    assert 1 <= len(slots) <= 3

    booked = tool(
        "create_booking",
        name="Jean Dupont",
        phone="06 12 34 56 78",
        address="12 rue de la Paix",
        postal_code="77240",
        service_type="installation_complete",
        start=slots[0]["start"],
    )
    assert booked["ok"] is True

    found = tool("find_booking", phone="0612345678")
    assert found["bookings"] == [booked["booking"]]

    # The booked slot is no longer offered.
    again = tool("get_available_slots", service_type="installation_complete")
    assert isinstance(again["slots"], list)
    assert slots[0] not in again["slots"]
