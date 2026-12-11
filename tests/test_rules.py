"""Business rules and slot computation. No network, no clock: `now` is always given."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from app.calendar.slots import Interval, find_slots, is_free, validate_slot
from app.rules import BusinessRules, Period, ServiceType, SlotRejection, load_rules

PARIS = ZoneInfo("Europe/Paris")
ONE_HOUR = timedelta(hours=1)
TWO_HOURS = timedelta(hours=2)

# January 2027: Monday 4, Tuesday 5, Wednesday 6, Thursday 7, Friday 8,
# Saturday 9, Sunday 10, Monday 11.
MON, TUE, WED, THU, FRI, SAT, SUN, NEXT_MON = 4, 5, 6, 7, 8, 9, 10, 11


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2027, 1, day, hour, minute, tzinfo=PARIS)


def busy(day: int, start_hour: int, end_hour: int) -> Interval:
    return Interval(at(day, start_hour), at(day, end_hour))


def starts(slots: list[Interval]) -> list[datetime]:
    return [slot.start for slot in slots]


NOW = at(MON, 10, 17)  # a call on Monday at 10:17


@pytest.fixture
def rules() -> BusinessRules:
    return BusinessRules(
        service_types={
            "installation_simple": ServiceType(label="installation simple", duration_minutes=60),
            "installation_complete": ServiceType(
                label="installation complète", duration_minutes=120
            ),
        },
        postal_codes=frozenset({"77240", "77176"}),
    )


# --- Service area ------------------------------------------------------------


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ("77240", True),
        ("77 240", True),  # speech-to-text often inserts a space
        ("77240.", True),
        ("75001", False),  # valid code, outside the area
        ("7724", False),  # too short
        ("", False),
    ],
)
def test_service_area(rules: BusinessRules, spoken: str, expected: bool) -> None:
    assert rules.is_in_service_area(spoken) is expected


# --- Slot search -------------------------------------------------------------


def test_first_slot_respects_the_24h_notice(rules: BusinessRules) -> None:
    slots = find_slots(rules, ONE_HOUR, [], NOW)
    # Monday 10:17 + 24 h = Tuesday 10:17, so the first grid start is 10:30.
    assert slots[0].start == at(TUE, 10, 30)
    assert slots[0].end == at(TUE, 11, 30)


def test_offers_are_spread_over_half_days(rules: BusinessRules) -> None:
    slots = find_slots(rules, ONE_HOUR, [], NOW)
    assert starts(slots) == [at(TUE, 10, 30), at(TUE, 12), at(WED, 9)]


def test_never_more_than_max_slots(rules: BusinessRules) -> None:
    assert len(find_slots(rules, ONE_HOUR, [], NOW)) == 3
    one_at_a_time = rules.model_copy(update={"max_slots": 1})
    assert len(find_slots(one_at_a_time, ONE_HOUR, [], NOW)) == 1


def test_travel_buffer_is_kept_around_busy_periods(rules: BusinessRules) -> None:
    slots = find_slots(rules, ONE_HOUR, [busy(WED, 10, 11)], NOW, preferred_day=date(2027, 1, WED))
    # 9:00-10:00 would leave no travel time before 10:00, and nothing may start
    # before 11:30. Morning is lost except 11:30; the afternoon is untouched.
    assert at(WED, 9) not in starts(slots)
    assert starts(slots)[0] == at(WED, 11, 30)


def test_slot_exactly_one_buffer_away_is_free(rules: BusinessRules) -> None:
    appointment = busy(WED, 10, 11)
    buffer = rules.travel_buffer
    assert is_free(Interval(at(WED, 8, 30), at(WED, 9, 30)), [appointment], buffer)
    assert is_free(Interval(at(WED, 11, 30), at(WED, 12, 30)), [appointment], buffer)
    assert not is_free(Interval(at(WED, 9), at(WED, 10)), [appointment], buffer)
    assert not is_free(Interval(at(WED, 11), at(WED, 12)), [appointment], buffer)


def test_long_service_must_end_before_closing(rules: BusinessRules) -> None:
    slots = find_slots(
        rules,
        TWO_HOURS,
        [],
        NOW,
        preferred_day=date(2027, 1, WED),
        period=Period.AFTERNOON,
    )
    # Only one half-day is allowed, so offers are spaced within it.
    assert starts(slots) == [at(WED, 12), at(WED, 13, 30), at(WED, 15)]
    assert all(slot.end <= at(WED, 18) for slot in slots)


def test_period_filter(rules: BusinessRules) -> None:
    mornings = find_slots(rules, ONE_HOUR, [], NOW, period=Period.MORNING)
    afternoons = find_slots(rules, ONE_HOUR, [], NOW, period=Period.AFTERNOON)
    assert all(slot.start.hour < 12 for slot in mornings)
    assert all(slot.start.hour >= 12 for slot in afternoons)
    assert starts(mornings) == [at(TUE, 10, 30), at(WED, 9), at(THU, 9)]


def test_sunday_is_skipped_and_saturday_is_open(rules: BusinessRules) -> None:
    friday_evening = at(FRI, 17)
    slots = find_slots(rules, ONE_HOUR, [], friday_evening)
    assert starts(slots) == [at(SAT, 17), at(NEXT_MON, 9), at(NEXT_MON, 12)]


def test_no_slot_on_a_fully_booked_day(rules: BusinessRules) -> None:
    slots = find_slots(rules, ONE_HOUR, [busy(WED, 9, 18)], NOW, preferred_day=date(2027, 1, WED))
    assert slots == []


def test_earliest_day_moves_the_start_of_the_search(rules: BusinessRules) -> None:
    slots = find_slots(rules, ONE_HOUR, [], NOW, earliest_day=date(2027, 1, THU))
    assert slots[0].start == at(THU, 9)


@pytest.mark.parametrize(
    "day",
    [
        date(2027, 1, MON),  # today: inside the 24 h notice
        date(2026, 12, 28),  # in the past
        date(2027, 1, SUN),  # not a working day
        date(2027, 3, 1),  # beyond the 14-day horizon
    ],
)
def test_preferred_day_that_cannot_be_served(rules: BusinessRules, day: date) -> None:
    assert find_slots(rules, ONE_HOUR, [], NOW, preferred_day=day) == []


# --- Validation right before booking ----------------------------------------


@pytest.mark.parametrize(
    ("start", "duration", "expected"),
    [
        (at(TUE, 10, 30), ONE_HOUR, None),
        (at(TUE, 10), ONE_HOUR, SlotRejection.TOO_SOON),
        (at(SUN, 10), ONE_HOUR, SlotRejection.NOT_A_WORKING_DAY),
        (at(WED, 8), ONE_HOUR, SlotRejection.OUTSIDE_WORKING_HOURS),
        (at(WED, 17, 30), ONE_HOUR, SlotRejection.OUTSIDE_WORKING_HOURS),
        (at(WED, 16), TWO_HOURS, None),
        (at(WED, 16, 30), TWO_HOURS, SlotRejection.OUTSIDE_WORKING_HOURS),
        (at(WED, 10, 15), ONE_HOUR, SlotRejection.OFF_GRID),
        (at(19, 10), ONE_HOUR, SlotRejection.TOO_FAR),  # Tuesday 19, horizon ends on the 18th
    ],
)
def test_static_rules(
    rules: BusinessRules, start: datetime, duration: timedelta, expected: SlotRejection | None
) -> None:
    assert validate_slot(rules, start, duration, [], NOW) is expected


def test_conflict_with_an_event_created_in_the_meantime(rules: BusinessRules) -> None:
    # The slot was free when offered; someone booked 10:00-11:00 before confirmation.
    taken = [busy(WED, 10, 11)]
    assert validate_slot(rules, at(WED, 10), ONE_HOUR, taken, NOW) is SlotRejection.CONFLICT
    assert validate_slot(rules, at(WED, 11), ONE_HOUR, taken, NOW) is SlotRejection.CONFLICT
    assert validate_slot(rules, at(WED, 11, 30), ONE_HOUR, taken, NOW) is None


def test_start_given_in_another_timezone_is_converted(rules: BusinessRules) -> None:
    ten_in_paris = datetime(2027, 1, WED, 9, 0, tzinfo=UTC)  # 09:00 UTC = 10:00 in Paris
    assert validate_slot(rules, ten_in_paris, ONE_HOUR, [], NOW) is None
    seven_in_paris = datetime(2027, 1, WED, 6, 0, tzinfo=UTC)
    assert (
        validate_slot(rules, seven_in_paris, ONE_HOUR, [], NOW)
        is SlotRejection.OUTSIDE_WORKING_HOURS
    )


def test_notice_is_24_real_hours_across_daylight_saving(rules: BusinessRules) -> None:
    # Clocks go forward on Sunday 28 March 2027: 24 real hours after Saturday
    # 10:00 is Sunday 11:00 on the wall clock.
    saturday = datetime(2027, 3, 27, 10, 0, tzinfo=PARIS)
    assert rules.earliest_start(saturday) == datetime(2027, 3, 28, 11, 0, tzinfo=PARIS)


def test_interval_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        Interval(datetime(2027, 1, 5, 9), datetime(2027, 1, 5, 10))  # noqa: DTZ001


# --- Rule file ---------------------------------------------------------------


def test_shipped_rules_file_is_valid() -> None:
    shipped = load_rules(Path("config/rules.yaml"))
    assert shipped.timezone == "Europe/Paris"
    assert shipped.service_types["installation_complete"].duration == TWO_HOURS
    assert shipped.is_in_service_area("77240")
    assert not shipped.is_working_day(date(2027, 1, SUN))


def _valid_rules() -> dict[str, object]:
    return {
        "service_types": {"depannage": {"label": "dépannage", "duration_minutes": 60}},
        "postal_codes": ["77240"],
    }


def test_unquoted_postal_codes_are_accepted() -> None:
    loaded = BusinessRules.model_validate(_valid_rules() | {"postal_codes": [77240]})
    assert loaded.postal_codes == frozenset({"77240"})


@pytest.mark.parametrize(
    "override",
    [
        {"opening_time": "18:00", "closing_time": "09:00"},
        {"timezone": "Europe/Cesson"},
        {"postal_codes": ["7724"]},
        {"postal_codes": []},
        {"service_types": {}},
        {"service_types": {"marathon": {"label": "marathon", "duration_minutes": 600}}},
        {"opening_hour": "09:00"},  # typo in a key
    ],
)
def test_invalid_rules_are_rejected_at_load_time(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        BusinessRules.model_validate(_valid_rules() | override)
