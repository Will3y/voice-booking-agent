"""Tool routes, end to end through FastAPI, with an in-memory calendar and database."""

from collections.abc import Iterator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.calendar.memory import InMemoryCalendar
from app.calendar.slots import Interval
from app.config import Settings, get_settings
from app.db import get_session
from app.deps import get_calendar, get_now, get_rules
from app.main import app
from app.models import BookingEvent, Message
from app.rules import BusinessRules, ServiceType

PARIS = ZoneInfo("Europe/Paris")
SECRET = "test-secret"

# January 2027: Monday 4 ... Saturday 9, Sunday 10, Monday 11.
MON, TUE, WED, THU = 4, 5, 6, 7


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2027, 1, day, hour, minute, tzinfo=PARIS)


NOW = at(MON, 10, 17)

RULES = BusinessRules(
    service_types={
        "installation_simple": ServiceType(label="installation simple", duration_minutes=60),
        "installation_complete": ServiceType(label="installation complète", duration_minutes=120),
    },
    postal_codes=frozenset({"77240", "77176"}),
)

CALLER = {
    "name": "Jean Dupont",
    "phone": "06 12 34 56 78",
    "address": "12 rue de la Paix",
    "postal_code": "77240",
    "service_type": "installation_simple",
}


@pytest.fixture
def calendar() -> InMemoryCalendar:
    return InMemoryCalendar()


@pytest.fixture
def engine() -> Engine:
    # One shared in-memory SQLite database for the test (StaticPool keeps a
    # single connection, otherwise each connection would see an empty database).
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def client(calendar: InMemoryCalendar, engine: Engine) -> Iterator[TestClient]:
    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, tool_shared_secret=SECRET
    )
    app.dependency_overrides[get_rules] = lambda: RULES
    app.dependency_overrides[get_calendar] = lambda: calendar
    app.dependency_overrides[get_now] = lambda: NOW
    app.dependency_overrides[get_session] = session_override
    yield TestClient(app, headers={"X-Tool-Secret": SECRET}, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def call(client: TestClient, tool: str, **body: Any) -> dict[str, Any]:
    """Call a tool the way ElevenLabs does. A tool always answers 200."""
    response = client.post(f"/tools/{tool}", json=body)
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


def book(client: TestClient, start: datetime, /, **overrides: Any) -> dict[str, Any]:
    return call(client, "create_booking", **{**CALLER, "start": start.isoformat(), **overrides})


# --- Authentication -----------------------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"X-Tool-Secret": "wrong"}, {"X-Tool-Secret": ""}])
def test_tools_reject_calls_without_the_secret(client: TestClient, headers: dict[str, str]) -> None:
    client.headers.pop("X-Tool-Secret")
    response = client.post(
        "/tools/check_service_area", json={"postal_code": "77240"}, headers=headers
    )
    assert response.status_code == 401


def test_bad_secret_is_rejected_before_the_body_is_looked_at(client: TestClient) -> None:
    response = client.post("/tools/create_booking", json={}, headers={"X-Tool-Secret": "wrong"})
    assert response.status_code == 401


def test_tools_are_closed_when_no_secret_is_configured(client: TestClient) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, tool_shared_secret="")
    response = client.post("/tools/check_service_area", json={"postal_code": "77240"})
    assert response.status_code == 503


def test_health_check_is_public(client: TestClient) -> None:
    client.headers.pop("X-Tool-Secret")
    assert client.get("/healthz").status_code == 200


# --- check_service_area ---------------------------------------------------------


def test_check_service_area(client: TestClient) -> None:
    inside = call(client, "check_service_area", postal_code="77 240")
    assert inside["ok"] is True
    assert inside["in_service_area"] is True
    assert inside["postal_code"] == "77240"

    outside = call(client, "check_service_area", postal_code="75001")
    assert outside["ok"] is True
    assert outside["in_service_area"] is False


def test_check_service_area_with_an_unusable_code(client: TestClient) -> None:
    result = call(client, "check_service_area", postal_code="sept sept")
    assert result == {
        "ok": False,
        "reason": "invalid_postal_code",
        "message": "Le code postal doit comporter 5 chiffres. Redemandez-le à l'appelant.",
    }


# --- get_available_slots --------------------------------------------------------


def test_slots_come_with_a_spoken_label(client: TestClient) -> None:
    result = call(client, "get_available_slots", service_type="installation_simple")
    assert result["ok"] is True
    assert result["today"] == "lundi 4 janvier"
    assert result["matches_preference"] is True
    assert result["slots"] == [
        {"start": "2027-01-05T10:30:00+01:00", "label": "mardi 5 janvier à 10 h 30"},
        {"start": "2027-01-05T12:00:00+01:00", "label": "mardi 5 janvier à 12 h"},
        {"start": "2027-01-06T09:00:00+01:00", "label": "mercredi 6 janvier à 9 h"},
    ]
    assert "note" not in result


def test_slots_for_a_preferred_day_and_period(client: TestClient) -> None:
    result = call(
        client,
        "get_available_slots",
        service_type="installation_complete",
        preferred_day="2027-01-06",
        preferred_period="afternoon",
    )
    assert [slot["label"] for slot in result["slots"]] == [
        "mercredi 6 janvier à 12 h",
        "mercredi 6 janvier à 13 h 30",
        "mercredi 6 janvier à 15 h",
    ]
    assert result["duration_minutes"] == 120


def test_slots_avoid_existing_events(client: TestClient, calendar: InMemoryCalendar) -> None:
    calendar.external_busy.append(Interval(at(TUE, 9), at(TUE, 18)))
    result = call(client, "get_available_slots", service_type="installation_simple")
    assert result["slots"][0]["label"] == "mercredi 6 janvier à 9 h"


def test_full_preferred_day_gives_the_nearest_alternatives(
    client: TestClient, calendar: InMemoryCalendar
) -> None:
    calendar.external_busy.append(Interval(at(WED, 9), at(WED, 18)))
    result = call(
        client,
        "get_available_slots",
        service_type="installation_simple",
        preferred_day="2027-01-06",
    )
    assert result["matches_preference"] is False
    assert (
        result["note"]
        == "Aucun créneau le mercredi 6 janvier. Voici les créneaux les plus proches."
    )
    assert result["slots"][0]["label"] == "jeudi 7 janvier à 9 h"


def test_no_availability_at_all(client: TestClient, calendar: InMemoryCalendar) -> None:
    calendar.external_busy.append(Interval(at(MON, 0), datetime(2027, 2, 1, tzinfo=PARIS)))
    result = call(client, "get_available_slots", service_type="installation_simple")
    assert result["ok"] is True
    assert result["slots"] == []
    assert "Proposez de laisser un message" in result["note"]


def test_blank_optional_parameters_are_ignored(client: TestClient) -> None:
    result = call(
        client,
        "get_available_slots",
        service_type="installation_simple",
        preferred_day="",
        preferred_period="",
    )
    assert result["ok"] is True
    assert len(result["slots"]) == 3


def test_unknown_service_type(client: TestClient) -> None:
    result = call(client, "get_available_slots", service_type="plomberie")
    assert result["ok"] is False
    assert result["reason"] == "unknown_service_type"
    assert "installation_simple" in result["message"]


def test_invalid_input_names_the_parameter(client: TestClient) -> None:
    result = call(
        client, "get_available_slots", service_type="installation_simple", preferred_day="demain"
    )
    assert result == {
        "ok": False,
        "reason": "invalid_input",
        "message": "Paramètres manquants ou invalides : preferred_day.",
    }


# --- create_booking -------------------------------------------------------------


def test_create_booking(client: TestClient, calendar: InMemoryCalendar, engine: Engine) -> None:
    result = book(client, at(TUE, 10, 30), conversation_id="conv_123")

    assert result["ok"] is True
    assert result["booking"]["label"] == "mardi 5 janvier à 10 h 30"
    assert result["booking"]["service"] == "installation simple"
    assert result["phone_spoken"] == "06 12 34 56 78"
    assert result["already_booked"] is False

    stored = calendar.get_booking(result["booking"]["booking_id"])
    assert stored is not None
    assert stored.slot == Interval(at(TUE, 10, 30), at(TUE, 11, 30))
    assert stored.details.phone == "+33612345678"
    assert stored.details.address == "12 rue de la Paix"

    with Session(engine) as session:
        event = session.exec(select(BookingEvent)).one()
    assert (event.action, event.booking_id, event.conversation_id) == (
        "created",
        result["booking"]["booking_id"],
        "conv_123",
    )


def test_start_without_offset_is_read_as_paris_time(
    client: TestClient, calendar: InMemoryCalendar
) -> None:
    result = book(client, at(TUE, 10, 30), start="2027-01-05T10:30:00")
    assert result["booking"]["start"] == "2027-01-05T10:30:00+01:00"


def test_slot_taken_between_offer_and_confirmation(
    client: TestClient, calendar: InMemoryCalendar
) -> None:
    offered = call(client, "get_available_slots", service_type="installation_simple")["slots"][0]
    # Someone adds an event to the agenda while the caller is giving their details.
    calendar.external_busy.append(Interval(at(TUE, 10), at(TUE, 11)))

    result = call(client, "create_booking", **CALLER, start=offered["start"])

    assert result["ok"] is False
    assert result["reason"] == "conflict"
    assert "get_available_slots" in result["message"]
    assert calendar.find_bookings("+33612345678", NOW) == []


def test_second_booking_must_leave_travel_time(client: TestClient) -> None:
    assert book(client, at(TUE, 10, 30))["ok"] is True
    other_caller = {"name": "Marie Martin", "phone": "07 11 22 33 44"}
    # 11:30 would start right when the first appointment ends: no time to drive.
    assert book(client, at(TUE, 11, 30), **other_caller)["reason"] == "conflict"
    assert book(client, at(TUE, 12), **other_caller)["ok"] is True


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"start": at(MON, 15).isoformat()}, "too_soon"),
        ({"start": at(10, 10).isoformat()}, "not_a_working_day"),
        ({"start": at(TUE, 19).isoformat()}, "outside_working_hours"),
        ({"start": at(WED, 10, 10).isoformat()}, "off_grid"),
        ({"postal_code": "75001"}, "outside_service_area"),
        ({"phone": "06 12 34"}, "invalid_phone"),
        ({"service_type": "plomberie"}, "unknown_service_type"),
        ({"name": ""}, "invalid_input"),
    ],
)
def test_create_booking_refusals(
    client: TestClient, calendar: InMemoryCalendar, overrides: dict[str, str], reason: str
) -> None:
    result = book(client, at(WED, 10), **overrides)
    assert result["ok"] is False
    assert result["reason"] == reason
    assert calendar.busy_intervals(Interval(at(MON, 0), at(30, 0))) == []


def test_repeating_the_same_booking_does_not_duplicate_it(
    client: TestClient, calendar: InMemoryCalendar
) -> None:
    first = book(client, at(TUE, 10, 30))
    again = book(client, at(TUE, 10, 30))
    assert again["ok"] is True
    assert again["already_booked"] is True
    assert again["booking"]["booking_id"] == first["booking"]["booking_id"]
    assert len(calendar.find_bookings("+33612345678", NOW)) == 1


# --- find, reschedule, cancel -----------------------------------------------------


def test_find_booking_whatever_the_phone_format(client: TestClient) -> None:
    created = book(client, at(TUE, 10, 30))
    found = call(client, "find_booking", phone="+33 6 12 34 56 78")
    assert found["bookings"] == [created["booking"]]
    # Data minimisation: the address is not read back by this tool.
    assert "address" not in found["bookings"][0]


def test_find_booking_with_an_unknown_number(client: TestClient) -> None:
    result = call(client, "find_booking", phone="06 99 99 99 99")
    assert result["ok"] is False
    assert result["reason"] == "no_booking_found"


def test_reschedule_booking(client: TestClient, calendar: InMemoryCalendar, engine: Engine) -> None:
    booking_id = book(client, at(TUE, 10, 30))["booking"]["booking_id"]

    result = call(
        client, "reschedule_booking", booking_id=booking_id, new_start=at(THU, 14).isoformat()
    )

    assert result["ok"] is True
    assert result["previous_label"] == "mardi 5 janvier à 10 h 30"
    assert result["booking"]["label"] == "jeudi 7 janvier à 14 h"
    moved = calendar.get_booking(booking_id)
    assert moved is not None
    assert moved.slot == Interval(at(THU, 14), at(THU, 15))
    with Session(engine) as session:
        actions = [event.action for event in session.exec(select(BookingEvent))]
    assert actions == ["created", "rescheduled"]


def test_reschedule_by_half_an_hour_does_not_conflict_with_itself(client: TestClient) -> None:
    booking_id = book(client, at(TUE, 10, 30))["booking"]["booking_id"]
    result = call(
        client, "reschedule_booking", booking_id=booking_id, new_start=at(TUE, 11).isoformat()
    )
    assert result["ok"] is True


def test_reschedule_onto_a_busy_slot_keeps_the_original(
    client: TestClient, calendar: InMemoryCalendar
) -> None:
    booking_id = book(client, at(TUE, 10, 30))["booking"]["booking_id"]
    calendar.external_busy.append(Interval(at(THU, 14), at(THU, 15)))

    result = call(
        client, "reschedule_booking", booking_id=booking_id, new_start=at(THU, 14).isoformat()
    )

    assert result["reason"] == "conflict"
    unchanged = calendar.get_booking(booking_id)
    assert unchanged is not None
    assert unchanged.slot.start == at(TUE, 10, 30)


def test_cancel_booking(client: TestClient, calendar: InMemoryCalendar) -> None:
    booking_id = book(client, at(TUE, 10, 30))["booking"]["booking_id"]

    result = call(client, "cancel_booking", booking_id=booking_id)
    assert result["ok"] is True
    assert result["cancelled_label"] == "mardi 5 janvier à 10 h 30"
    assert calendar.get_booking(booking_id) is None

    # The slot is free again, and a second cancellation is a clean refusal.
    assert call(client, "cancel_booking", booking_id=booking_id)["reason"] == "booking_not_found"
    assert book(client, at(TUE, 10, 30), phone="07 11 22 33 44")["ok"] is True


def test_unknown_booking_id(client: TestClient) -> None:
    result = call(
        client, "reschedule_booking", booking_id="does-not-exist", new_start=at(THU, 14).isoformat()
    )
    assert result["reason"] == "booking_not_found"


# --- leave_message ----------------------------------------------------------------


def test_leave_message_reaches_the_calendar_and_the_database(
    client: TestClient, calendar: InMemoryCalendar, engine: Engine
) -> None:
    result = call(
        client,
        "leave_message",
        name="Jean Dupont",
        phone="0612345678",
        message="Je voudrais un devis pour une borne de recharge.",
    )

    assert result["ok"] is True
    assert result["phone_spoken"] == "06 12 34 56 78"
    day, title, body = calendar.notes[0]
    assert day == NOW.date()
    assert title == "Message de Jean Dupont - rappeler le 06 12 34 56 78"
    assert "borne de recharge" in body
    with Session(engine) as session:
        message = session.exec(select(Message)).one()
    assert message.forwarded is True
    assert message.phone == "+33612345678"
    # A note never blocks time in the agenda.
    assert calendar.busy_intervals(Interval(at(MON, 0), at(TUE, 0))) == []


def test_message_is_kept_even_when_the_calendar_is_down(
    client: TestClient, calendar: InMemoryCalendar, engine: Engine
) -> None:
    calendar.unavailable = True
    result = call(client, "leave_message", name="Jean", phone="0612345678", message="Rappelez-moi.")
    assert result["ok"] is True
    with Session(engine) as session:
        assert session.exec(select(Message)).one().forwarded is False


# --- Failures -----------------------------------------------------------------------


def test_calendar_outage_is_reported_as_a_tool_failure(
    client: TestClient, calendar: InMemoryCalendar
) -> None:
    calendar.unavailable = True
    result = call(client, "get_available_slots", service_type="installation_simple")
    assert result["ok"] is False
    assert result["reason"] == "calendar_unavailable"


def test_unexpected_error_never_leaks_a_stack_trace(client: TestClient) -> None:
    class BrokenCalendar(InMemoryCalendar):
        def busy_intervals(self, window: Interval, **kwargs: Any) -> list[Interval]:
            raise RuntimeError("secret internal detail")

    app.dependency_overrides[get_calendar] = BrokenCalendar
    response = client.post(
        "/tools/get_available_slots", json={"service_type": "installation_simple"}
    )
    assert response.status_code == 200
    assert response.json()["reason"] == "internal_error"
    assert "secret internal detail" not in response.text
    assert "Traceback" not in response.text
