"""Calendar clients. The Google client is tested against a fake HTTP transport:
requests never leave the process, but their URL, query and body are checked."""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import google.auth.credentials
import httpx
import pytest

from app.calendar.base import BookingDetails, CalendarError
from app.calendar.factory import build_calendar
from app.calendar.google_client import (
    API_BASE_URL,
    GoogleAuth,
    GoogleCalendar,
    load_credentials,
)
from app.calendar.memory import InMemoryCalendar
from app.calendar.slots import Interval
from app.config import Settings
from app.rules import load_rules

PARIS = ZoneInfo("Europe/Paris")
RULES = load_rules(Path("config/rules.yaml"))
BOOKING_CALENDAR = "rdv123@group.calendar.google.com"
PERSONAL_CALENDAR = "perso@example.com"
PHONE = "+33612345678"

DETAILS = BookingDetails(
    name="Jean Dupont",
    phone=PHONE,
    address="12 rue de la Paix",
    postal_code="77240",
    service_type="installation_simple",
    service_label="installation simple",
)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2027, 1, day, hour, minute, tzinfo=PARIS)


WINDOW = Interval(at(6, 0), at(7, 0))
SLOT = Interval(at(6, 10), at(6, 11))

Handler = Callable[[httpx.Request], httpx.Response]


def make_calendar(handler: Handler) -> GoogleCalendar:
    http = httpx.Client(base_url=API_BASE_URL, transport=httpx.MockTransport(handler))
    return GoogleCalendar(http, BOOKING_CALENDAR, [PERSONAL_CALENDAR], PARIS)


def google_event(event_id: str, start: datetime, end: datetime, **extra: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "status": "confirmed",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": end.isoformat()},
        **extra,
    }


def booking_event(event_id: str = "evt1", **extra: Any) -> dict[str, Any]:
    private = {
        "vba_booking": "1",
        "vba_phone": PHONE,
        "vba_name": "Jean Dupont",
        "vba_address": "12 rue de la Paix",
        "vba_postal_code": "77240",
        "vba_service_type": "installation_simple",
        "vba_service_label": "installation simple",
    }
    return google_event(
        event_id, SLOT.start, SLOT.end, extendedProperties={"private": private}, **extra
    )


def free_busy_answer(*busy: tuple[datetime, datetime]) -> dict[str, Any]:
    periods = [{"start": start.isoformat(), "end": end.isoformat()} for start, end in busy]
    return {"calendars": {PERSONAL_CALENDAR: {"busy": periods}}}


# --- Google: availability -----------------------------------------------------


def test_busy_intervals_merges_events_and_free_busy() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/freeBusy"):
            return httpx.Response(200, json=free_busy_answer((at(6, 14), at(6, 15))))
        return httpx.Response(
            200,
            json={
                "items": [
                    google_event("blocking", at(6, 10), at(6, 11)),
                    google_event("free", at(6, 12), at(6, 13), transparency="transparent"),
                    google_event("gone", at(6, 16), at(6, 17), status="cancelled"),
                    google_event("moving", at(6, 17), at(6, 18)),
                ]
            },
        )

    busy = make_calendar(handler).busy_intervals(WINDOW, ignore_booking_id="moving")

    assert busy == [Interval(at(6, 10), at(6, 11)), Interval(at(6, 14), at(6, 15))]

    events_request, free_busy_request = requests
    assert events_request.url.params["singleEvents"] == "true"
    assert events_request.url.params["timeMin"] == "2027-01-06T00:00:00+01:00"
    # The "+" of the UTC offset must be escaped, or Google reads it as a space.
    assert b"%2B01" in events_request.url.query
    # Calendar ids are escaped in the path.
    assert b"rdv123%40group.calendar.google.com" in events_request.url.raw_path
    assert json.loads(free_busy_request.content)["items"] == [{"id": PERSONAL_CALENDAR}]


def test_all_day_event_blocks_the_whole_day() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/freeBusy"):
            return httpx.Response(200, json=free_busy_answer())
        all_day = {"id": "holiday", "start": {"date": "2027-01-06"}, "end": {"date": "2027-01-07"}}
        return httpx.Response(200, json={"items": [all_day]})

    assert make_calendar(handler).busy_intervals(WINDOW) == [Interval(at(6, 0), at(7, 0))]


def test_events_are_read_across_pages() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/freeBusy"):
            return httpx.Response(200, json=free_busy_answer())
        if "pageToken" not in request.url.params:
            first = [google_event("a", at(6, 9), at(6, 10))]
            return httpx.Response(200, json={"items": first, "nextPageToken": "page2"})
        assert request.url.params["pageToken"] == "page2"
        return httpx.Response(200, json={"items": [google_event("b", at(6, 15), at(6, 16))]})

    assert len(make_calendar(handler).busy_intervals(WINDOW)) == 2


def test_unreadable_busy_calendar_is_an_error_not_free_time() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/freeBusy"):
            errors = [{"domain": "global", "reason": "notFound"}]
            return httpx.Response(200, json={"calendars": {PERSONAL_CALENDAR: {"errors": errors}}})
        return httpx.Response(200, json={"items": []})

    with pytest.raises(CalendarError, match="cannot read availability"):
        make_calendar(handler).busy_intervals(WINDOW)


# --- Google: bookings -----------------------------------------------------------


def test_create_booking_writes_the_event() -> None:
    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        sent.update(json.loads(request.content))
        return httpx.Response(200, json={**sent, "id": "evt1", "status": "confirmed"})

    booking = make_calendar(handler).create_booking(DETAILS, SLOT)

    assert sent["summary"] == "Installation simple - Jean Dupont"
    assert sent["location"] == "12 rue de la Paix, 77240"
    assert sent["start"] == {"dateTime": "2027-01-06T10:00:00+01:00", "timeZone": "Europe/Paris"}
    assert sent["extendedProperties"]["private"]["vba_phone"] == PHONE
    assert booking.id == "evt1"
    assert booking.slot == SLOT
    assert booking.details == DETAILS


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404, json={"error": {"code": 404}}),
        httpx.Response(200, json=google_event("perso", at(6, 10), at(6, 11))),  # not the agent's
        httpx.Response(200, json=booking_event(status="cancelled")),
    ],
)
def test_get_booking_only_returns_live_agent_bookings(answer: httpx.Response) -> None:
    assert make_calendar(lambda request: answer).get_booking("evt1") is None


def test_get_booking() -> None:
    booking = make_calendar(lambda r: httpx.Response(200, json=booking_event())).get_booking("evt1")
    assert booking is not None
    assert booking.details == DETAILS
    assert booking.slot == SLOT


def test_find_bookings_filters_on_the_phone_property() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"items": [booking_event()]})

    bookings = make_calendar(handler).find_bookings(PHONE, at(5, 12))

    assert [booking.id for booking in bookings] == ["evt1"]
    assert requests[0].url.params["privateExtendedProperty"] == f"vba_phone={PHONE}"
    assert requests[0].url.params["timeMin"] == "2027-01-05T12:00:00+01:00"


def test_move_booking_patches_only_the_times() -> None:
    new_slot = Interval(at(7, 14), at(7, 15))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        patch = json.loads(request.content)
        assert set(patch) == {"start", "end"}
        return httpx.Response(200, json={**booking_event(), **patch})

    assert make_calendar(handler).move_booking("evt1", new_slot).slot == new_slot


@pytest.mark.parametrize(("status", "expected"), [(204, True), (404, False), (410, False)])
def test_cancel_booking(status: int, expected: bool) -> None:
    calendar = make_calendar(lambda request: httpx.Response(status))
    assert calendar.cancel_booking("evt1") is expected


# --- Google: failures -----------------------------------------------------------


def test_http_error_becomes_calendar_error_without_leaking_the_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "internal detail"}})

    with pytest.raises(CalendarError) as caught:
        make_calendar(handler).create_booking(DETAILS, SLOT)
    assert "403" in str(caught.value)
    assert "internal detail" not in str(caught.value)


def test_network_failure_becomes_calendar_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    with pytest.raises(CalendarError, match="unreachable"):
        make_calendar(handler).get_booking("evt1")


def test_malformed_answer_becomes_calendar_error() -> None:
    calendar = make_calendar(lambda request: httpx.Response(200, content=b"<html>oops</html>"))
    with pytest.raises(CalendarError, match="unexpected answer"):
        calendar.get_booking("evt1")


class FakeCredentials(google.auth.credentials.Credentials):  # type: ignore[misc]
    def __init__(self) -> None:
        super().__init__()  # type: ignore[no-untyped-call]
        self.refresh_count = 0

    def refresh(self, request: object) -> None:
        self.refresh_count += 1
        self.token = f"token-{self.refresh_count}"


def test_auth_refreshes_once_then_reuses_the_token() -> None:
    credentials = FakeCredentials()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={})

    http = httpx.Client(auth=GoogleAuth(credentials), transport=httpx.MockTransport(handler))
    http.get("https://example.test/a")
    http.get("https://example.test/b")

    assert seen == ["Bearer token-1", "Bearer token-1"]
    assert credentials.refresh_count == 1


def test_key_file_from_settings_is_loaded_explicitly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Regression: the path written in .env was ignored, and google-auth fell
    # back to the developer's own gcloud login (403 "insufficient scopes").
    # A path that does not exist must therefore fail loudly, not fall back.
    missing = str(tmp_path / "no-such-key.json")
    with pytest.raises(FileNotFoundError):
        load_credentials(missing)

    monkeypatch.setenv("CALENDAR_BACKEND", "google")
    monkeypatch.setenv("GOOGLE_BOOKING_CALENDAR_ID", BOOKING_CALENDAR)
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", missing)
    settings = Settings(_env_file=None)
    assert settings.google_application_credentials == missing
    with pytest.raises(FileNotFoundError):
        build_calendar(settings, RULES)


# --- In-memory calendar ---------------------------------------------------------


def test_memory_calendar_round_trip() -> None:
    calendar = InMemoryCalendar(external_busy=[Interval(at(6, 14), at(6, 15))])
    booking = calendar.create_booking(DETAILS, SLOT)

    assert calendar.busy_intervals(WINDOW) == [SLOT, Interval(at(6, 14), at(6, 15))]
    assert calendar.busy_intervals(WINDOW, ignore_booking_id=booking.id) == [
        Interval(at(6, 14), at(6, 15))
    ]
    assert calendar.find_bookings(PHONE, at(6, 9)) == [booking]
    assert calendar.find_bookings(PHONE, at(6, 12)) == []  # already over
    assert calendar.find_bookings("+33700000000", at(6, 9)) == []

    moved = calendar.move_booking(booking.id, Interval(at(7, 9), at(7, 10)))
    assert calendar.get_booking(booking.id) == moved
    assert calendar.cancel_booking(booking.id) is True
    assert calendar.cancel_booking(booking.id) is False
    assert calendar.get_booking(booking.id) is None


def test_memory_calendar_can_simulate_an_outage() -> None:
    calendar = InMemoryCalendar()
    calendar.unavailable = True
    with pytest.raises(CalendarError):
        calendar.busy_intervals(WINDOW)
