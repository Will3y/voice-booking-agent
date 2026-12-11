"""Choose the calendar implementation from the settings."""

from app.calendar.base import CalendarClient
from app.calendar.memory import InMemoryCalendar
from app.config import Settings
from app.rules import BusinessRules


def build_calendar(settings: Settings, rules: BusinessRules) -> CalendarClient:
    if settings.calendar_backend == "memory":
        return InMemoryCalendar()

    # Imported here so that the in-memory mode never loads google-auth nor
    # looks for credentials.
    from app.calendar.google_client import GoogleCalendar, build_http_client

    return GoogleCalendar(
        http=build_http_client(settings.google_application_credentials),
        booking_calendar_id=settings.google_booking_calendar_id,
        busy_calendar_ids=settings.google_busy_calendar_ids,
        tz=rules.tz,
    )
