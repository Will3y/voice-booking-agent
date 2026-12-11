"""In-memory calendar: used by the tests, the local demo and the evaluation.

Selected with CALENDAR_BACKEND=memory. It needs no Google account, and it
behaves like the real client from the tools' point of view.
"""

import itertools
from collections.abc import Iterable
from dataclasses import replace
from datetime import date, datetime

from app.calendar.base import Booking, BookingDetails, CalendarError
from app.calendar.slots import Interval


class InMemoryCalendar:
    def __init__(self, external_busy: Iterable[Interval] = ()) -> None:
        # Events the agent did not create (personal calendar, manual entries).
        self.external_busy: list[Interval] = list(external_busy)
        # Set to True to simulate a Google outage in tests.
        self.unavailable = False
        self.notes: list[tuple[date, str, str]] = []
        self._bookings: dict[str, Booking] = {}
        self._ids = itertools.count(1)

    def busy_intervals(
        self, window: Interval, *, ignore_booking_id: str | None = None
    ) -> list[Interval]:
        self._check_available()
        periods = [
            booking.slot for booking in self._bookings.values() if booking.id != ignore_booking_id
        ]
        periods += self.external_busy
        return sorted(
            (period for period in periods if period.overlaps(window)),
            key=lambda period: period.start,
        )

    def create_booking(self, details: BookingDetails, slot: Interval) -> Booking:
        self._check_available()
        booking = Booking(id=f"mem-{next(self._ids)}", slot=slot, details=details)
        self._bookings[booking.id] = booking
        return booking

    def get_booking(self, booking_id: str) -> Booking | None:
        self._check_available()
        return self._bookings.get(booking_id)

    def find_bookings(self, phone: str, after: datetime) -> list[Booking]:
        self._check_available()
        matches = [
            booking
            for booking in self._bookings.values()
            if booking.details.phone == phone and booking.slot.end > after
        ]
        return sorted(matches, key=lambda booking: booking.slot.start)

    def move_booking(self, booking_id: str, slot: Interval) -> Booking:
        self._check_available()
        current = self._bookings.get(booking_id)
        if current is None:
            raise CalendarError(f"booking {booking_id} not found")
        # dataclasses.replace: copy with some fields changed, like {...current, slot}.
        moved = replace(current, slot=slot)
        self._bookings[booking_id] = moved
        return moved

    def cancel_booking(self, booking_id: str) -> bool:
        self._check_available()
        return self._bookings.pop(booking_id, None) is not None

    def add_note(self, title: str, body: str, day: date) -> None:
        self._check_available()
        self.notes.append((day, title, body))

    def _check_available(self) -> None:
        if self.unavailable:
            raise CalendarError("calendar unavailable")
