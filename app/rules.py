"""Business rules: opening hours, service types, travel buffer, service area.

Everything here is pure: no network, no clock. Functions that depend on the
current time take `now` as an argument, so tests pass a fixed date instead of
mocking the system clock (the Python counterpart of avoiding `Date.now()` inside
business logic).
"""

from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

# date.weekday() returns 0 for Monday ... 6 for Sunday.
_WEEKDAY_NAMES: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class Period(StrEnum):
    """Half-day preference a caller can express.

    A StrEnum member *is* a string (`Period.MORNING == "morning"`), so it
    serialises to JSON as-is, like a TS string-literal union with runtime values.
    """

    MORNING = "morning"
    AFTERNOON = "afternoon"


class SlotRejection(StrEnum):
    """Why a requested start time cannot be booked."""

    NOT_A_WORKING_DAY = "not_a_working_day"
    OUTSIDE_WORKING_HOURS = "outside_working_hours"
    OFF_GRID = "off_grid"
    TOO_SOON = "too_soon"
    TOO_FAR = "too_far"
    CONFLICT = "conflict"


class ServiceType(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = Field(min_length=1)
    duration_minutes: int = Field(gt=0)

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.duration_minutes)


class BusinessRules(BaseModel):
    """The whole rule set, loaded once from `config/rules.yaml`.

    `frozen=True` makes instances immutable (assigning a field raises), and
    `extra="forbid"` turns a typo in the YAML into a startup error instead of a
    silently ignored key.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    timezone: str = "Europe/Paris"
    working_days: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat")
    opening_time: time = time(9, 0)
    closing_time: time = time(18, 0)
    afternoon_starts_at: time = time(12, 0)
    min_notice_hours: int = Field(default=24, ge=0)
    travel_buffer_minutes: int = Field(default=30, ge=0)
    slot_step_minutes: int = Field(default=30, gt=0)
    search_horizon_days: int = Field(default=14, gt=0)
    max_slots: int = Field(default=3, ge=1, le=5)
    service_types: dict[str, ServiceType] = Field(min_length=1)
    postal_codes: frozenset[str] = Field(min_length=1)

    @field_validator("timezone")
    @classmethod
    def _timezone_exists(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone: {value!r}") from exc
        return value

    @field_validator("postal_codes", mode="before")
    @classmethod
    def _postal_codes_as_strings(cls, value: object) -> object:
        # An unquoted 77240 in YAML arrives as an int: accept it.
        if isinstance(value, list | tuple | set | frozenset):
            return [str(item) for item in value]
        return value

    @field_validator("postal_codes")
    @classmethod
    def _postal_codes_are_valid(cls, value: frozenset[str]) -> frozenset[str]:
        invalid = sorted(code for code in value if normalize_postal_code(code) != code)
        if invalid:
            raise ValueError(f"postal codes must be 5 digits: {invalid}")
        return value

    @model_validator(mode="after")
    def _hours_are_consistent(self) -> Self:
        if self.opening_time >= self.closing_time:
            raise ValueError("opening_time must be before closing_time")
        day_length = _minutes(self.closing_time) - _minutes(self.opening_time)
        for key, service in self.service_types.items():
            if service.duration_minutes > day_length:
                raise ValueError(f"service {key!r} does not fit in a working day")
        return self

    # --- Derived values -------------------------------------------------

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)  # ZoneInfo caches instances per key

    @property
    def travel_buffer(self) -> timedelta:
        return timedelta(minutes=self.travel_buffer_minutes)

    @property
    def slot_step(self) -> timedelta:
        return timedelta(minutes=self.slot_step_minutes)

    # --- Service area ---------------------------------------------------

    def is_in_service_area(self, postal_code: str) -> bool:
        return normalize_postal_code(postal_code) in self.postal_codes

    # --- Time rules -----------------------------------------------------

    def is_working_day(self, day: date) -> bool:
        return _WEEKDAY_NAMES[day.weekday()] in self.working_days

    def period_of(self, start: datetime) -> Period:
        local = start.astimezone(self.tz)
        return Period.MORNING if local.time() < self.afternoon_starts_at else Period.AFTERNOON

    def earliest_start(self, now: datetime) -> datetime:
        """First instant an appointment may start, given the minimum notice.

        The addition is done in UTC on purpose. Adding a timedelta to a
        Europe/Paris datetime moves the wall clock, so "now + 24 h" across a
        daylight-saving change would really be 23 or 25 hours later.
        """
        return (now.astimezone(UTC) + timedelta(hours=self.min_notice_hours)).astimezone(self.tz)

    def last_bookable_day(self, now: datetime) -> date:
        return now.astimezone(self.tz).date() + timedelta(days=self.search_horizon_days)

    def working_hours(self, day: date) -> tuple[datetime, datetime]:
        """Opening and closing instants of a given day, timezone-aware."""
        return (
            datetime.combine(day, self.opening_time, tzinfo=self.tz),
            datetime.combine(day, self.closing_time, tzinfo=self.tz),
        )

    def check_slot(
        self, start: datetime, duration: timedelta, now: datetime
    ) -> SlotRejection | None:
        """Check a start time against the static rules (not against the calendar).

        Returns None when the slot is acceptable, otherwise the first rule broken.
        """
        local = start.astimezone(self.tz)
        if not self.is_working_day(local.date()):
            return SlotRejection.NOT_A_WORKING_DAY
        opening, closing = self.working_hours(local.date())
        if local < opening or local + duration > closing:
            return SlotRejection.OUTSIDE_WORKING_HOURS
        if (local - opening) % self.slot_step:
            return SlotRejection.OFF_GRID
        if local < self.earliest_start(now):
            return SlotRejection.TOO_SOON
        if local.date() > self.last_bookable_day(now):
            return SlotRejection.TOO_FAR
        return None


def normalize_postal_code(raw: str) -> str | None:
    """Keep the digits of a spoken or typed postal code; None if it is not 5 digits.

    Speech-to-text may produce "77 240" or "77240." for the same code.
    """
    digits = "".join(char for char in raw if char.isdigit())
    return digits if len(digits) == 5 else None


def load_rules(path: Path) -> BusinessRules:
    with path.open(encoding="utf-8") as file:
        raw = yaml.safe_load(file)
    return BusinessRules.model_validate(raw)


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute
