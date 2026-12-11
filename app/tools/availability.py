"""get_available_slots: up to three free slots for a type of intervention."""

from datetime import date, datetime, time, timedelta
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.calendar.slots import Interval, find_slots
from app.deps import CalendarDep, NowDep, RulesDep
from app.rules import BusinessRules, Period
from app.speech import spoken_date
from app.tools.common import SlotOut, ToolInput, require_service, slot_out

router = APIRouter()


class GetAvailableSlotsInput(ToolInput):
    service_type: str
    preferred_day: date | None = None
    preferred_period: Period | None = None


class GetAvailableSlotsResult(BaseModel):
    ok: Literal[True] = True
    service: str
    duration_minutes: int
    today: str
    slots: list[SlotOut]
    # False when the slots do not match the requested day or period.
    matches_preference: bool
    note: str | None = None


@router.post("/get_available_slots", response_model_exclude_none=True)
def get_available_slots(
    payload: GetAvailableSlotsInput, rules: RulesDep, calendar: CalendarDep, now: NowDep
) -> GetAvailableSlotsResult:
    service = require_service(rules, payload.service_type)
    day, period = payload.preferred_day, payload.preferred_period

    # One calendar read covers the whole search horizon; the fallbacks below
    # reuse it instead of querying Google again.
    busy = calendar.busy_intervals(_search_window(rules, now))

    slots = find_slots(rules, service.duration, busy, now, preferred_day=day, period=period)
    matches = True
    note: str | None = None
    if not slots and (day is not None or period is not None):
        matches = False
        # Nearest alternatives: same half-day from that day on, then anything.
        slots = find_slots(rules, service.duration, busy, now, earliest_day=day, period=period)
        if not slots:
            slots = find_slots(rules, service.duration, busy, now)
        if slots:
            wanted = f"le {spoken_date(day)}" if day is not None else "sur cette demi-journée"
            note = f"Aucun créneau {wanted}. Voici les créneaux les plus proches."
    if not slots:
        note = (
            f"Aucun créneau disponible dans les {rules.search_horizon_days} prochains jours. "
            "Proposez de laisser un message."
        )

    return GetAvailableSlotsResult(
        service=service.label,
        duration_minutes=service.duration_minutes,
        today=spoken_date(now.astimezone(rules.tz).date()),
        slots=[slot_out(slot, rules) for slot in slots],
        matches_preference=matches,
        note=note,
    )


def _search_window(rules: BusinessRules, now: datetime) -> Interval:
    last_day = rules.last_bookable_day(now) + timedelta(days=1)
    return Interval(now, datetime.combine(last_day, time.min, tzinfo=rules.tz))
