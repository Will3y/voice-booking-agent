"""Google Calendar client: direct calls to the REST API v3 with httpx.

Why not `google-api-python-client`? It builds its methods at runtime from a
discovery document, so nothing is typed, and it brings its own HTTP stack. The
five endpoints used here are plain JSON over HTTPS; calling them with httpx
keeps the code typed, small and easy to test with `httpx.MockTransport`.
`google-auth` is only used to obtain the access token.

Two kinds of calendars are involved:
- the booking calendar, where the agent reads and writes its own events;
- optional "busy" calendars (a personal agenda), shared as free/busy only and
  queried through the freeBusy endpoint, so the agent never sees their content.
"""

import datetime as dt
import threading
from collections.abc import Generator, Iterator, Sequence
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import google.auth
import google.auth.credentials
import google.auth.transport.requests
import httpx
from google.oauth2 import service_account
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.calendar.base import Booking, BookingDetails, CalendarError
from app.calendar.slots import Interval

API_BASE_URL = "https://www.googleapis.com/calendar/v3"

# Least privilege: manage events, and read availability. No access to
# calendar settings or sharing.
SCOPES = (
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.freebusy",
)

# Private extended properties are invisible in the Google Calendar UI and can
# be used as a search filter. They are how the agent recognises its own events
# and finds them by phone number.
_PROP_MARKER = "vba_booking"
_PROP_NOTE_MARKER = "vba_message"
_PROP_PHONE = "vba_phone"
_PROP_NAME = "vba_name"
_PROP_ADDRESS = "vba_address"
_PROP_POSTAL_CODE = "vba_postal_code"
_PROP_SERVICE_TYPE = "vba_service_type"
_PROP_SERVICE_LABEL = "vba_service_label"


class GoogleAuth(httpx.Auth):
    """Adds a Google access token to each request, refreshing it when expired.

    `httpx.Auth` is httpx's hook for this, the role an axios request
    interceptor plays in JS. `auth_flow` is a generator: it yields the request
    to send and could inspect the response to retry.
    """

    def __init__(self, credentials: google.auth.credentials.Credentials) -> None:
        self._credentials = credentials
        self._lock = threading.Lock()

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        # Routes run in a thread pool, so two requests may hit an expired token
        # at the same time: the lock makes sure only one of them refreshes it.
        with self._lock:
            if not self._credentials.valid:
                self._credentials.refresh(google.auth.transport.requests.Request())  # type: ignore[no-untyped-call]
        request.headers["Authorization"] = f"Bearer {self._credentials.token}"
        yield request


def load_credentials(key_file: str) -> google.auth.credentials.Credentials:
    """Credentials of the service account that the calendars are shared with.

    With a key file (local runs), the file is loaded explicitly. Without one
    (Cloud Run), Application Default Credentials give the identity attached to
    the service, so no key file is ever deployed.

    The explicit load matters: falling back to ADC on a developer machine would
    silently pick up the developer's own `gcloud` login, which has neither the
    calendar scopes nor access to the shared calendar.
    """
    credentials: google.auth.credentials.Credentials
    if key_file:
        credentials = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
            key_file, scopes=SCOPES
        )
    else:
        credentials, _project = google.auth.default(scopes=SCOPES)
    return credentials


def build_http_client(key_file: str = "") -> httpx.Client:
    return httpx.Client(
        base_url=API_BASE_URL, auth=GoogleAuth(load_credentials(key_file)), timeout=10.0
    )


# --- Shapes of the Google payloads we read ----------------------------------
# Pydantic models parse and validate the JSON at the boundary; unknown fields
# are ignored. `alias` maps Google's camelCase to Python's snake_case.


class _EventTime(BaseModel):
    date_time: dt.datetime | None = Field(default=None, alias="dateTime")
    date: dt.date | None = None  # set instead of dateTime for all-day events


class _ExtendedProperties(BaseModel):
    private: dict[str, str] = {}


class _Event(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    status: str = "confirmed"
    transparency: str = "opaque"  # "transparent" means the event does not block time
    start: _EventTime | None = None
    end: _EventTime | None = None
    extended_properties: _ExtendedProperties = Field(
        default_factory=_ExtendedProperties, alias="extendedProperties"
    )


class _EventList(BaseModel):
    items: list[_Event] = []
    next_page_token: str | None = Field(default=None, alias="nextPageToken")


class _BusyPeriod(BaseModel):
    start: dt.datetime
    end: dt.datetime


class _FreeBusyCalendar(BaseModel):
    busy: list[_BusyPeriod] = []
    errors: list[dict[str, Any]] = []


class _FreeBusyResponse(BaseModel):
    calendars: dict[str, _FreeBusyCalendar] = {}


class GoogleCalendar:
    def __init__(
        self,
        http: httpx.Client,
        booking_calendar_id: str,
        busy_calendar_ids: Sequence[str],
        tz: ZoneInfo,
    ) -> None:
        if not booking_calendar_id:
            raise ValueError("GOOGLE_BOOKING_CALENDAR_ID is required with CALENDAR_BACKEND=google")
        self._http = http
        self._calendar_id = booking_calendar_id
        # The booking calendar is read through its events, not through freeBusy.
        self._busy_calendar_ids = [cid for cid in busy_calendar_ids if cid != booking_calendar_id]
        self._tz = tz

    # --- CalendarClient -------------------------------------------------

    def busy_intervals(
        self, window: Interval, *, ignore_booking_id: str | None = None
    ) -> list[Interval]:
        periods: list[Interval] = []
        params = {"timeMin": window.start.isoformat(), "timeMax": window.end.isoformat()}
        for event in self._list_events(params):
            if event.id == ignore_booking_id or event.transparency == "transparent":
                continue
            interval = self._event_interval(event)
            if interval is not None:
                periods.append(interval)
        periods += self._free_busy(window)
        return sorted(periods, key=lambda period: period.start)

    def create_booking(self, details: BookingDetails, slot: Interval) -> Booking:
        body = {
            "summary": f"{details.service_label.capitalize()} - {details.name}",
            "location": f"{details.address}, {details.postal_code}",
            "description": (
                f"Client : {details.name}\n"
                f"Téléphone : {details.phone}\n"
                f"Intervention : {details.service_label}\n"
                "Rendez-vous pris par l'agent vocal."
            ),
            **self._time_fields(slot),
            "extendedProperties": {
                "private": {
                    _PROP_MARKER: "1",
                    _PROP_PHONE: details.phone,
                    _PROP_NAME: details.name,
                    _PROP_ADDRESS: details.address,
                    _PROP_POSTAL_CODE: details.postal_code,
                    _PROP_SERVICE_TYPE: details.service_type,
                    _PROP_SERVICE_LABEL: details.service_label,
                }
            },
        }
        response = self._request("POST", self._events_path(), json=body)
        booking = self._to_booking(self._parse(_Event, response))
        if booking is None:
            raise CalendarError("Google returned an event that is not a valid booking")
        return booking

    def get_booking(self, booking_id: str) -> Booking | None:
        response = self._request("GET", self._events_path(booking_id), accept=(404,))
        if response.status_code == 404:
            return None
        return self._to_booking(self._parse(_Event, response))

    def find_bookings(self, phone: str, after: dt.datetime) -> list[Booking]:
        params = {
            "timeMin": after.isoformat(),
            "privateExtendedProperty": f"{_PROP_PHONE}={phone}",
        }
        bookings = [self._to_booking(event) for event in self._list_events(params)]
        return [booking for booking in bookings if booking is not None]

    def move_booking(self, booking_id: str, slot: Interval) -> Booking:
        response = self._request(
            "PATCH", self._events_path(booking_id), json=self._time_fields(slot)
        )
        booking = self._to_booking(self._parse(_Event, response))
        if booking is None:
            raise CalendarError(f"event {booking_id} is not a booking made by the agent")
        return booking

    def cancel_booking(self, booking_id: str) -> bool:
        # 404: unknown id. 410: the event was already deleted.
        response = self._request("DELETE", self._events_path(booking_id), accept=(404, 410))
        return response.status_code not in (404, 410)

    def add_note(self, title: str, body: str, day: dt.date) -> None:
        # An all-day event marked "transparent": visible at the top of the day,
        # but it does not count as busy time, so it never hides a free slot.
        note = {
            "summary": title,
            "description": body,
            "start": {"date": day.isoformat()},
            "end": {"date": (day + dt.timedelta(days=1)).isoformat()},
            "transparency": "transparent",
            "extendedProperties": {"private": {_PROP_NOTE_MARKER: "1"}},
        }
        self._request("POST", self._events_path(), json=note)

    # --- Google API helpers ---------------------------------------------

    def _events_path(self, event_id: str | None = None) -> str:
        # httpx does not escape path segments; calendar ids contain "@" and
        # sometimes "#", so they are quoted explicitly.
        path = f"/calendars/{_quote(self._calendar_id)}/events"
        return path if event_id is None else f"{path}/{_quote(event_id)}"

    def _time_fields(self, slot: Interval) -> dict[str, Any]:
        timezone = self._tz.key
        return {
            "start": {"dateTime": slot.start.isoformat(), "timeZone": timezone},
            "end": {"dateTime": slot.end.isoformat(), "timeZone": timezone},
        }

    def _list_events(self, params: dict[str, str]) -> Iterator[_Event]:
        """Yield the non-cancelled events matching `params`, following pagination."""
        query = {**params, "singleEvents": "true", "orderBy": "startTime", "maxResults": "250"}
        while True:
            response = self._request("GET", self._events_path(), params=query)
            page = self._parse(_EventList, response)
            yield from (event for event in page.items if event.status != "cancelled")
            if page.next_page_token is None:
                return
            query["pageToken"] = page.next_page_token

    def _free_busy(self, window: Interval) -> list[Interval]:
        if not self._busy_calendar_ids:
            return []
        body = {
            "timeMin": window.start.isoformat(),
            "timeMax": window.end.isoformat(),
            "timeZone": self._tz.key,
            "items": [{"id": calendar_id} for calendar_id in self._busy_calendar_ids],
        }
        result = self._parse(_FreeBusyResponse, self._request("POST", "/freeBusy", json=body))
        periods: list[Interval] = []
        for calendar_id in self._busy_calendar_ids:
            calendar = result.calendars.get(calendar_id)
            # A calendar that is not shared with the service account comes back
            # as an error entry with no busy periods. Treating that as "free"
            # would let the agent double-book, so it is a hard failure.
            if calendar is None or calendar.errors:
                raise CalendarError(f"cannot read availability of calendar {calendar_id}")
            periods += [
                Interval(period.start, period.end)
                for period in calendar.busy
                if period.end > period.start
            ]
        return periods

    def _event_interval(self, event: _Event) -> Interval | None:
        if event.start is None or event.end is None:
            return None
        start = self._instant(event.start)
        end = self._instant(event.end)
        if start is None or end is None or end <= start:
            return None
        return Interval(start, end)

    def _instant(self, value: _EventTime) -> dt.datetime | None:
        if value.date_time is not None:
            # A "floating" time without offset is expressed in the calendar's zone.
            if value.date_time.tzinfo is None:
                return value.date_time.replace(tzinfo=self._tz)
            return value.date_time
        if value.date is not None:
            # All-day event: from midnight to midnight (the end date is exclusive).
            return dt.datetime.combine(value.date, dt.time.min, tzinfo=self._tz)
        return None

    def _to_booking(self, event: _Event) -> Booking | None:
        """Convert an event to a Booking, or None if the agent did not create it."""
        props = event.extended_properties.private
        interval = self._event_interval(event)
        if props.get(_PROP_MARKER) != "1" or event.status == "cancelled" or interval is None:
            return None
        return Booking(
            id=event.id,
            slot=Interval(interval.start.astimezone(self._tz), interval.end.astimezone(self._tz)),
            details=BookingDetails(
                name=props.get(_PROP_NAME, ""),
                phone=props.get(_PROP_PHONE, ""),
                address=props.get(_PROP_ADDRESS, ""),
                postal_code=props.get(_PROP_POSTAL_CODE, ""),
                service_type=props.get(_PROP_SERVICE_TYPE, ""),
                service_label=props.get(_PROP_SERVICE_LABEL, ""),
            ),
        )

    def _request(
        self, method: str, path: str, *, accept: tuple[int, ...] = (), **kwargs: Any
    ) -> httpx.Response:
        """Send a request; any failure becomes a CalendarError.

        `accept` lists error statuses the caller handles itself (e.g. 404).
        The Google error body is deliberately not included in the message: it
        may end up in a tool answer read by the LLM.
        """
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise CalendarError(f"Google Calendar unreachable: {type(exc).__name__}") from exc
        if response.is_error and response.status_code not in accept:
            raise CalendarError(f"Google Calendar answered {response.status_code} on {method}")
        return response

    @staticmethod
    def _parse[ModelT: BaseModel](model: type[ModelT], response: httpx.Response) -> ModelT:
        # `[ModelT: BaseModel]` is the Python 3.12 generic syntax, the same idea
        # as `<T extends BaseModel>(model: new () => T): T` in TypeScript.
        try:
            return model.model_validate_json(response.content)
        except ValidationError as exc:
            raise CalendarError("unexpected answer from Google Calendar") from exc


def _quote(segment: str) -> str:
    return quote(segment, safe="")
