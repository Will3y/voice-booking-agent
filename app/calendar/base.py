"""What the rest of the app needs from a calendar, independent of Google."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from app.calendar.slots import Interval


class CalendarError(Exception):
    """The calendar could not be read or written (network, quota, permissions)."""


@dataclass(frozen=True, slots=True)
class BookingDetails:
    name: str
    phone: str  # normalised, e.g. "+33612345678"
    address: str
    postal_code: str
    service_type: str  # key of the service in the rules, e.g. "installation_simple"
    service_label: str  # human label, e.g. "installation simple"


@dataclass(frozen=True, slots=True)
class Booking:
    id: str
    slot: Interval
    details: BookingDetails


class CalendarClient(Protocol):
    """Interface implemented by the Google client and by the in-memory one.

    A Protocol is Python's structural typing, the closest thing to a TS
    interface: a class does not inherit from it or declare that it implements
    it. mypy accepts any object that has these methods with these signatures.

    The calendar is the source of truth for bookings: `Booking.id` is the id of
    the calendar event, and nothing about a booking is stored anywhere else.
    """

    def busy_intervals(
        self, window: Interval, *, ignore_booking_id: str | None = None
    ) -> list[Interval]:
        """Busy periods overlapping `window`, across every calendar that counts.

        `ignore_booking_id` leaves one booking out, so that an appointment being
        rescheduled does not conflict with itself.
        """
        ...

    def create_booking(self, details: BookingDetails, slot: Interval) -> Booking: ...

    def get_booking(self, booking_id: str) -> Booking | None:
        """Return a booking made by the agent, or None.

        None also covers events that exist but were not created by the agent:
        the agent must never be able to move or delete a personal event.
        """
        ...

    def find_bookings(self, phone: str, after: datetime) -> list[Booking]:
        """Bookings for this phone number that end after `after`, soonest first."""
        ...

    def move_booking(self, booking_id: str, slot: Interval) -> Booking: ...

    def cancel_booking(self, booking_id: str) -> bool:
        """Delete a booking. False if it did not exist (already cancelled)."""
        ...

    def add_note(self, title: str, body: str, day: date) -> None:
        """Leave a note for the calendar owner on `day`, without blocking any time.

        This is how a caller's message reaches the owner: it shows up at the
        top of the day in the agenda, on every device, with no extra service.
        """
        ...
