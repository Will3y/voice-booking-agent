"""create_booking, find_booking, reschedule_booking, cancel_booking."""

import logging
import threading
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from app.calendar.base import Booking, BookingDetails
from app.calendar.slots import Interval, validate_slot
from app.deps import CalendarDep, NowDep, RulesDep, SessionDep
from app.models import BookingEvent
from app.phone import normalize_phone, spoken_phone
from app.rules import BusinessRules, normalize_postal_code
from app.speech import spoken_datetime
from app.tools.common import (
    ToolError,
    ToolInput,
    day_window,
    localize,
    require_service,
    slot_rejected,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Serialises "check the calendar, then write" so two calls handled by this
# process cannot both see the same slot as free. It does not protect against
# another process: the service is meant to run as a single instance.
_calendar_write_lock = threading.Lock()


class BookingOut(BaseModel):
    booking_id: str
    start: datetime
    label: str  # "mardi 5 janvier à 10 h 30"
    service: str


class CreateBookingInput(ToolInput):
    name: str = Field(max_length=100)
    phone: str = Field(max_length=30)
    address: str = Field(max_length=200)
    postal_code: str = Field(max_length=10)
    service_type: str
    start: datetime


class CreateBookingResult(BaseModel):
    ok: Literal[True] = True
    booking: BookingOut
    phone_spoken: str
    # True when this exact booking already existed (the tool was called twice).
    already_booked: bool = False
    message: str


class FindBookingInput(ToolInput):
    phone: str = Field(max_length=30)


class FindBookingResult(BaseModel):
    ok: Literal[True] = True
    bookings: list[BookingOut]


class RescheduleBookingInput(ToolInput):
    booking_id: str = Field(max_length=1024)
    new_start: datetime


class RescheduleBookingResult(BaseModel):
    ok: Literal[True] = True
    booking: BookingOut
    previous_label: str
    message: str


class CancelBookingInput(ToolInput):
    booking_id: str = Field(max_length=1024)


class CancelBookingResult(BaseModel):
    ok: Literal[True] = True
    cancelled_label: str
    message: str


@router.post("/create_booking")
def create_booking(
    payload: CreateBookingInput,
    rules: RulesDep,
    calendar: CalendarDep,
    session: SessionDep,
    now: NowDep,
) -> CreateBookingResult:
    phone = _require_phone(payload.phone)
    postal_code = normalize_postal_code(payload.postal_code)
    if postal_code is None or not rules.is_in_service_area(postal_code):
        raise ToolError(
            "outside_service_area",
            "Cette adresse est hors zone d'intervention. Proposez de laisser un message.",
        )
    service = require_service(rules, payload.service_type)
    start = localize(payload.start, rules)

    with _calendar_write_lock:
        # Idempotence: if the same request already went through (the agent
        # retried after a timeout), answer with the existing booking.
        for existing in calendar.find_bookings(phone, now):
            if existing.slot.start == start and existing.details.service_type == (
                payload.service_type
            ):
                return _created(existing, rules, already_booked=True)

        # The slot was free when it was offered; check again now, because the
        # calendar may have changed while the caller was talking.
        busy = calendar.busy_intervals(day_window(start, rules))
        rejection = validate_slot(rules, start, service.duration, busy, now)
        if rejection is not None:
            raise slot_rejected(rejection)

        booking = calendar.create_booking(
            BookingDetails(
                name=payload.name,
                phone=phone,
                address=payload.address,
                postal_code=postal_code,
                service_type=payload.service_type,
                service_label=service.label,
            ),
            Interval(start, start + service.duration),
        )

    _record(session, "created", booking, payload.conversation_id)
    return _created(booking, rules, already_booked=False)


@router.post("/find_booking")
def find_booking(
    payload: FindBookingInput, rules: RulesDep, calendar: CalendarDep, now: NowDep
) -> FindBookingResult:
    phone = _require_phone(payload.phone)
    bookings = calendar.find_bookings(phone, now)
    if not bookings:
        raise ToolError(
            "no_booking_found",
            "Aucun rendez-vous à venir pour ce numéro. Vérifiez le numéro avec l'appelant.",
        )
    # Only what is needed to identify the appointment out loud: no address.
    return FindBookingResult(bookings=[_booking_out(booking, rules) for booking in bookings])


@router.post("/reschedule_booking")
def reschedule_booking(
    payload: RescheduleBookingInput,
    rules: RulesDep,
    calendar: CalendarDep,
    session: SessionDep,
    now: NowDep,
) -> RescheduleBookingResult:
    new_start = localize(payload.new_start, rules)

    with _calendar_write_lock:
        booking = _require_booking(calendar.get_booking(payload.booking_id))
        if booking.slot.start <= now:
            raise ToolError(
                "booking_in_the_past",
                "Ce rendez-vous est déjà passé ou en cours. Proposez de laisser un message.",
            )
        duration = booking.slot.end - booking.slot.start
        # The booking being moved must not conflict with itself.
        busy = calendar.busy_intervals(day_window(new_start, rules), ignore_booking_id=booking.id)
        rejection = validate_slot(rules, new_start, duration, busy, now)
        if rejection is not None:
            raise slot_rejected(rejection)
        moved = calendar.move_booking(booking.id, Interval(new_start, new_start + duration))

    _record(session, "rescheduled", moved, payload.conversation_id)
    out = _booking_out(moved, rules)
    return RescheduleBookingResult(
        booking=out,
        previous_label=spoken_datetime(booking.slot.start.astimezone(rules.tz)),
        message=f"Rendez-vous déplacé au {out.label}.",
    )


@router.post("/cancel_booking")
def cancel_booking(
    payload: CancelBookingInput, rules: RulesDep, calendar: CalendarDep, session: SessionDep
) -> CancelBookingResult:
    with _calendar_write_lock:
        booking = _require_booking(calendar.get_booking(payload.booking_id))
        calendar.cancel_booking(booking.id)

    _record(session, "cancelled", booking, payload.conversation_id)
    label = spoken_datetime(booking.slot.start.astimezone(rules.tz))
    return CancelBookingResult(cancelled_label=label, message=f"Rendez-vous du {label} annulé.")


def _require_phone(raw: str) -> str:
    phone = normalize_phone(raw)
    if phone is None:
        raise ToolError(
            "invalid_phone",
            "Numéro de téléphone invalide. Redemandez-le chiffre par chiffre.",
        )
    return phone


def _require_booking(booking: Booking | None) -> Booking:
    if booking is None:
        raise ToolError(
            "booking_not_found",
            "Rendez-vous introuvable. Utilisez find_booking avec le numéro de téléphone.",
        )
    return booking


def _booking_out(booking: Booking, rules: BusinessRules) -> BookingOut:
    start = booking.slot.start.astimezone(rules.tz)
    return BookingOut(
        booking_id=booking.id,
        start=start,
        label=spoken_datetime(start),
        service=booking.details.service_label,
    )


def _created(
    booking: Booking, rules: BusinessRules, *, already_booked: bool
) -> CreateBookingResult:
    out = _booking_out(booking, rules)
    return CreateBookingResult(
        booking=out,
        phone_spoken=spoken_phone(booking.details.phone),
        already_booked=already_booked,
        message=f"Rendez-vous confirmé : {out.service}, {out.label}.",
    )


def _record(session: Session, action: str, booking: Booking, conversation_id: str | None) -> None:
    """Write one audit line. Never fails the tool: the calendar is already updated."""
    try:
        session.add(
            BookingEvent(
                action=action,
                booking_id=booking.id,
                service_type=booking.details.service_type,
                # SQLite has no timezone-aware type: store UTC.
                start=booking.slot.start.astimezone(UTC),
                conversation_id=conversation_id,
            )
        )
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        logger.exception("could not record booking event %s", action)
