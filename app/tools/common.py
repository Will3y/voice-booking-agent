"""Pieces shared by every tool: input base, failure shape, small helpers.

Contract with the agent: a tool always answers HTTP 200 with a small JSON
object. Success is `{"ok": true, ...}`; anything else is
`{"ok": false, "reason": "<code>", "message": "<what to do, in French>"}`.
The LLM reads the body, not the status code, so a business refusal ("slot
taken") must not look like a transport failure. Only a bad secret gets a 401.
"""

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.calendar.slots import Interval
from app.rules import BusinessRules, ServiceType, SlotRejection
from app.speech import spoken_datetime


class ToolInput(BaseModel):
    """Base class of every tool input."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    # Filled by ElevenLabs from the `system__conversation_id` variable, never
    # by the LLM. Links what the tools did to the post-call record.
    conversation_id: str | None = Field(default=None, max_length=100)

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_missing(cls, value: object) -> object:
        # LLMs often send "" for an optional parameter they have no value for.
        if isinstance(value, str) and not value.strip():
            return None
        return value


class ToolFailure(BaseModel):
    ok: Literal[False] = False
    reason: str
    message: str


class ToolError(Exception):
    """Raise from a tool to answer `{"ok": false, ...}`; converted in app/main.py."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message = message


class SlotOut(BaseModel):
    start: datetime  # ISO 8601 with offset: the value to send back to create_booking
    label: str  # the words to say: "mardi 5 janvier à 10 h 30"


def slot_out(slot: Interval, rules: BusinessRules) -> SlotOut:
    local = slot.start.astimezone(rules.tz)
    return SlotOut(start=local, label=spoken_datetime(local))


def require_service(rules: BusinessRules, service_type: str) -> ServiceType:
    service = rules.service_types.get(service_type)
    if service is None:
        known = ", ".join(rules.service_types)
        raise ToolError(
            "unknown_service_type",
            f"Type d'intervention inconnu. Valeurs possibles : {known}.",
        )
    return service


def localize(moment: datetime, rules: BusinessRules) -> datetime:
    """Interpret a datetime sent without offset as local time, then convert to local."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=rules.tz)
    return moment.astimezone(rules.tz)


def day_window(moment: datetime, rules: BusinessRules) -> Interval:
    """The whole local day containing `moment`: what must be read to validate a slot."""
    local = moment.astimezone(rules.tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return Interval(midnight, midnight + timedelta(days=1))


_REJECTION_MESSAGES: dict[SlotRejection, str] = {
    SlotRejection.NOT_A_WORKING_DAY: "Pas d'intervention ce jour-là.",
    SlotRejection.OUTSIDE_WORKING_HOURS: "Ce créneau est en dehors des horaires d'intervention.",
    SlotRejection.OFF_GRID: "Cet horaire n'est pas un créneau proposé.",
    SlotRejection.TOO_SOON: "Ce créneau est trop proche : il faut un délai minimum.",
    SlotRejection.TOO_FAR: "Ce créneau est trop éloigné dans le temps.",
    SlotRejection.CONFLICT: "Ce créneau vient d'être pris.",
}


def slot_rejected(rejection: SlotRejection) -> ToolError:
    return ToolError(
        rejection.value,
        f"{_REJECTION_MESSAGES[rejection]} "
        "Appelez get_available_slots et proposez de nouveaux créneaux.",
    )
